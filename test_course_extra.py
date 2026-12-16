"""Functional regression tests; no external access, no production writes."""
import ast
import datetime as dt
import itertools
import unittest
from pathlib import Path
from unittest.mock import patch

from wager_policy import (COURSE_EXTRA_RULES, course_extra, course_extra_enabled,
                          course_extra_fields, verify_course_extra)

ROOT = Path(__file__).resolve().parent
JST = dt.timezone(dt.timedelta(hours=9))
POST = dt.datetime(2026,12,19,12,0,tzinfo=JST)


def fixture(course="中山", distance=1200, unit=100, count=16):
    card = dict(race_date="2026-12-19",course=course,target_distance=distance,
                is_dirt_race=True,race_title="1勝クラス",target_going="良",
                entries=[{"active":True,"馬番":i} for i in range(1,count+1)])
    # Deliberately reverse the horse numbers: ranks must be mapped to numbers.
    ranking = [{"horse_no":i, "score":i} for i in range(count,0,-1)]
    four = [1,2,3,4]
    bets = [(1,2,3)] if unit==400 else list(itertools.combinations(four,3))
    target=POST-dt.timedelta(minutes=10)
    common=dict(timing="発走前取得",observed=target.isoformat())
    record=dict(race_id="202606050407",race_date=card["race_date"],
                scheduled_post=POST.isoformat(),target_at=target.isoformat(),
                win=dict(common,combinations={str(i):{"odds":2.0,"popularity":i} for i in range(1,count+1)}),
                trio=dict(common,combinations={"-".join(map(str,b)):{"odds":200.0}
                          for b in itertools.combinations(range(1,count+1),3)}))
    record["card"]=card
    return card,ranking,four,bets,unit,record


def payout_functions():
    source=(ROOT/"app.py").read_text(encoding="utf-8")
    tree=ast.parse(source)
    names={"received_payout","is_purchase_prediction","confirmed_hit","cumulative_daily"}
    tree.body=[n for n in tree.body if isinstance(n,ast.FunctionDef) and n.name in names]
    ns={"itertools":itertools}
    exec(compile(tree,"app.py","exec"),ns)
    return ns


class CourseExtraTests(unittest.TestCase):
    def test_eight_courses(self):
        self.assertEqual(len(COURSE_EXTRA_RULES),8)
        for (course,distance),ranks in COURSE_EXTRA_RULES.items():
            card,ranking,four,bets,unit,record=fixture(course,distance)
            result=course_extra_fields(card,ranking,bets,unit,record,True)
            self.assertEqual(result["stake"],500)
            self.assertEqual(result["extra_bet"]["ranks"],list(ranks))
            self.assertEqual(result["extra_bet"]["horses"],sorted(17-i for i in ranks))
            p=dict(result,ranking=ranking,bets=bets,bet_unit=unit)
            verify_course_extra(p,card,record)
            self.assertEqual(bets,list(itertools.combinations(four,3)))
    def test_disabled_and_old(self):
        self.assertFalse(course_extra_enabled("2026-12-18"))
        self.assertTrue(course_extra_enabled("2026-12-19"))
        self.assertTrue(course_extra_enabled("2027-01-04"))
        self.assertFalse(course_extra_enabled("2027-01-04","0"))
        card,ranking,four,bets,unit,record=fixture()
        self.assertEqual(course_extra_fields(card,ranking,bets,unit,record,False)["stake"],400)
        verify_course_extra(dict(bets=bets,bet_unit=100,stake=400),card,record)
    def test_duplicate_and_exclusion(self):
        card,ranking,four,bets,unit,record=fixture()
        self.assertIsNone(course_extra(card,ranking,[(11,13,14),(1,2,3),(1,2,4),(1,3,4)],unit,record,True))
        card["race_title"]="未勝利"
        self.assertIsNone(course_extra(card,ranking,bets,unit,record,True))
        card["race_title"]="1勝クラス";card["course"]="福島"
        self.assertIsNone(course_extra(card,ranking,bets,unit,record,True))
    def test_missing_market_and_rank(self):
        card,ranking,four,bets,unit,record=fixture()
        self.assertIsNone(course_extra(card,ranking[:-1],bets,unit,record,True))
        record["trio"]["combinations"].pop("11-13-14")
        self.assertIsNone(course_extra(card,ranking,bets,unit,record,True))
        record["trio"]["combinations"]["11-13-14"]={"odds":float("nan")}
        self.assertIsNone(course_extra(card,ranking,bets,unit,record,True))
        record["trio"]["combinations"]["11-13-14"]={"odds":200}
        record["trio"]["observed"]=POST.isoformat()
        self.assertIsNone(course_extra(card,ranking,bets,unit,record,True))
    def test_mixed_stakes_and_settlement(self):
        ns=payout_functions()
        for unit in (100,400):
            card,ranking,four,bets,unit,record=fixture(unit=unit)
            result=course_extra_fields(card,ranking,bets,unit,record,True)
            p=dict(result,ranking=ranking,top4=four,bets=bets,bet_unit=unit,eligible=True)
            self.assertEqual(p["stake"],500)
            for top3,paid in [([1,2,3],15000*unit//100),([11,13,14],15000),([5,6,7],0)]:
                r=dict(top3=top3,trio_payout_100yen=15000)
                self.assertEqual(ns["received_payout"](p,r),paid)
                self.assertEqual(ns["confirmed_hit"](p,r),paid>0)
            old=dict(p);old.pop("extra_bet");old.pop("course_extra_enabled");old["stake"]=400
            self.assertEqual(ns["received_payout"](old,dict(top3=[11,13,14],trio_payout_100yen=15000)),0)
            p["stake"]=400
            with self.assertRaises(ValueError):verify_course_extra(p,card,record)
    def test_collector(self):
        import collect_t10_odds as collector
        card,ranking,four,bets,unit,record=fixture()
        with patch.object(collector,"score",return_value=(ranking,"2026-12-13")), \
             patch.object(collector,"load_selection",return_value=("test",lambda *a:(four,bets,unit))), \
             patch.object(collector,"now",return_value=POST-dt.timedelta(minutes=9)), \
             patch.object(collector.store,"setting",return_value="1"):
            p=collector.make_prediction(record,{})
        self.assertEqual(p["stake"],500)
        self.assertEqual(p["extra_bet"]["horses"],[11,13,14])
        self.assertEqual(p["bets"],bets)
        self.assertEqual(p["top4"],four)
        verify_course_extra(p,card,record)


if __name__ == "__main__":
    suite=unittest.defaultTestLoader.loadTestsFromTestCase(CourseExtraTests)
    result=unittest.TextTestRunner(verbosity=2).run(suite)
    if not result.wasSuccessful():raise SystemExit(1)
    print("COURSE_EXTRA_FUNCTIONAL_TEST_OK",result.testsRun,flush=True)
