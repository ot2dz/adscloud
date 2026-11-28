# -*- coding: utf-8 -*-
"""Status check repairs expired image/video links from Meta's fresh answer.

Run with:  python -m unittest -v test_media_refresh
"""
import os
import tempfile
import time
import unittest
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

_TMP_DIR = tempfile.mkdtemp(prefix="adscloud-media-")
os.environ["META_ADS_SQLITE"] = os.path.join(_TMP_DIR, "test.sqlite")
os.environ["DATABASE_URL"] = ""
os.environ.setdefault("ALLOW_INSECURE_SECRET_KEY", "1")
os.environ["SESSION_COOKIE_SECURE"] = "0"
os.environ["AUTO_SCHEDULE"] = "off"
os.environ["TELEGRAM_BOT"] = "off"

import status_check  # noqa: E402
from db import db  # noqa: E402


def _fb(name, expires_in):
    oe = format(int(time.time() + expires_in), "x")
    return f"https://scontent.xx.fbcdn.net/v/{name}?_nc_ht=x&oe={oe}"


OLD_IMG = _fb("old.jpg", -3600)        # expired an hour ago
OLD_VID = _fb("old.mp4", -3600)
NEW_IMG = _fb("new.jpg", 5 * 86400)
NEW_VID = _fb("new.mp4", 5 * 86400)


def _ad(ad_id, coll="", img=OLD_IMG, vid=OLD_VID):
    start = (datetime.now(timezone.utc) - timedelta(days=6)).date().isoformat()
    return {"ad_id": ad_id, "page_name": "Lamp Store", "page_id": "700", "start_date": start,
            "is_active": True, "link_url": f"https://shop.dz/products/lamp-{ad_id}",
            "store_domain": "shop.dz", "body": f"مصباح {ad_id}", "cta_text": "SHOP_NOW",
            "collation_count": 1, "collation_id": coll, "preview_image_url": img,
            "video_url": vid, "video_sd_url": vid}


def _meta(ad_id, coll="", img=NEW_IMG, vid=NEW_VID):
    return SimpleNamespace(ad_id=ad_id, page_id="700", collation_id=coll, link_url="", body="",
                           store_domain="shop.dz", preview_image_url=img, video_url=vid, video_sd_url=vid)


def _row(ad_id):
    return db._query_one("SELECT preview_image_url, video_url, video_sd_url FROM meta_ads WHERE ad_id = ?",
                         (ad_id,))


def _clean():
    for t in ("meta_ads", "ad_keywords", "ad_niches", "ad_events"):
        db._execute(f"DELETE FROM {t}")


def tearDownModule():
    _clean()


class LinkExpiredTest(unittest.TestCase):
    def test_expiry(self):
        self.assertTrue(status_check.link_expired(""))
        self.assertTrue(status_check.link_expired(OLD_IMG))
        self.assertTrue(status_check.link_expired(_fb("soon.jpg", 3600)))  # within the day margin
        self.assertFalse(status_check.link_expired(NEW_IMG))
        self.assertFalse(status_check.link_expired("https://cdn.example.com/a.jpg"))  # no oe: unknown
        self.assertFalse(status_check.link_expired("https://x.fbcdn.net/a.jpg?oe=zz"))


class FreshMediaTest(unittest.TestCase):
    def test_own_ad_always_refreshed_sibling_only_when_broken(self):
        ours = [{"ad_id": "a1", "collation_id": "c1", "preview_image_url": NEW_IMG, "video_url": ""},
                {"ad_id": "a2", "collation_id": "c1", "preview_image_url": OLD_IMG, "video_url": OLD_VID},
                {"ad_id": "a3", "collation_id": "c1", "preview_image_url": NEW_IMG, "video_url": ""},
                {"ad_id": "a4", "collation_id": "c9", "preview_image_url": OLD_IMG, "video_url": ""}]
        out = status_check.fresh_media(ours, [_meta("a1", "c1")])
        self.assertEqual(set(out), {"a1", "a2"})  # a3 still fine, a4 has no copy in the answer
        self.assertEqual(out["a2"]["video_url"], NEW_VID)

    def test_empty_meta_media_ignored(self):
        out = status_check.fresh_media([{"ad_id": "a1"}], [_meta("a1", img="", vid="")])
        self.assertEqual(out, {})


class RefreshDbTest(unittest.TestCase):
    def setUp(self):
        _clean()

    def test_writes_new_links_keeps_old_on_empty_and_counts_changes(self):
        db.save_ad(_ad("a1"), query="lamp", country="DZ")
        n = db.refresh_ad_media({"a1": {"preview_image_url": NEW_IMG, "video_url": "",
                                        "video_sd_url": "javascript:alert(1)"}})
        self.assertEqual(n, 1)
        r = _row("a1")
        self.assertEqual(r["preview_image_url"], NEW_IMG)
        self.assertEqual(r["video_url"], OLD_VID)     # empty keeps the stored one
        self.assertEqual(r["video_sd_url"], OLD_VID)  # non-web link refused
        # Same links again: nothing changes.
        self.assertEqual(db.refresh_ad_media({"a1": {"preview_image_url": NEW_IMG}}), 0)


class StatusRunRepairsTest(unittest.TestCase):
    def setUp(self):
        _clean()

    def test_check_repairs_expired_links(self):
        db.save_ad(_ad("a1", coll="c1"), query="lamp", country="DZ")
        db.save_ad(_ad("a2", coll="c1"), query="lamp", country="DZ")  # copy Meta does not show

        def fetch(page_ids, proxy=None, should_stop=None, max_results=None):
            return [_meta("a1", "c1")], True, 1

        stats, logs = {}, []
        res = status_check.run(db, progress=logs.append, should_stop=lambda: False,
                               proxy="http://127.0.0.1:3128", fetch=fetch, sleep=lambda s: None,
                               stats=stats, pages=["700"])
        self.assertEqual(res, "done")
        self.assertEqual(stats["media_fixed"], 2)
        for aid in ("a1", "a2"):
            r = _row(aid)
            self.assertEqual(r["preview_image_url"], NEW_IMG)
            self.assertEqual(r["video_url"], NEW_VID)
        self.assertTrue(any("جُدّد" in m for m in logs))


if __name__ == "__main__":
    unittest.main()
