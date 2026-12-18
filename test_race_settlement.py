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


def schedule(day, meetings):
    text=f"{day.year}年{day.month}月{day.day}日（土曜）　競馬番組"
    for venue,kai,meet,n,h,m in meetings:
        text+=f" {kai}回{venue}{meet}日 レース番号 レース名・条件 発走時刻 "
        last=at(h,m,day)
        for i in range(1,n+1):
            start=last-dt.timedelta(minutes=30*(n-i))
            text+=f" {i}レース 3歳以上1勝クラス 1,800（ダ）定量 {start.hour}時{start.minute:02d}分"
    return text


def result_page(day=dt.date(2026,12,12), venue="阪神", kai=5, meet=3,
                n=12, h=16, m=1, trio="5-7-9 1,740円", horses=(7,9,5), suffix=""):
    cell=lambda val:types.SimpleNamespace(get_text=lambda:str(val))
    head=types.SimpleNamespace(find_all=lambda key:[cell(x) for x in ("着順","馬番","馬名","タイム","単勝人気")])
    rows=[types.SimpleNamespace(find_all=lambda key,recursive=False,i=i,x=x:
            [cell(i),cell(x),cell("馬"),cell("1:46.7"),cell(i)])
          for i,x in enumerate(horses,1)]
    table=types.SimpleNamespace(find=lambda key:head,find_all=lambda key:rows)
    identity=f"{day.year}年{day.month}月{day.day}日（土曜） {kai}回{venue}{meet}日"
    text=f"レース結果 {identity} {n}レース {identity} 発走時刻：{h}時{m:02d}分 レース結果 {n}レース 払戻金 3連複 {trio} 8番人気 {suffix}"
    return types.SimpleNamespace(get_text=lambda *args,**kwargs:text,find_all=lambda key:[table])


class GateTests(unittest.TestCase):
    def test_actual_final_races_normal_and_summer(self):
        day=dt.date(2026,12,12)
        posts=gate.parse_schedule(schedule(day,[("中山",5,3,12,16,15),("阪神",5,3,12,16,0),("中京",4,3,12,16,25)]),day)
        self.assertEqual(posts,{"202606050312":("中山",at(16,15,day)),
                                "202609050312":("阪神",at(16,0,day)),
                                "202607040312":("中京",at(16,25,day))})
        posts=gate.parse_schedule(schedule(DAY,[("新潟",2,1,7,18,30),("中京",2,1,7,18,20),("函館",2,1,12,16,30)]),DAY)
        self.assertEqual({rid[4:6]:rid[-2:] for rid in posts},{"04":"07","07":"07","02":"12"})
        self.assertEqual(max(t for _,t in posts.values()),at(18,30))
    def test_incomplete_or_wrong_day_schedule(self):
        with self.assertRaises(gate.SettlementPending):
            gate.parse_schedule(schedule(DAY,[("中京",2,1,6,18,30)]),DAY)
        with self.assertRaises(gate.SettlementPending):
            gate.parse_schedule(schedule(DAY,[("中京",2,1,7,18,30)]),DAY+dt.timedelta(days=1))
    def test_published_result_identity_and_delay(self):
        d=dt.date(2026,12,12);rid="202609050312"
        self.assertEqual(gate.parse_official_final(result_page(),d,"阪神",rid),at(16,1,d))
        self.assertEqual(gate.parse_official_final(result_page(trio="5 7 9 1,740円"),d,"阪神",rid),at(16,1,d))
        for kwargs in ({"day":d+dt.timedelta(days=1)},{"venue":"中山"},{"n":11},
                {"trio":"5-6-9 1,740円"},{"trio":""},{"horses":(7,7,5)},{"suffix":"審議中"}):
            with self.subTest(kwargs=kwargs), self.assertRaises(gate.SettlementPending):
                gate.parse_official_final(result_page(**kwargs),d,"阪神",rid)
    def test_official_client_and_pending(self):
        d=dt.date(2026,12,12);rid="202609050312";posts={rid:("阪神",at(16,0,d))}
        official=Mock();official.resolve.return_value="published";official.page.return_value=result_page()
        with patch.dict(sys.modules,{"official_popularity":types.SimpleNamespace(Official=lambda:official)}):
            self.assertEqual(gate.published_finals(d,posts),{rid:("阪神",at(16,1,d))})
            official.resolve.assert_called_once_with(rid,d)
            official.page.assert_called_once_with("published")
            official.close.assert_called_once()
            official.page.side_effect=RuntimeError("403 Client Error")
            with self.assertRaisesRegex(RuntimeError,"403"):
                gate.published_finals(d,posts)
    def test_before_and_after_actual_last(self):
        posts={"a":("中京",at(18,30)),"b":("函館",at(17,50))}
        actual={"a":("中京",at(18,45)),"b":("函館",at(17,50))}
        with patch.object(gate,"published_finals",return_value=actual) as confirm:
            with patch.object(gate,"now",return_value=at(18,39)):
                with self.assertRaises(gate.SettlementPending):gate.verify_final(DAY,posts)
                confirm.assert_not_called()
            with patch.object(gate,"now",return_value=at(18,40)):
                with self.assertRaises(gate.SettlementPending) as err:gate.verify_final(DAY,posts)
                self.assertEqual(err.exception.next_at,at(18,55))
            with patch.object(gate,"now",return_value=at(18,55)):
                self.assertEqual(gate.verify_final(DAY,posts),actual)
        self.assertEqual(confirm.call_count,2)
    def test_delay_recheck_and_pending_publication(self):
        clock=[at(17,40)]
        first={"a":("中京",at(18,30))}
        late={"a":("中京",at(18,55))}
        confirm=Mock(side_effect=[gate.SettlementPending("審議中"),late,late])
        sleep=Mock(side_effect=lambda sec:clock.__setitem__(0,clock[0]+dt.timedelta(seconds=sec)))
        with patch.object(gate,"published_finals",confirm), patch.object(gate,"now",side_effect=lambda:clock[0]), patch.object(gate,"final_posts",return_value=first), patch.object(gate.time,"sleep",sleep):
            self.assertEqual(gate.wait_for_final(DAY),late)
        self.assertEqual(clock[0],at(19,5))
        self.assertEqual(confirm.call_count,3)
    def test_access_limit_stops_immediately(self):
        with patch.object(gate,"verify_final",side_effect=RuntimeError("1回目 HTTP 429")) as verify, patch.object(gate.time,"sleep") as sleep:
            with self.assertRaises(RuntimeError):gate.wait_for_final(DAY)
        verify.assert_called_once(); sleep.assert_not_called()
    def test_all_venues_required(self):
        a={"a":("中京",at(18,30))}
        with patch.object(gate,"published_finals",return_value=a), patch.object(gate,"now",return_value=at(19)):
            with self.assertRaises(gate.SettlementPending):
                gate.verify_final(DAY,{**a,"b":("函館",at(17,50))})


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
    def test_watcher_only_moves_premature_timeout(self):
        sample="def checkjob():\n for x in []:\n  if x:\n   if m>=1100 and not x.get('succeededCount'):flag('終了未確認')\n"
        patched=watch_patch(sample)
        self.assertEqual(patched,sample.replace("m>=1100","m>=1305"))
        with self.assertRaises(ValueError):watch_patch(patched)


if __name__=="__main__":unittest.main(verbosity=2)
