# -*- coding: utf-8 -*-
"""Admin-to-admin personal data isolation:
Each admin keeps full access to market ads and admin tools, while tracked
competitors, winning products, saved folders, tracked sales stores, and
private competitor scrape jobs stay isolated per admin account. Only the
primary (oldest) admin may switch views via ?user_id= or manage the primary
admin account.

Run with:  python -m unittest -v test_admin_isolation
"""
import os
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

_TMP_DIR = tempfile.mkdtemp(prefix="adscloud-admin-iso-")
os.environ["META_ADS_SQLITE"] = os.path.join(_TMP_DIR, "test.sqlite")
os.environ["DATABASE_URL"] = ""
os.environ.setdefault("ALLOW_INSECURE_SECRET_KEY", "1")
os.environ["SESSION_COOKIE_SECURE"] = "0"
os.environ["AUTO_SCHEDULE"] = "off"
os.environ["TELEGRAM_BOT"] = "off"
os.environ["SCRAPE_ENABLED"] = "0"

from werkzeug.security import generate_password_hash  # noqa: E402

import app as app_module  # noqa: E402
from db import db  # noqa: E402


def _ad(ad_id, domain="market-shop.dz", page_id="901", body="منتج سوق عام"):
    start = (datetime.now(timezone.utc) - timedelta(days=5)).date().isoformat()
    return {
        "ad_id": ad_id,
        "page_name": "Market Shop",
        "page_id": page_id,
        "start_date": start,
        "is_active": True,
        "link_url": f"https://{domain}/products/p1",
        "store_domain": domain,
        "body": body,
        "cta_text": "SHOP_NOW",
        "collation_count": 2,
    }


def _clean():
    for t in (
        "meta_ads", "ad_keywords", "ad_niches", "ad_events",
        "winning_products", "user_targets", "user_pages", "targets",
        "jobs", "lf_stores", "lf_probes",
        "categories", "category_items", "users",
        "user_sessions", "auth_attempts", "security_events",
    ):
        try:
            db._execute(f"DELETE FROM {t}")
        except Exception:
            pass


def tearDownModule():
    _clean()


class AdminIsolationTest(unittest.TestCase):
    def setUp(self):
        _clean()
        app_module.app.config["TESTING"] = True
        db.save_ad(_ad("m1"), query="market", country="DZ")
        self.admin1_id = db.create_user(
            "owner@adscloud.dz", generate_password_hash("StrongPass123!"), role="admin", is_active=1
        )
        self.admin2_id = db.create_user(
            "friend@adscloud.dz", generate_password_hash("StrongPass123!"), role="admin", is_active=1
        )
        self.c1 = self._login("owner@adscloud.dz")
        self.c2 = self._login("friend@adscloud.dz")

    def _login(self, email):
        c = app_module.app.test_client()
        r = c.post("/api/auth/login", json={"email": email, "password": "StrongPass123!"})
        self.assertEqual(r.status_code, 200)
        return c

    def test_both_admins_see_full_market_ads(self):
        r1 = self.c1.get("/api/ads").get_json()
        r2 = self.c2.get("/api/ads").get_json()
        self.assertEqual(r1["total"], 1)
        self.assertEqual(r2["total"], 1)

    def test_primary_admin_flag_and_account_protection(self):
        me1 = self.c1.get("/api/auth/me").get_json()["user"]
        me2 = self.c2.get("/api/auth/me").get_json()["user"]
        self.assertTrue(me1["is_primary_admin"])
        self.assertFalse(me2["is_primary_admin"])

        # Secondary admin cannot disable, demote, sign-out, or delete primary admin
        self.assertEqual(self.c2.post(f"/api/admin/users/{self.admin1_id}/toggle-status").status_code, 403)
        self.assertEqual(self.c2.post(f"/api/admin/users/{self.admin1_id}/role", json={"role": "user"}).status_code, 403)
        self.assertEqual(self.c2.post(f"/api/admin/users/{self.admin1_id}/sign-out").status_code, 403)
        self.assertEqual(self.c2.delete(f"/api/admin/users/{self.admin1_id}").status_code, 403)

    def test_competitors_isolated_between_admins(self):
        r = self.c1.post("/api/targets", json={
            "type": "domain", "target_value": "secret-competitor.dz",
            "label": "My Secret Competitor", "skip_initial_scan": True,
        })
        self.assertEqual(r.status_code, 200)
        tid1 = r.get_json()["target_id"]

        # Admin 1 sees their competitor
        t1 = self.c1.get("/api/targets").get_json()["targets"]
        self.assertEqual(len(t1), 1)
        self.assertEqual(t1[0]["target_value"], "secret-competitor.dz")

        # Admin 2 does NOT see Admin 1's competitor (even with ?user_id= spoofing)
        self.assertEqual(self.c2.get("/api/targets").get_json()["targets"], [])
        self.assertEqual(self.c2.get(f"/api/targets?user_id={self.admin1_id}").get_json()["targets"], [])
        self.assertEqual(self.c2.delete(f"/api/targets/{tid1}").status_code, 404)
        self.assertEqual(self.c2.post(f"/api/targets/{tid1}/scan").status_code, 404)

        # Admin 2 adds their own competitor; Admin 1 does not see it by default
        r2 = self.c2.post("/api/targets", json={
            "type": "domain", "target_value": "friend-comp.dz",
            "label": "Friend Competitor", "skip_initial_scan": True,
        })
        self.assertEqual(r2.status_code, 200)
        t2 = self.c2.get("/api/targets").get_json()["targets"]
        self.assertEqual([t["target_value"] for t in t2], ["friend-comp.dz"])
        t1_after = self.c1.get("/api/targets").get_json()["targets"]
        self.assertEqual([t["target_value"] for t in t1_after], ["secret-competitor.dz"])

    def test_winning_and_saved_isolated_between_admins(self):
        wid = self.c1.post("/api/winning", json={"ad_id": "m1"}).get_json()["product"]["id"]
        self.assertEqual(len(self.c1.get("/api/winning").get_json()["products"]), 1)

        # Admin 2 sees empty winning list & cannot modify/delete Admin 1's saved product
        self.assertEqual(self.c2.get("/api/winning").get_json()["products"], [])
        self.assertEqual(self.c2.get(f"/api/winning?user_id={self.admin1_id}").get_json()["products"], [])
        self.assertEqual(self.c2.delete(f"/api/winning/{wid}").status_code, 404)
        self.assertEqual(self.c2.patch(f"/api/winning/{wid}", json={"notes": "hack"}).status_code, 404)

        # Saved overview also isolated
        ov2 = self.c2.get("/api/saved/overview").get_json()
        self.assertEqual(ov2.get("products", []), [])
        self.assertEqual(ov2.get("targets", []), [])

    def test_sales_stores_isolated_between_admins(self):
        fake_det = {
            "host": "owner-store.myecomsite.net",
            "url": "https://owner-store.myecomsite.net/P",
            "account_id": "89823",
            "account_uid": "acc_X",
            "account_name": "Owner Store",
            "funnel_id": "fun_1",
            "currency": "DZD",
        }
        with patch("web.sales.sales_tracker.detect", return_value=fake_det), \
             patch("web.sales._start_probe", return_value=True):
            r = self.c1.post("/api/sales/stores", json={"url": "https://owner-store.myecomsite.net/P"})
        self.assertEqual(r.status_code, 200, r.get_data(as_text=True))
        sid = r.get_json()["store"]["id"]

        self.assertEqual(len(self.c1.get("/api/sales/overview").get_json()["stores"]), 1)
        self.assertEqual(self.c2.get("/api/sales/overview").get_json()["stores"], [])
        self.assertEqual(self.c2.delete(f"/api/sales/stores/{sid}").status_code, 404)

    def test_jobs_hide_owner_private_competitor_jobs_from_secondary_admin(self):
        tid1 = self.c1.post("/api/targets", json={
            "type": "domain", "target_value": "hidden-target.dz",
            "label": "Hidden", "skip_initial_scan": True,
        }).get_json()["target_id"]

        # Create one private competitor job for Admin 1 and one market-wide job
        priv_job_id = db.create_job(
            query="hidden-target.dz", url="https://www.facebook.com/ads/library/?q=hidden-target.dz",
            country="DZ", stores_only=True, source="manual_target", target_id=tid1,
        )
        pub_job_id = db.create_job(
            query="market-scan", url="https://www.facebook.com/ads/library/?q=market",
            country="DZ", stores_only=True, source="manual", target_id=None,
        )

        j1 = self.c1.get("/api/jobs").get_json()
        j2 = self.c2.get("/api/jobs").get_json()

        ids1 = {j["id"] for j in (j1["waiting"] + j1["running"] + j1["history"]["jobs"])}
        ids2 = {j["id"] for j in (j2["waiting"] + j2["running"] + j2["history"]["jobs"])}

        self.assertIn(priv_job_id, ids1)
        self.assertIn(pub_job_id, ids1)
        self.assertIn(pub_job_id, ids2)
        self.assertNotIn(priv_job_id, ids2)


if __name__ == "__main__":
    unittest.main()
