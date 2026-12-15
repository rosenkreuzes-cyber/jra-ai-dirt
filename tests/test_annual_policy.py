"""Year-boundary tests, offline; no actual 2027 performance claims."""
import datetime as dt
import os
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from types import SimpleNamespace
import sys
sys.modules.setdefault('streamlit', SimpleNamespace(secrets={}))
import annual_policy as a
import aux_release as ar
import refresh_aux as refresh
import integrated_index as ii
import collect_t10_odds as collector
import race_services as races
import release171 as release


class AnnualTests(unittest.TestCase):
    def mode(self, mode='frozen2026', auto='1'):
        return patch.object(release.store,'setting',side_effect=lambda k: {'JRA_2027_MODE':mode,'JRA_AUTO_AUX':auto}.get(k))

    def test_no_silent_rollover(self):
        with self.mode(None):
            self.assertEqual(a.model_year('2026-12-27'),2026)
            with self.assertRaises(ValueError): a.model_year('2027-01-04')
        with self.mode(auto='0'):
            with self.assertRaises(ValueError): a.model_year('2027-01-04')

    def test_explicit_frozen_and_version(self):
        with self.mode():
            self.assertEqual(a.model_year('2027-01-04'),2026)
            self.assertEqual(a.version_for('2027-01-04','171'),'171/2027-frozen2026')
            self.assertEqual(a.version_for('2026-12-27','171'),'171')
            with self.assertRaises(ValueError): a.model_year('2028-01-01')

    def test_holidays_and_year_gap(self):
        self.assertEqual(a.previous_day('2027-01-04'),dt.date(2026,12,27))
        self.assertEqual(a.next_day('2026-12-27'),dt.date(2027,1,4))
        self.assertFalse(a.planned('2027-01-02'))
        self.assertFalse(a.planned('2027-01-03'))
        for day in a.EXTRA_2027: self.assertTrue(a.planned(day))
        self.assertEqual(a.previous_day('2027-01-05'),dt.date(2027,1,4))

    def test_freshness_across_year(self):
        with tempfile.TemporaryDirectory() as tmp:
            folder=Path(tmp)
            for name,table in zip(ar.NAMES,('history','past')):
                with sqlite3.connect(folder/name) as db:
                    db.execute(f'create table {table}(date text)')
                    db.execute(f"insert into {table} values ('2026-12-27')")
            ar.require_fresh(folder,'2027-01-04','2026-12-27')
            with self.assertRaises(ValueError): ar.require_fresh(folder,'2027-01-04','2026-12-13')
            with self.assertRaises(ValueError): ar.require_fresh(folder,'2027-01-05')
            for name,table in zip(ar.NAMES,('history','past')):
                with sqlite3.connect(folder/name) as db:
                    db.execute(f"insert into {table} values ('2027-01-04')")
            ar.require_fresh(folder,'2027-01-05')
            with self.assertRaises(ValueError): ar.require_fresh(folder,'2027-01-04')

    def test_no_missing_opening_day(self):
        with patch.object(refresh.store,'read_records',return_value={}):
            self.assertEqual(refresh.dates_to_process('2026-12-27','2027-01-05'),[dt.date(2027,1,4),dt.date(2027,1,5)])

    def test_private_guard_exact(self):
        original='def check(card,day):\n    if not day.startswith("2026-") or not card.get("is_dirt_race"):\n        raise ValueError("not dirt")\n    return day\n'
        space={}; exec(a.adapt_private171(original),space)
        with self.mode():
            self.assertEqual(space['check']({'is_dirt_race':True},'2027-01-04'),'2027-01-04')
            with self.assertRaises(ValueError): space['check']({'is_dirt_race':False},'2027-01-04')
        with self.mode(None):
            with self.assertRaises(ValueError): space['check']({'is_dirt_race':True},'2027-01-04')
        with self.assertRaises(ValueError): a.adapt_private171('unknown')

    def test_summer_seven_races(self):
        day=dt.date(2027,7,24)
        with patch.object(races,'mobile_schedule_venues',return_value=([('新潟',2,1),('函館',2,1)],'fixture')):
            ids,_=races.mobile_discover_race_ids(day,None,1,12)
        self.assertEqual(len(ids),19)
        self.assertEqual(max(int(i[-2:]) for i in ids if i[4:6]==races.TRIO_VENUE_CODES['新潟']),7)

    def test_nonrace_day_no_network(self):
        with patch.object(collector,'now',return_value=dt.datetime(2027,1,3,tzinfo=races.TRIO_JST)),patch.object(collector,'run') as run,patch.object(sys,'argv',['collector']):
            collector.main(); run.assert_not_called()

    def test_opening_day_scheduler(self):
        with patch.object(collector,'now',return_value=dt.datetime(2027,1,4,tzinfo=races.TRIO_JST)),patch.object(collector,'run') as run,patch.object(sys,'argv',['collector']):
            collector.main(); run.assert_called_once_with(dt.date(2027,1,4),archive_only=False)

    def test_actual_model_year_guard_before_drive(self):
        card=dict(race_date='2027-01-04',target_going='良',target_distance=1200,entries=[{'active':True,'馬番':i} for i in range(1,5)])
        with self.mode(None),patch.object(release.store,'read_index_updates') as read:
            with self.assertRaisesRegex(ValueError,'2027年'): ii.score(card,{})
            read.assert_not_called()
        with self.mode(),patch.object(release.store,'read_index_updates',side_effect=RuntimeError('read reached')):
            with self.assertRaisesRegex(RuntimeError,'read reached'): ii.score(card,{})

    def test_2027_selection_label(self):
        with self.mode(),patch.object(release,'_load171',return_value=('171',None)),patch.object(release,'_stage12_files'),patch.object(ar,'current_folder',return_value=Path('/tmp')):
            # The loader's actual source is verified separately; no inference here.
            with tempfile.TemporaryDirectory() as tmp, patch.object(ar,'current_folder',return_value=Path(tmp)):
                (Path(tmp)/'models.json').write_text('{}')
                version,_=release.load_selection('2027-01-04')
                self.assertIn('2027-frozen2026',version)
