"""One-shot stage12 release gate. No production job/scheduler/Drive writes."""
import argparse
import datetime as dt
import re
import json
import subprocess as sp
import tempfile
from pathlib import Path
import yaml

PROJECT = "sublime-bongo-510509-n4"
REGION = "asia-northeast1"
COMMIT = "0e5af6921b3d0989a0171b6ff9749a3dc3f4dbdc"
SOURCE = "jra-stage12-check-20261215073219"
TEMPLATE = "jra-stage12-official-check"
STAMP = dt.datetime.now(dt.timezone.utc).strftime("%Y%m%d%H%M%S")
NAME = "jra-stage12-gate-" + STAMP

def gc(*args, location=False):
    return ["gcloud", *map(str,args), "--project", PROJECT,
            "--location" if location else "--region", REGION, "--quiet"]

def read(*args):
    return sp.check_output(gc(*args), text=True)

def run(*args):
    sp.run(gc(*args), check=True)

def describe(name):
    return yaml.safe_load(read("run","jobs","describe",name,"--format=export"))

def task(job):
    return job["spec"]["template"]["spec"]["template"]["spec"]

def replace(job, name):
    job["metadata"] = {"name":name}
    with tempfile.TemporaryDirectory() as d:
        p = Path(d)/"job.yaml"
        p.write_text(yaml.safe_dump(job,sort_keys=False))
        p.chmod(0o600)
        run("run","jobs","replace",p)

def main():
    global NAME
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--inspect", action="store_true")
    parser.add_argument("--resume", metavar="JOB")
    args = parser.parse_args()
    if args.inspect:
        jobs = json.loads(sp.check_output(gc("scheduler","jobs","list","--format=json",location=True),text=True))
        for j in jobs:
            print("SCHEDULER",j["name"],j.get("schedule"),j.get("timeZone"),j.get("state"),j.get("httpTarget",{}).get("uri"),flush=True)
        prod = task(describe("jra-t10-odds"))
        print("PRODUCTION_IMAGE",prod["containers"][0]["image"],flush=True)
        print("READ_ONLY_INSPECT_OK",flush=True)
        return
    if args.resume:
        if not re.fullmatch(r"jra-stage12-gate-\d{14}",args.resume):
            raise ValueError("Unexpected diagnostic job name")
        NAME = args.resume
    original = Path("cloud_check.py").read_text()
    # The uploaded original audit script is intentionally used, never the four-horse override.
    if "JRA_PDF_CORRECTED_REPLAY_OK" in original:
        raise RuntimeError("Use the original cloud_check.py from the uploaded bundle")
    old = "e = races.result_get_stage12(races.race_key(day,card),card,[card])"
    if original.count(old) != 1:
        raise RuntimeError("Original diagnostic does not match")
    diag = original.replace(old,"e = verified_stage12_extra(day,card,resolver)")
    diag = diag.replace("from refresh_aux import day_cards, verify_coverage",
                        "from refresh_aux import day_cards, verify_coverage, verified_stage12_extra, refresh")
    # Inject a resolver in module scope. The diagnostic invokes the real integrated function.
    code = """from official_popularity import Official
resolver = Official()
try:
    exec(compile(DIAG, 'integrated_diagnostic.py', 'exec'), globals())
    import datetime as dt
    import drive_db_store as store
    from refresh_aux import day_cards, refresh
    from official_popularity import correct_from_page
    checked = 0
    for day in (dt.date(2026,12,5), dt.date(2026,11,29)):
        if not store.read_records('integrated_days',race_date=day):
            print('PAST_DAY_NOT_IN_DRIVE',day,flush=True)
            continue
        cards = day_cards(day)
        rid,card = next(iter(sorted(cards.items())))
        token = resolver.resolve(rid,day)
        print('PAST_JRA_LINK_OK',rid,day,token,flush=True)
        e = races.result_get_stage12(races.race_key(day,card),card,[card])
        correct_from_page(e,resolver.page(token))
        print('PAST_JRA_FIELD_OK',rid,flush=True)
        checked += 1
    if checked < 1:
        raise RuntimeError('No past race verified')
    # Pointer is already initialized; the refresh is an idempotency check.
    refresh('2026-12-13')
    print('INTEGRATED_VALIDATION_OK',flush=True)
finally:
    resolver.close()
"""
    # Set the diagnostic's __name__ to a non-main value, call main explicitly,
    # and share the resolver with its globals. No production entrypoint executed.
    diag = diag.replace("if __name__=='__main__':", "if False:")
    diag += "\nmain()\n"
    compile(diag,"integrated_diagnostic.py","exec")
    code = "DIAG = "+repr(diag)+"\n"+code
    compile(code,"gate.py","exec")
    template = describe(TEMPLATE)
    prod = describe("jra-t10-odds")
    base = task(describe(SOURCE))["containers"][0]["image"]
    # A source-controlled overlay of the previously built image; no pip install.
    repo = base.split("@")[0].rsplit(":",1)[0] if ":" in base.split("@")[0].split("/")[-1] else base.split("@")[0]
    image = repo+":stage12-integrated-"+STAMP
    previous = Path("stage12_verified_image.txt")
    if args.resume:
        image = task(describe(NAME))["containers"][0]["image"]
        if not image.startswith(repo+":stage12-integrated-"):
            raise RuntimeError("Unexpected resume image")
        print("REUSE_EXISTING_GATE",NAME,image,flush=True)
    elif previous.exists():
        proposed = previous.read_text().strip()
        if proposed.startswith(repo+":stage12-integrated-"):
            image = proposed
            print("REUSE_CANDIDATE",image,flush=True)
        else:
            raise RuntimeError("Unexpected candidate image; inspect stage12_verified_image.txt")
    else:
        with tempfile.TemporaryDirectory() as d:
            p = Path(d)
            for f in ("official_popularity.py","refresh_aux.py"):
                sp.run(["curl","-fsSL",f"https://raw.githubusercontent.com/rosenkreuzes-cyber/jra-ai-dirt/{COMMIT}/{f}","-o",str(p/f)],check=True)
                compile((p/f).read_text(),f,"exec")
            (p/"Dockerfile").write_text(f'FROM {base}\nCOPY official_popularity.py refresh_aux.py /app/\nENTRYPOINT ["python", "collect_t10_odds.py"]\n')
            run("builds","submit",p,"--tag",image)
    # New diagnostic job only; no modifications to the active collector.
    t = task(template)
    c = t["containers"][0]
    c["image"] = image
    c["command"] = ["python"]
    c["args"] = ["-c",code]
    t["maxRetries"] = 0
    if not args.resume:
        replace(template,NAME)
    result = sp.run(gc("run","jobs","execute",NAME,"--wait"))
    executions = json.loads(read("run","jobs","executions","list","--job",NAME,"--limit=1","--format=json"))
    execution = executions[0]["metadata"]["name"] if executions else None
    query = f'resource.type="cloud_run_job" AND resource.labels.job_name="{NAME}"'
    if execution:
        query += f' AND labels."run.googleapis.com/execution_name"="{execution}"'
    sp.run(["gcloud","logging","read",query,
            "--project",PROJECT,"--freshness=2h","--limit=150",
            "--order=asc","--format=value(textPayload)"])
    result.check_returncode()
    Path("stage12_verified_image.txt").write_text(image+"\n")
    print("RELEASE_GATE_OK",image,NAME,flush=True)

    # Create a retry job with identical production credentials and settings;
    # leave it unscheduled until the app and main collector can switch together.
    t = task(prod)
    c = t["containers"][0]
    c["image"] = image
    c["command"] = ["python","collect_t10_odds.py"]
    c["args"] = ["--retry-aux-today"]
    env = c.setdefault("env",[])
    for key,value in (("JRA_AUTO_AUX","1"),("JRA_2027_MODE","frozen2026")):
        env[:] = [x for x in env if x["name"]!=key]
        env.append({"name":key,"value":value})
    t["maxRetries"] = 0
    retry = "jra-stage12-retry-"+STAMP
    replace(prod,retry)
    print("RETRY_JOB_READY",retry,flush=True)
    # Do not print environment variables, secrets or scheduler auth headers.
    cmd = gc("scheduler","jobs","list","--format=json",location=True)
    jobs = json.loads(sp.check_output(cmd,text=True))
    for j in jobs:
        http = j.get("httpTarget",{})
        print("SCHEDULER",j["name"],j.get("schedule"),j.get("timeZone"),
              j.get("state"),http.get("uri"),flush=True)
    print("PRODUCTION_NOT_CHANGED",flush=True)
    Path("stage12_release_gate.json").write_text(json.dumps(
        {"image":image,"diagnostic":NAME,"retry":retry},indent=2)+"\n")

if __name__ == "__main__":
    main()
