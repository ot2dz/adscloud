# -*- coding: utf-8 -*-
"""Lifecycle state written into product_groups by the summary rebuild.

Run with:  python -m unittest -v test_lifecycle_db
"""
import json
import os
import tempfile
import unittest
from datetime import datetime, timedelta, timezone

_TMP_DIR = tempfile.mkdtemp(prefix="adscloud-lifecycle-")
os.environ["META_ADS_SQLITE"] = os.path.join(_TMP_DIR, "test.sqlite")
os.environ["DATABASE_URL"] = ""
os.environ["DB_CACHE_TTL"] = "0"

from db.core import Database  # noqa: E402


def _ad(ad_id, store, days_ago, active=True):
    start = (datetime.now(timezone.utc) - timedelta(days=days_ago)).date().isoformat()
    return {
        "ad_id": ad_id, "page_name": f"Page {store}", "page_id": f"p-{store}",
        "start_date": start, "is_active": active,
        "link_url": f"https://{store}.dz/products/item",
        "store_domain": f"{store}.dz",
        "body": f"منتج {store} توصيل لكل الولايات نسخة {ad_id}",
        "cta_text": "SHOP_NOW", "collation_count": 1,
    }


class LifecycleDbTest(unittest.TestCase):
    def setUp(self):
        self.db = Database()
        for table in ("meta_ads", "ad_keywords", "ad_niches", "product_groups", "ad_events"):
            self.db._execute(f"DELETE FROM {table}")

    def _save(self, store, days_list, active=True):
        for i, d in enumerate(days_list):
            self.assertTrue(self.db.save_ad(_ad(f"{store}-{i}", store, d, active), query="kw"))
        return self.db._query_one(
            "SELECT product_key FROM meta_ads WHERE ad_id = ?", (f"{store}-0",))["product_key"]

    def _state(self, pkey):
        return self.db._query_one(
            "SELECT state, state_since, state_reason, new_7d, comeback_days "
            "FROM product_groups WHERE product_key = ?", (pkey,))

    def test_rebuild_writes_states(self):
        scaling = self._save("scaling", [1, 2, 3, 3, 20])
        stale = self._save("stale", [200])
        comeback = self._save("comeback", [60, 61])
        fading = self._save("fading", [40, 41, 42, 43])
        now = datetime.now(timezone.utc).isoformat()
        # Three of the four "fading" ads stopped today.
        self.db._execute(
            "UPDATE meta_ads SET is_active = 0, stopped_at = ? "
            "WHERE ad_id IN ('fading-0', 'fading-1', 'fading-2')", (now,))
        # A relaunch after 12 days down, and a resume after 1 day (noise).
        self.db._execute(
            "INSERT INTO ad_events (ad_id, market, product_key, event, event_at, detail) "
            "VALUES (?, 'dz', ?, 'launched', ?, ?)",
            ("comeback-1", comeback, now, json.dumps({"relaunch_of": "old", "downtime_days": 12})))
        self.db._execute(
            "INSERT INTO ad_events (ad_id, market, product_key, event, event_at, detail) "
            "VALUES (?, 'dz', ?, 'resumed', ?, ?)",
            ("stale-0", stale, now, json.dumps({"downtime_days": 1})))

        self.db.mark_groups_stale()
        self.assertTrue(self.db.rebuild_group_summary())

        self.assertEqual(self._state(scaling)["state"], "scaling")
        self.assertEqual(self._state(scaling)["new_7d"], 4)
        self.assertEqual(self._state(stale)["state"], "stale")
        row = self._state(comeback)
        self.assertEqual(row["state"], "comeback")
        self.assertEqual(row["comeback_days"], 12)
        self.assertIn("12", row["state_reason"])
        self.assertEqual(self._state(fading)["state"], "fading")

    def test_per_product_refresh_updates_state(self):
        pkey = self._save("solo", [3])
        self.db.mark_groups_stale()
        self.assertTrue(self.db.rebuild_group_summary())
        self.assertEqual(self._state(pkey)["state"], "testing")
        # Three new creatives this week: the product is now scaling.
        for i in range(1, 4):
            self.assertTrue(self.db.save_ad(_ad(f"solo-{i}", "solo", 1), query="kw"))
        self.db._refresh_group_keys([pkey])
        self.assertEqual(self._state(pkey)["state"], "scaling")

    def test_grouped_cards_carry_state_and_filter_by_it(self):
        scaling = self._save("scaling", [1, 2, 3, 3, 20])
        stale = self._save("stale", [200])
        self.db.mark_groups_stale()
        self.assertTrue(self.db.rebuild_group_summary())

        cards = {c["group"]["key"]: c["group"]["state"]
                 for c in self.db.get_ad_groups(limit=10, stores_only=True)}
        self.assertEqual(cards[scaling]["code"], "scaling")
        self.assertEqual(cards[scaling]["badge"], "🔥")
        self.assertTrue(cards[scaling]["reason"])
        self.assertEqual(cards[stale]["code"], "stale")

        only = self.db.get_ad_groups(limit=10, stores_only=True, states=["scaling", "winner"])
        self.assertEqual([c["group"]["key"] for c in only], [scaling])
        self.assertEqual(self.db.count_ad_groups(stores_only=True, states=["stale"]), 1)
        self.assertEqual(self.db.count_ads(stores_only=True, states=["scaling"]), 5)

    def test_stats_are_read_only_and_cover_every_product(self):
        a = self._save("a", [5])
        b = self._save("b", [50, 51])
        stats = self.db.product_lifecycle_stats()
        self.assertEqual(set(stats), {a, b})
        self.assertEqual(stats[b]["ads_count"], 2)
        self.assertEqual(self.db._query_one("SELECT COUNT(*) AS c FROM product_groups")["c"], 0)


if __name__ == "__main__":
    unittest.main()
