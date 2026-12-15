"""Guarded Cloud Run/Scheduler cutover. Default is a read-only preflight."""
import argparse
import datetime as dt
import json
import os
import re
import subprocess as sp
import tempfile
from pathlib import Path
from zoneinfo import ZoneInfo
import yaml

PROJECT = "sublime-bongo-510509-n4"
REGION = "asia-northeast1"
MAIN = "jra-t10-odds"
WATCH = "jra-171-watch"
MORNING = "jra-t10-odds-weekend"
RETRY_SCHED = "jra-stage12-retry-daily"
OLD = "asia-northeast1-docker.pkg.dev/sublime-bongo-510509-n4/jra-odds/collector@sha256:2c69856ae075d39fdd64a2f51c0eb0691888da94519b97d95f9c040aae11cf18"
URI = f"https://run.googleapis.com/v2/projects/{PROJECT}/locations/{REGION}/jobs/"

def cmd(*args, scheduler=False, regional=True):
    return ["gcloud", *map(str,args), "--project",PROJECT,
            *(["--location" if scheduler else "--region",REGION] if regional else []),
            "--quiet"]

def get(*args, scheduler=False, regional=True):
    return sp.check_output(cmd(*args,scheduler=scheduler,regional=regional),text=True)

def run(*args, scheduler=False, regional=True):
    sp.run(cmd(*args,scheduler=scheduler,regional=regional),check=True)

def job(name):
    return yaml.safe_load(get("run","jobs","describe",name,"--format=export"))

def task(j):
    return j["spec"]["template"]["spec"]["template"]["spec"]

def scheds():
    return {j["name"].rsplit("/",1)[-1]:j for j in
            json.loads(get("scheduler","jobs","list","--format=json",scheduler=True))}

def require(ok,message):
    if not ok:
        raise RuntimeError(message)

def no_active(name):
    rows = json.loads(get("run","jobs","executions","list","--job",name,"--limit=20","--format=json"))
    require(not any(not x.get("status",{}).get("completionTime") for x in rows),
            "Active execution: "+name)

def pin(tag):
    raw = json.loads(get("artifacts","docker","images","describe",tag,"--format=json",regional=False))
    digest = raw.get("image_summary",{}).get("digest")
    require(bool(digest and re.fullmatch(r"sha256:[0-9a-f]{64}",digest)),
            "Could not verify image digest")
    return tag.rsplit(":",1)[0]+"@"+digest

def replace(j,name):
    j["metadata"] = {"name":name}
    with tempfile.TemporaryDirectory() as d:
        p = Path(d)/"job.yaml"
        p.write_text(yaml.safe_dump(j,sort_keys=False))
        p.chmod(0o600)
        run("run","jobs","replace",p)

def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--apply",action="store_true")
    parser.add_argument("--watch-reviewed-safe",action="store_true")
    parser.add_argument("--streamlit-ready",action="store_true")
    args=parser.parse_args()
    gate=json.loads(Path("stage12_release_gate.json").read_text())
    image=gate["image"]
    retry=gate["retry"]
    diag=gate["diagnostic"]
    require(re.fullmatch(r"jra-stage12-retry-\d{14}",retry),"Invalid retry job")
    require(re.fullmatch(r"jra-stage12-gate-\d{14}",diag),"Invalid diagnostic job")
    require(image.startswith(OLD.split("@")[0]+":stage12-integrated-"),"Invalid image")
    prod=job(MAIN)
    old=task(prod)["containers"][0]
    require(old["image"]==OLD,"Production changed since review; stop")
    dc=task(job(diag))["containers"][0]
    rc=task(job(retry))["containers"][0]
    require(dc["image"]==rc["image"]==image,"Candidate mismatch")
    require(rc.get("args")==["--retry-aux-today"],"Retry command mismatch")
    require(task(prod).get("serviceAccountName")==task(job(retry)).get("serviceAccountName"),
            "Retry identity mismatch")
    env={x["name"]:x.get("value") for x in rc.get("env",[])}
    require(env.get("JRA_AUTO_AUX")=="1" and env.get("JRA_2027_MODE")=="frozen2026","Retry flags missing")
    releases=json.loads(get("run","jobs","executions","list","--job",diag,"--limit=10","--format=json"))
    require(any(any(c.get("type")=="Completed" and c.get("status")=="True"
                    for c in e.get("status",{}).get("conditions",[])) for e in releases),
            "No successful diagnostic execution")
    image_pin=pin(image)
    ss=scheds()
    morning=ss[MORNING]
    h=morning["httpTarget"]
    require(h["uri"]==URI+MAIN+":run" and h.get("httpMethod")=="POST","Morning target changed")
    require(morning.get("schedule")=="20 8 * * SAT,SUN" and morning.get("timeZone")=="Asia/Tokyo"
            and morning.get("state")=="ENABLED","Morning schedule changed")
    oauth=h.get("oauthToken",{})
    sa=oauth.get("serviceAccountEmail")
    scope=oauth.get("scope") or "https://www.googleapis.com/auth/cloud-platform"
    require(sa,"Existing OAuth scheduler identity unavailable")
    require(RETRY_SCHED not in ss,"Retry schedule already exists; inspect before changing")
    print("CANDIDATE_PIN",image_pin,flush=True)
    print("MORNING_CURRENT",morning["schedule"],morning["timeZone"],flush=True)
    print("RETRY_PLAN",retry,"0 19,21 * * *",flush=True)
    print("WATCH_UNCHANGED",WATCH,flush=True)
    if not args.apply:
        print("READ_ONLY_PREFLIGHT_OK",flush=True)
        return
    require(args.watch_reviewed_safe and args.streamlit_ready,
            "Review watch writes and confirm deployed Streamlit before activation")
    now=dt.datetime.now(ZoneInfo("Asia/Tokyo"))
    require(now.weekday()<5 and now.hour>=22 or now.weekday()<5 and now.hour<7,
            "Cutover outside racing hours only; review holiday calendar")
    for n in (MAIN,WATCH,retry):
        no_active(n)
    backup=Path.home()/("stage12_rollback_"+now.strftime("%Y%m%d%H%M%S"))
    backup.mkdir(mode=0o700)
    for n,data in (("production.yaml",prod),("morning.json",morning),("retry.yaml",job(retry))):
        p=backup/n
        p.write_text(yaml.safe_dump(data))
        p.chmod(0o600)
    print("ROLLBACK_BACKUP",backup,flush=True)
    paused=False
    changed=False
    created=False
    try:
        run("scheduler","jobs","pause",MORNING,scheduler=True)
        paused=True
        no_active(MAIN)
        # Pin both images; preserve existing secrets and every unrelated env var.
        run("run","jobs","update",retry,"--image",image_pin)
        run("run","jobs","update",MAIN,"--image",image_pin,
            "--update-env-vars","JRA_AUTO_AUX=1,JRA_2027_MODE=frozen2026")
        changed=True
        run("run","jobs","add-iam-policy-binding",retry,
            "--member","serviceAccount:"+sa,"--role","roles/run.invoker")
        run("scheduler","jobs","update","http",MORNING,
            "--schedule","20 8 * * *","--time-zone","Asia/Tokyo",scheduler=True)
        run("scheduler","jobs","create","http",RETRY_SCHED,
            "--schedule","0 19,21 * * *","--time-zone","Asia/Tokyo",
            "--uri",URI+retry+":run","--http-method","POST",
            "--oauth-service-account-email",sa,"--oauth-token-scope",scope,
            "--headers","Content-Type=application/json","--message-body","{}",
            "--max-retry-attempts","0",scheduler=True)
        created=True
        require(task(job(MAIN))["containers"][0]["image"]==image_pin,"Main image readback failed")
        require(task(job(retry))["containers"][0]["image"]==image_pin,"Retry image readback failed")
        run("scheduler","jobs","resume",MORNING,scheduler=True)
        final=scheds()
        require(final[MORNING]["state"]=="ENABLED" and final[MORNING]["schedule"]=="20 8 * * *"
                and final[RETRY_SCHED]["state"]=="ENABLED"
                and final[RETRY_SCHED]["schedule"]=="0 19,21 * * *","Scheduler readback failed")
        print("CLOUD_RUN_SCHEDULER_CUTOVER_OK",flush=True)
    except BaseException:
        print("CUTOVER_FAILED: attempting rollback; backup",backup,flush=True)
        try:
            if RETRY_SCHED in scheds():
                run("scheduler","jobs","delete",RETRY_SCHED,scheduler=True)
            replace(prod,MAIN)
            run("scheduler","jobs","update","http",MORNING,
                "--schedule",morning["schedule"],"--time-zone",morning["timeZone"],scheduler=True)
            run("scheduler","jobs","resume",MORNING,scheduler=True)
            print("ROLLBACK_MAIN_OK",flush=True)
        except Exception as e:
            print("ROLLBACK_INCOMPLETE",type(e).__name__,"inspect backup",backup,flush=True)
        raise

if __name__=="__main__":
    main()
