"""Non-authoritative display cache. Drive records are never overwritten here.

A complete past race day is reused until the next Saturday. Live/incomplete
days are refreshed frequently, and explicit acquisition invalidates the cache.
GCS is optional; the local atomic JSON cache survives browser sessions.
"""
from __future__ import annotations

import copy
import datetime as dt
import hashlib
import json
import os
import tempfile
from pathlib import Path

import drive_db_store as store
from annual_policy import planned, next_day

JST = dt.timezone(dt.timedelta(hours=9))
ROOT = Path(tempfile.gettempdir()) / "jra_dirt_ai" / "display_v1"
SCHEMA = 1


def now():
    return dt.datetime.now(JST)


def _day(value):
    return dt.date.fromisoformat(str(value))


def _path(day):
    return ROOT / f"{_day(day).isoformat()}.json"


def _read_local(path):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def _write_local(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(value, f, ensure_ascii=False, allow_nan=False, default=str)
        os.replace(tmp, path)
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)


def _read_cloud(name):
    bucket = store.setting("ODDS_STAGING_BUCKET")
    if not bucket:
        return None
    try:
        with store._session() as session:
            r = session.get(store._bucket_object(bucket, name),
                            params={"alt": "media"}, timeout=10)
            if r.status_code == 404:
                return None
            r.raise_for_status()
            return r.json()
    except Exception:
        return None


def _write_cloud(name, value):
    bucket = store.setting("ODDS_STAGING_BUCKET")
    if not bucket:
        return
    # Best effort, isolated from canonical DB writes. The generation
    # precondition prevents stale concurrent writers replacing newer data.
    try:
        with store._session() as session:
            r = session.get(store._bucket_object(bucket, name), timeout=10)
            if r.status_code == 404:
                generation = 0
            else:
                r.raise_for_status()
                generation = r.json()["generation"]
                old = session.get(store._bucket_object(bucket, name),
                                  params={"alt": "media", "generation": generation}, timeout=10)
                old.raise_for_status()
                existing = old.json()
                if (existing.get("updated_at", ""), existing.get("written_at", "")) >= (value.get("updated_at", ""), value.get("written_at", "")):
                    return
            store._bucket_put(session, bucket, name, value,
                              ifGenerationMatch=generation).raise_for_status()
    except Exception:
        return


def cloud_name(day):
    return f"display-cache/v1/{_day(day).isoformat()}.json"


def valid(value, day):
    if not isinstance(value, dict) or value.get("schema") != SCHEMA or value.get("day") != str(day):
        return False
    try:
        stamp = dt.datetime.fromisoformat(value["updated_at"])
        if stamp.tzinfo is None:
            return False
        current = now()
        if stamp > current:
            return False
        date = _day(day)
        card_ids = {str(c["netkeiba_race_id"]) for c in value.get("cards", [])}
        settled = bool(card_ids) and card_ids <= set(value.get("results", {}))
        # A complete result list is not proof of complete predictions. Refresh
        # recent settled days normally while T-10 records lack confirmed bets.
        odds_ids = set(value.get("odds", {})) | set(value.get("staged", {}))
        predicted = set(value.get("predictions", {}))
        for rid, record in value.get("staged", {}).items():
            p = record.get("prediction")
            if not isinstance(p, dict):
                continue
            try:
                saved_at = dt.datetime.fromisoformat(p["saved_at"])
                post = dt.datetime.fromisoformat(record["scheduled_post"])
                if (str(record.get("race_id")) == str(rid) == str(p.get("race_id"))
                        and str(record.get("race_date")) == str(day) == str(p.get("race_date"))
                        and saved_at.tzinfo and post.tzinfo
                        and post.date() == date and saved_at < post):
                    predicted.add(rid)
            except (KeyError, TypeError, ValueError):
                continue
        pending = bool(card_ids & odds_ids - predicted)
        recent_pending = pending and 0 <= (current.date()-date).days <= 7
        if (date <= current.date() and settled and value.get("complete_cards")
                and not value.get("stage_error") and not recent_pending):
            next_sat = (next_day(date) if date >= dt.date(2026,12,27) and date < dt.date(2027,12,28)
                        else date + dt.timedelta(days=(5-date.weekday()) % 7 or 7))
            until = dt.datetime.combine(next_sat, dt.time.min, tzinfo=JST)
            return current < max(until, stamp + dt.timedelta(hours=24))
        return current - stamp < (dt.timedelta(minutes=10) if date < current.date() else dt.timedelta(seconds=90))
    except (KeyError, ValueError, TypeError):
        return False


def load(day, force=False):
    day = str(_day(day))
    local = _read_local(_path(day))
    if not force and valid(local, day):
        return copy.deepcopy(local), bool(local.get("stage_error"))
    cloud = None if force else _read_cloud(cloud_name(day))
    if not force and valid(cloud, day):
        _write_local(_path(day), cloud)
        return copy.deepcopy(cloud), bool(cloud.get("stage_error"))
    try:
        record = store.read_records("integrated_days", race_date=day).get(day, {})
        results = store.read_records("integrated_results", race_date=day)
        predictions = store.read_records("integrated_predictions", race_date=day)
        odds = store.read_records("integrated_t10_odds", race_date=day)
        staged = {}
        stage_error = False
        bucket = store.setting("ODDS_STAGING_BUCKET")
        if bucket:
            try:
                with store._session() as session:
                    staged = store.load_t10_stage(session, bucket, day)
            except Exception:
                stage_error = True
                previous = local if isinstance(local, dict) else cloud
                staged = (previous or {}).get("staged", {})
        cards = record.get("cards") or [r["card"] for r in staged.values() if r.get("card")]
        value = dict(schema=SCHEMA, day=day, updated_at=now().isoformat(), cards=cards,
                     results=results, predictions=predictions, odds=odds, staged=staged,
                     stage_error=stage_error, complete_cards=bool(record.get("cards")), rankings={}, manual_odds={})
        # A refresh retains only cached scores with a matching card/model hash.
        previous = local if isinstance(local, dict) else cloud
        if isinstance(previous, dict):
            value["rankings"] = previous.get("rankings", {})
            value["manual_odds"] = previous.get("manual_odds", {})
        save(value)
        return value, stage_error
    except Exception:
        if cloud is None:
            cloud = _read_cloud(cloud_name(day))
        for previous in (local, cloud):
            if isinstance(previous, dict) and previous.get("day") == day and previous.get("cards"):
                return copy.deepcopy(previous), True
        raise


def save(value):
    value["written_at"] = now().isoformat()
    _write_local(_path(value["day"]), value)
    if value.get("cards"):
        _write_cloud(cloud_name(value["day"]), value)
        # Keep latest known date locally and in cloud; never roll it back.
        pointer = _read_local(ROOT/"latest.json") or {}
        if value["day"] > pointer.get("day", ""):
            pointer = {"day":value["day"], "updated_at":now().isoformat()}
            _write_local(ROOT/"latest.json", pointer)
            cloud_pointer = _read_cloud("display-cache/v1/latest.json") or {}
            if value["day"] > cloud_pointer.get("day", ""):
                _write_cloud("display-cache/v1/latest.json", pointer)


def invalidate(day):
    # Preserve the existing data for offline fallback; a force load ignores TTL.
    path = _path(day)
    value = _read_local(path)
    if value:
        value["updated_at"] = "1970-01-01T00:00:00+09:00"
        value["rankings"] = {}
        _write_local(path, value)


def default_day(today):
    rollover = dt.date(2026,12,28) <= today <= dt.date(2027,12,28)
    if (planned(today) if rollover else today.weekday() >= 5):
        return today
    pointer = _read_local(ROOT/"latest.json") or _read_cloud("display-cache/v1/latest.json") or {}
    try:
        prior = _day(pointer["day"])
        if (0 <= (today-prior).days <= 6 or
                (rollover and dt.date(2026,12,27) <= prior < today and today < next_day(prior))):
            return prior
    except (KeyError, ValueError, TypeError):
        pass
    return today


def ranking_key(card, version):
    raw = json.dumps([version, card], ensure_ascii=False, sort_keys=True, default=str)
    return hashlib.sha256(raw.encode()).hexdigest()


def cached_ranking(bundle, card, version):
    return bundle.get("rankings", {}).get(ranking_key(card, version))


def remember_ranking(bundle, card, version, ranking, through):
    bundle.setdefault("rankings", {})[ranking_key(card, version)] = [ranking, through]

