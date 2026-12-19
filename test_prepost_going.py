"""Offline regression: actual field and timestamp rules, no network."""
import ast
import datetime as dt
import copy
import re
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock
import prepost_going as fix

JST=dt.timezone(dt.timedelta(hours=9))
DAY=dt.date(2026,12,19)
POST=dt.datetime.combine(DAY,dt.time(10,15),JST)
TARGET=POST-dt.timedelta(minutes=10)
CHECK=TARGET+dt.timedelta(seconds=12)
RID="202607040502"


def fixture(rid=RID,course="中京",race_no=2):
    return dict(race_id=rid,race_date=DAY.isoformat(),scheduled_post=POST.isoformat(),
                target_at=TARGET.isoformat(),win={"observed":TARGET.isoformat(),"combinations":{"9":{"odds":2.5}}},
                trio={"observed":TARGET.isoformat(),"combinations":{"2-4-9":{"odds":29.5}}},
                card=dict(netkeiba_race_id=rid,race_date=str(DAY),course=course,race_no=race_no,
                          is_dirt_race=True,heading_raw="発走時刻：10時15分",target_going=None))


def real_helpers():
    # In Cloud Build, the unchanged production race_services.py is beside this test.
    path=Path(__file__).with_name("race_services.py")
    if not path.exists():
        path=Path(__file__).resolve().parent.parent/"timing/race_services.py"
    tree=ast.parse(path.read_text())
    wanted={"going_normalize","_going_observed_datetime","_going_not_older","going_apply",
            "race_post_time","trio_snapshot_kind","trio_race_id"}
    tree.body=[n for n in tree.body if isinstance(n,ast.FunctionDef) and n.name in wanted]
    import unicodedata
    env={"datetime":dt,"re":re,"unicodedata":unicodedata,"TRIO_JST":JST,
         "TRIO_VENUE_CODES":{"中京":"07","中山":"06","阪神":"09"}}
    exec(compile(tree,str(path),"exec"),env)
    r=SimpleNamespace(**{n:env[n] for n in wanted},TRIO_JST=JST)
    r.jm_public_get_soup=Mock(return_value=object())
    r.going_netkeiba_track=Mock(return_value={"07":("稍重",(TARGET-dt.timedelta(minutes=5)).isoformat()),
                                           "06":("重",(TARGET-dt.timedelta(minutes=1)).isoformat())})
    r.going_jra_site=Mock(return_value={})
    return r


class Tests(unittest.TestCase):
    def setUp(self): self.r=real_helpers(); self.clock=lambda:CHECK
    def test_missing_going_recovers_and_preserves_markets(self):
        row=fixture();before=copy.deepcopy(row)
        self.assertEqual(fix.complete([row],self.r,self.clock),1)
        self.assertTrue(fix.confirmed(row,self.r,self.clock))
        self.assertEqual(row["target_going"],"稍重")
        self.assertEqual(row["card"]["target_going"],"稍重")
        self.assertEqual(row["going_checked_at"],CHECK.isoformat())
        self.assertEqual(row["win"],before["win"]);self.assertEqual(row["trio"],before["trio"])
        self.assertEqual(row["target_at"],before["target_at"])
        self.r.going_jra_site.assert_not_called()
    def test_batch_distinct_venues(self):
        a=fixture();b=fixture("202606050502","中山",2)
        self.assertEqual(fix.complete([a,b],self.r,self.clock),2)
        self.assertEqual((a["target_going"],b["target_going"]),("稍重","重"))
        self.r.jm_public_get_soup.assert_called_once()
    def test_direct_read_no_network(self):
        a=fixture();a["card"].update(target_going="良",going_source="netkeiba 出馬表",
            going_checked_at=TARGET.isoformat(),going_source_url="https://race.netkeiba.com/race/shutuba.html?race_id="+RID)
        self.assertEqual(fix.complete([a],self.r,self.clock),1)
        self.r.jm_public_get_soup.assert_not_called()
    def test_jra_fallback(self):
        a=fixture();self.r.jm_public_get_soup.side_effect=RuntimeError("HTTP 403")
        self.r.going_jra_site.return_value={RID:("重","JRA 開催お知らせ",(CHECK-dt.timedelta(minutes=1)).isoformat(),
                                               "https://www.jra.go.jp/JRADB/accessI.html",CHECK)}
        self.assertEqual(fix.complete([a],self.r,self.clock),1)
        self.assertEqual(a["target_going"],"重")
    def test_no_guess(self):
        a=fixture();self.r.going_netkeiba_track.return_value={}
        self.assertEqual(fix.complete([a],self.r,self.clock),0)
        self.assertFalse(fix.confirmed(a,self.r,self.clock))
        self.assertIsNone(a["target_going"])
    def test_after_post(self):
        a=fixture();self.assertEqual(fix.complete([a],self.r,lambda:POST),0)
        self.r.jm_public_get_soup.assert_not_called()
        self.assertFalse(fix.confirmed(a,self.r,lambda:POST))
    def test_old_or_future_obs(self):
        for when in [TARGET-dt.timedelta(days=1),CHECK+dt.timedelta(seconds=1)]:
            a=fixture();self.r.going_netkeiba_track.return_value={"07":("稍重",when.isoformat())}
            self.assertEqual(fix.complete([a],self.r,self.clock),0)
            self.assertFalse(fix.confirmed(a,self.r,self.clock))
    def test_wrong_race(self):
        a=fixture();a["card"]["race_no"]=3
        self.assertEqual(fix.complete([a],self.r,self.clock),0)
        self.r.jm_public_get_soup.assert_not_called()
    def test_late_source_response(self):
        a=fixture();clock=[CHECK]
        def slow(*args):clock[0]=POST;return object()
        self.r.jm_public_get_soup.side_effect=slow
        self.assertEqual(fix.complete([a],self.r,lambda:clock[0]),0)
        self.assertFalse(fix.confirmed(a,self.r,lambda:clock[0]))
    def test_collector_saves_snapshot_before_going_and_score(self):
        path=Path(__file__).with_name("collect_t10_odds.py")
        s=path.read_text()
        run=s[s.index("def run(day"):s.index("def audit_history")]
        self.assertLess(run.index("store.save_t10_stage(session, bucket, day, records)"),run.index("complete_prepost_going(to_score"))
        self.assertLess(run.index("confirmed_prepost_going(record, races, now)"),run.index("make_prediction(record, registry)"))

if __name__=="__main__":
    unittest.main()
