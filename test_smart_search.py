# -*- coding: utf-8 -*-
"""Product profiles (what a product is) and the smart search filters.

Run with:  python -m unittest -v test_smart_search
"""
import unittest

import test_competitor  # noqa: F401  — sets the test DB env before db is imported
import product_profile


class ParseTest(unittest.TestCase):
    def test_clean_answer(self):
        text = ('{"items":[{"id":"P1","t":"problem","p":"انسداد المجاري","b":"seasonal","s":"winter","price":2400},'
                '{"id":"P2","t":"fashion","p":"x","b":"trend","s":"none","price":"2.900"},'
                '{"id":"P3","t":"weird","b":"evergreen"}]}')
        a = product_profile.parse_answer(text, 3)
        self.assertEqual(a[1], {"ptype": "problem", "problem": "انسداد المجاري", "behavior": "seasonal",
                                "season": "winter", "price": 2400})
        self.assertEqual(a[2]["problem"], "")      # only problem products keep a problem
        self.assertEqual(a[2]["season"], "")
        self.assertNotIn(3, a)                     # unknown type dropped

    def test_cut_answer_keeps_complete_items(self):
        text = '{"items":[{"id":"P1","t":"beauty","p":"","b":"evergreen","s":"none","price":0},{"id":"P2","t":"pro'
        a = product_profile.parse_answer(text, 2)
        self.assertEqual(list(a), [1])

    def test_price_bounds(self):
        self.assertEqual(product_profile._price("50"), 0)
        self.assertEqual(product_profile._price("3500"), 3500)


class FilterTest(unittest.TestCase):
    def test_profile_filter_and_card(self):
        from db.core import Database
        db = Database()
        base = {"page_name": "Prof Shop", "store_domain": "profshop.dz", "cta_text": "SHOP_NOW",
                "collation_count": 1, "start_date": "2026-12-01", "is_active": True}
        db.save_ad(dict(base, ad_id="pf1", page_id="801", link_url="https://profshop.dz/p/drain",
                        body="مصفاة المجاري للبيع"), query="t")
        db.save_ad(dict(base, ad_id="pf2", page_id="802", link_url="https://profshop.dz/p/robe",
                        body="روبا شتوية للبيع"), query="t")
        k1 = db._query_one("SELECT product_key FROM meta_ads WHERE ad_id='pf1'")["product_key"]
        k2 = db._query_one("SELECT product_key FROM meta_ads WHERE ad_id='pf2'")["product_key"]
        db.save_profile(k1, {"ptype": "problem", "problem": "انسداد المجاري", "behavior": "evergreen",
                             "season": "", "price": 3200}, model="m")
        db.save_profile(k2, {"ptype": "fashion", "problem": "", "behavior": "seasonal",
                             "season": "winter", "price": 0}, model="m")
        rows = db.get_ad_groups(stores_only=True, store_domain="profshop.dz",
                                profile={"ptypes": ["problem"], "behaviors": ["evergreen"]})
        self.assertEqual([r["ad_id"] for r in rows], ["pf1"])
        self.assertEqual(rows[0]["group"]["profile"]["problem"], "انسداد المجاري")
        # The ad price fills an empty product price.
        self.assertEqual(db._query_one("SELECT price FROM product_prices WHERE product_key = ?",
                                       (k1,))["price"], 3200)
        self.assertEqual(db.count_ad_groups(stores_only=True, store_domain="profshop.dz", price_min=3000),
                         1)

    def test_failed_try_is_counted(self):
        from db.core import Database
        db = Database()
        db.save_profile("nokey-1", None)
        db.save_profile("nokey-1", None)
        self.assertEqual(db._query_one("SELECT tries FROM product_profiles WHERE product_key='nokey-1'")["tries"], 2)


class CleanFiltersTest(unittest.TestCase):
    def test_unknown_values_dropped(self):
        from web.smart_search import clean_filters
        f = clean_filters({"ptypes": ["problem", "magic"], "behaviors": "evergreen",
                           "states": ["restock", "x"], "price_min": "3000", "price_max": 1000,
                           "sort": "drop table", "active_only": "yes"})
        self.assertEqual(f["ptypes"], ["problem"])
        self.assertEqual(f["behaviors"], ["evergreen"])
        self.assertEqual(f["states"], ["restock"])
        self.assertEqual((f["price_min"], f["price_max"]), (1000, 3000))
        self.assertEqual(f["sort"], "hunter")
        self.assertFalse(f["active_only"])


if __name__ == "__main__":
    unittest.main()
