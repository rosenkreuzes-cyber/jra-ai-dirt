"""Offline regression: actual field and timestamp rules, no network."""
import ast
import datetime as dt
import copy
import re
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock,patch
import jra_current_going as official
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
    return r


class Tests(unittest.TestCase):
    def setUp(self):
        self.r=real_helpers(); self.clock=lambda:CHECK
        self.source=Mock(return_value={
            RID:("稍重","JRA 開催お知らせ",None,official.NOTICE,CHECK),
            "202606050502":("重","JRA 開催お知らせ",None,official.NOTICE,CHECK)})
        patcher=patch.object(fix,"read_current",self.source)
        patcher.start();self.addCleanup(patcher.stop)
    def test_missing_going_recovers_and_preserves_markets(self):
        row=fixture();before=copy.deepcopy(row)
        self.assertEqual(fix.complete([row],self.r,self.clock),1)
        self.assertTrue(fix.confirmed(row,self.r,self.clock))
        self.assertEqual(row["target_going"],"稍重")
        self.assertEqual(row["card"]["target_going"],"稍重")
        self.assertEqual(row["going_checked_at"],CHECK.isoformat())
        self.assertEqual(row["win"],before["win"]);self.assertEqual(row["trio"],before["trio"])
        self.assertEqual(row["target_at"],before["target_at"])
        self.source.assert_called_once()
    def test_batch_distinct_venues(self):
        a=fixture();b=fixture("202606050502","中山",2)
        self.assertEqual(fix.complete([a,b],self.r,self.clock),2)
        self.assertEqual((a["target_going"],b["target_going"]),("稍重","重"))
        self.source.assert_called_once()
    def test_direct_read_no_network(self):
        a=fixture();a["card"].update(target_going="良",going_source="netkeiba 出馬表",
            going_checked_at=TARGET.isoformat(),going_source_url="https://race.netkeiba.com/race/shutuba.html?race_id="+RID)
        self.assertEqual(fix.complete([a],self.r,self.clock),1)
        self.source.assert_not_called()
    def test_source_denied(self):
        a=fixture();self.source.side_effect=RuntimeError("HTTP 403")
        self.assertEqual(fix.complete([a],self.r,self.clock),0)
        self.assertIsNone(a["target_going"])
        self.source.assert_called_once()
    def test_no_guess(self):
        a=fixture();self.source.return_value={}
        self.assertEqual(fix.complete([a],self.r,self.clock),0)
        self.assertFalse(fix.confirmed(a,self.r,self.clock))
        self.assertIsNone(a["target_going"])
    def test_after_post(self):
        a=fixture();self.assertEqual(fix.complete([a],self.r,lambda:POST),0)
        self.source.assert_not_called()
        self.assertFalse(fix.confirmed(a,self.r,lambda:POST))
    def test_old_or_future_obs(self):
        for when in [TARGET-dt.timedelta(days=1),CHECK+dt.timedelta(seconds=1)]:
            a=fixture();self.source.return_value={RID:("稍重","JRA 開催お知らせ",when.isoformat(),official.NOTICE,CHECK)}
            self.assertEqual(fix.complete([a],self.r,self.clock),0)
            self.assertFalse(fix.confirmed(a,self.r,self.clock))
    def test_wrong_race(self):
        a=fixture();a["card"]["race_no"]=3
        self.assertEqual(fix.complete([a],self.r,self.clock),0)
        self.source.assert_not_called()
    def test_late_source_response(self):
        a=fixture();clock=[CHECK]
        def slow(*args):clock[0]=POST;return {RID:("稍重","JRA 開催お知らせ",None,official.NOTICE,POST)}
        self.source.side_effect=slow
        self.assertEqual(fix.complete([a],self.r,lambda:clock[0]),0)
        self.assertFalse(fix.confirmed(a,self.r,lambda:clock[0]))
    def test_collector_saves_snapshot_before_going_and_score(self):
        path=Path(__file__).with_name("collect_t10_odds.py")
        s=path.read_text()
        run=s[s.index("def run(day"):s.index("def audit_history")]
        self.assertLess(run.index("store.save_t10_stage(session, bucket, day, records)"),run.index("complete_prepost_going(to_score"))
        self.assertLess(run.index("confirmed_prepost_going(record, races, now)"),run.index("make_prediction(record, registry)"))

MENU_HTML="""<a href="#" onclick="doAction('/JRADB/accessI.html','pw01ide01/4F');return false;">開催お知らせ</a>"""
def notice():
    cells=[]
    for dirt in ("重","不良","稍重"):
        cells.append(f'<td><ul><li><span class="inner"><span class="cap turf">芝</span><span class="main">良</span></span></li><li><span class="inner"><span class="cap dirt">ダート</span><span class="main">{dirt}</span></span></li></ul></td>')
    return """<h1>今週の開催お知らせ</h1><div class="kaisai_info_unit"><h2>12月19日（土曜）　開催情報</h2>
    <div class="weather_block mt20"><table class="basic simple fixed"><caption><div>現在の天候・馬場状態</div></caption>
    <thead><tr><th>競馬場</th><th>中山</th><th>阪神</th><th>中京</th></tr></thead>
    <tbody><tr class="weather"><th>天候</th><td>晴</td><td>曇</td><td>晴</td></tr><tr class="baba"><th>馬場</th>"""+''.join(cells)+"""</tr></tbody></table></div>
    <table><caption>5回中山5日</caption></table><table><caption>5回阪神5日</caption></table><table><caption>4回中京5日</caption></table></div>
    <div class="kaisai_info_unit"><h2>12月20日（日曜）　開催情報</h2><table><caption>5回中山6日</caption></table></div>"""
RIDS=[RID,"202606050502","202609050501"]

class OfficialTests(unittest.TestCase):
    def test_menu_token(self):
        self.assertEqual(official.menu_token(MENU_HTML),"pw01ide01/4F")
    def test_current_table(self):
        self.assertEqual(official.parse_notice(notice(),DAY,official.expected_meetings(RIDS)),{"中山":"重","阪神":"不良","中京":"稍重"})
    def test_wrong_meeting(self):
        self.assertNotIn("中京",official.parse_notice(notice().replace("4回中京5日","4回中京4日"),DAY,official.expected_meetings(RIDS)))
    def test_next_day(self):
        with self.assertRaises(ValueError):
            official.parse_notice(notice(),DAY+dt.timedelta(days=1),official.expected_meetings(RIDS))
    def test_turf_not_dirt(self):
        self.assertEqual(official.parse_notice(notice().replace(">ダート<",">芝<"),DAY,official.expected_meetings(RIDS)),{})
    def test_wrong_column(self):
        with self.assertRaises(ValueError):
            official.parse_notice(notice().replace("<th>阪神</th>","<th>中山</th>"),DAY,official.expected_meetings(RIDS))
    def test_post_navigation(self):
        def response(url,html):
            return SimpleNamespace(url=url,headers={},content=html.encode(),raise_for_status=lambda:None)
        http=Mock()
        http.get.return_value=response(official.MENU,MENU_HTML)
        http.post.return_value=response(official.NOTICE,notice())
        session=Mock();session.__enter__=Mock(return_value=http);session.__exit__=Mock(return_value=False)
        result=official.read_current(DAY,RIDS,lambda:CHECK,lambda:session)
        http.get.assert_called_once_with(official.MENU,timeout=(5,12))
        http.post.assert_called_once_with(official.NOTICE,data={"cname":"pw01ide01/4F"},timeout=(5,12))
        self.assertEqual(result[RID],("稍重","JRA 開催お知らせ",None,official.NOTICE,CHECK))
        self.assertEqual(len(result),3)
        http.post.return_value.raise_for_status=Mock(side_effect=RuntimeError("HTTP 403"))
        with self.assertRaises(RuntimeError):official.read_current(DAY,RIDS,lambda:CHECK,lambda:session)
        self.assertEqual(http.post.call_count,2)
    def test_stale_response(self):
        response=SimpleNamespace(url=official.NOTICE,headers={"Age":"301"},content=b"",raise_for_status=lambda:None)
        with self.assertRaises(ValueError):official.checked_response(response,"/JRADB/accessI.html",CHECK)

if __name__=="__main__":
    unittest.main()
