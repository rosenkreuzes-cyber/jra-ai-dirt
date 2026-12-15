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

WATCH_OLD=OLD.split("@")[0]+"@sha256:8da19e42ce3ab9d561e48a1851a39fa1deab68d9d09ee402d82027f0ae1df22f"
COLLECTOR=OLD.split("@")[0]+"@sha256:744efd1586e5cb252abe7d740064c6ba10a3598c62d43747f05e0db119e4bd00"
WATCH_NEW=OLD.split("@")[0]+"@sha256:498aedf3178f3f2492e12707a793d80f0127523986d8e3cc178e0a02579a40a4"
WATCH_DAY="jra-171-watch-weekend"
WATCH_FINAL="jra-171-watch-retention"
SCHEDULES={MORNING:("20 8 * * SAT,SUN","20 8 * * *",MAIN),
           WATCH_DAY:("*/5 8-18 * * SAT,SUN","*/5 8-18 * * *",WATCH),
           WATCH_FINAL:("20 12 * * MON-FRI","45,50,55 21 * * *",WATCH)}
FLAGS="JRA_AUTO_AUX=1,JRA_2027_MODE=frozen2026"

def container(j):
    return task(j)["containers"][0]

def success(name):
    rows=json.loads(get("run","jobs","executions","list","--job",name,"--limit=10","--format=json"))
    require(any(any(c.get("type")=="Completed" and c.get("status")=="True"
                    for c in e.get("status",{}).get("conditions",[])) for e in rows),
            "No successful diagnostic: "+name)

def restore(backup):
    jobs={n:yaml.safe_load((backup/(n+".yaml")).read_text())
          for n in (MAIN,WATCH,(backup/"retry-name.txt").read_text().strip())}
    before=json.loads((backup/"schedulers.json").read_text())
    failures=[]
    def attempt(fn,*a,**kw):
        try:fn(*a,**kw)
        except Exception as e:failures.append(type(e).__name__)
    if RETRY_SCHED in scheds():
        attempt(run,"scheduler","jobs","pause",RETRY_SCHED,scheduler=True)
        attempt(run,"scheduler","jobs","delete",RETRY_SCHED,scheduler=True)
    for n in SCHEDULES:
        attempt(run,"scheduler","jobs","pause",n,scheduler=True)
    for n,j in jobs.items():attempt(replace,j,n)
    for n in SCHEDULES:
        attempt(run,"scheduler","jobs","update","http",n,"--schedule",before[n]["schedule"],
                "--time-zone",before[n]["timeZone"],scheduler=True)
    if not failures:
        for n in SCHEDULES:
            attempt(run,"scheduler","jobs","resume",n,scheduler=True)
    require(not failures,"ROLLBACK_INCOMPLETE: "+str(backup)+" "+str(failures))
    print("ROLLBACK_OK",str(backup),flush=True)

def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--apply",action="store_true")
    parser.add_argument("--streamlit-ready",action="store_true")
    parser.add_argument("--rollback",type=Path)
    args=parser.parse_args()
    if args.rollback:
        require(not args.apply,"Choose apply or rollback")
        restore(args.rollback)
        return
    oldgate=json.loads(Path("stage12_release_gate.json").read_text())
    gate=json.loads(Path("stage12_watch_gate.json").read_text())
    retry=gate["retry"];diag=gate["diagnostic"]
    require(re.fullmatch(r"jra-stage12-retry-\d{14}",retry) and retry==oldgate["retry"],"Retry mismatch")
    require(re.fullmatch(r"jra-stage12-watch-replay-\d{14}",diag),"Invalid watch diagnostic")
    require(gate["collector"]==COLLECTOR and gate["watch"]==WATCH_NEW,"Unverified image")
    jobs={n:job(n) for n in (MAIN,WATCH,retry)}
    require(container(jobs[MAIN])["image"]==OLD,"Main changed")
    require(container(jobs[WATCH])["image"]==WATCH_OLD,"Watch changed")
    require(container(jobs[retry])["image"] in (oldgate["image"],pin(oldgate["image"])),"Retry changed")
    require(container(jobs[retry]).get("args")==["--retry-aux-today"],"Retry command")
    require(task(jobs[MAIN]).get("serviceAccountName")==task(jobs[retry]).get("serviceAccountName"),"Retry identity")
    require(container(job(diag))["image"]==WATCH_NEW,"Watch diagnostic digest")
    success(diag);success(oldgate["diagnostic"])
    before=scheds()
    require(RETRY_SCHED not in before,"Retry scheduler exists")
    for n,(old,new,target) in SCHEDULES.items():
        j=before[n]; h=j["httpTarget"]
        require(j["schedule"]==old and j["timeZone"]=="Asia/Tokyo" and j["state"]=="ENABLED","Scheduler changed: "+n)
        require(h["uri"]==URI+target+":run" and h["httpMethod"]=="POST","Scheduler target changed: "+n)
        print("SCHEDULER_PLAN",n,old,"=>",new,flush=True)
    oauth=before[MORNING]["httpTarget"].get("oauthToken",{})
    sa=oauth.get("serviceAccountEmail")
    require(sa,"Morning OAuth identity missing")
    scope=oauth.get("scope") or "https://www.googleapis.com/auth/cloud-platform"
    print("VERIFIED_COLLECTOR",COLLECTOR,flush=True)
    print("VERIFIED_WATCH",WATCH_NEW,flush=True)
    print("RETRY_PLAN",retry,"0 19,21 * * *",flush=True)
    if not args.apply:
        print("READ_ONLY_PREFLIGHT_OK",flush=True)
        return
    require(args.streamlit_ready,"Confirm Streamlit secrets and coordinated main deployment first")
    now=dt.datetime.now(ZoneInfo("Asia/Tokyo"))
    require(now.hour>=22 or now.hour<7,"Cutover only outside scheduler windows")
    for n in jobs:no_active(n)
    backup=Path.home()/("stage12_rollback_"+now.strftime("%Y%m%d%H%M%S"))
    backup.mkdir(mode=0o700)
    def save(name,data):
        p=backup/name;p.write_text(data);p.chmod(0o600)
    for n,j in jobs.items():save(n+".yaml",yaml.safe_dump(j))
    save("retry-name.txt",retry)
    save("schedulers.json",json.dumps({n:before[n] for n in SCHEDULES}))
    print("ROLLBACK_BACKUP",backup,flush=True)
    try:
        for n in SCHEDULES:run("scheduler","jobs","pause",n,scheduler=True)
        for n in jobs:no_active(n)
        for n,image in ((MAIN,COLLECTOR),(WATCH,WATCH_NEW),(retry,COLLECTOR)):
            run("run","jobs","update",n,"--image",image,"--update-env-vars",FLAGS)
        # Bind only the existing scheduler's identity to the unscheduled retry job.
        run("run","jobs","add-iam-policy-binding",retry,"--member","serviceAccount:"+sa,"--role","roles/run.invoker")
        for n,(_,schedule,_) in SCHEDULES.items():
            run("scheduler","jobs","update","http",n,"--schedule",schedule,"--time-zone","Asia/Tokyo",scheduler=True)
        run("scheduler","jobs","create","http",RETRY_SCHED,"--schedule","0 19,21 * * *",
            "--time-zone","Asia/Tokyo","--uri",URI+retry+":run","--http-method","POST",
            "--oauth-service-account-email",sa,"--oauth-token-scope",scope,
            "--headers","Content-Type=application/json","--message-body","{}",
            "--max-retry-attempts","0",scheduler=True)
        for n,image in ((MAIN,COLLECTOR),(WATCH,WATCH_NEW),(retry,COLLECTOR)):
            c=container(job(n));require(c["image"]==image,"Image readback "+n)
            env={x["name"]:x.get("value") for x in c.get("env",[])}
            require(env.get("JRA_AUTO_AUX")=="1" and env.get("JRA_2027_MODE")=="frozen2026","Flag readback "+n)
        for n in SCHEDULES:run("scheduler","jobs","resume",n,scheduler=True)
        final=scheds()
        for n,(_,schedule,target) in SCHEDULES.items():
            j=final[n];require(j["state"]=="ENABLED" and j["schedule"]==schedule and j["httpTarget"]["uri"]==URI+target+":run","Schedule readback "+n)
        j=final[RETRY_SCHED]
        require(j["state"]=="ENABLED" and j["schedule"]=="0 19,21 * * *" and j["httpTarget"]["uri"]==URI+retry+":run","Retry readback")
        print("CLOUD_RUN_SCHEDULER_CUTOVER_OK",flush=True)
    except BaseException:
        print("CUTOVER_FAILED; restoring",backup,flush=True)
        restore(backup)
        raise

if __name__=="__main__":
    main()
