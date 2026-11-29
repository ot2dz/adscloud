# -*- coding: utf-8 -*-
"""Each ad records which scan first found it (found_via) and keeps it.

Run with:  python -m unittest -v test_found_via
"""
import os
import tempfile
import unittest
from datetime import datetime, timedelta, timezone

_TMP_DIR = tempfile.mkdtemp(prefix="adscloud-foundvia-")
os.environ["META_ADS_SQLITE"] = os.path.join(_TMP_DIR, "test.sqlite")
os.environ["DATABASE_URL"] = ""
os.environ.setdefault("ALLOW_INSECURE_SECRET_KEY", "1")
os.environ["SESSION_COOKIE_SECURE"] = "0"
os.environ["AUTO_SCHEDULE"] = "off"
os.environ["TELEGRAM_BOT"] = "off"

import ad_source  # noqa: E402
from db import db  # noqa: E402


def _ad(ad_id):
    start = (datetime.now(timezone.utc) - timedelta(days=3)).date().isoformat()
    return {"ad_id": ad_id, "page_name": "Shop", "page_id": "700", "start_date": start, "is_active": True,
            "link_url": f"https://shop.dz/products/p-{ad_id}", "store_domain": "shop.dz",
            "body": f"منتج {ad_id}", "cta_text": "SHOP_NOW", "collation_count": 1}


def _fv(ad_id):
    r = db._query_one("SELECT found_via, found_job_id FROM meta_ads WHERE ad_id = ?", (ad_id,))
    return r["found_via"], r["found_job_id"]


def _clean():
    for t in ("meta_ads", "ad_keywords", "ad_niches", "ad_events"):
        db._execute(f"DELETE FROM {t}")


def tearDownModule():
    _clean()


class ForJobTest(unittest.TestCase):
    def test_codes(self):
        f = ad_source.for_job
        self.assertEqual(f({"mode": "month_days", "source": "daily_rescan"}), "market_daily")
        self.assertEqual(f({"mode": "month_days", "source": "manual"}), "market")
        self.assertEqual(f({"mode": "page_expand", "source": "page_expand"}), "expand")
        self.assertEqual(f({"mode": "status_check", "source": "daily"}), "check")
        self.assertEqual(f({"mode": "winning_check", "source": "schedule"}), "winning")
        self.assertEqual(f({"mode": "", "source": "manual"}), "search")
        self.assertEqual(f({"mode": "", "source": "manual_target"}), "search")
        self.assertEqual(f({"mode": "", "source": "schedule"}), "target")
        self.assertEqual(f(None), "unknown")


class SaveTest(unittest.TestCase):
    def setUp(self):
        _clean()

    def test_first_source_kept_on_later_saves(self):
        db.save_ad(_ad("a1"), query="مصباح", found_via="search", found_job_id=12)
        db.save_ad(_ad("a1"), query="🔁 توسيع الصفحات", found_via="expand", found_job_id=40)
        self.assertEqual(_fv("a1"), ("search", 12))

    def test_extension_tag_and_bad_code(self):
        db.save_ad(_ad("e1"), query="chrome_extension")
        db.save_ad(_ad("e2"), query="page:123")
        db.save_ad(_ad("x1"), query="kw", found_via="nonsense")
        self.assertEqual(_fv("e1")[0], "extension")
        self.assertEqual(_fv("e2")[0], "extension")
        self.assertEqual(_fv("x1")[0], "unknown")

    def test_filter(self):
        db.save_ad(_ad("a1"), query="kw", found_via="search")
        db.save_ad(_ad("a2"), query="كل إعلانات السوق (متاجر فقط)", found_via="market_daily")
        ids = [r["ad_id"] for r in db.get_ads(found_via="market_daily", stores_only=True)]
        self.assertEqual(ids, ["a2"])
        self.assertEqual(db.count_ads(found_via="search", stores_only=True), 1)
        groups = db.get_ad_groups(found_via="search", stores_only=True)
        self.assertEqual([g["ad_id"] for g in groups], ["a1"])


class BackfillTest(unittest.TestCase):
    def setUp(self):
        _clean()

    def test_old_ads_get_source_from_first_tag(self):
        db.save_ad(_ad("m1"), query="كل إعلانات السوق (متاجر فقط)", found_via="market")
        db.save_ad(_ad("x1"), query="🔁 توسيع الصفحات", found_via="expand")
        db.save_ad(_ad("s1"), query="زعفران", found_via="search")
        db.save_ad(_ad("t1"), query="shop.dz", target_id=5, found_via="target")
        db.save_ad(_ad("c1"), query="", found_via="check")
        # A check-found ad later tagged by page expansion stays a check find.
        db.save_ad(_ad("c2"), query="", found_via="check")
        db._execute("UPDATE meta_ads SET first_seen = '2026-11-01T00:00:00+00:00' WHERE ad_id = 'c2'")
        db.save_ad(_ad("c2"), query="🔁 توسيع الصفحات", found_via="expand")
        db._execute("UPDATE meta_ads SET found_via = NULL, found_job_id = NULL")

        conn = db._connect()
        try:
            db._backfill_found_via(conn.cursor(), conn)
        finally:
            conn.close()
        got = {a: _fv(a)[0] for a in ("m1", "x1", "s1", "t1", "c1", "c2")}
        self.assertEqual(got, {"m1": "market", "x1": "expand", "s1": "search", "t1": "target",
                               "c1": "check", "c2": "check"})


if __name__ == "__main__":
    unittest.main()
