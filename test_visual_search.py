# -*- coding: utf-8 -*-
"""Tests for visual/search.py (Task 6): ranking, phash exact, diversification,
grouping, filters, candidate expansion, prices, coverage summary, and ad_id errors.

Run with:  python -m unittest -v test_visual_search
"""
from __future__ import annotations

import os
import tempfile
import threading
import time
import unittest
from unittest import mock

import numpy as np

_TMP_DIR = tempfile.mkdtemp(prefix="adscloud-vsearch-")
os.environ["META_ADS_SQLITE"] = os.path.join(_TMP_DIR, "test.sqlite")
os.environ["DATABASE_URL"] = ""
os.environ["DB_CACHE_TTL"] = "0"

from db.core import Database  # noqa: E402
from visual.schema import drop_schema, ensure_schema  # noqa: E402
from visual.search import search  # noqa: E402
from visual.store import LocalStore  # noqa: E402


def _u(a: float, b: float, c: float = 0.0, d: float = 0.0) -> np.ndarray:
    v = np.asarray([a, b, c, d], dtype=np.float32)
    return v / np.linalg.norm(v)


MV = "test_model@v1"
THRESH = {"exact": 0.96, "same": 0.82, "similar": 0.65}


class VisualSearchTest(unittest.TestCase):
    def setUp(self):
        self.db = Database()
        drop_schema(self.db)
        ensure_schema(self.db, store_kind="local")
        for t in ("meta_ads", "ad_keywords", "ad_niches", "product_groups",
                  "product_prices", "product_profiles"):
            self.db._execute(f"DELETE FROM {t}")
        self.store = LocalStore(self.db)

    def _add_indexed(
        self,
        ad_id: str,
        media_key: str,
        vec: np.ndarray,
        *,
        phash: int = 0,
        store_domain: str = "s1.dz",
        page_id: str = "p1",
        page_name: str = "Page 1",
        is_active: bool = True,
        start_date: str = "2026-12-01",
        days_active: int = 10,
        product_key: str = "",
        body: str = "منتج رائع",
        thumb_path: str = "",
    ) -> int:
        ad = {
            "ad_id": ad_id,
            "page_name": page_name,
            "page_id": page_id,
            "start_date": start_date,
            "is_active": is_active,
            "link_url": f"https://{store_domain}/p/{product_key or ad_id}",
            "store_domain": store_domain,
            "body": body,
            "cta_text": "SHOP_NOW",
            "collation_count": 1,
            "preview_image_url": f"https://cdn.example/{media_key}.jpg",
        }
        self.db.save_ad(ad, query="kw", country="DZ", market="dz")
        self.db._execute(
            "UPDATE meta_ads SET is_active = ?, days_active = ?, last_seen_active = ? WHERE ad_id = ?",
            (1 if is_active else 0, days_active, "2026-12-24", ad_id),
        )
        if product_key:
            self.db._execute(
                "UPDATE meta_ads SET product_key = ? WHERE ad_id = ?",
                (product_key, ad_id),
            )
        row = self.db._query_one("SELECT id FROM visual_media WHERE media_key = ?", (media_key,))
        if row:
            mid = int(row["id"])
        else:
            self.db._execute(
                "INSERT INTO visual_media (media_key, phash, kind, status, thumb_path) "
                "VALUES (?, ?, 'image', 'ok', ?)",
                (media_key, phash, thumb_path),
            )
            mid = int(self.db._query_one("SELECT id FROM visual_media WHERE media_key = ?", (media_key,))["id"])
            self.store.upsert(MV, [(mid, vec)])
        self.db._execute(
            "INSERT OR IGNORE INTO visual_media_ads (media_id, ad_id) VALUES (?, ?)",
            (mid, ad_id),
        )
        return mid

    def test_ranking_by_similarity(self):
        q = _u(1.0, 0.0)
        self._add_indexed("a_low", "m1", _u(0.75, 0.66))
        self._add_indexed("a_high", "m2", _u(0.99, 0.14))
        self._add_indexed("a_mid", "m3", _u(0.90, 0.43))
        out = search(self.db, self.store, model_version=MV, query_vec=q, thresholds=THRESH)
        self.assertEqual([r["ad_id"] for r in out["results"]], ["a_high", "a_mid", "a_low"])
        self.assertEqual(out["results"][0]["match_level"], "exact")
        self.assertEqual(out["results"][1]["match_level"], "same_product")
        self.assertEqual(out["results"][2]["match_level"], "similar")

    def test_phash_near_duplicate_is_exact(self):
        q = _u(1.0, 0.0)
        # Cosine similarity 0.85 (same_product), but phash distance 2 -> exact + ranking boost
        self._add_indexed("a_cos", "m1", _u(0.88, 0.475), phash=0x0F0F0F0F0F0F0F0F)
        self._add_indexed("a_dup", "m2", _u(0.85, 0.526), phash=-1)
        out = search(
            self.db, self.store, model_version=MV, query_vec=q,
            query_phash=-2, thresholds=THRESH,  # hamming(-2, -1) == 1
        )
        self.assertEqual(out["results"][0]["ad_id"], "a_dup")
        self.assertEqual(out["results"][0]["match_level"], "exact")
        self.assertEqual(out["results"][0]["phash_distance"], 1)
        # Returned similarity remains raw (not boosted)
        self.assertAlmostEqual(out["results"][0]["similarity"], 0.8501, places=2)

    def test_diversify_caps_same_media(self):
        q = _u(1.0, 0.0)
        for i in range(10):
            self._add_indexed(f"dup_{i}", "same_m", q)
        out = search(
            self.db, self.store, model_version=MV, query_vec=q,
            limit=20, max_per_media=3, thresholds=THRESH,
        )
        self.assertEqual(len(out["results"]), 3)
        self.assertEqual(out["summary"]["matched_ads"], 10)
        self.assertEqual(out["summary"]["hidden_same_media"], 7)

    def test_grouped_one_row_per_product(self):
        q = _u(1.0, 0.0)
        self._add_indexed("g1", "m1", _u(0.99, 0.1), product_key="pk-A")
        self._add_indexed("g2", "m2", _u(0.95, 0.3), product_key="pk-A")
        self._add_indexed("g3", "m3", _u(0.90, 0.4), product_key="pk-B")
        out = search(
            self.db, self.store, model_version=MV, query_vec=q,
            grouped=True, thresholds=THRESH,
        )
        self.assertEqual(len(out["results"]), 2)
        self.assertEqual({r["group"]["key"] for r in out["results"]}, {"pk-A", "pk-B"})

    def test_filters_empty_reports_before_count(self):
        q = _u(1.0, 0.0)
        self._add_indexed("f1", "m1", q, is_active=False, product_key="pk-1")
        self._add_indexed("f2", "m2", _u(0.95, 0.3), is_active=False, product_key="pk-2")
        out = search(
            self.db, self.store, model_version=MV, query_vec=q,
            active_only=True, thresholds=THRESH,
        )
        self.assertEqual(out["results"], [])
        self.assertEqual(out["summary"]["visual_candidates_before_filter"], 2)
        self.assertTrue(out["summary"]["note"])

    def test_ad_id_excludes_self_by_default(self):
        q = _u(1.0, 0.0)
        self._add_indexed("self_ad", "m1", q)
        self._add_indexed("other_ad", "m2", _u(0.95, 0.3))
        out = search(self.db, self.store, model_version=MV, ad_id="self_ad", thresholds=THRESH)
        self.assertEqual([r["ad_id"] for r in out["results"]], ["other_ad"])
        out_inc = search(
            self.db, self.store, model_version=MV, ad_id="self_ad",
            include_self=True, thresholds=THRESH,
        )
        self.assertEqual([r["ad_id"] for r in out_inc["results"]], ["self_ad", "other_ad"])

    def test_ad_id_not_indexed_reports_reason(self):
        self.db._execute(
            "INSERT INTO visual_media (media_key, kind, status, fail_reason) "
            "VALUES ('dead_m', 'image', 'skipped', 'expired_link_inactive')"
        )
        mid = int(self.db._query_one("SELECT id FROM visual_media WHERE media_key='dead_m'")["id"])
        self.db._execute("INSERT INTO visual_media_ads (media_id, ad_id) VALUES (?, 'dead_ad')", (mid,))
        out = search(self.db, self.store, model_version=MV, ad_id="dead_ad", thresholds=THRESH)
        self.assertEqual(out["error"], "ad_media_not_indexed")
        self.assertEqual(out["reason"], "expired_link_inactive")

    def test_summary_counts(self):
        q = _u(1.0, 0.0)
        self._add_indexed("s1", "m1", q, store_domain="a.dz", page_id="p1",
                          is_active=True, start_date="2026-11-01", days_active=50)
        self._add_indexed("s2", "m2", _u(0.95, 0.3), store_domain="b.dz", page_id="p2",
                          is_active=False, start_date="2026-12-10", days_active=5)
        self._add_indexed("s3", "m3", _u(0.92, 0.38), store_domain="a.dz", page_id="p1",
                          is_active=True, start_date="2026-12-20", days_active=4)
        out = search(self.db, self.store, model_version=MV, query_vec=q, thresholds=THRESH)
        s = out["summary"]
        self.assertEqual(s["matched_ads"], 3)
        self.assertEqual(s["distinct_pages"], 2)
        self.assertEqual(s["distinct_stores"], 2)
        self.assertEqual(s["active_now"], 2)
        self.assertEqual(s["oldest"]["ad_id"], "s1")
        self.assertEqual(s["oldest"]["start_date"], "2026-11-01")
        self.assertEqual(s["oldest"]["days_active"], 50)

    def test_below_similar_threshold_dropped(self):
        q = _u(1.0, 0.0)
        self._add_indexed("far", "m1", _u(0.3, 0.95))
        out = search(self.db, self.store, model_version=MV, query_vec=q, thresholds=THRESH)
        self.assertEqual(out["results"], [])
        self.assertEqual(out["summary"]["matched_ads"], 0)

    def test_price_attached_from_product_prices(self):
        q = _u(1.0, 0.0)
        self._add_indexed("pr1", "m1", q, product_key="pk-price")
        self._add_indexed("pr2", "m2", _u(0.95, 0.3), product_key="pk-prof")
        self.db._execute(
            "INSERT INTO product_prices (product_key, price, source, status) VALUES ('pk-price', 3500, 'page', 'ok')"
        )
        self.db._execute(
            "INSERT INTO product_profiles (product_key, ad_price) VALUES ('pk-prof', 2900)"
        )
        out = search(self.db, self.store, model_version=MV, query_vec=q, thresholds=THRESH)
        by_id = {r["ad_id"]: r for r in out["results"]}
        self.assertEqual(by_id["pr1"]["price"], {"value": 3500, "source": "product_prices"})
        self.assertEqual(by_id["pr2"]["price"], {"value": 2900, "source": "product_profiles"})

    def test_candidate_expansion_when_filters_strict(self):
        q = _u(1.0, 0.0)
        # Closest 4 media are inactive; 5th & 6th are active with sim ~0.85 (>= T_SIMILAR)
        for i in range(4):
            self._add_indexed(f"inact_{i}", f"mi_{i}", _u(0.99 - i * 0.01, 0.1 + i * 0.05), is_active=False)
        self._add_indexed("act_far_1", "ma_1", _u(0.86, 0.51), is_active=True)
        self._add_indexed("act_far_2", "ma_2", _u(0.84, 0.54), is_active=True)
        out = search(
            self.db, self.store, model_version=MV, query_vec=q,
            active_only=True, limit=2, k_initial=2, k_max=16, thresholds=THRESH,
        )
        self.assertEqual(len(out["results"]), 2)
        self.assertGreaterEqual(out["summary"]["candidate_pool"]["expanded_times"], 1)
        self.assertEqual({r["ad_id"] for r in out["results"]}, {"act_far_1", "act_far_2"})

    def test_expansion_stops_below_similar_threshold(self):
        q = _u(1.0, 0.0)
        # First 2 are inactive, 3rd is below T_SIMILAR -> stop expanding
        self._add_indexed("in1", "m1", _u(0.95, 0.3), is_active=False)
        self._add_indexed("in2", "m2", _u(0.50, 0.86), is_active=False)  # < 0.65
        self._add_indexed("in3", "m3", _u(0.20, 0.98), is_active=True)
        out = search(
            self.db, self.store, model_version=MV, query_vec=q,
            active_only=True, limit=5, k_initial=2, k_max=16, thresholds=THRESH,
        )
        self.assertEqual(out["summary"]["candidate_pool"]["expanded_times"], 0)
        self.assertEqual(out["summary"]["candidate_pool"]["k_searched"], 2)

    def test_summary_reports_candidate_pool_and_coverage(self):
        q = _u(1.0, 0.0)
        self._add_indexed("c1", "m1", q, thumb_path="0/1.jpg")
        # Add an unindexed ad
        self.db.save_ad({
            "ad_id": "unidx", "page_name": "P", "page_id": "p9",
            "start_date": "2026-12-01", "is_active": True,
            "link_url": "https://x.dz/p", "store_domain": "x.dz",
            "body": "منتج آخر غير مفهرس", "cta_text": "SHOP_NOW", "collation_count": 1,
        }, query="kw", country="DZ", market="dz")
        out = search(
            self.db, self.store, model_version=MV, query_vec=q,
            thresholds=THRESH,
            thumb_url_fn=lambda mid: f"/visual/thumb/{mid}?exp=1&sig=abc",
        )
        cp = out["summary"]["candidate_pool"]
        idx = out["summary"]["index"]
        self.assertIn("k_searched", cp)
        self.assertIn("media_considered", cp)
        self.assertIn("ads_considered", cp)
        self.assertIn("expanded_times", cp)
        self.assertIn("reached_k_max", cp)
        self.assertEqual(idx["indexed_media"], 1)
        self.assertEqual(idx["indexed_ads"], 1)
        self.assertAlmostEqual(idx["coverage_pct_dz_ads"], 50.0, places=1)
        self.assertTrue(out["results"][0]["thumbnail_url"].startswith("/visual/thumb/"))

    def test_default_k_initial_is_150_with_gradual_expansion(self):
        q = _u(1.0, 0.0)
        self._add_indexed("k1", "mk1", q)
        out = search(self.db, self.store, model_version=MV, query_vec=q, thresholds=THRESH)
        self.assertEqual(out["summary"]["candidate_pool"]["k_searched"], 150)
        self.assertEqual(out["summary"]["candidate_pool"]["expanded_times"], 0)

    def test_index_stats_ttl_cache_reuses_and_expires(self):
        import visual.search as vsearch

        q = _u(1.0, 0.0)
        self._add_indexed("t1", "mt1", q)
        vsearch.clear_index_stats_cache()

        now = [1000.0]
        count_calls = [0]
        orig_count = self.store.count

        def spy_count(mv):
            count_calls[0] += 1
            return orig_count(mv)

        with mock.patch.dict(os.environ, {"VISUAL_STATS_CACHE_TTL_SEC": "300"}), \
             mock.patch.object(vsearch, "_monotonic", side_effect=lambda: now[0]), \
             mock.patch.object(self.store, "count", side_effect=spy_count):
            out1 = search(self.db, self.store, model_version=MV, query_vec=q, thresholds=THRESH)
            self.assertEqual(count_calls[0], 1)
            self.assertEqual(out1["summary"]["index"]["indexed_media"], 1)
            self.assertEqual(out1["summary"]["index"]["indexed_ads"], 1)

            # Within TTL (t = 1200 < 1300): cache hit even with a new store instance for same DB
            now[0] = 1200.0
            self._add_indexed("t2", "mt2", _u(0.95, 0.3))
            store2 = LocalStore(self.db)
            with mock.patch.object(store2, "count", side_effect=spy_count):
                out2 = search(self.db, store2, model_version=MV, query_vec=q, thresholds=THRESH)
            self.assertEqual(count_calls[0], 1)
            self.assertEqual(out2["summary"]["index"], out1["summary"]["index"])
            self.assertEqual(
                set(out2["summary"]["candidate_pool"].keys()),
                {"k_searched", "media_considered", "ads_considered", "expanded_times", "reached_k_max"},
            )

            # After TTL expiry (t = 1301 >= 1300): recomputes and picks up newly indexed media
            now[0] = 1301.0
            out3 = search(self.db, self.store, model_version=MV, query_vec=q, thresholds=THRESH)
            self.assertEqual(count_calls[0], 2)
            self.assertEqual(out3["summary"]["index"]["indexed_media"], 2)
            self.assertEqual(out3["summary"]["index"]["indexed_ads"], 2)

    def test_index_stats_cache_thread_safe(self):
        import visual.search as vsearch

        q = _u(1.0, 0.0)
        self._add_indexed("ts1", "mts1", q)
        vsearch.clear_index_stats_cache()

        count_calls = [0]
        count_lock = threading.Lock()
        orig_count = self.store.count

        def slow_count(mv):
            time.sleep(0.02)
            with count_lock:
                count_calls[0] += 1
            return orig_count(mv)

        results = []
        errors = []
        barrier = threading.Barrier(6)

        def worker():
            try:
                barrier.wait(timeout=5)
                out = search(self.db, self.store, model_version=MV, query_vec=q, thresholds=THRESH)
                results.append(out["summary"]["index"])
            except Exception as exc:  # noqa: BLE001
                errors.append(exc)

        with mock.patch.dict(os.environ, {"VISUAL_STATS_CACHE_TTL_SEC": "300"}), \
             mock.patch.object(self.store, "count", side_effect=slow_count):
            threads = [threading.Thread(target=worker) for _ in range(6)]
            for th in threads:
                th.start()
            for th in threads:
                th.join(timeout=10)

        self.assertEqual(errors, [])
        self.assertEqual(len(results), 6)
        self.assertEqual(count_calls[0], 1)
        for r in results:
            self.assertEqual(r["indexed_media"], 1)
            self.assertEqual(r["indexed_ads"], 1)


if __name__ == "__main__":
    unittest.main()
