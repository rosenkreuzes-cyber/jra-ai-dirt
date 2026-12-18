"""Forward-only course eligibility regression tests (no network or writes)."""
import ast
import datetime as dt
import itertools
import types
import unittest
from pathlib import Path

from wager_policy import (COURSE_EXCLUSIONS, COURSE_EXTRA_RULES,
                          course_extra_enabled, course_extra_fields,
                          wager_exclusion_reasons, verify_course_extra)
from test_course_extra import fixture, payout_functions, POST

ROOT = Path(__file__).resolve().parent
FIVE = {("小倉", 1000), ("東京", 1300), ("阪神", 2000),
        ("京都", 1900), ("中京", 1900)}


def collector_make_prediction():
    """Execute the actual collector function with only IO inputs mocked."""
    source = (ROOT / "collect_t10_odds.py").read_text(encoding="utf-8")
    tree = ast.parse(source)
    tree.body = [n for n in tree.body if isinstance(n, ast.FunctionDef)
                 and n.name == "make_prediction"]
    env = dict(dt=dt, wager_exclusion_reasons=wager_exclusion_reasons,
               course_extra_enabled=course_extra_enabled,
               course_extra_fields=course_extra_fields,
               now=lambda: POST-dt.timedelta(minutes=9),
               store=types.SimpleNamespace(setting=lambda k: "1"))
    exec(compile(tree, "collect_t10_odds.py", "exec"), env)
    return env


class CourseExclusionTests(unittest.TestCase):
    def test_exact_course_matrix_and_forward_only(self):
        self.assertEqual(COURSE_EXCLUSIONS, FIVE)
        venues = ["札幌", "函館", "福島", "新潟", "東京", "中山",
                  "中京", "京都", "阪神", "小倉"]
        distances = [1000, 1150, 1200, 1300, 1400, 1600, 1700,
                     1800, 1900, 2000, 2100, 2400, 2500]
        for venue in venues:
            for distance in distances:
                card, *_ = fixture(venue, distance)
                current = venue == "新潟" or distance == 1700
                for day in ("2020-01-05", "2026-12-18", "2026-12-19", "2027-01-05"):
                    card["race_date"] = day
                    self.assertEqual(bool(wager_exclusion_reasons(card)),
                                     current or (day >= "2026-12-19" and (venue, distance) in FIVE),
                                     (venue, distance, day))
    def test_existing_conditions_and_cancelled_horse_count(self):
        for title in ("2歳新馬", "3歳未勝利", "メイクデビュー"):
            card, *_ = fixture("東京", 1400)
            card["race_title"] = title
            self.assertTrue(wager_exclusion_reasons(card))
        for count in range(8, 17):
            card, *_ = fixture("東京", 1400)
            for entry in card["entries"][count:]:
                entry["active"] = False
            self.assertEqual(bool(wager_exclusion_reasons(card)), count <= 10 or count in (12, 13))
        card, *_ = fixture("新潟", 1800)
        card["race_date"] = "2027-05-01"
        self.assertIn("新潟", wager_exclusion_reasons(card))
    def test_tokyo_1400_released_and_eight_extras_unchanged(self):
        self.assertEqual(COURSE_EXTRA_RULES[("東京", 1400)], (3, 8, 12))
        for course, distance in COURSE_EXTRA_RULES:
            card, ranking, four, bets, unit, record = fixture(course, distance)
            self.assertFalse(wager_exclusion_reasons(card))
            fields = course_extra_fields(card, ranking, bets, unit, record, True)
            self.assertEqual(fields["stake"], 500)
            self.assertIsNotNone(fields["extra_bet"])
            verify_course_extra(dict(fields, ranking=ranking, bets=bets, bet_unit=unit), card, record)
    def test_collector_research_not_purchase_and_old_record_payout(self):
        env = collector_make_prediction()
        ns = payout_functions()
        for course, distance in FIVE:
            card, ranking, four, bets, unit, record = fixture(course, distance)
            env.update(score=lambda *a, **kw: (ranking, "2026-12-13"),
                       load_selection=lambda *a: ("test", lambda *a: (four, bets, unit)))
            p = env["make_prediction"](record, {})
            self.assertFalse(p["eligible"])
            self.assertTrue(p["exclusion_reasons"])
            self.assertIsNone(p["extra_bet"])
            self.assertFalse(ns["is_purchase_prediction"](p))
            r = dict(top3=[1, 2, 3], trio_payout_100yen=15000)
            self.assertFalse(ns["confirmed_hit"](p, r))
            self.assertEqual(ns["received_payout"](p, r) if ns["is_purchase_prediction"](p) else 0, 0)
            # A prior saved purchase is not recalculated or removed by policy.
            old = dict(p, eligible=True, race_date="2026-12-12")
            self.assertEqual(ns["received_payout"](old, r), 15000)
    def test_unknown_date_fails_closed_for_new_exclusion(self):
        card, *_ = fixture("東京", 1300)
        del card["race_date"]
        self.assertIn("開催日未確認", wager_exclusion_reasons(card))
    def test_reference_replay_supplies_saved_race_date(self):
        tree = ast.parse((ROOT/"app.py").read_text(encoding="utf-8"))
        tree.body = [n for n in tree.body if isinstance(n, ast.FunctionDef)
                     and n.name in {"reference_box_payout", "cumulative_reference_rows"}]
        ns = {}
        exec(compile(tree, "app.py", "exec"), ns)
        for day, eligible in [("2026-12-18", True), ("2026-12-19", False)]:
            card, *_ = fixture("東京", 1300)
            card.pop("race_date")
            card["netkeiba_race_id"] = "1"
            rows, skipped = ns["cumulative_reference_rows"](
                {day: {"cards": [card]}},
                {"1": {"race_date": day, "top3": [1,2,3], "trio_payout_100yen": 500}},
                lambda c: ([{"horse_no": i} for i in range(1,5)], day),
                wager_exclusion_reasons)
            self.assertFalse(skipped)
            self.assertEqual(rows[0]["eligible"], eligible)


if __name__ == "__main__":
    unittest.main(verbosity=2)
