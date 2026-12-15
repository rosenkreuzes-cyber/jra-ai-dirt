"""Resume the existing watch candidate using archived T10 and Drive cards.
No build, no production updates, no public fetch, no Drive/GCS writes.
"""
import datetime as dt
import json
import subprocess as sp
import tempfile
from pathlib import Path
import yaml

PROJECT="sublime-bongo-510509-n4"
REGION="asia-northeast1"
REPO=f"{REGION}-docker.pkg.dev/{PROJECT}/jra-odds/collector"
STAMP="20261215134918"
SOURCE_JOB="jra-stage12-watch-check-"+STAMP
SOURCE="fabe8305412808037b1393f7e80816ec736fd504"

CHECK = """
import ast,datetime as dt,itertools,json,os
from pathlib import Path
from google.oauth2.service_account import Credentials
from google.auth.transport.requests import AuthorizedSession
import drive_db_store as store
import release171 as release
from aux_release import pointer,current_folder,check_pins
from aux_history import cutoff
from watch_stage12_support import selection,expected_model
from integrated_index import score
from wager_policy import wager_exclusion_reasons
from annual_policy import planned

DAY="2026-12-12"
# Six races previously reproduced using the archived T10 markets and stored
# Drive cards in the handover s10/audit.csv. These are retrospective tests,
# not original stage12 predictions; never insert a prediction record.
EXPECTED={
 "202606050307":[8,10,12,15],
 "202606050310":[2,3,5,14],
 "202606050312":[6,10,13,16],
 "202607040303":[2,3,5,9],
 "202607040312":[3,5,12,14],
 "202609050308":[2,3,4,5],
}
def require(ok,message):
    if not ok:raise AssertionError(message)
info=json.loads(os.environ["GOOGLE_SERVICE_ACCOUNT_JSON"])
def readonly():
    return AuthorizedSession(Credentials.from_service_account_info(info,scopes=[
        "https://www.googleapis.com/auth/drive.readonly",
        "https://www.googleapis.com/auth/devstorage.read_only"]))
store._session=readonly
bucket=store.setting("ODDS_STAGING_BUCKET")
require(store.setting("JRA_AUTO_AUX")=="1" and store.setting("JRA_2027_MODE")=="frozen2026","model flags")
with readonly() as s:
    p,_=pointer(s,bucket)
    require(p is not None and p["through"]=="2026-12-13","pointer date")
    check_pins(p,release.DIGEST,release.STAGE12_SHA)
    stage=store.load_t10_stage(s,bucket,DAY)
require(len(stage)==18,"T10 count")
folder=current_folder(release.DIGEST,release.STAGE12_SHA)
require(cutoff(folder/"aux171.sqlite","history")==cutoff(folder/"history.sqlite","past")=="2026-12-13","pointer files")
print("WATCH_POINTER_OK",p["through"],flush=True)
print("ARCHIVED_STAGE_COUNTS",len(stage),
      "cards",sum(bool(r.get("card")) for r in stage.values()),
      "predictions",sum(bool(r.get("prediction")) for r in stage.values()),flush=True)
with readonly() as s:
    path,meta=store._ensure_local(s)
# Pin the verified Drive copy during this read-only diagnostic.
store._ensure_local=lambda s:(path,meta)
day_record=store.read_records("integrated_days",DAY).get(DAY,{})
cards={str(c["netkeiba_race_id"]):c for c in day_record.get("cards",[]) if c.get("is_dirt_race")}
odds=store.read_records("integrated_t10_odds",DAY)
pred=store.read_records("integrated_predictions",DAY)
print("DRIVE_ARCHIVE_COUNTS",len(cards),len(odds),len(pred),flush=True)
require(set(EXPECTED)<=set(stage) and set(EXPECTED)<=set(cards),"six archive races absent")
model,choose=selection(DAY)
require(model==expected_model(DAY),"monitor version mismatch")
registry=store.jockey_registry()
passed=0;failures=[]
for rid,expected in EXPECTED.items():
    try:
        r=stage[rid]
        saved=odds.get(rid)
        if saved:
            for k in ("scheduled_post","win","trio"):
                require(saved.get(k)==r.get(k),"GCS/Drive market mismatch "+k)
        card=dict(cards[rid])
        require(str(card["race_date"])==DAY,"card date")
        post=dt.datetime.fromisoformat(r["scheduled_post"])
        when=post-dt.timedelta(minutes=8) # same hypothetical pre-post time as the handover replay
        rows=[]
        ranking,through=score(card,registry,inputs171=rows)
        require(str(through)<DAY,"future base history")
        four,bets,unit=choose(card,rows,through,r,when)
        require(sorted(four)==expected,"base four differ: "+str(sorted(four)))
        require(not wager_exclusion_reasons(card) and unit in (100,400),"eligible wager")
        require(len(bets)==(4 if unit==100 else 1),"ticket count")
        require(len({tuple(sorted(b)) for b in bets})==len(bets),"duplicate tickets")
        require(sum(unit for b in bets)==400,"stake")
        require(all(r["trio"]["combinations"].get("-".join(map(str,sorted(b))),{}).get("odds",0)>0 for b in bets),"market ticket")
        four2,bets2,unit2=choose(card,rows,through,r,when)
        require((four,bets,unit)==(four2,bets2,unit2),"non-deterministic replay")
        print("WATCH_RETROSPECTIVE_OK",rid,"four",sorted(four),"tickets",[list(b) for b in bets],"unit",unit,"through",through,flush=True)
        passed+=1
    except Exception as e:
        failures.append(rid)
        print("WATCH_RETROSPECTIVE_FAIL",rid,type(e).__name__,str(e)[:350],flush=True)
print("WATCH_RETROSPECTIVE_REPLAY",passed,"/6","original_predictions",sum(bool(r.get("prediction")) for r in stage.values()),flush=True)
require(passed==6,"fixed six race replay failed: "+",".join(failures))
require(cutoff(folder/"aux171.sqlite","history")==cutoff(folder/"history.sqlite","past")=="2026-12-13","source history changed")
tree=ast.parse(Path("/app/ui171.py").read_text(encoding="utf-8"))
names={"received_payout","is_purchase_prediction","confirmed_hit","cumulative_daily","staged_prediction","merge_staged_predictions"}
tree.body=[n for n in tree.body if isinstance(n,ast.FunctionDef) and n.name in names]
ns={"dt":dt,"itertools":itertools}
exec(compile(tree,"ui171.py","exec"),ns)
require(ns["cumulative_daily"]([{"race_date":DAY,"stake":400,"payout":1000}])[-1]["累積損益"]==600,"UI cumulative")
require(planned("2027-01-04") and planned("2027-01-05"),"calendar")
print("WATCH_INTEGRATED_VALIDATION_OK",flush=True)
"""

def gc(*args,regional=True):
    return ["gcloud",*map(str,args),"--project",PROJECT,
            *(["--region",REGION] if regional else []),"--quiet"]

def read(*args,regional=True):
    return sp.check_output(gc(*args,regional=regional),text=True)

def pin(tag):
    r=json.loads(read("artifacts","docker","images","describe",tag,"--format=json",regional=False))
    d=r["image_summary"]["digest"]
    if not d.startswith("sha256:") or len(d)!=71:raise ValueError("invalid digest")
    return REPO+"@"+d

def main():
    gate=json.loads(Path("stage12_release_gate.json").read_text())
    collector=pin(REPO+":stage12-collector-watchfix-"+STAMP)
    watch=pin(REPO+":stage12-watch-"+STAMP)
    j=yaml.safe_load(read("run","jobs","describe",SOURCE_JOB,"--format=export"))
    t=j["spec"]["template"]["spec"]["template"]["spec"]
    c=t["containers"][0]
    if c["image"] not in (watch,REPO+":stage12-watch-"+STAMP):
        raise ValueError("candidate watch image mismatch")
    name="jra-stage12-watch-replay-"+dt.datetime.now(dt.timezone.utc).strftime("%Y%m%d%H%M%S")
    j["metadata"]={"name":name}
    c["image"]=watch;c["command"]=["python"];c["args"]=["-c",CHECK]
    t["maxRetries"]=0
    with tempfile.TemporaryDirectory() as d:
        p=Path(d)/"job.yaml"
        p.write_text(yaml.safe_dump(j,sort_keys=False))
        p.chmod(0o600)
        sp.run(gc("run","jobs","replace",p),check=True)
    result=sp.run(gc("run","jobs","execute",name,"--wait"))
    sp.run(["gcloud","logging","read",f'resource.type="cloud_run_job" AND resource.labels.job_name="{name}"',
        "--project",PROJECT,"--freshness=2h","--limit=150","--order=asc","--format=value(textPayload)"])
    result.check_returncode()
    Path("stage12_watch_gate.json").write_text(json.dumps(
        {"collector":collector,"watch":watch,"diagnostic":name,
         "retry":gate["retry"],"source":SOURCE,"validation":"six archived retrospective replays"},indent=2)+"\n")
    print("WATCH_GATE_READY",collector,watch,flush=True)
    print("PRODUCTION_NOT_CHANGED",flush=True)

if __name__=="__main__":
    main()
