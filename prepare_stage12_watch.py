"""Build stage12 collector/watch overlays and run read-only archive replay."""
import datetime as dt
import json
import subprocess as sp
import tempfile
from pathlib import Path
import yaml

PROJECT="sublime-bongo-510509-n4"
REGION="asia-northeast1"
REPO=f"{REGION}-docker.pkg.dev/{PROJECT}/jra-odds/collector"
BASE=REPO+"@sha256:b1d08ea5c4c4cef89426e4dd528ebf6146d5c1bcbf81df4770dd009870ecb098"
WATCH=REPO+"@sha256:8da19e42ce3ab9d561e48a1851a39fa1deab68d9d09ee402d82027f0ae1df22f"
COMMIT="f8e69c4087d7fc0acfe2185e9d4168bce35656c4"
STAMP=dt.datetime.now(dt.timezone.utc).strftime("%Y%m%d%H%M%S")

def gc(*args,regional=True):
    return ["gcloud",*map(str,args),"--project",PROJECT,
            *(["--region",REGION] if regional else []),"--quiet"]

def run(*args,regional=True):
    sp.run(gc(*args,regional=regional),check=True)

def read(*args,regional=True):
    return sp.check_output(gc(*args,regional=regional),text=True)

def job(name):
    return yaml.safe_load(read("run","jobs","describe",name,"--format=export"))

def task(j):
    return j["spec"]["template"]["spec"]["template"]["spec"]

def pin(tag):
    r=json.loads(read("artifacts","docker","images","describe",tag,"--format=json",regional=False))
    d=r["image_summary"]["digest"]
    if not d.startswith("sha256:") or len(d)!=71:raise ValueError("invalid digest")
    return REPO+"@"+d

CAPTURE_TEST = """
import datetime as dt
from contextlib import nullcontext
from unittest.mock import patch
import collect_t10_odds as c
jst=c.races.TRIO_JST
day=dt.date(2026,12,19)
post=dt.datetime.combine(day,dt.time(10,0),jst)
stamp=post-dt.timedelta(minutes=10)+dt.timedelta(seconds=5)
card=dict(target_going="良",going_source="netkeiba 出馬表")
def market(fetch,rid):
    return stamp,{"observed":stamp.isoformat(),"timing":"発走前取得","combinations":{}}
with patch.object(c,"now",return_value=stamp),patch.object(c.races,"mobile_browser_session",return_value=nullcontext(None)),patch.object(c,"get_dirt_page",return_value=(post,object())),patch.object(c,"fetch_market",side_effect=market),patch.object(c,"parse_card",return_value=card):
    _,r=c.capture(day,stamp,"202606050501")
assert r["going_checked_at"]==stamp.isoformat()==r["card"]["going_checked_at"]
assert r["target_going"]=="良" and r["going_source"]==card["going_source"]
print("CAPTURE_PROVENANCE_TEST_OK")
"""

WATCH_TEST = """
import ast
import sqlite3
import tempfile
from pathlib import Path
from contextlib import closing
from watch_stage12_support import audit_folder,retention_days,patch_basic_model_gate,expected_model
from annual_policy import planned
from unittest.mock import patch
from types import SimpleNamespace
import sys
fake=SimpleNamespace(_load171=lambda:("171.34-2026-frozen",None),STAGE12_SHA="2bb56670f45d"+"0"*52)
with patch.dict(sys.modules,{"release171":fake}),patch.dict("os.environ",{"JRA_AUTO_AUX":"1","JRA_2027_MODE":"frozen2026"}):
    for d,expected in (("2026-12-19","171.34-2026-frozen/split12-2bb56670f45d"),("2027-01-04","171.34-2026-frozen/2027-frozen2026/split12-2bb56670f45d")):
        assert expected_model(d)==expected
        source="def basic(p):\\n    return p.get('model') == '171.34-2026-frozen'\\n"
        ns={"day":d,"stage12_watch":SimpleNamespace(expected_model=expected_model)}
        exec(patch_basic_model_gate(source),ns)
        assert ns["basic"]({"model":expected})
        assert not ns["basic"]({"model":"171.34-2026-frozen"})
    try:
        patch_basic_model_gate("def basic(p):\\n    return p.get('other') == '171.34-2026-frozen'\\n")
    except ValueError:pass
    else:raise AssertionError("unknown model gate accepted")
print("WATCH_BASIC_MODEL_TEST_OK")
assert planned("2027-01-04") and planned("2027-01-05")
assert not planned("2027-01-02")
assert [str(x) for x in retention_days("2027-01-06")]==["2027-01-05","2027-01-04"]
with tempfile.TemporaryDirectory() as d:
    a=Path(d)/"a";b=Path(d)/"b";a.mkdir();b.mkdir()
    for filename,table in (("aux171.sqlite","history"),("history.sqlite","past")):
        with closing(sqlite3.connect(a/filename)) as db,db:
            db.execute("create table "+table+"(date text)")
            db.executemany("insert into "+table+" values(?)",[("2026-12-06",),("2026-12-12",)])
            if table=="history":
                db.execute("create table pending(date text)")
                db.execute("insert into pending values('2026-12-13')")
    originals={p.name:p.read_bytes() for p in a.iterdir()}
    audit_folder(a,b,"2026-12-12")
    for filename,table in (("aux171.sqlite","history"),("history.sqlite","past")):
        with closing(sqlite3.connect(b/filename)) as db:
            assert db.execute("select date from "+table).fetchall()==[("2026-12-06",)]
        assert (a/filename).read_bytes()==originals[filename]
    with closing(sqlite3.connect(b/"aux171.sqlite")) as db:
        assert db.execute("select count(*) from pending").fetchone()[0]==0
print("WATCH_CUTOFF_TEST_OK")
tree=ast.parse(Path("/app/ui171.py").read_text())
names={"received_payout","is_purchase_prediction","confirmed_hit","cumulative_daily","staged_prediction","merge_staged_predictions"}
assert names<={n.name for n in tree.body if isinstance(n,ast.FunctionDef)}
print("WATCH_UI_FUNCTIONS_OK")
"""

CLOUD_TEST = """
import datetime as dt
import os,json
from google.oauth2.service_account import Credentials
from google.auth.transport.requests import AuthorizedSession
import drive_db_store as store
import release171
from aux_release import pointer,current_folder,check_pins
from aux_history import cutoff
from watch_stage12_support import selection
from integrated_index import score
from stage12 import select_stage12
from pathlib import Path
import ast
import itertools
from unittest.mock import patch
from annual_policy import planned
# No Drive or GCS write scopes, no watcher notification, no public fetch.
info=json.loads(os.environ["GOOGLE_SERVICE_ACCOUNT_JSON"])
def readonly():
    return AuthorizedSession(Credentials.from_service_account_info(info,scopes=[
        "https://www.googleapis.com/auth/drive.readonly",
        "https://www.googleapis.com/auth/devstorage.read_only"]))
store._session=readonly
bucket=store.setting("ODDS_STAGING_BUCKET")
assert store.setting("JRA_AUTO_AUX")=="1" and store.setting("JRA_2027_MODE")=="frozen2026"
with readonly() as s:
    p,_=pointer(s,bucket)
    assert p and p["through"]=="2026-12-13"
    check_pins(p,release171.DIGEST,release171.STAGE12_SHA)
    stage=store.load_t10_stage(s,bucket,"2026-12-12")
assert len(stage)==18
folder=current_folder(release171.DIGEST,release171.STAGE12_SHA)
assert cutoff(folder/"aux171.sqlite","history")==cutoff(folder/"history.sqlite","past")=="2026-12-13"
print("WATCH_POINTER_OK 2026-12-13",flush=True)
model,choose=selection("2026-12-12")
assert model.endswith("/split12-"+release171.STAGE12_SHA[:12])
registry=store.jockey_registry()
tested=0
for rid,r in sorted(stage.items()):
    if not r.get("prediction"):continue
    p=r["prediction"]
    card=dict(r["card"]);rows=[]
    ranking,through=score(card,registry,inputs171=rows)
    assert str(through)<"2026-12-12"
    four,bets,unit=choose(card,rows,through,r,dt.datetime.fromisoformat(p["saved_at"]))
    assert len(set(four))==4 and unit in (0,100,400)
    print("WATCH_REPLAY_OK",rid,unit,flush=True)
    tested+=1
assert tested>0
assert cutoff(folder/"aux171.sqlite","history")==cutoff(folder/"history.sqlite","past")=="2026-12-13"
print("WATCH_ARCHIVE_REPLAY",tested,"/18",flush=True)
# Verify display functions against archived predictions without executing app.py.
tree=ast.parse(Path("/app/ui171.py").read_text(encoding="utf-8"))
names={"received_payout","is_purchase_prediction","confirmed_hit","cumulative_daily","staged_prediction","merge_staged_predictions"}
tree.body=[n for n in tree.body if isinstance(n,ast.FunctionDef) and n.name in names]
ns={"dt":dt,"itertools":itertools}
exec(compile(tree,"ui171.py","exec"),ns)
assert ns["cumulative_daily"]([{"race_date":"2026-12-12","stake":400,"payout":1000}])[-1]["累積損益"]==600
assert planned("2027-01-04") and planned("2027-01-05")
print("WATCH_INTEGRATED_VALIDATION_OK",flush=True)
"""

def main():
    gate=json.loads(Path("stage12_release_gate.json").read_text())
    assert pin(gate["image"])==BASE,"verified collector digest changed"
    prodwatch=job("jra-171-watch")
    assert task(prodwatch)["containers"][0]["image"]==WATCH,"production watch changed"
    collector=REPO+":stage12-collector-watchfix-"+STAMP
    watch=REPO+":stage12-watch-"+STAMP
    with tempfile.TemporaryDirectory() as d:
        p=Path(d)
        for f in ("collect_t10_odds.py","watch_stage12_support.py","app.py","weekly_display_cache.py"):
            sp.run(["curl","-fsSL",f"https://raw.githubusercontent.com/rosenkreuzes-cyber/jra-ai-dirt/{COMMIT}/{f}","-o",str(p/f)],check=True)
            compile((p/f).read_text(),f,"exec")
        (p/"capture_test.py").write_text(CAPTURE_TEST)
        (p/"watch_test.py").write_text(WATCH_TEST)
        (p/"Dockerfile.collector").write_text(f"""FROM {BASE}
COPY collect_t10_odds.py capture_test.py /app/
RUN python /app/capture_test.py
ENTRYPOINT ["python","collect_t10_odds.py"]
""")
        (p/"Dockerfile.watch").write_text(f"""FROM {BASE} AS core
FROM {WATCH}
COPY --from=core /app/ /app/
COPY collect_t10_odds.py watch_stage12_support.py weekly_display_cache.py watch_test.py /app/
COPY app.py /app/ui171.py
RUN python /app/watch_stage12_support.py && python /app/watch_test.py
ENTRYPOINT ["python","watch171.py"]
""")
        (p/"cloudbuild.json").write_text(json.dumps({"steps":[
            {"name":"gcr.io/cloud-builders/docker","args":["build","-f","Dockerfile.collector","-t",collector,"."]},
            {"name":"gcr.io/cloud-builders/docker","args":["build","-f","Dockerfile.watch","-t",watch,"."]}
        ],"images":[collector,watch],"timeout":"1800s"}))
        run("builds","submit",p,"--config",p/"cloudbuild.json")
    cp,wp=pin(collector),pin(watch)
    name="jra-stage12-watch-check-"+STAMP
    prodwatch["metadata"]={"name":name}
    t=task(prodwatch);c=t["containers"][0]
    c["image"]=wp;c["command"]=["python"];c["args"]=["-c",CLOUD_TEST]
    env=c.setdefault("env",[])
    for k,v in (("JRA_AUTO_AUX","1"),("JRA_2027_MODE","frozen2026")):
        env[:]=[x for x in env if x["name"]!=k];env.append({"name":k,"value":v})
    t["maxRetries"]=0
    with tempfile.TemporaryDirectory() as d:
        p=Path(d)/"job.yaml";p.write_text(yaml.safe_dump(prodwatch,sort_keys=False));p.chmod(0o600)
        run("run","jobs","replace",p)
    r=sp.run(gc("run","jobs","execute",name,"--wait"))
    sp.run(["gcloud","logging","read",f'resource.type="cloud_run_job" AND resource.labels.job_name="{name}"',
        "--project",PROJECT,"--freshness=2h","--limit=100","--order=asc","--format=value(textPayload)"])
    r.check_returncode()
    Path("stage12_watch_gate.json").write_text(json.dumps(
        {"collector":cp,"watch":wp,"diagnostic":name,"retry":gate["retry"],"source":COMMIT},indent=2)+"\n")
    print("WATCH_GATE_READY",cp,wp,flush=True)
    print("PRODUCTION_NOT_CHANGED",flush=True)

if __name__=="__main__":
    main()
