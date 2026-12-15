"""Annual 171 stage 12 inference. Only validated pre-race inputs are accepted."""

import numpy as np
from contextlib import closing
from datetime import date
from itertools import combinations
import json
import math
import re
import sqlite3
import statistics
import unicodedata


def level(text):
    text = unicodedata.normalize("NFKC", str(text))
    for i, pattern in enumerate(
        ("新馬|未勝利", "1勝|500万", "2勝|1000万", "3勝|1600万", "オープン|重賞")
    ):
        if re.search(pattern, text):
            return i
    return math.nan


def probability(m, row):
    x = [row[k] for k in m["features"]]
    b = m["b"]
    if "trees" in m:
        for tree in m["trees"]:
            node = tree[0]
            while not node[6]:
                _, j, limit, missing_left, left, right, _ = node
                go_left = missing_left if math.isnan(x[j]) else x[j] <= limit
                node = tree[left if go_left else right]
            b += node[0]
    else:
        values = [v if not math.isnan(v) else md for v, md in zip(x, m["median"])]
        values.extend(int(math.isnan(x[i])) for i in m["missing"])
        b += sum(
            (v - u) / s * c
            for v, u, s, c in zip(values, m["mean"], m["scale"], m["coef"], strict=True)
        )
    return 1 / (1 + math.exp(-b))


def features(db, r):
    past = [
        dict(t)
        for t in db.execute(
            "select * from past where horse_id=? and date<? and date>=date(?,'-730 days') order by date desc limit 10",
            (r["horse_id"], r["date"], r["date"]),
        )
    ]

    def vals(k, rows):
        return [p[k] for p in rows if p[k] is not None]

    def avg(k, rows):
        a = vals(k, rows)
        return statistics.mean(a) if a else math.nan

    def last(k):
        return avg(k, past[:1])

    f, opp, late = last("f"), last("opp"), last("late")
    delta = r["distance"] - last("distance")
    gaps = vals("gap", past)
    five = past[:5]
    r.update(
        logn=math.log1p(r["dirt_speed_count"]),
        days=math.log1p(r["dirt_latest_days"]),
        f1=f,
        f5=avg("f", five),
        prevmarket=avg("lp", five),
        opp1=opp,
        opp5=avg("opp", five),
        vs5=avg("f", five) + avg("opp", [p for p in five if p["f"] is not None]) - 0.5,
        strongloss=(opp - 0.5) * (1 - f),
        absdist=abs(delta) / 100,
        distchange=delta / 100,
        dclass=level(r["race_name"]) - last("cls"),
        late5=avg("late", five),
        late1=late,
        fastloss=late - f,
        pace5=avg("advance", five),
    )
    return past, delta, gaps


def scores(db, rows, model):
    valid = [r["dirt_wmedian"] for r in rows if math.isfinite(r["dirt_wmedian"])]
    median = statistics.median(valid) if valid else math.nan
    result = {}
    for row in rows:
        r = row.copy()
        past, delta, gaps = features(db, r)
        s = result[r["horse_no"]] = dict(
            pop=r["pop"], full=probability(model["full"], r)
        )
        if r["pop"] < 6:
            continue

        def mean(k, group, length=10):
            a = [p[k] for p in group if p[k] is not None]
            return np.sum(a + [0.0] * (length - len(a))) / len(a) if a else math.nan

        last = mean("gap", past[:1])
        best = min(gaps, default=math.nan)
        first = mean("gap", past[:3], 3)
        r.update(
            days=(
                date.fromisoformat(r["date"]) - date.fromisoformat(past[0]["date"])
            ).days
            if past
            else math.nan,
            last=last,
            last3=first,
            best=best,
            recover=last - best,
            form=mean("gap", past[3:6], 3) - first,
            prevpop=mean("lp", past),
            upset=mean("surprise", past),
            n=len(gaps),
            distdelta=delta,
            peak=r["dirt_wq75"] - r["dirt_recent_wmedian"],
            rel=r["dirt_wmedian"] - median,
            near=sum(
                p["gap"] is not None and p["gap"] <= 0.35 and p["top3"] == 0
                for p in past
            ),
        )
        for prefix, k in (("dist", "distance"), ("track", "venue"), ("going", "going")):
            same = [p for p in past if p[k] == r[k] and p["gap"] is not None]
            r[prefix + "best"] = min((p["gap"] for p in same), default=math.nan)
            r[prefix + "return"] = mean("gap", same) - last
            r[prefix + "n"] = len(same)
        for k in ("market", "history", "tree"):
            s[k] = probability(model[k], r)
    return result


def split(original, s, threshold):
    def best(group, k):
        return max(sorted(group), key=lambda i: s[i][k])

    def long(i):
        return s[i]["pop"] >= 6

    base = list(original)
    outside = set(s) - set(base)
    if outside and not any(map(long, base)):
        j = best(outside, "full")
        z = min(sorted(base), key=lambda i: s[i]["full"])
        if s[j]["full"] - s[z]["full"] >= 0.05:
            base[base.index(z)] = j
    order = sorted(sorted(base), key=lambda i: -s[i]["full"])
    tickets = set(combinations(sorted(base), 3))
    q = {i for i in outside - set(base) if long(i)}
    count = sum(map(long, base))
    candidate = None
    if count == 0 and q:
        j = best(q, "market")
        ensemble = sum(s[j][k] for k in ("history", "tree", "full")) / 3
        if (
            j == best(q, "history") == best(q, "tree")
            and ensemble >= 0.8 * s[order[-1]]["full"]
        ):
            candidate = j
            drop = tuple(sorted(order[1:]))
    elif count == 1:
        edges = {}
        for i in sorted(q):
            p = s[i]["pop"]
            if p >= 9:
                edge = (s[i]["history"] + s[i]["tree"]) / 2 - s[i]["market"]
                if edge >= threshold[str(p)]:
                    edges[i] = edge
        if edges:
            candidate = max(edges, key=edges.get)
            drop = tuple(sorted(i for i in base if not long(i)))
    if candidate is not None:
        tickets.remove(drop)
        tickets.add(tuple(sorted([*order[:2], candidate])))
    return base, sorted(tickets)


def select_stage12(select171, folder, card, rows, through, record, now):
    original, bets, unit = select171(card, rows, through, record, now)
    active = sorted(e["馬番"] for e in card["entries"] if e["active"])
    expected = {"-".join(map(str, t)) for t in combinations(active, 3)}
    if (
        sorted(r["horse_no"] for r in rows) != active
        or set(record["win"]["combinations"]) != set(map(str, active))
        or set(record["trio"]["combinations"]) != expected
    ):
        raise ValueError("出走馬と10分前オッズが不一致")
    if unit != 100:
        return original, bets, unit
    win = record["win"]["combinations"]
    if sum(win[str(i)]["popularity"] <= 3 for i in original) < 2:
        return original, bets, unit
    day = str(card["race_date"])
    from annual_policy import model_year
    model = json.loads((folder / "models.json").read_text(encoding="utf-8"))[str(model_year(day))]
    inputs = []
    for raw in rows:
        r = {k: (math.nan if v is None else v) for k, v in raw.items()}
        w = win[str(raw["horse_no"])]
        if not math.isfinite(w["odds"]) or w["odds"] <= 0:
            raise ValueError("10分前単勝オッズ未確認")
        r.update(
            date=day,
            horse_id=f"{raw['name']}_{int(day[:4]) - int(raw['age'])}",
            race_name=" ".join([card["race_title"], *card["race_info"]]),
            field_size=len(rows),
            venue=card["course"],
            going=card["target_going"],
            distance=card["target_distance"],
            lo=-math.log(w["odds"]),
            lp=-math.log(w["popularity"]),
            pop=w["popularity"],
        )
        inputs.append(r)
    with closing(
        sqlite3.connect((folder / "history.sqlite").as_uri() + "?mode=ro", uri=True)
    ) as db:
        db.row_factory = sqlite3.Row
        last = db.execute("select max(date) from past where date<?", (day,)).fetchone()[
            0
        ]
        if not last or last < str(through):
            raise ValueError("第12段階の履歴未更新")
        s = scores(db, inputs, model)
    four, tickets = split(original, s, model["threshold"])
    for ticket in tickets:
        key = "-".join(map(str, ticket))
        if not record["trio"]["combinations"].get(key, {}).get("odds", 0) > 0:
            raise ValueError("3連複オッズ未確認")
    return four, tickets, 100
