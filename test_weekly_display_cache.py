"""Offline tests for display retention; no Google account access required."""
import datetime as dt
import importlib
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest.mock import patch

fake = types.ModuleType("drive_db_store")
fake.setting = lambda name: None
fake.read_records = lambda kind, race_date=None: {}
sys.modules["drive_db_store"] = fake
import weekly_display_cache as cache


class CacheTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = patch.object(cache, "ROOT", Path(self.tmp.name))
        self.root.start()
        self.addCleanup(self.root.stop)
        self.day = "2026-12-13"
        self.clock = patch.object(cache, "now", return_value=dt.datetime(2026, 12, 14, 9, tzinfo=cache.JST))
        self.now = self.clock.start()
        self.addCleanup(self.clock.stop)
        self.card = {"netkeiba_race_id": "r1", "race_date": self.day}
        self.payload = {"schema": cache.SCHEMA, "day": self.day,
                        "updated_at": dt.datetime(2026,12,13,18,tzinfo=cache.JST).isoformat(),
                        "cards": [self.card], "complete_cards": True,
                        "results": {"r1": {"top3": [1,2,3]}}, "predictions": {},
                        "odds": {}, "staged": {}, "rankings": {}, "stage_error": False}

    def test_week_retention_and_expiry(self):
        self.assertTrue(cache.valid(self.payload, self.day))
        self.now.return_value = dt.datetime(2026,12,19,0,0,tzinfo=cache.JST)
        self.assertFalse(cache.valid(self.payload, self.day))

    def test_incomplete_not_cached_for_week(self):
        self.payload["complete_cards"] = False
        self.assertFalse(cache.valid(self.payload, self.day))
        self.payload["complete_cards"] = True
        self.payload["results"] = {}
        self.assertFalse(cache.valid(self.payload, self.day))

    def test_reopen_without_drive_and_keep_rankings(self):
        cache.remember_ranking(self.payload, self.card, "v1", [{"horse_no":1}], self.day)
        cache.save(self.payload)
        with patch.object(fake,"read_records",side_effect=AssertionError("Drive should not be read")):
            result, stale = cache.load(self.day)
        self.assertFalse(stale)
        self.assertEqual(result["results"], self.payload["results"])
        self.assertEqual(cache.cached_ranking(result,self.card,"v1")[0],[{"horse_no":1}])
        self.assertIsNone(cache.cached_ranking(result,self.card,"v2"))
        self.assertIsNone(cache.cached_ranking(result,dict(self.card,going="重"),"v1"))
        self.assertEqual(cache.default_day(dt.date(2026,12,14)),dt.date(2026,12,13))
        self.assertEqual(cache.default_day(dt.date(2026,12,19)),dt.date(2026,12,19))

    def test_cloud_restart_restore(self):
        cache._write_cloud = lambda name, value: None
        with patch.object(cache,"_read_cloud",return_value=self.payload), patch.object(fake,"read_records",side_effect=AssertionError("Drive should not be read")):
            result, stale = cache.load(self.day)
        self.assertFalse(stale)
        self.assertEqual(result["cards"],self.payload["cards"])

    def test_force_refresh_and_stale_fallback(self):
        cache.save(self.payload)
        with patch.object(fake,"read_records",side_effect=RuntimeError("offline")):
            result, stale = cache.load(self.day,force=True)
        self.assertTrue(stale)
        self.assertEqual(result["results"],self.payload["results"])

    def test_refresh_gets_new_data(self):
        cache.save(self.payload)
        records = {"integrated_days": {self.day: {"cards": [self.card]}},
                   "integrated_results": {"r1":{"top3":[4,5,6]}},
                   "integrated_predictions": {}, "integrated_t10_odds": {}}
        with patch.object(fake,"read_records",side_effect=lambda kind,race_date=None:records[kind]) as reader:
            result, stale = cache.load(self.day,force=True)
        self.assertEqual(reader.call_count,4)
        self.assertFalse(stale)
        self.assertEqual(result["results"]["r1"]["top3"],[4,5,6])


if __name__ == "__main__":
    unittest.main()
