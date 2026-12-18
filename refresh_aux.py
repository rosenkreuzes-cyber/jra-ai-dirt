"""After-racing job: Drive facts -> verified pair -> immutable GCS -> CAS pointer."""
import datetime as dt
import shutil
import sqlite3
import tempfile
import time
from pathlib import Path
from contextlib import closing

import drive_db_store as store
import race_services as races
import release171 as release
from aux_history import append12, append171, cutoff, require, verify
from aux_release import pointer, read_blob, extract, check_pins, publish
from integrated_index import score
from annual_policy import planned, race_count, model_year
from official_popularity import Official


def day_cards(day):
    cards={}
    for row in store.read_records('integrated_days',race_date=day).values():
        for card in row['cards']:
            if card['is_dirt_race']:
                rid=card['netkeiba_race_id']; require(rid not in cards,'出走表重複')
                cards[rid]=card
    require(cards,f'開催出走表なし {day}')
    return cards


def verify_coverage(day,cards):
    # Do not accept incomplete saved cards after a failed morning fetch.
    from collect_t10_odds import get_dirt_page
    with races.mobile_browser_session() as http:
        sessions,_=races.mobile_schedule_venues(day,http)
        ids=[f'{day.year:04d}{races.TRIO_VENUE_CODES[v]}{k:02d}{d:02d}{r:02d}' for v,k,d in sessions for r in range(1,race_count(day,v)+1)]
        actual=set()
        for rid in ids:
            start,_=get_dirt_page(day,rid,http)
            if start is not None: actual.add(rid)
            time.sleep(1)
    require(set(cards)==actual,f'公式開催の全ダート出走表不一致 {day}')


def dates_to_process(after, through):
    # Existing collector is scheduled every Sat/Sun. Missing entire weekends
    # are not silently skipped. Holiday/alternate schedules may be supplied as
    # saved official cards; cancellations require explicit operator review.
    days={dt.date.fromisoformat(str(r['race_date'])) for r in store.read_records('integrated_days').values() if after<str(r['race_date'])<=through}
    d=dt.date.fromisoformat(after)+dt.timedelta(days=1)
    end=dt.date.fromisoformat(through)
    while d<=end:
        if planned(d): days.add(d)
        d+=dt.timedelta(days=1)
    days.add(end)
    return sorted(days)


def verified_stage12_extra(day, card, resolver, existing=None):
    """Always recheck equal-odds groups, including previously saved raw facts."""
    e = existing if existing is not None else races.result_get_stage12(
        races.race_key(day,card),card,[card])
    require(e.get("source")=="netkeiba 確定個別成績", "公開確定個別成績の出典不一致")
    e = resolver.correct(e)
    if e.get("jra_popularity_source"):
        print("JRA_AUTO_CHECK_OK", e["race_id"], flush=True)
    return e


def refresh(through):
    through=str(through)
    current=dt.datetime.now(races.TRIO_JST)
    model_year(through)
    require(through<=current.date().isoformat(),'未来日の履歴は更新しない')
    if through==current.date().isoformat():
        from race_settlement import verify_final
        verify_final(current.date())
    bucket=store.setting('ODDS_STAGING_BUCKET'); require(bucket,'GCS未設定')
    with store._session() as session, store.bucket_lock(session,bucket,'locks/jra-aux-history-2026'), tempfile.TemporaryDirectory() as tmp, closing(Official()) as resolver:
        folder=Path(tmp); p,generation=pointer(session,bucket)
        release._load171(); seed=release._stage12_files()
        import engine171
        if p:
            check_pins(p,release.DIGEST,release.STAGE12_SHA)
            extract(read_blob(session,bucket,p),folder,p)
        else:
            import os
            shutil.copy2(os.environ['JRA_AUX171'],folder/'aux171.sqlite')
            shutil.copy2(seed/'history.sqlite',folder/'history.sqlite')
        a,b=folder/'aux171.sqlite',folder/'history.sqlite'
        ca,cb=cutoff(a,'history'),cutoff(b,'past')
        require(ca and cb and max(ca,cb)<=through,'履歴日逆行')
        if p and ca==cb==through:
            print(f'補助履歴更新済み {through}',flush=True); return p
        for day in dates_to_process(min(ca,cb),through) if min(ca,cb)<through else []:
            date=day.isoformat(); cards=day_cards(day); verify_coverage(day,cards)
            detail=store.read_records('integrated_runner_results',race_date=day)
            summaries=store.read_records('integrated_results',race_date=day)
            require(set(cards)==set(detail)==set(summaries),f'未確定レースあり {day}')
            extras=store.read_records('integrated_stage12_results',race_date=day) if date>cb else {}
            new=[]
            for rid,card in sorted(cards.items()):
                verify(card,detail[rid],summaries[rid])
                if date>cb:
                    existing=extras.get(rid)
                    e=verified_stage12_extra(day,card,resolver,existing)
                    if existing is None:
                        time.sleep(2)
                        new.append(e)
                    verify(card,detail[rid],summaries[rid],e); extras[rid]=e
            if new:
                # Only newly verified facts are appended; pre-existing records
                # are preserved and rechecked in memory before computing history.
                store.write_records('integrated_stage12_results',new,overwrite=False)
                readback=store.read_records('integrated_stage12_results',race_date=day)
                for e in new:
                    require(readback.get(e['race_id'])==e,'Drive個別結果書込み後不一致')
            for rid,card in sorted(cards.items()):
                if date>ca: append171(a,card,detail[rid],summaries[rid],score,engine171)
                if date>cb: append12(b,card,detail[rid],summaries[rid],extras[rid])
            print(f'補助履歴候補 {date}: {len(cards)}R',flush=True)
        require(cutoff(a,'history')==cutoff(b,'past')==through,'補助履歴基準日不一致')
        with closing(sqlite3.connect(a)) as db:
            require(db.execute('select count(*) from pending').fetchone()[0]==0,'171未確認履歴あり')
        result=publish(session,bucket,folder,through,generation,release.DIGEST,release.STAGE12_SHA)
        print(f'両補助履歴公開完了 {through} {result["sha256"]}',flush=True)
        return result


def retry_today():
    from collect_t10_odds import repair_pending, collect_results
    current=dt.datetime.now(races.TRIO_JST)
    from race_settlement import verify_final
    day=current.date(); bucket=store.setting('ODDS_STAGING_BUCKET')
    require(bucket,'GCS未設定')
    with store._session() as session:
        p,_=pointer(session,bucket)
        if p and p['through']==day.isoformat():
            check_pins(p,release.DIGEST,release.STAGE12_SHA)
            with tempfile.TemporaryDirectory() as tmp:
                extract(read_blob(session,bucket,p),Path(tmp),p)
            print('両補助履歴は更新済み',flush=True); return
        # Serialize with the current day's morning collector. No T-10 overlap.
        with store.bucket_lock(session,bucket,f'locks/t10-{day}'):
            # Not a clock cutoff: do not enter today's repair before the
            # live final races are demonstrably settled.
            verify_final(day)
            require(repair_pending()==0,'過去の全馬履歴未補完')
            collect_results(day,day_cards(day))
            return refresh(day)
