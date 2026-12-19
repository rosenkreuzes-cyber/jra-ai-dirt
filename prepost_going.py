"""Pre-post going recovery. Never alter T-10 odds or use a result page."""
import datetime as dt
from urllib.parse import urlsplit
from jra_current_going import read_current

FIELDS=("target_going","going_source","going_checked_at","going_observed_at","going_source_url")


def stamp(value):
    try:
        t=value if isinstance(value,dt.datetime) else dt.datetime.fromisoformat(value)
        return t if t.tzinfo is not None else None
    except (TypeError,ValueError):
        return None


def identity(record,races,now):
    """The exact race, day and stored scheduled post must agree."""
    c=record.get("card")
    start=stamp(record.get("scheduled_post"))
    target=stamp(record.get("target_at"))
    if not isinstance(c,dict) or not start or not target or target != start-dt.timedelta(minutes=10):
        return None
    try:
        day=dt.date.fromisoformat(record["race_date"])
        current=now().astimezone(races.TRIO_JST)
        start=start.astimezone(races.TRIO_JST)
        if (start.date()!=day or current.date()!=day or not target<=current<start
                or str(c.get("race_date"))!=day.isoformat() or not c.get("is_dirt_race")):
            return None
        probe=dict(c,race_date=day)
        if (races.trio_race_id(probe)!=record.get("race_id")
                or races.race_post_time(probe)!=start.time()):
            return None
        return probe,start,target
    except (KeyError,TypeError,ValueError):
        return None


def valid(card,start,target,races,current):
    label=races.going_normalize(card.get("target_going"))
    source=card.get("going_source")
    checked=stamp(card.get("going_checked_at"))
    observed_raw=card.get("going_observed_at")
    observed=stamp(observed_raw)
    if not (label and source in ("netkeiba 出馬表","netkeiba 当日ダート馬場","JRA 開催お知らせ","JRA 出馬表")
            and checked and target<=checked<start and checked<=current):
        return False
    if observed_raw and (not observed or observed.astimezone(races.TRIO_JST).date()!=start.date()
                         or observed>checked):
        return False
    if source=="netkeiba 当日ダート馬場" and not observed:
        return False
    # The race header and official links are installed by capture/providers, not users.
    try:
        url=urlsplit(card.get("going_source_url") or "")
    except ValueError:
        return False
    hosts=("race.netkeiba.com",) if source.startswith("netkeiba") else ("www.jra.go.jp","jra.go.jp")
    return url.scheme=="https" and url.hostname in hosts


def confirmed(record,races,now):
    ident=identity(record,races,now)
    return bool(ident and valid(*ident,races,now()))


def sync(record,card):
    card=dict(card,race_date=record["race_date"])
    record["card"]=card
    for key in FIELDS:
        record[key]=card.get(key)


def apply_reading(record,probe,start,target,reading,races,now):
    if not reading:
        return False
    # Apply to a copy: no partially validated state is written back.
    candidate=dict(probe)
    if not races.going_apply(candidate,reading):
        return False
    if not valid(candidate,start,target,races,now()):
        return False
    sync(record,candidate)
    print("PREPOST_GOING_OK",record["race_id"],candidate["target_going"],
          candidate["going_source"],candidate["going_checked_at"],flush=True)
    return True


def complete(records,races,now):
    """Read the official current track table after preserving the odds."""
    pending={}
    confirmed=0
    for record in records:
        ident=identity(record,races,now)
        if not ident:
            # No post-race or wrong-race forecast can be manufactured.
            if isinstance(record.get("card"),dict):
                record["card"]=dict(record["card"],target_going=None)
                record["target_going"]=None
            print("PREPOST_GOING_SKIP",record.get("race_id"),"発走前の開催・時刻未確認",flush=True)
            continue
        probe,start,target=ident
        if valid(probe,start,target,races,now()):
            sync(record,probe);confirmed+=1
            print("PREPOST_GOING_OK",record["race_id"],probe["target_going"],probe["going_source"],probe["going_checked_at"],flush=True)
            continue
        # Remove invalid/undated/after-post provenance before asking another source.
        for key in FIELDS:
            probe.pop(key,None)
        sync(record,probe)
        pending[record["race_id"]]=(record,probe,start,target)
    if not pending:
        return confirmed
    day=now().astimezone(races.TRIO_JST).date()
    official={}
    active=[rid for rid,(_,_,start,_) in pending.items() if now()<start]
    if active:
        try:
            official=read_current(day,active,now)
            print("PREPOST_GOING_JRA_NOTICE",day,sorted(official),flush=True)
        except Exception as exc:
            print("PREPOST_GOING_JRA_ERROR",day,type(exc).__name__,str(exc)[:150],flush=True)
    for rid,(record,probe,start,target) in pending.items():
        if now()<start and apply_reading(record,probe,start,target,official.get(rid),races,now):
            confirmed+=1
        else:
            print("PREPOST_GOING_PENDING",rid,"馬場未確認（推測せず採点保留）",flush=True)
    return confirmed
