# -*- coding: utf-8 -*-
"""Foreign market by country + keyword: targets per country, scans in that
country, lifecycle states for foreign products, and isolation from the
Algerian bank.

Run with:  python -m unittest -v test_global_keyword
"""
import unittest
from urllib.parse import unquote

import test_competitor as tc  # sets the test DB env before db is imported
from db import db


def _foreign(ad_id, domain, days_ago, kw="بدون ثقب", country="EG", page_id="900"):
    ad = tc._ad(ad_id, domain, f"رف حمام {kw} نسخة {ad_id}", days_ago=days_ago, page_id=page_id)
    ad["market"] = "global"
    return db.save_ad(ad, query=kw, country=country, market="global")


class GlobalKeywordDbTest(unittest.TestCase):
    def setUp(self):
        tc._clean()
        for t in ("targets", "user_targets", "product_groups", "global_product_states", "jobs"):
            db._execute(f"DELETE FROM {t}")
        db._global_states_at = None

    def test_same_keyword_in_two_countries(self):
        self.assertTrue(db.add_target("keyword", "بدون ثقب", country="EG", market="global"))
        self.assertTrue(db.add_target("keyword", "بدون ثقب", country="MA", market="global"))
        self.assertFalse(db.add_target("keyword", "بدون ثقب", country="EG", market="global"))
        eg = db.find_target("keyword", "بدون ثقب", market="global", country="EG")
        ma = db.find_target("keyword", "بدون ثقب", market="global", country="MA")
        self.assertNotEqual(eg["id"], ma["id"])
        # A dz keyword with the same text is another target.
        self.assertTrue(db.add_target("keyword", "بدون ثقب", country="DZ", market="dz"))

    def test_counts_are_per_country(self):
        db.add_target("keyword", "بدون ثقب", country="EG", market="global")
        db.add_target("keyword", "بدون ثقب", country="MA", market="global")
        for i in range(3):
            _foreign(f"eg{i}", "shop.eg", 20 + i)
        _foreign("ma0", "shop.ma", 4, country="MA", page_id="901")
        counts = {t["country"]: t["ads_count"] for t in db.list_competitors(market="global")}
        self.assertEqual(counts, {"EG": 3, "MA": 1})

    def test_foreign_products_get_states_and_filters(self):
        for i, d in enumerate([1, 2, 3, 3, 20]):        # 4 new ads this week -> scaling
            _foreign(f"s{i}", "scale.eg", d)
        _foreign("t0", "test.ma", 2, country="MA", page_id="901")   # 2 days -> testing
        # A dz product never shows up in the foreign view (and vice versa).
        db.save_ad(tc._ad("dz0", "dz.store", "منتج جزائري"), query="بدون ثقب", country="DZ")

        self.assertEqual(db.refresh_global_states(), 2)
        self.assertEqual(db.refresh_global_states(), 0)          # fresh: skipped
        cards = {c["store_domain"]: c["group"]["state"]
                 for c in db.get_ad_groups(limit=20, market="global")}
        self.assertEqual(set(cards), {"scale.eg", "test.ma"})
        self.assertEqual(cards["scale.eg"]["code"], "scaling")
        self.assertEqual(cards["test.ma"]["code"], "testing")

        eg = db.get_ad_groups(limit=20, market="global", country="EG")
        self.assertEqual([c["store_domain"] for c in eg], ["scale.eg"])
        strong = db.get_ad_groups(limit=20, market="global", states=["comeback", "scaling", "winner"])
        self.assertEqual([c["store_domain"] for c in strong], ["scale.eg"])
        self.assertEqual(db.count_ad_groups(market="global", states=["testing"]), 1)
        self.assertEqual(db.count_ads(market="global", country="EG"), 5)
        self.assertEqual(db.count_ads(market="global", keywords=["بدون ثقب"], country="MA"), 1)
        # The Algerian summary holds no foreign product.
        db.mark_groups_stale()
        db.rebuild_group_summary()
        keys = {r["product_key"] for r in db._query("SELECT product_key FROM product_groups")}
        self.assertEqual(len(keys), 1)


class GlobalKeywordApiTest(unittest.TestCase):
    def setUp(self):
        tc._clean()
        for t in ("targets", "user_targets", "jobs", "global_product_states"):
            db._execute(f"DELETE FROM {t}")
        db._global_states_at = None
        from werkzeug.security import generate_password_hash
        db.create_user("g@test.dz", generate_password_hash("pass-12345"), role="admin")
        import app as app_module
        self.c = app_module.app.test_client()
        self.c.post("/api/auth/login", json={"email": "g@test.dz", "password": "pass-12345"})

    def test_add_keyword_queues_a_scan_in_that_country(self):
        r = self.c.post("/api/global/targets", json={"kind": "keyword", "value": "  بدون   ثقب ", "country": "eg"})
        self.assertTrue(r.get_json()["ok"], r.get_json())
        tid = r.get_json()["target_id"]
        again = self.c.post("/api/global/targets", json={"kind": "keyword", "value": "بدون ثقب", "country": "EG"})
        self.assertEqual(again.status_code, 400)
        bad = self.c.post("/api/global/targets", json={"kind": "keyword", "value": "بدون ثقب", "country": "DZ"})
        self.assertEqual(bad.status_code, 400)

        self.assertTrue(self.c.post(f"/api/global/targets/{tid}/scan").get_json()["ok"])
        job = db._query_one("SELECT * FROM jobs WHERE target_id = ?", (tid,))
        self.assertEqual(job["country"], "EG")
        self.assertEqual(job["market"], "global")
        self.assertEqual(job["query"], "بدون ثقب")
        self.assertIn("country=EG", job["url"])
        self.assertIn('"بدون ثقب"', unquote(job["url"]))
        t = self.c.get("/api/global/targets").get_json()["targets"][0]
        self.assertEqual((t["type"], t["country"]), ("keyword", "EG"))

    def test_broad_keyword_scans_without_quotes(self):
        exact = self.c.post("/api/global/targets", json={"kind": "keyword", "value": "بدون خرم", "country": "EG"})
        broad = self.c.post("/api/global/targets", json={"kind": "keyword", "value": "بدون خرم",
                                                          "country": "EG", "match": "broad"})
        self.assertTrue(broad.get_json()["ok"], broad.get_json())
        bid = broad.get_json()["target_id"]
        self.assertNotEqual(exact.get_json()["target_id"], bid)
        again = self.c.post("/api/global/targets", json={"kind": "keyword", "value": "بدون خرم",
                                                          "country": "EG", "match": "broad"})
        self.assertEqual(again.status_code, 400)
        self.c.post(f"/api/global/targets/{bid}/scan")
        job = db._query_one("SELECT * FROM jobs WHERE target_id = ?", (bid,))
        self.assertIn("search_type=keyword_unordered", job["url"])
        self.assertNotIn('"', unquote(job["url"]))
        self.assertFalse(job["exact_phrase"])
        rows = {t["id"]: t for t in self.c.get("/api/global/targets").get_json()["targets"]}
        self.assertEqual(int(rows[bid]["exact_phrase"]), 0)
        self.assertIn("بحث واسع", rows[bid]["label"])

    def test_domain_targets_still_scan_all_countries(self):
        r = self.c.post("/api/global/targets", json={"value": "flolyeb.com"})
        tid = r.get_json()["target_id"]
        self.c.post(f"/api/global/targets/{tid}/scan")
        job = db._query_one("SELECT * FROM jobs WHERE target_id = ?", (tid,))
        self.assertEqual(job["country"], "ALL")

    def test_products_api_filters_and_states(self):
        for i, d in enumerate([1, 2, 3, 3, 20]):
            _foreign(f"s{i}", "scale.eg", d)
        _foreign("t0", "test.ma", 2, country="MA", page_id="901")
        d = self.c.get("/api/global/products?country=EG&state=comeback,scaling,winner").get_json()
        self.assertEqual(d["total"], 1)
        self.assertEqual(d["total_ads"], 5)
        self.assertEqual(d["products"][0]["group"]["state"]["code"], "scaling")
        d = self.c.get("/api/global/products?keyword=" + "بدون ثقب").get_json()
        self.assertEqual(d["total"], 2)
        strip = self.c.get("/api/global/products?state=testing").get_json()["state_counts"]
        self.assertEqual((strip["scaling"], strip["testing"], strip["all"]), (1, 1, 2))
        self.assertNotIn("state_counts", self.c.get("/api/global/products?offset=60").get_json())
        csv_text = self.c.get("/api/global/products.csv?country=MA").get_data().decode("utf-8-sig")
        self.assertIn("test.ma", csv_text)
        self.assertNotIn("scale.eg", csv_text)
        self.assertEqual(len(self.c.get("/api/global/countries").get_json()["countries"]) > 5, True)


if __name__ == "__main__":
    unittest.main()
