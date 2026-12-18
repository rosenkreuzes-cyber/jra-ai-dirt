"""Shared purchase policy for the app and scheduled predictions."""
import itertools
from datetime import date


# Forward-only operation policy from the 2020–2026 course review.
COURSE_EXCLUSION_VERSION = "course-exclusion-v1"
COURSE_EXCLUSION_START = date(2026, 12, 19)
COURSE_EXCLUSIONS = frozenset({
    ("小倉", 1000), ("東京", 1300), ("阪神", 2000),
    ("京都", 1900), ("中京", 1900),
})
# 東京1400m: user-confirmed release; ordinary eligibility and extra ticket remain.
# 新潟春1800m: study candidate only; existing 新潟 exclusion is unchanged.


def trio_wager(top4, market):
    trio = tuple(sorted(top4[:3]))
    key = "-".join(map(str, trio))
    combinations = market.get("combinations", {}) if market and market.get("timing") == "発走前取得" else {}
    favorites = [combo for combo, odds in combinations.items() if odds.get("popularity") == 1]
    if favorites == [key] and 0 < combinations[key]["odds"] < 4.0:
        return [trio], 400
    return list(itertools.combinations(sorted(top4), 3)), 100


def wager_exclusion_reasons(card):
    count = sum(bool(entry["active"]) for entry in card["entries"])
    reasons = []
    if any(label in card["race_title"] for label in ("新馬", "未勝利", "メイクデビュー")):
        reasons.append("新馬・未勝利")
    if count <= 10 or count in (12, 13):
        reasons.append(f"出走{count}頭")
    if card.get("target_distance") == 1700:
        reasons.append("ダート1700m")
    if card["course"] == "新潟":
        reasons.append("新潟")
    course = (card["course"], card.get("target_distance"))
    if card.get("is_dirt_race", True) and course in COURSE_EXCLUSIONS:
        try:
            race_day = date.fromisoformat(str(card.get("race_date", "")))
        except (ValueError, TypeError):
            # Do not authorize a newly excluded course with an unknown date.
            reasons.append("開催日未確認")
        else:
            if race_day >= COURSE_EXCLUSION_START:
                reasons.append(f"{course[0]}ダート{course[1]}m（7年研究除外）")
    return reasons


# Fixed course/rank rules selected in the seven-year exploratory comparison.
# Rank means the displayed integrated_index.score order, NOT horse number,
# market popularity, or the stage12 selected four. No odds threshold was
# tested in that comparison; valid T-10 odds are required but no cutoff at 100x.
COURSE_EXTRA_RULES = {
    ("中山", 1200): (3, 4, 6),
    ("中京", 1200): (3, 5, 12),
    ("東京", 1400): (3, 8, 12),
    ("中京", 1400): (1, 6, 12),
    ("東京", 1600): (2, 3, 7),
    ("中山", 1800): (1, 6, 9),
    ("阪神", 1800): (2, 4, 12),
    ("東京", 2100): (2, 6, 7),
}
COURSE_EXTRA_VERSION = "course-extra-v1"
COURSE_EXTRA_START = "2026-12-19"


def course_extra_enabled(day, setting=None):
    # Default on from first scheduled release day. Explicit "0" disables
    # FUTURE decisions only, not settlement of previously confirmed tickets.
    return str(day) >= COURSE_EXTRA_START and str(setting if setting is not None else "1") == "1"


def course_extra(card, ranking, bets, unit, record, enabled):
    """Return a separate 100-yen ticket or None; preserve base bets and unit."""
    import math
    import datetime as dt
    if not enabled or not card.get("is_dirt_race") or wager_exclusion_reasons(card):
        return None
    if unit not in (100, 400) or unit * len(bets) != 400:
        return None
    ranks = COURSE_EXTRA_RULES.get((card.get("course"), card.get("target_distance")))
    if not ranks or len(ranking) < max(ranks):
        return None
    active = sorted(e["馬番"] for e in card["entries"] if e["active"])
    try:
        order = [int(r["horse_no"]) for r in ranking]
        if sorted(order) != active or len(set(order)) != len(order):
            return None
        horses = tuple(sorted(order[i-1] for i in ranks))
        if horses in {tuple(sorted(t)) for t in bets}:
            return None
        if str(record["race_date"]) != str(card["race_date"]):
            return None
        post = dt.datetime.fromisoformat(record["scheduled_post"])
        target = dt.datetime.fromisoformat(record["target_at"])
        if post.tzinfo is None or target != post - dt.timedelta(minutes=10):
            return None
        for market in (record["win"], record["trio"]):
            observed = dt.datetime.fromisoformat(market["observed"])
            if market["timing"] != "発走前取得" or not target <= observed < target+dt.timedelta(minutes=1):
                return None
        if set(record["win"]["combinations"]) != set(map(str, active)):
            return None
        key = "-".join(map(str, horses))
        odds = float(record["trio"]["combinations"][key]["odds"])
        if not math.isfinite(odds) or odds <= 0:
            return None
    except (KeyError, TypeError, ValueError, IndexError, OverflowError):
        return None
    return dict(version=COURSE_EXTRA_VERSION, ranks=list(ranks), horses=list(horses),
                stake=100)


def course_extra_fields(card, ranking, bets, unit, record, enabled):
    extra = course_extra(card, ranking, bets, unit, record, enabled)
    return dict(course_extra_enabled=bool(enabled), extra_bet=extra,
                stake=unit * len(bets) + (100 if extra else 0))


def prediction_stake(prediction):
    return int(prediction.get("bet_unit", 100)) * len(prediction.get("bets", [])) + (
        int(prediction["extra_bet"]["stake"]) if prediction.get("extra_bet") else 0)


def verify_course_extra(prediction, card, record):
    """Verify persisted extra against the original T-10 card/ranking/markets."""
    if "course_extra_enabled" not in prediction:
        if prediction.get("extra_bet"):
            raise ValueError("追加券の設定記録なし")
        return
    enabled = prediction["course_extra_enabled"]
    if type(enabled) is not bool:
        raise ValueError("追加券設定不正")
    expected = course_extra_fields(card, prediction["ranking"], prediction["bets"],
                                   prediction["bet_unit"], record, enabled)
    for key, value in expected.items():
        if prediction.get(key) != value:
            raise ValueError("追加券照合不一致: " + key)
