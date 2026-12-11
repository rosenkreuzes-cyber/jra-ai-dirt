"""Offline-only Drive repair and readiness checks. No network calls."""
import datetime as dt
import json
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.modules.setdefault('streamlit', SimpleNamespace(secrets={}))
import drive_db_store as store
import collect_t10_odds as collector


class PendingRepairTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db_path = Path(self.tmp.name) / 'race.sqlite'
        with sqlite3.connect(self.db_path) as con:
            con.execute('CREATE TABLE app_records(kind TEXT NOT NULL, race_id TEXT NOT NULL, '
                        'race_date TEXT, payload_json TEXT NOT NULL, updated_at TEXT NOT NULL, '
                        'PRIMARY KEY(kind,race_id))')
            for day, race in [('2026-12-05', '202606050101'), ('2026-12-06', '202606050201')]:
                p = {'cards': [{'netkeiba_race_id': race, 'is_dirt_race': True, 'race_date': day,
                                'course': '中山', 'race_no': 1, 'entries': []}]}
                con.execute('INSERT INTO app_records VALUES(?,?,?,?,?)',
                            ('integrated_days', day, day, json.dumps(p), ''))
            p = {'race_id': '202606050101', 'race_date': '2026-12-05', 'runners': []}
            con.execute('INSERT INTO app_records VALUES(?,?,?,?,?)',
                        ('integrated_runner_results', p['race_id'], p['race_date'], json.dumps(p), ''))

    def tearDown(self):
        self.tmp.cleanup()

    def test_pending_excludes_processed_and_target_day(self):
        with patch.object(store, '_session', return_value=object()), \
             patch.object(store, '_ensure_local', return_value=(self.db_path, {'version': 1})):
            missing = store.pending_history_cards('2026-11-30', dt.date(2026,12,7))
            self.assertEqual(list(missing.keys()), [dt.date(2026,12,6)])
            self.assertEqual(list(missing[dt.date(2026,12,6)]), ['202606050201'])
            self.assertEqual(store.pending_history_cards('2026-11-30', dt.date(2026,12,6)), {})

    def test_repair_batched_once_and_remaining_zero(self):
        day1, day2 = dt.date(2026,12,5), dt.date(2026,12,6)
        card = {'course': '中山', 'race_no': 1}
        pending = [{day1: {'r1': card}, day2: {'r2': card}}, {}]
        stored = []
        def fake_collect(day, cards, stop_before=None):
            rid = next(iter(cards))
            return ([{'race_id': rid, 'race_date': day.isoformat()}],
                    [{'race_id': rid, 'race_date': day.isoformat(), 'runners': []}],0,0,False)
        def fake_write(batches):
            stored.append(batches)
            return {kind: len(rows) for kind, rows, _ in batches}
        with patch.object(collector, 'model_history_through', return_value='2026-11-30'), \
             patch.object(collector, 'now', return_value=dt.datetime(2026,12,11,tzinfo=collector.races.TRIO_JST)), \
             patch.object(store, 'pending_history_cards', side_effect=pending) as inspect, \
             patch.object(collector, '_collect_result_rows', side_effect=fake_collect), \
             patch.object(store, 'write_record_batches', side_effect=fake_write):
            self.assertEqual(collector.repair_pending(),0)
        self.assertEqual(inspect.call_count,2)
        self.assertEqual(len(stored),1)
        self.assertEqual([len(rows) for _,rows,_ in stored[0]], [2,2])
        self.assertTrue(all(not overwrite for _,_,overwrite in stored[0]))

    def test_rate_limit_stops_other_days_and_keeps_partial(self):
        day1, day2 = dt.date(2026,12,5), dt.date(2026,12,6)
        with patch.object(collector, 'model_history_through', return_value='2026-11-30'), \
             patch.object(collector, 'now', return_value=dt.datetime(2026,12,11,tzinfo=collector.races.TRIO_JST)), \
             patch.object(store, 'pending_history_cards', side_effect=[{day1:{'r1':{}},day2:{'r2':{}}}, {day2:{'r2':{}}}]), \
             patch.object(collector, '_collect_result_rows', return_value=([],[{'race_id':'r1'}],0,0,True)) as collect, \
             patch.object(store, 'write_record_batches', return_value={'integrated_results':0,'integrated_runner_results':1}):
            self.assertEqual(collector.repair_pending(),1)
            collect.assert_called_once()

    def test_preflight_requires_gcs_lock(self):
        with patch.object(store, 'setting', return_value=None):
            with self.assertRaisesRegex(RuntimeError, 'ODDS_STAGING_BUCKET'):
                store.drive_write_preflight()

    def test_preflight_fails_closed_on_missing_edit_permission(self):
        response=SimpleNamespace(json=lambda: {
            'id':'ID','size':'779005952','md5Checksum':'hash','version':'12',
            'capabilities':{'canEdit':True,'canModifyContent':False}}, status_code=200)
        session=SimpleNamespace(get=lambda *a,**k: response)
        with patch.object(store,'setting',return_value='test-bucket'), \
             patch.object(store,'_session',return_value=session):
            with self.assertRaisesRegex(RuntimeError,'更新権限'):
                store.drive_write_preflight()

if __name__ == '__main__':
    unittest.main()
