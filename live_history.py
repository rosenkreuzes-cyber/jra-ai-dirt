"""Merge independently verified post-export races into the *unchanged* 2026 model.

The original trained coefficients, historical rows, and 1826-day/same-condition
reference-time formula are not altered. All generated features are computed on
pre-race evidence only. Unverified detail is not represented as a scored run.
"""
from __future__ import annotations

import datetime as dt
import math
import statistics
from collections import defaultdict

from research.time_index.rebuild_speed_index import compact, predicted_run_error, weighted_quantile


def _date(value):
    return dt.date.fromisoformat(str(value)[:10])


def _jockey_key(row, model_meta):
    jid = str(row.get("jockey_id") or "").strip()
    name = compact(row.get("jockey_name") or "")
    if not jid and name:
        jid = model_meta["rider_names"].get(name)
    return "J:" + jid if jid else "N:" + name if name else None


def _reference_times(base_winners, new_races):
    # Each record represents one race winner, never one entry. Distinct IDs in
    # the archive and the live append-only store can be safely combined by date.
    grouped = defaultdict(list)
    for entry in base_winners:
        try:
            day, venue, distance, going, seconds = entry
            key = (str(venue), int(distance), str(going))
            sec = float(seconds)
            if sec > 0:
                grouped[key].append((_date(day), sec))
        except (TypeError, ValueError):
            continue
    for race in new_races:
        winners = [r for r in race["runners"] if r.get("finish") == 1 and r.get("seconds") is not None]
        if len(winners) != 1:
            continue
        key = (race["venue"], int(race["distance"]), race["going"])
        grouped[key].append((_date(race["race_date"]), float(winners[0]["seconds"])))
    for records in grouped.values():
        records.sort()
    return grouped


def _new_row(race, runner, reference):
    day = _date(race["race_date"])
    key = (race["venue"], int(race["distance"]), race["going"])
    recent = [sec for earlier, sec in reference.get(key, ()) if 0 < (day - earlier).days <= 1826]
    par = statistics.median(recent) if len(recent) >= 8 else None
    seconds = runner.get("seconds")
    speed = (100.0 + 1000.0 * (par - float(seconds)) / par
             if par is not None and seconds is not None and runner.get("finish") is not None else None)
    return dict(date=day.isoformat(), race_id=race["race_id"], horse_id=runner["horse_id"],
                horse_no=runner["horse_no"], venue=race["venue"], distance=race["distance"],
                going=race["going"], surface="ダート", speed_index=speed,
                weight=runner.get("weight"), jockey_id=runner.get("jockey_id"),
                jockey_name=runner.get("jockey_name"), finish=runner.get("finish"),
                field_size=sum(1 for item in race["runners"] if item.get("started", True)),
                par_n=len(recent))


def make_updates(base_winners, new_races, model_meta, base_horse_history):
    """Return (new horse runs, new rider residuals), grouped by model keys.

    base_horse_history(horse_id) retrieves compressed original model evidence.
    Runs are processed by date; races sharing a date never see each other.
    """
    new_races = sorted(new_races, key=lambda r: (r["race_date"], r["race_id"]))
    reference = _reference_times(base_winners, new_races)
    additions = defaultdict(list)
    rider_additions = defaultdict(list)
    by_day = defaultdict(list)
    for race in new_races:
        for runner in race["runners"]:
            if not runner.get("started", True):
                continue
            by_day[race["race_date"]].append(_new_row(race, runner, reference))
    for day in sorted(by_day):
        grouped = defaultdict(list)
        for row in by_day[day]:
            grouped[row["race_id"]].append(row)
        for rows in grouped.values():
            # The rider residual algorithm requires the *complete* field.
            if len(rows) != rows[0]["field_size"] or len({r["horse_no"] for r in rows}) != len(rows):
                continue
            scored = []
            for row in rows:
                hid = row["horse_id"]
                earlier_runs = list(base_horse_history(hid)) + additions[hid]
                prior = [r for r in earlier_runs if r["date"] < day and r["surface"] == "ダート"
                         and r.get("speed_index") is not None]
                skill = None
                if prior:
                    model_row = dict(date=day, venue=row["venue"], distance=row["distance"], going=row["going"])
                    weights = [math.exp(-predicted_run_error(p, model_row, model_meta["kernel"],
                                                             model_meta["geometry"]) /
                                        max(model_meta["kernel"].get("scale", 10.0), 1.0)) for p in prior]
                    skill = weighted_quantile([float(p["speed_index"]) for p in prior], weights, 0.5)
                scored.append((row, skill))
            known = [skill for _, skill in scored if skill is not None]
            if len(known) < 4:
                continue
            midpoint = statistics.median(known)
            ability = [float(midpoint if skill is None else skill) for _, skill in scored]
            for row, skill in scored:
                key = _jockey_key(row, model_meta)
                finish = row["finish"]
                if not key or finish is None:
                    continue
                value = float(midpoint if skill is None else skill)
                lower = sum(v > value for v in ability)
                equal = sum(v == value for v in ability)
                n = len(scored)
                expected_pct = 1.0 - (lower + (equal - 1) / 2.0) / max(n - 1, 1)
                actual_pct = max(0.0, min(1.0, 1.0 - (int(finish) - 1) / max(n - 1, 1)))
                rider_additions[key].append(dict(date=day, venue=row["venue"], distance=row["distance"],
                                                going=row["going"], horse_id=row["horse_id"],
                                                finish_pct=actual_pct, top3=int(finish <= 3),
                                                value_added=actual_pct - expected_pct))
        # Add this date only after processing *all* races on that date.
        for row in by_day[day]:
            additions[row["horse_id"]].append({k: row[k] for k in
                ("date", "venue", "distance", "going", "speed_index", "surface", "weight")})
    return additions, rider_additions
