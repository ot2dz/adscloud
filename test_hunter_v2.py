# -*- coding: utf-8 -*-
"""Tests for Hunter Score v2 (scoring.hunter_v2) and its DB path.

Run with:  python -m unittest -v test_hunter_v2
"""
import json
import os
import tempfile
import unittest
from datetime import date, datetime, timedelta, timezone
from unittest import mock

_TMP_DIR = tempfile.mkdtemp(prefix="adscloud-hunter-v2-")
os.environ["META_ADS_SQLITE"] = os.path.join(_TMP_DIR, "test.sqlite")
os.environ["DATABASE_URL"] = ""
os.environ["DB_CACHE_TTL"] = "0"

import scoring  # noqa: E402
from db.core import Database  # noqa: E402

TODAY = date(2026, 12, 7)


def ago(days: int) -> str:
    return (TODAY - timedelta(days=days)).isoformat()


def v2(**g) -> dict:
    return scoring.hunter_v2(g, TODAY)


class HunterV2Test(unittest.TestCase):
    def test_renewed_winner_is_winning(self):
        r = v2(count=30, active=10, texts=5, first_launch=ago(60), last_launch=ago(5),
               new_7d=1, keywords=["kw"])
        self.assertEqual(r["state"], "winner")
        self.assertGreaterEqual(r["score"], scoring.WINNING_THRESHOLD)

    def test_forgotten_old_ad_scores_low(self):
        # The 1,300-day single ad that v1 ranked as a winner.
        r = v2(count=1, active=1, texts=1, first_launch=ago(1300), last_launch=ago(1300),
               max_days=1300, keywords=["a", "b"])
        self.assertEqual(r["state"], "stale")
        self.assertLess(r["score"], 40)
        self.assertNotIn("age", [p["k"] for p in r["parts"]])

    def test_comeback_adds_points(self):
        base = dict(count=12, active=6, texts=4, first_launch=ago(90), last_launch=ago(3),
                    new_7d=1, keywords=["kw"])
        plain = v2(**base)
        back = v2(**base, comeback_at=ago(3), comeback_days=12)
        self.assertEqual(back["state"], "comeback")
        self.assertEqual(back["score"] - plain["score"], 15)
        self.assertGreaterEqual(back["score"], scoring.WINNING_THRESHOLD)

    def test_scaling_counts_new_creatives(self):
        r = v2(count=20, active=8, texts=6, first_launch=ago(40), last_launch=ago(1),
               new_7d=5, keywords=["kw"])
        self.assertEqual(r["state"], "scaling")
        self.assertIn({"k": "scaling", "pts": 15, "v": 5}, r["parts"])
        self.assertGreaterEqual(r["score"], scoring.WINNING_THRESHOLD)

    def test_fading_product_is_capped(self):
        r = v2(count=30, active=1, texts=8, first_launch=ago(40), last_launch=ago(2),
               new_7d=2, stopped_7d=20, last_stop=ago(1), keywords=["a", "b"])
        self.assertEqual(r["state"], "fading")
        self.assertLessEqual(r["score"], scoring.V2_CAPS["fading"])

    def test_nothing_active_is_never_winning(self):
        for g in (
            dict(count=120, active=0, texts=10, first_launch=ago(60), last_launch=ago(25),
                 max_days=40, last_stop=ago(3), keywords=["a", "b"]),        # paused
            dict(count=67, active=0, texts=10, first_launch=ago(20), max_days=3,
                 last_stop=ago(9), keywords=["a", "b"]),                     # ended
        ):
            self.assertLess(v2(**g)["score"], scoring.WINNING_THRESHOLD)

    def test_steady_without_renewal_stays_below_winning(self):
        r = v2(count=77, active=15, texts=10, first_launch=ago(200), last_launch=ago(75),
               keywords=["a", "b", "c"])
        self.assertEqual(r["state"], "steady")
        self.assertLess(r["score"], scoring.WINNING_THRESHOLD)

    def test_score_stays_in_range(self):
        r = v2(count=500, active=15, texts=50, first_launch=ago(100), last_launch=ago(1),
               new_7d=40, comeback_at=ago(1), comeback_days=20, keywords=list("abcdef"))
        self.assertLessEqual(r["score"], 100)
        self.assertEqual(v2()["score"], 0)

    def test_version_switch(self):
        with mock.patch.dict(os.environ, {"HUNTER_VERSION": "2"}):
            self.assertEqual(scoring.hunter_version(), 2)
        with mock.patch.dict(os.environ, {"HUNTER_VERSION": ""}):
            self.assertEqual(scoring.hunter_version(), 1)


def _ad(ad_id, store, days_ago, body):
    start = (datetime.now(timezone.utc) - timedelta(days=days_ago)).date().isoformat()
    return {
        "ad_id": ad_id, "page_name": f"Page {store}", "page_id": f"p-{store}",
        "start_date": start, "is_active": True,
        "link_url": f"https://{store}.dz/products/item", "store_domain": f"{store}.dz",
        "body": body, "cta_text": "SHOP_NOW", "collation_count": 1,
    }


class HunterV2DbTest(unittest.TestCase):
    def setUp(self):
        self.db = Database()
        for table in ("meta_ads", "ad_keywords", "ad_niches", "product_groups", "ad_events"):
            self.db._execute(f"DELETE FROM {table}")

    def _score(self, ad_id):
        return self.db._query_one("SELECT hunter_score FROM meta_ads WHERE ad_id = ?",
                                  (ad_id,))["hunter_score"]

    def test_v2_backfill_demotes_forgotten_ad_and_rewards_comeback(self):
        with mock.patch.dict(os.environ, {"HUNTER_VERSION": "2"}):
            self.assertTrue(self.db.save_ad(_ad("old-0", "old", 400, "نص قديم"), query="kw"))
            for i in range(6):
                self.assertTrue(self.db.save_ad(
                    _ad(f"back-{i}", "back", 90 if i < 5 else 2, f"منتج عاد نسخة {i}"), query="kw"))
            pkey = self.db._query_one("SELECT product_key FROM meta_ads WHERE ad_id='back-0'")[
                "product_key"]
            now = datetime.now(timezone.utc).isoformat()
            self.db._execute(
                "INSERT INTO ad_events (ad_id, market, product_key, event, event_at, detail) "
                "VALUES ('back-5', 'dz', ?, 'launched', ?, ?)",
                (pkey, now, json.dumps({"relaunch_of": "back-4", "downtime_days": 9})))
            before = self._score("back-0")
            self.db.backfill_hunter_scores(force=True)
            self.assertGreater(self._score("back-0"), before)   # comeback is counted
            self.assertLess(self._score("old-0"), 40)             # no renewal in 400 days
            self.assertEqual(self._score("back-0"), self._score("back-5"))


if __name__ == "__main__":
    unittest.main()
