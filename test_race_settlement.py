"""Synthetic normal/late/delayed races; no live network, no Drive writes."""
import ast
import datetime as dt
import sys
import types
import unittest
from contextlib import nullcontext
from pathlib import Path
from unittest.mock import Mock, patch

import race_settlement as gate
from patch_settlement_watch import patch as watch_patch

ROOT = Path(__file__).resolve().parent
DAY = dt.date(2027, 7, 24)
def at(h, m=0, day=DAY):
    return dt.datetime.combine(day, dt.time(h, m), tzinfo=gate.JST)


def source_functions(filename, names, env):
    tree = ast.parse((ROOT/filename).read_text(encoding="utf-8"))
    tree.body = [n for n in tree.body if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)) and n.name in names]
    exec(compile(tree, filename, "exec"), env)
    return env


class GateTests(unittest.TestCase):
    def test_actual_final_races_normal_and_summer(self):
        venues=[("新潟", 2, 1), ("中京", 2, 1), ("函館", 2, 1)]
        get = Mock(side_effect=lambda url, **kw: url[-12:])
        verify = Mock()
        races = types.SimpleNamespace(TRIO_VENUE_CODES={"新潟":"04","中京":"07","函館":"02"},
                mobile_browser_session=lambda:nullcontext(object()),
                mobile_schedule_venues=lambda day,http:(venues,"test"),
                mobile_get_soup=get,mobile_validate_race_page=verify)
        collector = types.SimpleNamespace(post_time=lambda day,page:at(18,30,day))
        with patch.dict(sys.modules, {"race_services":races,"collect_t10_odds":collector}):
            for day, suffixes in [(DAY,{"04":"07","07":"07","02":"12"}),
                                    (dt.date(2027,5,1),{"04":"12","07":"12","02":"12"})]:
                posts=gate.final_posts(day)
                self.assertEqual({rid[4:6]:rid[-2:] for rid in posts},suffixes)
                self.assertTrue(all(post.date()==day for _,post in posts.values()))
        self.assertEqual(verify.call_count,6)
    def test_before_and_after_actual_last(self):
        confirm=Mock(return_value=True)
        races=types.SimpleNamespace(result_get_final_confirmation=confirm)
        posts={"a":("中京",at(18,30)),"b":("函館",at(17,50))}
        with patch.dict(sys.modules,{"race_services":races}), patch.object(gate,"now",return_value=at(18,39)):
            with self.assertRaises(gate.SettlementPending):gate.verify_final(DAY,posts)
            confirm.assert_not_called()
        with patch.dict(sys.modules,{"race_services":races}), patch.object(gate,"now",return_value=at(18,40)):
            self.assertEqual(gate.verify_final(DAY,posts),posts)
        self.assertEqual(confirm.call_count,2)
    def test_delay_recheck_and_pending_publication(self):
        clock=[at(17,40)]
        first={"a":("中京",at(18,30))}
        late={"a":("中京",at(18,55))}
        confirm=Mock(side_effect=[ValueError("審議中"),True])
        sleep=Mock(side_effect=lambda sec:clock.__setitem__(0,clock[0]+dt.timedelta(seconds=sec)))
        races=types.SimpleNamespace(result_get_final_confirmation=confirm)
        with patch.dict(sys.modules,{"race_services":races}), patch.object(gate,"now",side_effect=lambda:clock[0]), patch.object(gate,"final_posts",side_effect=[first,late,late,late]), patch.object(gate.time,"sleep",sleep):
            self.assertEqual(gate.wait_for_final(DAY),late)
        self.assertEqual(clock[0],at(19,10))
        self.assertEqual(confirm.call_count,2)
    def test_access_limit_stops_immediately(self):
        with patch.object(gate,"verify_final",side_effect=RuntimeError("1回目 HTTP 429")) as verify, patch.object(gate.time,"sleep") as sleep:
            with self.assertRaises(RuntimeError):gate.wait_for_final(DAY)
        verify.assert_called_once(); sleep.assert_not_called()
    def test_all_venues_required(self):
        confirm=Mock(side_effect=[True,ValueError("未確定")])
        races=types.SimpleNamespace(result_get_final_confirmation=confirm)
        with patch.dict(sys.modules,{"race_services":races}), patch.object(gate,"now",return_value=at(19)):
            with self.assertRaises(gate.SettlementPending):
                gate.verify_final(DAY,{"a":("中京",at(18,30)),"b":("函館",at(17,50))})
        self.assertEqual(confirm.call_count,2)


class CollectorTests(unittest.TestCase):
    def fixture(self, results, details, scans, day=DAY):
        records={"integrated_results":results,"integrated_runner_results":details}
        collect=Mock(side_effect=scans)
        def commit(summaries,rows):
            for r in summaries:results.setdefault(r["race_id"],r)
            for r in rows:details.setdefault(r["race_id"],r)
        save=Mock(side_effect=commit)
        sleep=Mock()
        env=dict(now=lambda:at(18,45),dt=dt,races=types.SimpleNamespace(TRIO_JST=gate.JST),
                 time=types.SimpleNamespace(sleep=sleep),RESULT_POLL_BUDGET=dt.timedelta(minutes=45),
                 RESULT_POLL_ATTEMPTS=8,RESULT_POLL_INTERVAL=dt.timedelta(minutes=5),
                 _collect_result_rows=collect,_store_result_rows=save,
                 store=types.SimpleNamespace(read_records=lambda kind,**kw:records[kind]))
        return source_functions("collect_t10_odds.py",{"collect_results"},env),collect,save,sleep
    def test_complete_only_after_committed_rows(self):
        a={"race_id":"a"};b={"race_id":"b"}
        results={};details={}
        ns,scan,save,sleep=self.fixture(results,details,[([a],[a],0,0,False),([b],[b],1,1,False)])
        with patch.object(gate,"wait_for_final") as settled:
            ns["collect_results"](DAY,{"a":{},"b":{}})
        settled.assert_called_once_with(DAY)
        self.assertEqual(scan.call_count,2);sleep.assert_called_once_with(300)
        self.assertEqual(set(results),{"a","b"});self.assertEqual(set(details),{"a","b"})
    def test_partial_failure_does_not_claim_completion(self):
        a={"race_id":"a"}
        ns,scan,save,sleep=self.fixture({}, {}, [([a],[],0,0,True)])
        with patch.object(gate,"wait_for_final"):
            with self.assertRaises(RuntimeError):ns["collect_results"](DAY,{"a":{}})
        save.assert_called_once();sleep.assert_not_called()
    def test_not_settled_no_results_or_writes(self):
        ns,scan,save,sleep=self.fixture({}, {}, [])
        with patch.object(gate,"wait_for_final",side_effect=gate.SettlementPending("未確定")):
            with self.assertRaises(gate.SettlementPending):ns["collect_results"](DAY,{"a":{}})
        scan.assert_not_called();save.assert_not_called()
    def test_past_backfill_not_delayed(self):
        ns,scan,save,sleep=self.fixture({}, {}, [([],[],0,0,False)])
        with patch.object(gate,"wait_for_final") as settled:
            ns["collect_results"](DAY-dt.timedelta(days=1),{"a":{}})
        settled.assert_not_called();scan.assert_called_once();sleep.assert_not_called()


class IntegrationGuardTests(unittest.TestCase):
    def test_manual_refresh_cannot_publish_before_final(self):
        class FakeDateTime(dt.datetime):
            @classmethod
            def now(cls,tz=None):return at(19)
        ns=dict(dt=types.SimpleNamespace(datetime=FakeDateTime),
                races=types.SimpleNamespace(TRIO_JST=gate.JST),model_year=Mock(),
                require=lambda ok,msg:None if ok else self.fail(msg),
                store=Mock())
        source_functions("refresh_aux.py",{"refresh"},ns)
        with patch.object(gate,"verify_final",side_effect=gate.SettlementPending("未確定")):
            with self.assertRaises(gate.SettlementPending):ns["refresh"](DAY)
        ns["store"].setting.assert_not_called()
    def test_final_confirm_preserves_strict_default(self):
        validate=Mock(return_value=("soup",None,None,None,None))
        parse=Mock()
        ns=dict(datetime=dt,race_key=lambda day,race:"key",_validated_result_page=validate,result_parse_public=parse)
        source_functions("race_services.py",{"result_get_final_confirmation"},ns)
        self.assertTrue(ns["result_get_final_confirmation"](DAY,"中京","202707020107",at(18,30)))
        self.assertEqual(validate.call_args.kwargs,{"require_dirt":False})
        parse.assert_called_once_with("soup", allow_refund_rows=True)
        tree=ast.parse((ROOT/"race_services.py").read_text(encoding="utf-8"))
        for name in ("result_select_check","_validated_result_page"):
            fn=next(x for x in tree.body if isinstance(x,ast.FunctionDef) and x.name==name)
            self.assertEqual(fn.args.kwonlyargs[0].arg,"require_dirt")
            self.assertIs(fn.args.kw_defaults[0].value,True)
    def test_watcher_only_moves_premature_timeout(self):
        sample="def checkjob():\n for x in []:\n  if x:\n   if m>=1100 and not x.get('succeededCount'):flag('終了未確認')\n"
        patched=watch_patch(sample)
        self.assertEqual(patched,sample.replace("m>=1100","m>=1305"))
        with self.assertRaises(ValueError):watch_patch(patched)


if __name__=="__main__":unittest.main(verbosity=2)
