# -*- coding: utf-8 -*-
"""Foreign products vs the Algerian bank (dz_match.py): AI naming, counts,
opportunity sort and filter, Telegram alerts, saved foreign products.

Run with:  python -m unittest -v test_dz_match
"""
import unittest
from unittest import mock

import test_competitor as tc  # sets the test DB env before db is imported
from db import db
import dz_match


def _foreign(ad_id, domain, days_ago, body, country="EG", page_id="900"):
    ad = tc._ad(ad_id, domain, body, days_ago=days_ago, page_id=page_id)
    ad["market"] = "global"
    return db.save_ad(ad, query="kw", country=country, market="global")


def _dz(ad_id, domain, body, page_id="100"):
    return db.save_ad(tc._ad(ad_id, domain, body, page_id=page_id), query="kw", country="DZ")


class DzMatchTest(unittest.TestCase):
    def setUp(self):
        tc._clean()
        for t in ("global_product_states", "global_dz_match", "global_alerts", "winning_products", "users"):
            db._execute(f"DELETE FROM {t}")
        db._global_states_at = None
        db.set_setting(dz_match.SEEDED_KEY, "")
        # Strong in Egypt (scaling), not sold in Algeria.
        for i, d in enumerate([1, 2, 3, 3, 20]):
            _foreign(f"rack{i}", "racks.eg", d, f"رف حمام من غير شنيور لزق قوي نسخة {i}")
        # Strong in Egypt, already sold by two Algerian stores.
        for i, d in enumerate([1, 2, 2, 4]):
            _foreign(f"mop{i}", "mops.eg", d, f"ممسحة دوارة سحرية للتنضيف نسخة {i}", page_id="901")
        _dz("dz1", "shop1.dz", "ممسحة دوارة بالدلو توصيل 58 ولاية", page_id="101")
        _dz("dz2", "shop2.dz", "Serpillière rotative ممسحة دوارة", page_id="102")
        db.refresh_global_states(force=True)
        self.keys = {r["store_domain"]: r["product_key"] for r in
                     db._query("SELECT DISTINCT store_domain, product_key FROM meta_ads WHERE market = 'global'")}

    def _name_all(self):
        answers = {"racks.eg": ("رف حمام لاصق", ["رف حمام", "étagère salle de bain", "sans perçage"]),
                   "mops.eg": ("ممسحة دوارة", ["ممسحة دوارة", "serpillière rotative"])}

        def fake_ask(ai, messages, count):
            text = messages[1]["content"]
            out = {}
            for i in range(1, count + 1):
                block = text.split(f"[P{i}]")[1].split("[P")[0]
                for store, ans in answers.items():
                    if store in block:
                        out[i] = ans
            return out
        with mock.patch.object(dz_match, "_ask", fake_ask):
            return dz_match.name_batch(db, ai={"conf": {}, "chain": ["x"]})

    def test_parse_answer_and_clean_terms(self):
        got = dz_match.parse_answer(
            '{"items":[{"id":"P1","name":"رف حمام","terms":["رف حمام","توصيل","ab","رف حمام","sans perçage"]},'
            '{"id":"P9","name":"x","terms":["outside"]}]}', 2)
        self.assertEqual(got, {1: ("رف حمام", ["رف حمام", "sans perçage"])})
        self.assertEqual(dz_match.parse_answer("not json", 1), {})

    def test_naming_counts_algerian_stores(self):
        self.assertEqual(self._name_all(), 2)
        m = db.dz_match_for(list(self.keys.values()))
        self.assertEqual(m[self.keys["racks.eg"]]["stores"], 0)
        self.assertEqual(m[self.keys["mops.eg"]]["stores"], 2)
        self.assertEqual(sorted(m[self.keys["mops.eg"]]["examples"]), ["shop1.dz", "shop2.dz"])
        self.assertEqual(db.dz_match_pending(), [])          # nothing left to name
        # A new Algerian seller shows up in the next daily recount.
        _dz("dz3", "shop3.dz", "رف حمام بدون ثقب", page_id="103")
        db._execute("UPDATE global_dz_match SET counted_at = '2000-01-01'")
        self.assertEqual(dz_match.recount(db), 2)
        self.assertEqual(db.dz_match_for([self.keys["racks.eg"]])[self.keys["racks.eg"]]["stores"], 1)

    def test_failed_naming_is_retried_then_left(self):
        with mock.patch.object(dz_match, "_ask", return_value={}):
            for _ in range(3):
                dz_match.name_batch(db, ai={"conf": {}, "chain": ["x"]})
        self.assertEqual(db.dz_match_pending(), [])
        self.assertTrue(db.dz_match_for([self.keys["racks.eg"]])[self.keys["racks.eg"]]["failed"])

    def test_opportunity_sort_and_filter(self):
        self._name_all()
        first = db.get_ad_groups(limit=5, market="global", sort_by="opportunity")
        self.assertEqual(first[0]["store_domain"], "racks.eg")
        none = db.get_ad_groups(limit=5, market="global", dz_presence="none")
        self.assertEqual([c["store_domain"] for c in none], ["racks.eg"])
        self.assertEqual(db.count_ad_groups(market="global", dz_presence="few"), 1)
        self.assertEqual(db.count_ads(market="global", dz_presence="few"), 4)

    def test_alerts_seed_first_then_send_new_ones(self):
        self._name_all()
        sent = []
        self.assertEqual(dz_match.notify(db, send=lambda t: sent.append(t) or True), 0)
        self.assertEqual(sent, [])                           # first run: remember only
        # A new foreign product starts scaling.
        for i, d in enumerate([1, 1, 2, 3]):
            _foreign(f"lamp{i}", "lamps.sa", d, f"إضاءة لاصقة للخزانة بالحركة {i}", country="SA", page_id="902")
        db.refresh_global_states(force=True)
        self.assertEqual(dz_match.notify(db, send=lambda t: sent.append(t) or True), 1)
        self.assertIn("lamps.sa", sent[0])
        self.assertIn("🇸🇦", sent[0])
        self.assertEqual(dz_match.notify(db, send=lambda t: sent.append(t) or True), 0)   # once only

    def test_message_shows_algeria_status(self):
        text = dz_match.build_message([
            {"state": "scaling", "country": "EG", "store_domain": "racks.eg", "ads": 5,
             "dz": {"name": "رف حمام", "stores": 0}},
            {"state": "comeback", "country": "MA", "store_domain": "x.ma", "ads": 2,
             "dz": {"name": "ممسحة", "stores": 3, "examples": ["a.dz"]}}])
        self.assertIn("غير موجود في الجزائر", text)
        self.assertIn("موجود عند 3 متجر", text)
        self.assertIn("🇪🇬", text)

    def test_saved_foreign_product_is_not_checked_in_algeria(self):
        from werkzeug.security import generate_password_hash
        db.create_user("w@test.dz", generate_password_hash("pass-12345"), role="admin")
        uid = db._query_one("SELECT id FROM users WHERE email = 'w@test.dz'")["id"]
        self.assertTrue(db.add_winning_product(uid, "rack0"))
        self.assertTrue(db.add_winning_product(uid, "dz1"))
        self.assertEqual(db.winning_pages(), ["101"])

    def test_products_api_carries_algeria_status(self):
        self._name_all()
        from werkzeug.security import generate_password_hash
        db.create_user("g@test.dz", generate_password_hash("pass-12345"), role="admin")
        import app as app_module
        c = app_module.app.test_client()
        c.post("/api/auth/login", json={"email": "g@test.dz", "password": "pass-12345"})
        d = c.get("/api/global/products?sort=opportunity").get_json()
        self.assertEqual(d["products"][0]["dz"]["stores"], 0)
        self.assertEqual(d["state_counts"]["opportunity"], 1)
        d = c.get("/api/global/products?dz=many").get_json()
        self.assertEqual(d["total"], 0)
        csv_text = c.get("/api/global/products.csv?dz=none").get_data().decode("utf-8-sig")
        self.assertIn("racks.eg", csv_text)
        self.assertNotIn("mops.eg", csv_text)


if __name__ == "__main__":
    unittest.main()
