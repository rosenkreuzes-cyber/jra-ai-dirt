"""Build and verify dynamic end-of-racing settlement on the deployed course-exclusion images.
After the Streamlit main branch is updated, --apply pins all three jobs
with rollback. Existing schedules, secrets, private models and DBs remain.
"""
import argparse
import datetime as dt
import json
import re
import subprocess as sp
import tempfile
import time
import urllib.request
from pathlib import Path
from zoneinfo import ZoneInfo
import yaml

from stage12_cutover import (PROJECT,REGION,MAIN,WATCH,MORNING,RETRY_SCHED,
    COLLECTOR,WATCH_NEW,SCHEDULES,URI,cmd,get,run,job,task,container,scheds,
    no_active,pin,replace,require,success)

REPO=COLLECTOR.split("@")[0]
COLLECTOR=REPO+"@sha256:facbacb4275310c9d01f30b031bc3e8eb33393a77868760f4805718bf0bcc4b0"
WATCH_NEW=REPO+"@sha256:65d2a621d00e9b7f6521d060a503e8959d504794f3a9a762b1d8913173d665d3"
RAW="https://raw.githubusercontent.com/rosenkreuzes-cyber/jra-ai-dirt/"
MANIFEST=Path("race_settlement_gate.json")
FILES=("race_settlement.py","collect_t10_odds.py","race_services.py","refresh_aux.py",
       "patch_settlement_watch.py","test_race_settlement.py")
SCHEDULE_NAMES=(*SCHEDULES,RETRY_SCHED)
EXPECTED_OLD={MAIN:COLLECTOR,WATCH:WATCH_NEW}
CHECK = """
import json,os,sys,datetime as dt
sys.path.insert(0,"/app")
from google.oauth2.service_account import Credentials
from google.auth.transport.requests import AuthorizedSession
import drive_db_store as store
import release171 as release
from aux_release import pointer,check_pins,current_folder
from aux_history import cutoff
from wager_policy import COURSE_EXTRA_RULES,COURSE_EXCLUSIONS,course_extra_enabled
from pathlib import Path
# Only read scopes; do not run the production watcher, collector or notification.
info=json.loads(os.environ["GOOGLE_SERVICE_ACCOUNT_JSON"])
def readonly():
    return AuthorizedSession(Credentials.from_service_account_info(info,scopes=[
        "https://www.googleapis.com/auth/drive.readonly",
        "https://www.googleapis.com/auth/devstorage.read_only"]))
store._session=readonly
bucket=store.setting("ODDS_STAGING_BUCKET")
assert store.setting("JRA_AUTO_AUX")=="1"
assert store.setting("JRA_2027_MODE")=="frozen2026"
assert course_extra_enabled("2026-12-19",store.setting("JRA_COURSE_EXTRA"))
with readonly() as s:
    p,_=pointer(s,bucket)
    assert p
    check_pins(p,release.DIGEST,release.STAGE12_SHA)
    stage=store.load_t10_stage(s,bucket,"2026-12-12")
    assert len(stage)==18
folder=current_folder(release.DIGEST,release.STAGE12_SHA)
assert cutoff(folder/"aux171.sqlite","history")==cutoff(folder/"history.sqlite","past")==p["through"]
print("COURSE_EXTRA_HISTORY_OK",p["through"],flush=True)
# Run all offline regression suites, including true collector integration.
import unittest
suite=unittest.defaultTestLoader.loadTestsFromNames(["test_race_settlement","test_course_extra","test_course_exclusion"])
assert unittest.TextTestRunner(verbosity=2).run(suite).wasSuccessful()
# Read-only real historical final-race replay including non-dirt races.
# Never create a prediction, update Drive/history, or send a notification.
from race_settlement import final_posts,published_finals
d=dt.date(2026,12,12)
posts=final_posts(d)
assert set(posts)=={"202606050312","202609050312","202607040312"}, "Expected exact historical final races"
print("RACE_SETTLEMENT_PROGRAM_OK", sorted(posts),flush=True)
actual=published_finals(d,posts)
assert set(actual)==set(posts)
assert posts["202609050312"][1].strftime("%H:%M")=="16:00"
assert actual["202609050312"][1].strftime("%H:%M")=="16:01"
for rid,(venue,post) in sorted(actual.items()):
    print("RACE_SETTLEMENT_REPLAY_OK",venue,rid,"scheduled="+posts[rid][1].isoformat(),"published="+post.isoformat(),"source=JRA",flush=True)
print("RACE_SETTLEMENT_CLOUD_OK",flush=True)
"""

def retry_name():
    g=json.loads(Path("course_exclusion_gate.json").read_text())
    require(g["collector"]==COLLECTOR and g["watch"]==WATCH_NEW,"Prior course-exclusion gate differs")
    n=g["retry"]
    require(re.fullmatch(r"jra-stage12-retry-\d{14}",n),"Retry job name")
    return n

def preflight():
    retry=retry_name()
    jobs={n:job(n) for n in (MAIN,WATCH,retry)}
    for n,img in {**EXPECTED_OLD,retry:COLLECTOR}.items():
        require(container(jobs[n])["image"]==img,"Current production image differs: "+n)
        env={e["name"]:e.get("value") for e in container(jobs[n]).get("env",[])}
        require(env.get("JRA_AUTO_AUX")=="1" and env.get("JRA_2027_MODE")=="frozen2026" and env.get("JRA_COURSE_EXTRA")=="1","Production flags: "+n)
    require(container(jobs[retry]).get("args")==["--retry-aux-today"],"Retry arguments")
    ss=scheds()
    for n,(_,schedule,target) in SCHEDULES.items():
        a=ss[n]
        require(a["state"]=="ENABLED" and a["schedule"]==schedule and a["httpTarget"]["uri"]==URI+target+":run","Scheduler differs: "+n)
    a=ss[RETRY_SCHED]
    require(a["state"]=="ENABLED" and a["schedule"]=="0 19,21 * * *" and a["httpTarget"]["uri"]==URI+retry+":run","Retry schedule")
    return jobs,{n:ss[n] for n in SCHEDULE_NAMES},retry

def fetch(commit,name):
    with urllib.request.urlopen(RAW+commit+"/"+name,timeout=30) as r:
        return r.read()

def build(commit):
    require(re.fullmatch(r"[0-9a-f]{40}",commit),"Pin full GitHub commit")
    jobs,ss,retry=preflight()
    stamp=dt.datetime.now(dt.timezone.utc).strftime("%Y%m%d%H%M%S")
    collector=REPO+":race-settlement-collector-"+stamp
    watch=REPO+":race-settlement-watch-"+stamp
    with tempfile.TemporaryDirectory() as d:
        p=Path(d)
        for name in FILES:(p/name).write_bytes(fetch(commit,name))
        copy="COPY "+" ".join(FILES)+" /app/\n"
        tests=("RUN cd /app && python -m py_compile race_settlement.py collect_t10_odds.py race_services.py refresh_aux.py "
               "&& python -m unittest -v test_race_settlement test_course_extra test_course_exclusion\n")
        (p/"Dockerfile.collector").write_text(f"FROM {COLLECTOR}\n"+copy+tests)
        (p/"Dockerfile.watch").write_text(f"FROM {WATCH_NEW}\n"+copy+
            "RUN python /app/patch_settlement_watch.py && python -m py_compile /app/watch171.py\n"+tests)
        config={"steps":[{"name":"gcr.io/cloud-builders/docker",
                          "args":["build","-f","Dockerfile.collector","-t",collector,"."]},
                         {"name":"gcr.io/cloud-builders/docker",
                          "args":["build","-f","Dockerfile.watch","-t",watch,"."]}],
                "images":[collector,watch],"timeout":"1200s"}
        (p/"cloudbuild.json").write_text(json.dumps(config))
        run("builds","submit",p,"--config",p/"cloudbuild.json")
    collector,watch=pin(collector),pin(watch)
    name="jra-settlement-check-"+stamp
    diagnostic=job(WATCH); c=container(diagnostic)
    c["image"]=watch;c["command"]=["python"];c["args"]=["-c",CHECK]
    task(diagnostic)["maxRetries"]=0
    # Execute only read-only diagnostic, not the original watcher.
    replace(diagnostic,name)
    result=sp.run(cmd("run","jobs","execute",name,"--wait"))
    sp.run(["gcloud","logging","read",f'resource.type="cloud_run_job" AND resource.labels.job_name="{name}"',
            "--project",PROJECT,"--freshness=2h","--limit=100","--order=asc","--format=value(textPayload)"])
    result.check_returncode()
    # Read back exact digest on the successful diagnostic.
    require(container(job(name))["image"]==watch,"Diagnostic image mismatch")
    success(name)
    MANIFEST.write_text(json.dumps(dict(commit=commit,collector=collector,watch=watch,
                              retry=retry,diagnostic=name),indent=2)+"\n")
    print("RACE_SETTLEMENT_GATE_READY",collector,watch,flush=True)
    print("PRODUCTION_NOT_CHANGED",flush=True)

def wait_inactive(names, seconds=180):
    """Drain already submitted jobs after their schedulers have been paused."""
    deadline=time.monotonic()+seconds
    while True:
        active=[]
        for n in names:
            try:no_active(n)
            except RuntimeError as e:
                if str(e)!="Active execution: "+n:raise
                active.append(n)
        if not active:
            print("RACE_SETTLEMENT_JOBS_IDLE",flush=True)
            return
        if time.monotonic()>=deadline:
            raise RuntimeError("Active jobs did not finish; no forced cancellation: "+", ".join(active))
        print("RACE_SETTLEMENT_DRAIN",", ".join(active),flush=True)
        time.sleep(5)

def restore_schedulers(before):
    for n in SCHEDULE_NAMES:
        current=scheds()[n]["state"]
        if before[n]["state"]=="ENABLED" and current!="ENABLED":
            run("scheduler","jobs","resume",n,scheduler=True)

def rollback(backup):
    old=json.loads((backup/"manifest.json").read_text())
    for n in SCHEDULE_NAMES:
        if scheds()[n]["state"]=="ENABLED":run("scheduler","jobs","pause",n,scheduler=True)
    wait_inactive((MAIN,WATCH,old["retry"]))
    for n in (MAIN,WATCH,old["retry"]):
        replace(yaml.safe_load((backup/(n+".yaml")).read_text()),n)
    for n in SCHEDULE_NAMES:
        if scheds()[n]["state"]!="ENABLED":run("scheduler","jobs","resume",n,scheduler=True)
    print("RACE_SETTLEMENT_ROLLBACK_OK",backup,flush=True)

def apply():
    gate=json.loads(MANIFEST.read_text())
    jobs,ss,retry=preflight()
    require(gate["retry"]==retry,"Retry mismatch")
    require(container(job(gate["diagnostic"]))["image"]==gate["watch"],"Diagnostic image changed")
    success(gate["diagnostic"])
    # Do not switch unless the exact verified commit has reached Streamlit main.
    require(re.fullmatch(r"[0-9a-f]{40}",gate["commit"]),"Commit mismatch")
    for name in (*FILES,"app.py","wager_policy.py","annual_policy.py"):
        require(fetch("main",name)==fetch(gate["commit"],name),"GitHub main is not the verified app: "+name)
    now=dt.datetime.now(ZoneInfo("Asia/Tokyo"))
    # Permit maintenance outside racing dates or outside the active window.
    # The 2026/2027 calendar comes from the same immutable source.
    ns={}
    exec(compile(fetch(gate["commit"],"annual_policy.py"),"annual_policy.py","exec"),ns)
    require(not ns["planned"](now.date()) or now.hour>=22 or now.hour<7,"Race-day active hours: no update")
    backup=Path.home()/("race_settlement_rollback_"+now.strftime("%Y%m%d%H%M%S"))
    backup.mkdir(mode=0o700)
    for n,j in jobs.items():
        p=backup/(n+".yaml");p.write_text(yaml.safe_dump(j));p.chmod(0o600)
    (backup/"manifest.json").write_text(json.dumps(gate))
    print("RACE_SETTLEMENT_ROLLBACK_BACKUP",backup,flush=True)
    changed=False
    try:
        for n in SCHEDULE_NAMES:run("scheduler","jobs","pause",n,scheduler=True)
        require(all(scheds()[n]["state"]=="PAUSED" for n in SCHEDULE_NAMES),"Scheduler pause readback")
        wait_inactive(jobs)
        # A second read catches executions submitted just before the pause.
        time.sleep(5)
        wait_inactive(jobs)
        current=dt.datetime.now(ZoneInfo("Asia/Tokyo"))
        require(not ns["planned"](current.date()) or current.hour>=22 or current.hour<7,
                "Race-day active hours after drain: no update")
        for n,img in ((MAIN,gate["collector"]),(retry,gate["collector"]),(WATCH,gate["watch"])):
            changed=True
            run("run","jobs","update",n,"--image",img,"--update-env-vars","JRA_COURSE_EXTRA=1")
            c=container(job(n));require(c["image"]==img,"Image readback: "+n)
            require({x["name"]:x.get("value") for x in c.get("env",[])}.get("JRA_COURSE_EXTRA")=="1","Flag readback")
        for n in SCHEDULE_NAMES:run("scheduler","jobs","resume",n,scheduler=True)
        final=scheds()
        require(all(final[n]["state"]=="ENABLED" and final[n]["schedule"]==ss[n]["schedule"]
                    and final[n]["httpTarget"]["uri"]==ss[n]["httpTarget"]["uri"] for n in SCHEDULE_NAMES),"Scheduler readback")
        print("RACE_SETTLEMENT_PRODUCTION_OK",flush=True)
    except BaseException:
        print("RACE_SETTLEMENT_CUTOVER_FAILED",backup,flush=True)
        if changed:
            rollback(backup)
        else:
            restore_schedulers(ss)
            require(all(scheds()[n]["state"]==ss[n]["state"] for n in SCHEDULE_NAMES),"Scheduler restoration incomplete")
            print("RACE_SETTLEMENT_ABORTED_NO_IMAGE_CHANGE",flush=True)
        raise

def main():
    parser=argparse.ArgumentParser(description=__doc__)
    group=parser.add_mutually_exclusive_group(required=True)
    group.add_argument("--prepare",metavar="COMMIT")
    group.add_argument("--apply",action="store_true")
    group.add_argument("--rollback",type=Path)
    args=parser.parse_args()
    if args.prepare:build(args.prepare)
    elif args.apply:apply()
    else:rollback(args.rollback)

if __name__=="__main__":main()
