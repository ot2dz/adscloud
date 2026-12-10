# -*- coding: utf-8 -*-
"""Tested, stopped for an import, relaunched with the same ads = a won test.

Run with:  python -m unittest -v test_restock
"""
import unittest
from datetime import date

import test_competitor  # noqa: F401  — sets the test DB env before db is imported
import lifecycle

TODAY = date(2026, 12, 10)


def ad(start, days, active=0, stop=None, key="v:A"):
    return {"start_date": start, "days_active": days, "is_active": active,
            "stopped_at": stop, "creative_key": key}


class CreativeKeyTest(unittest.TestCase):
    def test_same_file_with_new_query_is_same_creative(self):
        a = lifecycle.creative_key("https://video.x.fbcdn.net/o1/v/t2/AQN9W.mp4?oh=1&oe=2")
        b = lifecycle.creative_key("https://video.y.fbcdn.net/o1/v/t2/AQN9W.mp4?oh=9")
        self.assertEqual(a, "v:AQN9W.mp4")
        self.assertEqual(a, b)

    def test_image_when_no_video(self):
        self.assertEqual(lifecycle.creative_key("", "https://s.fbcdn.net/a/123_n.jpg?x"), "i:123_n.jpg")
        self.assertEqual(lifecycle.creative_key("", ""), "")


class RestockTest(unittest.TestCase):
    def test_dream_box_case(self):
        ads = [ad("2026-11-16", 4, stop="2026-11-19", key=k) for k in ("v:A", "v:B", "v:C")]
        ads += [ad("2026-12-08", 3, active=1, key=k) for k in ("v:A", "v:B", "v:C")]
        r = lifecycle.restock(ads, TODAY)
        self.assertEqual(r["at"], "2026-12-08")
        self.assertEqual(r["gap_days"], 19)
        self.assertEqual(r["test_days"], 4)
        self.assertEqual(r["reused"], 3)

    def test_new_creatives_are_not_a_restock(self):
        ads = [ad("2026-11-16", 4, stop="2026-11-19", key="v:A"),
               ad("2026-12-08", 3, active=1, key="v:NEW")]
        self.assertEqual(lifecycle.restock(ads, TODAY), {})

    def test_long_first_run_is_not_a_test(self):
        ads = [ad("2026-10-01", 30, stop="2026-10-30"), ad("2026-11-20", 3, active=1)]
        self.assertEqual(lifecycle.restock(ads, TODAY), {})

    def test_short_or_too_long_pause(self):
        short = [ad("2026-11-16", 4, stop="2026-11-19"), ad("2026-11-23", 3, active=1)]
        long_ = [ad("2026-09-01", 4, stop="2026-09-04"), ad("2026-12-01", 3, active=1)]
        self.assertEqual(lifecycle.restock(short, TODAY), {})
        self.assertEqual(lifecycle.restock(long_, TODAY), {})

    def test_one_day_ad_is_a_rejection(self):
        ads = [ad("2026-11-16", 1, stop="2026-11-16"), ad("2026-12-01", 3, active=1)]
        self.assertEqual(lifecycle.restock(ads, TODAY), {})

    def test_past_restock_still_counts(self):
        ads = [ad("2026-08-01", 3, stop="2026-08-03"), ad("2026-08-15", 60, stop="2026-10-13")]
        self.assertEqual(lifecycle.restock(ads, TODAY)["at"], "2026-08-15")


class RestockDbTest(unittest.TestCase):
    def test_saved_ads_get_flag_and_filter(self):
        from db.core import Database
        import os
        db = Database()
        base = {"page_id": "9001", "page_name": "Restock Shop", "store_domain": "restockshop.dz",
                "link_url": "https://restockshop.dz/p/gutter", "body": "مصفاة المزاريب للبيع",
                "cta_text": "SHOP_NOW", "collation_count": 1}
        rows = [("r1", "2026-11-16", False, "2026-11-19"), ("r2", "2026-12-08", True, "")]
        for ad_id, start, active, stop in rows:
            db.save_ad(dict(base, ad_id=ad_id, start_date=start, is_active=active, stop_date=stop,
                            video_url="https://video.fbcdn.net/o1/v/AQgutter.mp4?oe=" + ad_id),
                       query="test-restock")
        keys = [r["product_key"] for r in db._query(
            "SELECT DISTINCT product_key FROM meta_ads WHERE store_domain = 'restockshop.dz'")]
        self.assertEqual(len(keys), 1)
        found = db.product_restocks(keys, TODAY)
        self.assertIn(keys[0], found)
        self.assertEqual(found[keys[0]]["reused"], 1)

    def test_backfill_fills_old_ads(self):
        from db.core import Database
        db = Database()
        conn = db._connect()
        conn.execute("UPDATE meta_ads SET creative_key = NULL")
        conn.commit()
        conn.close()
        self.assertGreater(db.backfill_creative_keys(batch=1), 0)
        self.assertEqual(db._query("SELECT ad_id FROM meta_ads WHERE creative_key IS NULL"), [])
        self.assertEqual(db.backfill_creative_keys(), 0)


if __name__ == "__main__":
    unittest.main()
