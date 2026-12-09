"""Shared purchase policy for the app and scheduled predictions."""
import itertools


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
    return reasons
