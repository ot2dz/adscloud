# -*- coding: utf-8 -*-
"""Card menu quick filter: ads of a page, a store, or both together.

Run with:  python -m unittest -v test_quick_filter
"""
import os
import tempfile
import unittest

_TMP_DIR = tempfile.mkdtemp(prefix="adscloud-quickfilter-")
os.environ["META_ADS_SQLITE"] = os.path.join(_TMP_DIR, "test.sqlite")
os.environ["DATABASE_URL"] = ""
os.environ.setdefault("ALLOW_INSECURE_SECRET_KEY", "1")
os.environ["SESSION_COOKIE_SECURE"] = "0"
os.environ["AUTO_SCHEDULE"] = "off"
os.environ["TELEGRAM_BOT"] = "off"

from db import db  # noqa: E402


def _ad(ad_id, page_id, store):
    return {"ad_id": ad_id, "page_name": "P" + page_id, "page_id": page_id, "start_date": "2026-11-20",
            "is_active": True, "link_url": f"https://{store}/products/p-{ad_id}",
            "store_domain": store, "body": f"منتج {ad_id}", "cta_text": "SHOP_NOW", "collation_count": 1}


class QuickFilterTest(unittest.TestCase):
    def setUp(self):
        for t in ("meta_ads", "ad_keywords", "ad_niches", "ad_events"):
            db._execute(f"DELETE FROM {t}")
        db.save_ad(_ad("a1", "700", "shop.dz"), query="x")    # page and store
        db.save_ad(_ad("a2", "700", "other.dz"), query="x")   # same page, other store
        db.save_ad(_ad("a3", "800", "shop.dz"), query="x")    # same store, other page
        db.save_ad(_ad("a4", "900", "far.dz"), query="x")     # unrelated

    def ids(self, **kw):
        return sorted(a["ad_id"] for a in db.get_ads(limit=50, stores_only=True, **kw))

    def test_page_store_and_both(self):
        self.assertEqual(self.ids(page_id="700"), ["a1", "a2"])
        self.assertEqual(self.ids(store_domain="shop.dz"), ["a1", "a3"])
        self.assertEqual(self.ids(page_id="700", store_domain="shop.dz"), ["a1", "a2", "a3"])
        self.assertEqual(db.count_ads(page_id="700", store_domain="shop.dz", stores_only=True), 3)


if __name__ == "__main__":
    unittest.main()
