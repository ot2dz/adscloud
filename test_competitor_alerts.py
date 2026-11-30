# -*- coding: utf-8 -*-
"""Telegram alerts when a followed competitor launches, stops or brings
back ads.

Run with:  python -m unittest -v test_competitor_alerts
"""
import os
import tempfile
import unittest
from datetime import datetime, timedelta, timezone

_TMP_DIR = tempfile.mkdtemp(prefix="adscloud-compalerts-")
os.environ["META_ADS_SQLITE"] = os.path.join(_TMP_DIR, "test.sqlite")
os.environ["DATABASE_URL"] = ""
os.environ.setdefault("ALLOW_INSECURE_SECRET_KEY", "1")
os.environ["SESSION_COOKIE_SECURE"] = "0"
os.environ["AUTO_SCHEDULE"] = "off"
os.environ["TELEGRAM_BOT"] = "off"

import competitor_alerts  # noqa: E402
from db import db  # noqa: E402


def _ad(ad_id, page_id="700", active=True, days_ago=1, store="shop.dz", link=None):
    start = (datetime.now(timezone.utc) - timedelta(days=days_ago)).date().isoformat()
    return {"ad_id": ad_id, "page_name": "Lamp Store", "page_id": page_id, "start_date": start,
            "is_active": active, "link_url": link or f"https://{store}/products/p-{ad_id}",
            "store_domain": store, "body": f"منتج رائع {ad_id}", "cta_text": "SHOP_NOW",
            "collation_count": 1}


def _clean():
    for t in ("meta_ads", "ad_keywords", "ad_niches", "ad_events", "targets", "user_targets",
              "users", "settings", "winning_products", "user_pages"):
        db._execute(f"DELETE FROM {t}")


def tearDownModule():
    _clean()


class CompetitorAlertTest(unittest.TestCase):
    def setUp(self):
        _clean()
        self.admin = db.create_user("boss@test.localhost", "x", role="admin")
        db.set_setting("telegram_token", "t")
        db.set_setting("telegram_chat_id", "c")
        self.sent = []

    def _send(self, token, chat, text):
        self.sent.append(text)
        return True

    def _run(self):
        return competitor_alerts.notify_new_events(db, send=self._send)

    def test_launch_stop_resume_for_followed_page(self):
        db.add_user_target(self.admin, "page", "700", label="Lamp Store")
        db.save_ad(_ad("old1"), query="x")
        self.assertEqual(self._run(), 0)             # first run only sets the watermark

        db.save_ad(_ad("n1"), query="x")             # launch
        db.save_ad(_ad("old1", active=False), query="x")  # stop
        self.assertEqual(self._run(), 1)
        msg = self.sent[-1]
        self.assertIn("Lamp Store", msg)
        self.assertIn("أطلق <b>1</b>", msg)
        self.assertIn("أوقف <b>1</b>", msg)
        self.assertIn("/?page_id=700", msg)

        db.save_ad(_ad("old1", active=True), query="x")  # comes back
        self.assertEqual(self._run(), 1)
        self.assertIn("أعاد تشغيل <b>1</b>", self.sent[-1])
        self.assertEqual(self._run(), 0)             # nothing new: no repeat

    def test_old_ads_found_late_are_not_launches(self):
        db.add_user_target(self.admin, "page", "700")
        self._run()
        for i in range(5):
            db.save_ad(_ad(f"h{i}", days_ago=40), query="x")
        self.assertEqual(self._run(), 0)
        self.assertEqual(self.sent, [])

    def test_store_competitor_and_unfollowed_pages(self):
        db.add_user_target(self.admin, "domain", "Shop.dz")
        self._run()
        db.save_ad(_ad("s1", page_id="900"), query="x")             # same store, other page
        db.save_ad(_ad("z1", page_id="901", store="other.dz"), query="x")  # not followed
        self.assertEqual(self._run(), 1)
        self.assertIn("(متجر)", self.sent[-1])
        self.assertNotIn("z1", self.sent[-1])

    def test_only_admin_competitors_and_paused_ones_skipped(self):
        uid = db.create_user("user@test.localhost", "x", role="user")
        db.add_user_target(uid, "page", "700")
        self._run()
        db.save_ad(_ad("n1"), query="x")
        self.assertEqual(self._run(), 0)

        tid, _ = db.add_user_target(self.admin, "page", "700")
        db._execute("UPDATE user_targets SET enabled = 0 WHERE user_id = ? AND target_id = ?",
                    (self.admin, tid))
        db.save_ad(_ad("n2"), query="x")
        self.assertEqual(self._run(), 0)
        self.assertEqual(db.alert_competitors(), [])

    def test_send_failure_keeps_events(self):
        db.add_user_target(self.admin, "page", "700")
        self._run()
        db.save_ad(_ad("n1"), query="x")
        self.assertEqual(competitor_alerts.notify_new_events(db, send=lambda *a: False), 0)
        self.assertEqual(self._run(), 1)

    def test_page_competitor_holding_a_store_host_matches_by_store(self):
        db.add_user_target(self.admin, "page", "www.Shop.dz", label="Shop")
        self.assertEqual([(c["type"], c["value"]) for c in db.alert_competitors()], [("domain", "shop.dz")])
        self.assertEqual(db.watched_pages(), [])
        self._run()
        db.save_ad(_ad("n1", page_id="900"), query="x")
        self.assertEqual(self._run(), 1)
        self.assertIn("Shop", self.sent[-1])

    def test_backfilled_history_is_not_sent(self):
        db.add_user_target(self.admin, "page", "700")
        self._run()
        db.save_ad(_ad("n1"), query="x")
        db._execute("UPDATE ad_events SET detail = '{\"backfilled\": true}'")
        self.assertEqual(self._run(), 0)
        self.assertEqual(self.sent, [])

    def test_sends_are_logged_and_test_message(self):
        import notify
        db.add_user_target(self.admin, "page", "700", label="Lamp Store")
        self.assertIn("لم يتغيّر شيء", competitor_alerts.test_message(db))
        self._run()
        db.save_ad(_ad("n1"), query="x")
        self._run()
        log = notify.alert_log(db)
        self.assertEqual((log[0]["kind"], log[0]["ok"]), ("competitor", True))
        self.assertIn("Lamp Store", log[0]["title"])
        msg = competitor_alerts.test_message(db)
        self.assertIn("🧪", msg)
        self.assertIn("أطلق <b>1</b>", msg)

    def test_watched_pages_include_page_competitors(self):
        db.add_user_target(self.admin, "page", "700")
        db.add_user_target(self.admin, "domain", "shop.dz")
        self.assertEqual(db.watched_pages(), ["700"])


if __name__ == "__main__":
    unittest.main()
