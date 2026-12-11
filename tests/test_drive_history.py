"""Offline regression tests. No production Drive/GCS or netkeiba calls."""
import datetime as dt
import importlib
import os
import json
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path
from contextlib import closing
from types import SimpleNamespace
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.modules.setdefault("streamlit", SimpleNamespace(secrets={}))

import drive_db_store as store
import race_services as races
import collect_t10_odds as collector
import integrated_index
from live_history import make_updates
from bs4 import BeautifulSoup


class UpdateTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.fixture_path = Path(os.environ.get("JRA_TEST_RACE_DB", "/mnt/data/db_inspect/JRA_dirt_drive.db"))
        cls.fixture = (sqlite3.connect(cls.fixture_path.as_uri()+"?mode=ro", uri=True)
                       if cls.fixture_path.exists() else None)
        cls.model = ROOT / "models/integrated_2026.sqlite"

    @classmethod
    def tearDownClass(cls):
        if cls.fixture is not None:
            cls.fixture.close()

    @staticmethod
    def race(day, race_id, n=5):
        return dict(race_id=race_id, race_date=day, venue='中山', distance=1200, going='良',
                    runners=[dict(horse_no=i, horse_id=f'20241000{i:02d}',
                                  jockey_id=f'0000{i}', jockey_name=f'騎手{i}',
                                  finish=i, started=True, seconds=73+i/10, weight=56.0)
                             for i in range(1,n+1)])

    def test_only_past_reference_and_same_day_no_leak(self):
        winners = [('2026-11-%02d'%d, '中山', 1200, '良', 72.0) for d in range(1,12)]
        races = [self.race('2026-12-05', 'a'), self.race('2026-12-05', 'b'),
                 self.race('2026-12-06', 'c')]
        with closing(sqlite3.connect(f'file:{self.model}?mode=ro', uri=True)) as db:
            meta = json.loads(db.execute('select payload from meta').fetchone()[0])
        old = lambda key: [dict(date='2026-08-01', venue='中山',distance=1200, going='良',
                                surface='ダート',speed_index=100.0,weight=56.0)]
        horses, riders = make_updates(winners, races, meta, old)
        self.assertEqual(len(horses['2024100001']), 3)
        self.assertEqual(len(riders['J:00001']), 3)
        self.assertTrue(all('value_added' in x for x in riders['J:00001']))
        base_expected = 100 + 1000*(72.0-73.1)/72.0
        self.assertAlmostEqual(horses['2024100001'][0]['speed_index'], base_expected)
        self.assertAlmostEqual(horses['2024100001'][1]['speed_index'], base_expected)
        # 12/06 sees two 12/05 winners in the new same-condition par sample.
        vals = [72.0]*11 + [73.1]*2
        import statistics
        latest_expected = 100+1000*(statistics.median(vals)-73.1)/statistics.median(vals)
        self.assertAlmostEqual(horses['2024100001'][2]['speed_index'], latest_expected)

    def test_model_coefficients_identical_and_no_overlay_same_day(self):
        if self.fixture is None:
            self.skipTest("real race DB not supplied (set JRA_TEST_RACE_DB)")
        record = self.fixture.execute("SELECT payload_json FROM app_records WHERE kind='integrated_days' AND race_date='2026-12-06'").fetchone()
        cards = json.loads(record[0])['cards']
        card = next(c for c in cards if c.get('target_going') and c.get('target_distance')
                    and not c.get('horse_numbers_unverified') and sum(e['active'] for e in c['entries']) >= 4)
        card = dict(card, race_date='2026-12-06')
        with patch.object(store, 'read_index_updates', return_value=([], [])):
            result, through = integrated_index.score(card, {})
        self.assertGreaterEqual(len(result),4)
        self.assertEqual(through,'2026-11-30')
        import math
        self.assertTrue(all(math.isfinite(row['score']) for row in result))
        original_spec = importlib.util.spec_from_file_location('old_index', ROOT/'tests/fixtures/integrated_index_before.py')
        old_index = importlib.util.module_from_spec(original_spec)
        original_spec.loader.exec_module(old_index)
        old_index.MODEL_PATH = self.model
        old_result, old_through = old_index.score(card,{})
        self.assertEqual((result, through),(old_result,old_through))
        with patch.object(store, 'read_index_updates', return_value=([], [self.race('2026-12-05','test')])):
            updated, through = integrated_index.score(card,{})
        self.assertEqual(through,'2026-12-05')
        with closing(sqlite3.connect(f'file:{self.model}?mode=ro',uri=True)) as model:
            self.assertEqual(json.loads(model.execute('select payload from meta').fetchone()[0])['through'],'2026-11-30')

    def test_parse_full_results_then_reject_partial_or_mismatch(self):
        race = self.race('2026-12-05','202606050101')
        card = dict(entries=[{'馬番':r['horse_no'], '馬名':f'テスト{r["horse_no"]}',
                              '馬ID':r['horse_id'], 'active':True, '騎手':r['jockey_name'],
                              'jockey_id':r['jockey_id']} for r in race['runners']],
                    horse_numbers_unverified=False)
        heading = '<tr>'+''.join(f'<th>{x}</th>' for x in ('着順','馬番','馬名','斤量','タイム','騎手'))+'</tr>'
        lines = []
        for r in race['runners']:
            i=r['horse_no']; lines.append(
                f'<tr><td>{i}</td><td>{i}</td><td><a href="/horse/{r["horse_id"]}/">テスト{i}</a></td>'
                f'<td>56.0</td><td>1:13.{i}</td><td><a href="/jockey/{r["jockey_id"]}/">騎手{i}</a></td></tr>')
        soup = BeautifulSoup('<table id="All_Result_Table">'+heading+''.join(lines)+'</table>','html.parser')
        parsed=races.result_parse_runner_details(soup,card,[1,2,3]); self.assertEqual(len(parsed),5)
        self.assertEqual(parsed[0]['jockey_id'],'00001')
        with self.assertRaises(ValueError):
            races.result_parse_runner_details(BeautifulSoup('<table id="All_Result_Table">'+heading+''.join(lines[:-1])+'</table>','html.parser'),card,[1,2,3])
        bad_soup=BeautifulSoup(str(soup).replace('テスト1</a>','別馬</a>'),'html.parser')
        with self.assertRaises(ValueError): races.result_parse_runner_details(bad_soup,card,[1,2,3])

    def test_published_result_going_overrides_morning_card(self):
        card = dict(course='中山',target_distance=1200,target_going='稍重')
        soup = BeautifulSoup('<div class="RaceData01">12:00発走 / ダ1200m 右 / 良 / 10頭</div>',
                             'html.parser')
        with patch.object(races,'_validated_result_page',return_value=(soup,'202606050101',dt.date(2026,12,5),'中山','https://race.netkeiba.com/race/result.html?race_id=202606050101')), \
             patch.object(races,'result_parse_public',return_value=([1,2,3],1000)), \
             patch.object(races,'result_parse_runner_details',return_value=[]):
            summary, detailed, reason = races.result_get_public_with_runners('unused',card,[card])
        self.assertIsNone(reason)
        self.assertEqual(detailed['going'],'良')
        self.assertNotEqual(detailed['going'],card['target_going'])

    def test_existing_settled_results_not_overwritten(self):
        day=dt.date(2026,12,5)
        card=dict(race_date=day.isoformat(),course='中山',race_no=1,netkeiba_race_id='r')
        old={'r':dict(top3=[1,2,3],trio_payout_100yen=100)}
        write_calls=[]
        def fake_read(kind,race_date=None):
            return old if kind=='integrated_results' else {}
        def fake_write(batches):
            rows = [(kind, list(batch), overwrite) for kind,batch,overwrite in batches]
            write_calls.append(rows)
            return {kind:len(batch) for kind,batch,overwrite in rows}
        with patch.object(store,'read_records',side_effect=fake_read), \
             patch.object(store,'write_record_batches',side_effect=fake_write), \
             patch.object(races,'result_get_public_with_runners',return_value=(
                 dict(top3=[1,2,3],trio_payout_100yen=100),self.race('2026-12-05','r'),None)), \
             patch.object(collector.time,'sleep'):
            collector.collect_results(day,{'r':card})
        self.assertEqual(len(write_calls),1)
        self.assertEqual(write_calls[0][1][0], 'integrated_runner_results')
        self.assertFalse(write_calls[0][1][2])
        self.assertEqual(write_calls[0][0][1], [])

    def test_conflict_or_http_error_cannot_overwrite_existing(self):
        day=dt.date(2026,12,5)
        old={'r':dict(top3=[1,2,3],trio_payout_100yen=100)}
        with patch.object(store,'read_records',side_effect=lambda kind,race_date=None:old if kind=='integrated_results' else {}), \
             patch.object(store,'write_record_batches') as write, \
             patch.object(races,'result_get_public_with_runners',return_value=(
                 dict(top3=[3,2,1],trio_payout_100yen=100),self.race('2026-12-05','r'),None)), \
             patch.object(collector.time,'sleep'):
            collector.collect_results(day,{'r':dict(race_date=day.isoformat(),course='中山',race_no=1)})
        write.assert_not_called()

    def test_two_kinds_single_upload_and_no_duplicate_overwrite(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder)/'db.sqlite'
            db = sqlite3.connect(path)
            db.execute('CREATE TABLE app_records(kind TEXT NOT NULL,race_id TEXT NOT NULL,race_date TEXT,payload_json TEXT NOT NULL,updated_at TEXT NOT NULL,PRIMARY KEY(kind,race_id))')
            db.commit();db.close()
            record = dict(race_id='test',race_date='2026-12-05',top3=[1,2,3])
            detail = self.race('2026-12-05','test')
            with patch.object(store,'setting',return_value=None), \
                 patch.object(store,'_session',return_value=object()), \
                 patch.object(store,'_ensure_local',return_value=(path,{'version':'1'})), \
                 patch.object(store,'_upload',return_value={'version':'2'}) as upload:
                counts=store.write_record_batches([('integrated_results',[record],False),('integrated_runner_results',[detail],False)])
                self.assertEqual(counts,{'integrated_results':1,'integrated_runner_results':1})
                self.assertEqual(upload.call_count,1)
                counts=store.write_record_batches([('integrated_results',[record],False),('integrated_runner_results',[detail],False)])
                self.assertEqual(counts,{'integrated_results':0,'integrated_runner_results':0})
                self.assertEqual(upload.call_count,1)
            db = sqlite3.connect(path)
            self.assertEqual(db.execute('select count(*) from app_records').fetchone()[0],2)
            db.close()

    def test_upload_failure_retains_original_db(self):
        with tempfile.TemporaryDirectory() as folder:
            path=Path(folder)/'db.sqlite'
            db=sqlite3.connect(path)
            db.execute('CREATE TABLE app_records(kind TEXT NOT NULL,race_id TEXT NOT NULL,race_date TEXT,payload_json TEXT NOT NULL,updated_at TEXT NOT NULL,PRIMARY KEY(kind,race_id))')
            db.commit();db.close()
            old_bytes=path.read_bytes()
            with patch.object(store,'setting',return_value=None), \
                 patch.object(store,'_session',return_value=object()), \
                 patch.object(store,'_ensure_local',return_value=(path,{'version':'1'})), \
                 patch.object(store,'_upload',side_effect=RuntimeError('simulated Drive failure')):
                with self.assertRaisesRegex(RuntimeError,'simulated Drive failure'):
                    store.write_record_batches([('integrated_runner_results',[self.race('2026-12-05','test')],False)])
            self.assertEqual(path.read_bytes(),old_bytes)

    def test_saved_december_cards_available_for_backfill(self):
        if self.fixture is None:
            self.skipTest("real race DB not supplied")
        for day,expected in ((dt.date(2026,12,5),18),(dt.date(2026,12,6),19)):
            old = self.fixture.execute("SELECT payload_json FROM app_records WHERE kind='integrated_days' AND race_date=?",(day.isoformat(),)).fetchone()
            def fake_read(kind,race_date=None):
                return {day.isoformat():json.loads(old[0])} if kind=='integrated_days' else {}
            with patch.object(store,'read_records',side_effect=fake_read), \
                 patch.object(collector,'collect_results') as collect:
                collector.backfill_results(day)
                self.assertEqual(len(collect.call_args.args[1]),expected)

    def test_unfilled_saved_race_fails_closed(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder)/'db.sqlite'
            con = sqlite3.connect(path)
            con.execute('CREATE TABLE app_records(kind TEXT,race_date TEXT,race_id TEXT,payload_json TEXT)')
            con.execute('CREATE TABLE "統合ダート履歴"(date TEXT,競馬場 TEXT,距離m TEXT,馬場 TEXT,win_seconds TEXT,finish TEXT)')
            stored = {'cards':[{'is_dirt_race':True,'netkeiba_race_id':'202606050101'}]}
            con.execute('INSERT INTO app_records VALUES(?,?,?,?)',('integrated_days','2026-12-05','2026-12-05',json.dumps(stored)))
            con.commit();con.close()
            with patch.object(store,'_session',return_value=object()), \
                 patch.object(store,'_ensure_local',return_value=(path,{})):
                with self.assertRaisesRegex(RuntimeError,'全馬履歴が未反映'):
                    store.read_index_updates('2026-11-30','2026-12-06')

    def test_drive_index_sql_filters_target_day(self):
        with tempfile.TemporaryDirectory() as folder:
            file=Path(folder)/'db.sqlite'; db=sqlite3.connect(file)
            db.execute('create table app_records (kind text,race_date text,race_id text,payload_json text)')
            db.execute('create table "統合ダート履歴" (date text,競馬場 text,距離m text,馬場 text,win_seconds text,finish text)')
            for day in ['2026-12-05','2026-12-06']:
                db.execute('insert into app_records values(?,?,?,?)',('integrated_runner_results',day,day,json.dumps(self.race(day,day))))
                db.execute('insert into "統合ダート履歴" values(?,?,?,?,?,?)',(day,'中山','1200','良','72.1','1.0'))
            db.commit();db.close()
            with patch.object(store,'_session',return_value=object()), \
                 patch.object(store,'_ensure_local',return_value=(file,{})):
                winners, runs=store.read_index_updates('2026-11-30','2026-12-06')
            self.assertEqual(len(winners),1)
            self.assertEqual(len(runs),1)
            self.assertEqual(runs[0]['race_date'],'2026-12-05')

if __name__ == '__main__': unittest.main()
