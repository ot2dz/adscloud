# -*- coding: utf-8 -*-
"""Security rules: secrets, roles, shared data, SSRF, login throttling.

Run with:  python -m unittest -v test_security
"""
import os
import socket
import unittest
import urllib.error
from unittest import mock

import test_competitor as tc  # sets the test DB env before db is imported
from db import db
import app as webapp
import price_fetch
import url_guard
from web import ads as web_ads
from web import common
from werkzeug.security import generate_password_hash

PW = "pass-12345"


class SecurityTest(unittest.TestCase):
    def setUp(self):
        tc._clean()
        for t in ("targets", "user_targets", "tracked_pages", "auth_attempts", "api_tokens", "jobs"):
            db._execute(f"DELETE FROM {t}")
        webapp.app.config["SESSION_COOKIE_SECURE"] = False
        for name, role in (("boss", "admin"), ("joe", "user")):
            db.create_user(f"{name}@test.dz", generate_password_hash(PW), role=role)
        self.joe = db.get_user_by_email("joe@test.dz")

    def tearDown(self):
        for k in ("meta_ads_proxy", "telegram_token", "status_check_proxy"):
            db.set_setting(k, "")

    def login(self, name, ip="5.5.5.5", pw=PW):
        c = webapp.app.test_client()
        r = c.post("/api/auth/login", json={"email": f"{name}@test.dz", "password": pw},
                   headers={"X-Forwarded-For": ip})
        return c, r.status_code

    def ext(self, name="joe"):
        u = db.get_user_by_email(f"{name}@test.dz")
        return {"X-Ingest-Token": db.create_api_token(u["id"])}

    def test_settings_never_return_secrets(self):
        db.set_setting("meta_ads_proxy", "h.example:1:u:S3CRET")
        db.set_setting("telegram_token", "123:S3CRET")
        c, _ = self.login("boss")
        r = c.get("/api/settings")
        self.assertNotIn("S3CRET", r.get_data(as_text=True))
        self.assertTrue(r.json["has_meta_ads_proxy"])
        c.post("/api/settings", json={"meta_ads_proxy": "", "telegram_token": "-"})
        self.assertIn("S3CRET", db.get_settings()["meta_ads_proxy"])  # empty keeps
        self.assertEqual(db.get_settings()["telegram_token"], "")      # "-" erases

    def test_egress_is_admin_only(self):
        c, code = self.login("joe")
        self.assertEqual(code, 200)
        self.assertEqual(c.get("/api/egress-ip").status_code, 403)
        self.assertEqual(c.post("/api/egress-ip/rotate").status_code, 403)

    def test_status_hides_logs_from_users(self):
        with mock.patch.dict(webapp.manager.state, {"log": ["IP 9.9.9.9"], "error": "proxy x"}):
            self.assertNotIn("9.9.9.9", self.login("joe")[0].get("/api/status").get_data(as_text=True))
            self.assertIn("9.9.9.9", self.login("boss")[0].get("/api/status").get_data(as_text=True))

    def test_extension_rejects_script_ids(self):
        c = webapp.app.test_client()
        for bad in ("1');alert(1)//", "abc", "<b>"):
            r = c.post("/api/v1/ads", json={"facebook_ad_id": bad}, headers=self.ext())
            self.assertEqual(r.status_code, 400)
            r = c.post("/api/v1/pages/track", json={"facebook_page_id": bad}, headers=self.ext())
            self.assertEqual(r.status_code, 400)

    def test_user_cannot_rewrite_shared_rows(self):
        db.save_ad(tc._ad("1234567890", "a.youcan.store", "نص أصلي"), query="", country="DZ")
        db.upsert_tracked_page("7654321", page_name="الأصل")
        c = webapp.app.test_client()
        body = {"facebook_ad_id": "1234567890", "ad_text": "نص مزور", "cta": "SHOP_NOW",
                "landing_url": "https://evil.example/p"}
        self.assertEqual(c.post("/api/v1/ads", json=body, headers=self.ext()).status_code, 200)
        self.assertEqual(db._query_one("SELECT body FROM meta_ads WHERE ad_id='1234567890'")["body"], "نص أصلي")
        c.post("/api/v1/pages/track", json={"facebook_page_id": "7654321", "page_name": "مزور"}, headers=self.ext())
        self.assertEqual(db._query_one("SELECT page_name FROM tracked_pages WHERE page_id='7654321'")["page_name"], "الأصل")
        body["facebook_ad_id"] = "9999999999"  # adding a new ad still works
        self.assertTrue(c.post("/api/v1/ads", json=body, headers=self.ext()).json["data"]["is_new"])

    def test_limits(self):
        c, _ = self.login("joe")
        with mock.patch.object(common, "MAX_TARGETS_PER_USER", 1), mock.patch.object(common, "SCANS_PER_HOUR", 1):
            r = c.post("/api/targets", json={"type": "keyword", "target_value": "a1"})
            self.assertEqual(r.status_code, 200)
            self.assertEqual(c.post("/api/targets", json={"type": "keyword", "target_value": "a2"}).status_code, 429)
            db._execute("DELETE FROM jobs")
            self.assertEqual(c.post(f"/api/targets/{r.json['target_id']}/scan").status_code, 429)
            self.assertEqual(c.post("/api/targets/scan-all").json["enqueued"], 0)
            self.assertEqual(c.post("/api/v1/pages/track", json={"facebook_page_id": "555666"},
                                    headers=self.ext()).status_code, 429)

    def test_stranger_cannot_lock_the_owner_out(self):
        self.assertEqual(self.login("boss", ip="1.1.1.1")[1], 200)
        for _ in range(6):
            last = self.login("boss", ip="6.6.6.6", pw="wrong")[1]
        self.assertEqual(last, 429)
        self.assertEqual(self.login("boss", ip="1.1.1.1")[1], 200)
        for i in range(40):
            last = self.login("boss", ip=f"7.7.7.{i}", pw="wrong")[1]
        self.assertEqual(last, 429)                                   # spread guessing is capped
        self.assertEqual(self.login("boss", ip="1.1.1.1")[1], 200)    # known address still enters

    def test_spoofed_forwarded_hop_is_ignored(self):
        for i in range(6):
            last = self.login("boss", ip=f"8.8.8.{i}, 6.6.6.6", pw="wrong")[1]
        self.assertEqual(last, 429)

    def test_video_rules(self):
        self.assertEqual(webapp.app.test_client().get("/api/video?u=https://x.fbcdn.net/a").status_code, 401)
        for bad in ("http://x.fbcdn.net/a", "https://l.facebook.com/l.php", "https://x.fbcdn.net:8443/a",
                    "https://u@x.fbcdn.net/a", "https://fbcdn.net.evil.com/", "https://127.0.0.1/"):
            self.assertFalse(web_ads._video_url_ok(bad), bad)
        c, _ = self.login("joe")
        up = mock.Mock(status_code=200, headers={"Content-Type": "video/mp4"})
        up.iter_content.side_effect = lambda n: iter([b"abc"])
        with mock.patch("curl_cffi.requests.get", return_value=up) as get:
            for _ in range(12):  # slots are given back (GET and HEAD)
                r = c.get("/api/video?u=https://x.fbcdn.net/a")
                self.assertEqual(r.data, b"abc")
                r.close()  # the WSGI server does this
                r = c.head("/api/video?u=https://x.fbcdn.net/a")
                self.assertEqual(r.status_code, 200)
                r.close()
            self.assertFalse(get.call_args.kwargs["allow_redirects"])
            up.headers = {"Content-Type": "text/html"}
            for _ in range(12):
                self.assertEqual(c.get("/api/video?u=https://x.fbcdn.net/a").status_code, 502)

    def test_video_follows_fbcdn_redirects_only(self):
        c, _ = self.login("joe")
        ok = mock.Mock(status_code=206, headers={"Content-Type": "video/mp4"})
        ok.iter_content.side_effect = lambda n: iter([b"vid"])

        def hop(to):
            return mock.Mock(status_code=302, headers={"Location": to})

        with mock.patch("curl_cffi.requests.get",
                        side_effect=[hop("https://video.xx.fbcdn.net/b?oe=1"), ok]) as get:
            r = c.get("/api/video?u=https://video.fogx1-1.fna.fbcdn.net/a", headers={"Range": "bytes=0-9"})
            self.assertEqual((r.status_code, r.data), (206, b"vid"))
            r.close()
            self.assertEqual(get.call_args_list[1].args[0], "https://video.xx.fbcdn.net/b?oe=1")
            self.assertEqual(get.call_args_list[1].kwargs["headers"], {"Range": "bytes=0-9"})
        for bad in ("https://evil.com/x", "http://video.xx.fbcdn.net/b"):
            with mock.patch("curl_cffi.requests.get", side_effect=[hop(bad)]):
                self.assertEqual(c.get("/api/video?u=https://x.fbcdn.net/a").status_code, 502)
        loop = [hop("https://x.fbcdn.net/a") for _ in range(4)]
        with mock.patch("curl_cffi.requests.get", side_effect=loop) as get:
            self.assertEqual(c.get("/api/video?u=https://x.fbcdn.net/a").status_code, 502)
            self.assertEqual(get.call_count, 4)
        # Slots all came back after the refusals.
        with mock.patch("curl_cffi.requests.get", return_value=ok):
            for _ in range(6):
                r = c.get("/api/video?u=https://x.fbcdn.net/a")
                self.assertEqual(r.status_code, 206)
                r.close()

    def test_ssrf_blocked(self):
        for ip in ("127.0.0.1", "10.0.1.1", "169.254.169.254", "100.74.85.73", "192.168.1.1", "0.0.0.0",
                   "::1", "::ffff:10.0.0.1", "64:ff9b::a00:1", "fd00::1"):
            self.assertFalse(url_guard.is_public_ip(ip), ip)
        self.assertTrue(url_guard.is_public_ip("8.8.8.8"))
        # A public-looking name that resolves inside is refused, for http and https.
        inside = [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("10.0.1.1", 80))]
        for scheme in ("http", "https"):
            with mock.patch("socket.getaddrinfo", return_value=inside), \
                    mock.patch("socket.create_connection") as conn:
                r = price_fetch.fetch_price(f"{scheme}://shop.example/{scheme}")
                self.assertEqual((r["status"], r["detail"]), ("error", "address not allowed"))
                conn.assert_not_called()
        for url in ("file:///etc/passwd", "ftp://8.8.8.8/"):
            with self.assertRaises((urllib.error.URLError, AttributeError)):
                url_guard.open_public(url, 3).read()


class StaticTest(unittest.TestCase):
    def test_no_data_inside_inline_js_strings(self):
        """Ad data must reach handlers through data-* attributes: HTML escaping
        does not protect a value placed inside a JS string in onclick."""
        import glob
        import re
        here = os.path.dirname(os.path.abspath(__file__))
        bad = []
        for f in glob.glob(os.path.join(here, "static/js/*.js")):
            with open(f, encoding="utf-8-sig") as fh:
                for n, line in enumerate(fh, 1):
                    if re.search(r"\bon\w+=\"[^\"]*'\$\{(?:escT\(|a\.|p\.|raw\.|g\.)", line):
                        bad.append(f"{os.path.basename(f)}:{n}")
        self.assertEqual(bad, [])


if __name__ == "__main__":
    unittest.main()
