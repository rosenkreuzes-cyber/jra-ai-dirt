"""Build read-only source diagnostic then guarded cutover; no historical backdating."""
import argparse,datetime as dt,json,re,subprocess as sp,tempfile,time,urllib.request
from pathlib import Path
from zoneinfo import ZoneInfo

from stage12_cutover import (PROJECT,REGION,MAIN,WATCH,SCHEDULES,RETRY_SCHED,URI,
    cmd,get,run,job,task,container,scheds,no_active,pin,replace,require,success)

REPO=f"{REGION}-docker.pkg.dev/{PROJECT}/jra-odds/collector"
OLD=REPO+"@sha256:2540cedc096b56f0f63e9d135ffce4cf1afa3cea3c681984f0a2bbf602a4f137"
OLD_WATCH=REPO+"@sha256:f0ec77e8a791da47f5fb923f84117592d1117427ba32c23896eb034a9dda508f"
RAW="https://raw.githubusercontent.com/rosenkreuzes-cyber/jra-ai-dirt/"
FILES=("collect_t10_odds.py","jra_current_going.py","prepost_going.py","test_prepost_going.py")
GATE=Path("prepost_going_gate.json")
JST=ZoneInfo("Asia/Tokyo")
NAMES=(*SCHEDULES,RETRY_SCHED)
CHECK=r"""
from collections import Counter
import datetime as dt,os,json
import drive_db_store as store, race_services as races, release171 as release
from google.oauth2.service_account import Credentials
from google.auth.transport.requests import AuthorizedSession
from aux_release import pointer,check_pins
from race_settlement import verify_final
from pathlib import Path
import unittest
info=json.loads(os.environ["GOOGLE_SERVICE_ACCOUNT_JSON"])
def readonly():
    return AuthorizedSession(Credentials.from_service_account_info(info,scopes=[
        "https://www.googleapis.com/auth/drive.readonly",
        "https://www.googleapis.com/auth/devstorage.read_only"]))
store._session=readonly
assert unittest.TextTestRunner(verbosity=2).run(unittest.defaultTestLoader.loadTestsFromName("test_prepost_going")).wasSuccessful()
bucket=store.setting("ODDS_STAGING_BUCKET")
day=dt.date(2026,12,19)
with readonly() as s:
    rows=store.load_t10_stage(s,bucket,day.isoformat())
    p,_=pointer(s,bucket)
    assert p
    check_pins(p,release.DIGEST,release.STAGE12_SHA)
print("PREPOST_DIAG_HISTORY_POINTER",p["through"],flush=True)
assert rows,"2026-12-19 T10 record missing"
status=Counter(str(r.get("prediction_status") or "status absent") for r in rows.values())
print("PREPOST_DIAG_ARCHIVE",len(rows),sum(bool(r.get("prediction")) for r in rows.values()),dict(status),flush=True)
expected={rid[4:6] for rid in rows}
assert expected=={"06","07","09"},expected
for rid,r in sorted(rows.items()):
    c=r.get("card") or {}
    print("PREPOST_DIAG_ORIGINAL",rid,c.get("target_going"),r.get("prediction_status"),flush=True)
# Retrospective source-access check ONLY. Do not feed these post-race observations to a model.
from jra_current_going import read_current
actual=read_current(day,list(rows),lambda:dt.datetime.now(races.TRIO_JST))
observed={rid[4:6]:v[0] for rid,v in actual.items()}
print("PREPOST_DIAG_JRA_NOTICE_ACTUAL",observed,flush=True)
assert expected<=set(observed),"JRA公式開催お知らせの馬場供給元を全3場確認できません。配備を停止します。"
print("PREPOST_DIAG_REAL_SOURCE_OK",sorted(observed),flush=True)
# The actual model remains hash-pinned. Only import/read it, never score a completed race.
version,select=release.load_selection(day.isoformat())
assert "split12" in version and callable(select),version
print("PREPOST_DIAG_MODEL_OK",version,flush=True)
# Optional early maintenance gate. A failed current-day final-status check
# does not invalidate the source diagnostic; apply is then limited to 22:00 onward.
final_day=None
try:
    today=dt.datetime.now(races.TRIO_JST).date()
    verify_final(today)
    final_day=today.isoformat()
except Exception as exc:
    print("PREPOST_DIAG_FINAL_PENDING",type(exc).__name__,str(exc)[:150],flush=True)
print("PREPOST_GOING_CLOUD_OK",final_day or "AFTER_22_ONLY",flush=True)
"""


def fetch(commit,name):
    with urllib.request.urlopen(RAW+commit+"/"+name,timeout=30) as r:
        return r.read()


def preflight():
    previous=json.loads(Path("race_settlement_gate.json").read_text())
    require(previous["collector"]==OLD and previous["watch"]==OLD_WATCH,"Race-settlement baseline differs")
    retry=previous["retry"]
    require(re.fullmatch(r"jra-stage12-retry-\d{14}",retry)!=None,"Retry identifier")
    jobs={n:job(n) for n in (MAIN,WATCH,retry)}
    for n in jobs:
        c=container(jobs[n]);require(c["image"]==(OLD_WATCH if n==WATCH else OLD),"Unexpected image "+n)
        env={a["name"]:a.get("value") for a in c.get("env",[])}
        require(all(env.get(k)==v for k,v in {"JRA_AUTO_AUX":"1","JRA_2027_MODE":"frozen2026","JRA_COURSE_EXTRA":"1"}.items()),"Unexpected flags "+n)
    require(container(jobs[retry]).get("args")==["--retry-aux-today"],"Unexpected retry arguments")
    ss=scheds()
    for n,(_,cron,target) in SCHEDULES.items():
        require(ss[n]["state"]=="ENABLED" and ss[n]["schedule"]==cron and ss[n]["httpTarget"]["uri"]==URI+target+":run","Scheduler changed "+n)
    require(ss[RETRY_SCHED]["state"]=="ENABLED" and ss[RETRY_SCHED]["schedule"]=="0 19,21 * * *"
            and ss[RETRY_SCHED]["httpTarget"]["uri"]==URI+retry+":run","Retry scheduler changed")
    return jobs,{n:ss[n] for n in NAMES},retry


def source_probe(commit,suffix):
    # Test the public official route using the existing production image.
    # No database access, no odds replay, no update to production or its schedules.
    script=fetch(commit,"jra_current_going.py").decode("utf-8")+"""
day=dt.date(2026,12,19)
rids=["202606050501","202607040501","202609050501"]
print("PREPOST_JRA_SOURCE_PROBE_START",day,flush=True)
try:
    readings=read_current(day,rids,lambda:dt.datetime.now(JST))
    values={rid[4:6]:v[0] for rid,v in readings.items()}
    print("PREPOST_JRA_SOURCE_PROBE_ACTUAL",values,flush=True)
    assert set(values)=={"06","07","09"},"JRA公式馬場全3場未確認"
except Exception as exc:
    print("PREPOST_JRA_SOURCE_PROBE_FAILED",type(exc).__name__,str(exc)[:240],flush=True)
    raise
print("PREPOST_JRA_SOURCE_PROBE_OK",flush=True)
"""
    name="jra-prepost-source-"+suffix
    probe=job(WATCH)
    c=container(probe)
    c["command"]=["python"];c["args"]=["-c",script]
    task(probe)["maxRetries"]=0
    replace(probe,name)
    execution=sp.run(cmd("run","jobs","execute",name,"--wait"))
    logs=sp.check_output(["gcloud","logging","read",
        f'resource.type="cloud_run_job" AND resource.labels.job_name="{name}"',
        "--project",PROJECT,"--freshness=2h","--limit=50","--order=asc","--format=value(textPayload)"],text=True)
    print(logs,flush=True)
    execution.check_returncode();success(name)
    print("PREPOST_JRA_SOURCE_PROBE_VERIFIED",name,flush=True)


def build(commit):
    require(re.fullmatch(r"[0-9a-f]{40}",commit)!=None,"Supply full verified commit SHA")
    jobs,ss,retry=preflight()
    GATE.unlink(missing_ok=True)
    suffix=dt.datetime.now(dt.timezone.utc).strftime("%Y%m%d%H%M%S")
    source_probe(commit,suffix)
    collector,watch=(REPO+":prepost-going-"+x+"-"+suffix for x in ("collector","watch"))
    with tempfile.TemporaryDirectory() as d:
        p=Path(d)
        for n in FILES:(p/n).write_bytes(fetch(commit,n))
        checks="RUN cd /app && python -m py_compile collect_t10_odds.py prepost_going.py jra_current_going.py && python -m unittest -v test_prepost_going test_race_settlement test_course_extra test_course_exclusion\n"
        copy="COPY "+" ".join(FILES)+" /app/\n"
        for variant,base in (("collector",OLD),("watch",OLD_WATCH)):
            (p/("Dockerfile."+variant)).write_text("FROM "+base+"\n"+copy+checks)
        (p/"cloudbuild.json").write_text(json.dumps({"steps":[
            {"name":"gcr.io/cloud-builders/docker","args":["build","-f","Dockerfile.collector","-t",collector,"."]},
            {"name":"gcr.io/cloud-builders/docker","args":["build","-f","Dockerfile.watch","-t",watch,"."]}],
            "images":[collector,watch],"timeout":"1200s"}))
        run("builds","submit",p,"--config",p/"cloudbuild.json")
    collector,watch=pin(collector),pin(watch)
    diag="jra-prepost-going-check-"+suffix
    diagnostic=job(WATCH)
    c=container(diagnostic);c["image"]=watch;c["command"]=["python"];c["args"]=["-c",CHECK]
    task(diagnostic)["maxRetries"]=0
    replace(diagnostic,diag)
    execution=sp.run(cmd("run","jobs","execute",diag,"--wait"))
    logs=sp.check_output(["gcloud","logging","read",f'resource.type="cloud_run_job" AND resource.labels.job_name="{diag}"',
        "--project",PROJECT,"--freshness=2h","--limit=200","--order=asc","--format=value(textPayload)"],text=True)
    print(logs,flush=True);execution.check_returncode()
    require(container(job(diag))["image"]==watch,"Diagnostic digest differs");success(diag)
    # A delayed logging entry may preclude early cutover, but cannot create authorization.
    match=re.search(r"PREPOST_GOING_CLOUD_OK (\d{4}-\d{2}-\d{2})",logs)
    final_day=match.group(1) if match else None
    GATE.write_text(json.dumps(dict(commit=commit,collector=collector,watch=watch,retry=retry,diagnostic=diag,final_day=final_day),indent=2)+"\n")
    print("PREPOST_GOING_GATE_READY",collector,watch,flush=True)
    print("PRODUCTION_NOT_CHANGED",flush=True)


def idle(names):
    end=time.monotonic()+180
    while True:
        active=[]
        for n in names:
            try:no_active(n)
            except RuntimeError as e:
                if str(e)!="Active execution: "+n:raise
                active.append(n)
        if not active:return
        if time.monotonic()>=end:raise RuntimeError("Active jobs remain: "+", ".join(active))
        print("PREPOST_GOING_DRAIN",active,flush=True);time.sleep(5)


def safe_window(gate):
    now=dt.datetime.now(JST)
    require(now.hour>=22 or now.hour<7 or gate.get("final_day")==now.date().isoformat(),
            "当日最終競走の確定を確認できないため22時以降に適用してください")


def update_image(n,image):
    run("run","jobs","update",n,"--image",image)
    require(container(job(n))["image"]==image,"Image update readback "+n)


def resume(before):
    for n in NAMES:
        if before[n]["state"]=="ENABLED" and scheds()[n]["state"]!="ENABLED":
            run("scheduler","jobs","resume",n,scheduler=True)
    done=scheds()
    require(all(done[n]["state"]==before[n]["state"] and done[n]["schedule"]==before[n]["schedule"]
                and done[n]["httpTarget"]["uri"]==before[n]["httpTarget"]["uri"] for n in NAMES),"Scheduler restore check")


def apply():
    gate=json.loads(GATE.read_text())
    jobs,before,retry=preflight()
    require(retry==gate["retry"],"Retry mismatch")
    require(container(job(gate["diagnostic"]))["image"]==gate["watch"],"Diagnostic image changed")
    success(gate["diagnostic"])
    for n in FILES:require(fetch("main",n)==fetch(gate["commit"],n),"Main differs from verified code: "+n)
    safe_window(gate)
    previous={n:container(j)["image"] for n,j in jobs.items()}
    backup=Path.home()/("prepost_going_rollback_"+dt.datetime.now(JST).strftime("%Y%m%d%H%M%S"))
    backup.mkdir(mode=0o700)
    (backup/"images.json").write_text(json.dumps(previous,indent=2))
    print("PREPOST_GOING_ROLLBACK_BACKUP",backup,flush=True)
    changed=[]
    try:
        for n in NAMES:run("scheduler","jobs","pause",n,scheduler=True)
        require(all(scheds()[n]["state"]=="PAUSED" for n in NAMES),"Pause readback")
        idle(jobs);time.sleep(5);idle(jobs);safe_window(gate)
        for n in (MAIN,retry,WATCH):
            changed.append(n)
            update_image(n,gate["watch"] if n==WATCH else gate["collector"])
        resume(before)
        print("PREPOST_GOING_PRODUCTION_OK",flush=True)
    except BaseException:
        try:
            for n in changed:update_image(n,previous[n])
        finally:
            resume(before)
        print("PREPOST_GOING_ROLLBACK_OK",flush=True)
        raise


if __name__=="__main__":
    parser=argparse.ArgumentParser()
    group=parser.add_mutually_exclusive_group(required=True)
    group.add_argument("--prepare",metavar="COMMIT")
    group.add_argument("--apply",action="store_true")
    a=parser.parse_args()
    if a.prepare:build(a.prepare)
    else:apply()
