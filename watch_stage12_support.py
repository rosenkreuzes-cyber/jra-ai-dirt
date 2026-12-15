"""Stage12 watch compatibility. Production selector stays unchanged.
Only local audit copies may be truncated to reconstruct the pre-race cutoff.
"""
import datetime as dt
import os
import shutil
import sqlite3
import tempfile
from contextlib import closing
from pathlib import Path

from annual_policy import model_year, version_for, planned, previous_day

def require(ok, message):
    if not ok:
        raise ValueError(message)

def audit_folder(source, target, day):
    """Never modify source, including the locally cached production history."""
    day = dt.date.fromisoformat(str(day)).isoformat()
    for name, table in (("aux171.sqlite","history"),("history.sqlite","past")):
        src, dst = source/name, target/name
        with closing(sqlite3.connect(src.resolve().as_uri()+"?mode=ro",uri=True)) as a, closing(sqlite3.connect(dst)) as b:
            a.backup(b)
            with b:
                b.execute(f"delete from {table} where date>=?",(day,))
                if table=="history":
                    b.execute("delete from pending where date>=?",(day,))
            require(b.execute("pragma quick_check").fetchone()[0]=="ok","audit DB integrity")
    return target

def selection(day):
    """Read-only, dated replay for the monitor; never for live predictions."""
    import release171 as release
    from aux_release import current_folder, require_fresh, LOCK
    from stage12 import select_stage12
    model_year(day)
    version, select = release._load171()
    seed = release._stage12_files()
    current = current_folder(release.DIGEST,release.STAGE12_SHA)
    tmp = tempfile.TemporaryDirectory(prefix="jra-watch-replay-")
    folder = audit_folder(current,Path(tmp.name),day)
    shutil.copy2(seed/"models.json",folder/"models.json")
    require_fresh(folder,day)
    version = f"{version_for(day,version)}/split12-{release.STAGE12_SHA[:12]}"
    def selected(*args):
        # Keep temporary replay files alive for the lifetime of the callable.
        require(tmp.name==str(folder),"audit temporary directory")
        require(str(args[0]["race_date"])==str(day),"audit date mismatch")
        require_fresh(folder,day,args[2])
        with LOCK:
            old=os.environ.get("JRA_AUX171")
            os.environ["JRA_AUX171"]=str(folder/"aux171.sqlite")
            try:
                return select_stage12(select,folder,*args)
            finally:
                if old is None: os.environ.pop("JRA_AUX171",None)
                else: os.environ["JRA_AUX171"]=old
    return version,selected

def check_history(day):
    import drive_db_store as store
    import release171 as release
    from aux_release import pointer,check_pins,current_folder
    from aux_history import cutoff
    bucket=store.setting("ODDS_STAGING_BUCKET")
    with store._session() as s:
        p,_=pointer(s,bucket)
    require(p is not None,"missing history pointer")
    check_pins(p,release.DIGEST,release.STAGE12_SHA)
    require(p["through"]==str(day),"history not updated through "+str(day))
    f=current_folder(release.DIGEST,release.STAGE12_SHA)
    require(cutoff(f/"aux171.sqlite","history")==cutoff(f/"history.sqlite","past")==str(day),"history dates mismatch")

def retention_days(day):
    first=previous_day(day)
    return (first,previous_day(first))

def expected_model(day):
    """Exactly the same year/version identifier as the production selector."""
    import release171 as release
    model_year(day)
    version, _ = release._load171()
    return f"{version_for(day,version)}/split12-{release.STAGE12_SHA[:12]}"


def patch_basic_model_gate(source):
    """Change only equality checks on the model field in the old basic audit."""
    import ast
    tree=ast.parse(source)
    basic=[n for n in tree.body if isinstance(n,ast.FunctionDef) and n.name=="basic"]
    require(len(basic)==1,"watch basic function missing")
    legacy="171.34-2026-frozen"
    constants=[n for n in ast.walk(basic[0]) if isinstance(n,ast.Constant) and n.value==legacy]
    require(bool(constants),"watch basic legacy model gate missing")
    targets=[]
    for node in constants:
        comparisons=[c for c in ast.walk(basic[0]) if isinstance(c,ast.Compare)
                     and (c.left is node or any(x is node for x in c.comparators))]
        require(len(comparisons)==1,"unexpected basic model gate: "+ast.unparse(basic[0]))
        c=comparisons[0]
        require(len(c.ops)==1 and isinstance(c.ops[0],(ast.Eq,ast.NotEq)) and
                any(isinstance(x,ast.Constant) and x.value=="model" for x in ast.walk(c)),
                "unreviewed basic model comparison: "+ast.unparse(c))
        targets.append(node)
        print("WATCH_BASIC_MODEL_GATE",ast.unparse(c),flush=True)
    # AST offsets are UTF-8 byte offsets; preserve every other source byte.
    lines=source.encode("utf-8").splitlines(keepends=True)
    for node in sorted(targets,key=lambda n:(n.lineno,n.col_offset),reverse=True):
        require(node.lineno==node.end_lineno,"multiline model literal")
        i=node.lineno-1
        lines[i]=lines[i][:node.col_offset]+b"stage12_watch.expected_model(day)"+lines[i][node.end_col_offset:]
    updated=b"".join(lines).decode("utf-8")
    ast.parse(updated)
    return updated


def patch_source(source):
    """Patch exact inspected anchors; refuse an unexpected old image."""
    import ast
    s=source.replace("\r\n","\n")
    def sub(old,new):
        nonlocal s
        require(s.count(old)==1,"watch anchor mismatch: "+old[:100])
        s=s.replace(old,new)
    sub("def put(name,value):","import watch_stage12_support as stage12_watch\nfrom annual_policy import planned, race_count\n\ndef put(name,value):")
    sub(" release171.load_selection()\n import collect_t10_odds as job"," release171.load_selection(day)\n import collect_t10_odds as job")
    sub("  ids,_=job.races.mobile_discover_race_ids(date,http,1,12)",
        "  sessions,_=job.races.mobile_schedule_venues(date,http)\n  ids=[f'{date.year:04d}{job.races.TRIO_VENUE_CODES[v]}{k:02d}{d:02d}{r:02d}' for v,k,d in sessions for r in range(1,race_count(date,v)+1)]")
    sub("   except Exception:flag('発走時刻未確認',rid)\n if not plan:flag('予定表なし')",
        "   except Exception:\n    flag('発走時刻未確認',rid)\n    raise\n if not plan:flag('予定表なし')")
    sub(" model,select=release171.load_selection()\n if model!='171.34-2026-frozen':raise ValueError()",
        " model,select=stage12_watch.selection(day)")
    sub("   p=r['prediction']; card=dict(cards.get(rid) or r['card'])",
        "   p=r['prediction']; card=dict(r['card'])\n   if p.get('model')!=model:flag('選出モデル相違',rid);continue")
    sub("   four,bets,unit=select(card,rows,through,r,ts(p['saved_at']))",
        "   if str(through)!=str(p.get('history_through')):flag('予想時履歴基準日相違',rid);continue\n   four,bets,unit=select(card,rows,through,r,ts(p['saved_at']))")
    sub(" if not v or not cache.valid(v,d) or not v.get('complete_cards') or not expected<=set(v.get('results',{})) or not expected<={str(a['netkeiba_race_id']) for a in v.get('cards',[])}:flag('開催週キャッシュ未確認',d)",
        " if not v or v.get('schema')!=cache.SCHEMA or v.get('day')!=str(d) or v.get('stage_error') or not v.get('complete_cards') or not expected<=set(v.get('results',{})) or not expected<={str(a['netkeiba_race_id']) for a in v.get('cards',[])}:flag('開催週キャッシュ未確認',d)")
    sub(" if not test and (day<'2026-12-19' or (date.weekday()>=5 and not 500<=m<1130)):return",
        " if not test and (day<'2026-12-19' or (planned(date) and not 500<=m<1320) or (not planned(date) and not 740<=m<745)):return")
    sub(" if date.weekday()<5 and not test:\n  for k in (date.weekday()+1,date.weekday()+2):\n   d=str(date-dt.timedelta(days=k))",
        " if not planned(date) and not test:\n  for previous in stage12_watch.retention_days(date):\n   d=str(previous)")
    sub(" final=1100<=m<1130\n if m>=1100 and get(prefix+'daily.json'):return",
        " final=1305<=m<1320\n if m>=1305 and get(prefix+'daily.json'):return")
    sub(" shown=display_check(day,stage,final) if stage else 0",
        """ if final:
  try:stage12_watch.check_history(day)
  except Exception:flag('両補助履歴更新未確認')
  # Publish display cache without any Drive write permission. The old
  # watch used a read-only Drive identity and that restriction is retained.
  read_only=store._session
  try:
   store._session=lambda:auth('read_write')
   bundle,stale=cache.load(day,force=True)
   if stale or not bundle.get('complete_cards'):flag('画面キャッシュ更新保留',day)
  except Exception:flag('画面キャッシュ更新失敗',day)
  finally:store._session=read_only
 shown=display_check(day,stage,final) if stage else 0""")
    s=patch_basic_model_gate(s)
    # Refuse any other unreviewed legacy gate in active functions.
    tree=ast.parse(s)
    for n in tree.body:
        if isinstance(n,ast.FunctionDef) and n.name not in ("dryrun",):
            require(not any(isinstance(x,ast.Constant) and x.value=="171.34-2026-frozen" for x in ast.walk(n)),
                    "unreviewed legacy model gate: "+n.name)
    compile(s,"watch171.py","exec")
    return s

def main():
    p=Path("/app/watch171.py")
    updated=patch_source(p.read_text(encoding="utf-8"))
    p.write_text(updated,encoding="utf-8")
    print("WATCH_SOURCE_PATCH_OK",flush=True)

if __name__=="__main__":
    main()
