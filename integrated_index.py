"""Live inference using the same feature builder and logistic model as the annual backtest."""
import gzip
import json
import sqlite3
from collections import defaultdict
from contextlib import closing
from pathlib import Path

from research.time_index.rebuild_speed_index import compact, make_runner_features, predict_logistic
from live_history import make_updates
from annual_policy import model_year

MODEL_PATH = Path(__file__).resolve().parent / "models" / "integrated_2026.sqlite"
VERSION = "統合指数2026・公式騎乗DB反映"


def score(race, registry, *, inputs171=None):
    day = str(race["race_date"])
    unconfirmed = [label for label, missing in (
        ("馬場", not race.get("target_going")),
        ("距離", not race.get("target_distance")),
        ("馬番", race.get("horse_numbers_unverified")),
    ) if missing]
    if unconfirmed:
        raise ValueError("未確認：" + "・".join(unconfirmed))
    entries = [e for e in race["entries"] if e["active"]]
    if len(entries) < 4 or len({e["馬番"] for e in entries}) != len(entries):
        raise ValueError("4頭BOXに必要な出走馬を確認できません")
    with closing(sqlite3.connect(MODEL_PATH.as_uri()+"?mode=ro", uri=True)) as db:
        meta = json.loads(db.execute("SELECT payload FROM meta").fetchone()[0])
        if model_year(day) != meta["year"]:
            raise ValueError(f"{day[:4]}年用の学習済みモデルが必要です")
        def history(kind, key):
            record = db.execute("SELECT payload FROM history WHERE kind=? AND key=?", (kind,key)).fetchone()
            return json.loads(gzip.decompress(record[0])) if record else []
        # Every score reads the version-checked Drive master, not a stale local
        # model snapshot. If Drive is unavailable, do not silently claim the
        # fixed 11/30 index was calculated with current history.
        import drive_db_store as store
        winners, verified_races = store.read_index_updates(meta["through"], day)
        new_horses, new_riders = make_updates(winners, verified_races, meta,
                                              lambda hid: history("horse", hid))
        latest_verified = max((r["race_date"] for r in verified_races), default=meta["through"])
        horses, riders, partners = {}, {}, defaultdict(list)
        rows = []
        for entry in entries:
            hid = str(entry["馬ID"])
            original_hid = hid
            runs = history("horse",hid)
            if not runs and entry["age"]:
                alias = f"HNAME:{compact(entry['馬名'])}:{int(day[:4])-entry['age']}"
                runs = history("horse",alias)
                if runs:
                    hid = alias
            horses[hid] = sorted(runs + new_horses.get(original_hid, []), key=lambda r: r["date"])
            jid = entry.get("jockey_id")
            name = compact(registry.get(jid) or entry["騎手"])
            jid = jid or meta["rider_names"].get(name)
            key = "J:"+jid if jid else "N:"+name if name else None
            recs = history("rider",key)
            if not recs and name:
                by_name = history("rider","N:"+name)
                if by_name:
                    key, recs = "N:"+name, by_name
            recs = sorted(recs + new_riders.get(key, []), key=lambda r: r["date"])
            riders[key] = recs
            partners[key,hid] = [r for r in recs if r["horse_id"] in {hid, original_hid}]
            rows.append(dict(date=day,horse_id=hid,jockey_key=key,venue=race["course"],
                             distance=race["target_distance"],going=race["target_going"],
                             weight=entry["weight"],age=entry["age"],sex=entry["sex"]))
        features = [make_runner_features(row,rows,horses,riders,partners,meta["kernel"],meta["geometry"]) for row in rows]
        logits = predict_logistic(meta["model"],features)
        if inputs171 is not None:
            for entry, row, feature, value in zip(entries, rows, features, logits):
                inputs171.append(dict(feature, horse_no=entry["馬番"], logit=value, age=entry["age"],
                                      jockey_id=entry.get("jockey_id"), name=entry["馬名"], provider_id=entry["馬ID"]))
    ranking = [dict(horse_no=e["馬番"],name=e["馬名"],jockey=registry.get(e.get("jockey_id")) or e["騎手"],
                    weight=e["weight"],score=value,horse_runs=f["dirt_speed_count"],
                    rider_rides=f["rider_residual_count_all"])
               for e,f,value in zip(entries,features,logits)]
    return sorted(ranking,key=lambda r:(-r["score"],r["horse_no"])), latest_verified
