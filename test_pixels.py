# -*- coding: utf-8 -*-
"""Store pixels: extraction from real-world page shapes, networks of stores
sharing a pixel, platform pixels left out, and the new-store alert.

Run with:  python -m unittest -v test_pixels
"""
import json
import os
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from unittest import mock

_TMP_DIR = tempfile.mkdtemp(prefix="adscloud-pixels-")
os.environ["META_ADS_SQLITE"] = os.path.join(_TMP_DIR, "test.sqlite")
os.environ["DATABASE_URL"] = ""
os.environ.setdefault("ALLOW_INSECURE_SECRET_KEY", "1")
os.environ["SESSION_COOKIE_SECURE"] = "0"
os.environ["AUTO_SCHEDULE"] = "off"
os.environ["TELEGRAM_BOT"] = "off"

import pixels  # noqa: E402
import price_fetch  # noqa: E402
from db import db  # noqa: E402

FB1, FB2, FB3 = "1780367873256317", "2144566969796141", "1632899960711447"


def _ad(ad_id, store, page="700", active=True, first_seen=None):
    return {"ad_id": ad_id, "page_name": "P" + page, "page_id": page, "start_date": "2026-11-20",
            "is_active": active, "link_url": f"https://{store}/products/p-{ad_id}?fbclid=x&color=red",
            "store_domain": store, "body": f"منتج {ad_id}", "cta_text": "SHOP_NOW", "collation_count": 1}


def _clean():
    for t in ("meta_ads", "ad_keywords", "ad_niches", "ad_events", "store_pixels", "pixel_scans",
              "targets", "user_targets", "users", "settings"):
        db._execute(f"DELETE FROM {t}")


class ExtractTest(unittest.TestCase):
    def test_page_shapes(self):
        cases = {
            "fbq": (f"<script>fbq('init', '{FB1}');fbq('track','PageView')</script>", {"fb": [FB1]}),
            "noscript": (f'<img src="https://www.facebook.com/tr?id={FB1}&ev=PageView&noscript=1">', {"fb": [FB1]}),
            "shopify": ('webPixelsConfigList: [{"id":"2780725385","configuration":"{\\"pixel_id\\":\\"'
                        + FB2 + '\\",\\"pixel_type\\":\\"facebook_pixel\\"}"}]', {"fb": [FB2]}),
            "hanotify": ('window.storePixels = JSON.parse("{\\u0022facebookPixelsId\\u0022: [\\u0022' + FB3
                         + '\\u0022, \\u0022' + FB1 + '\\u0022], \\u0022tiktokPixelsId\\u0022: []}");',
                         {"fb": sorted([FB1, FB3])}),
            "justsell": ('"initialTrackingConfig":{"facebook":{"trackingID":1763,"pixelID":"' + FB1 + '"}}',
                         {"fb": [FB1]}),
            "youcan": ('"pixels":[{"type":"F","pixel":"' + FB2 + '"}]', {"fb": [FB2]}),
            "foorweb": ('"crossSell":true,"facebookPixel":"751934984044221"', {"fb": ["751934984044221"]}),
            "tiktok": ("ttq.load('D98GFQRC77U3GHS8EO10'); \"tiktokPixelId\":\"DA3CDM3C77U6E65BCVC0\"",
                       {"tt": ["D98GFQRC77U3GHS8EO10", "DA3CDM3C77U6E65BCVC0"]}),
            "google": ("GTM-TKZ6LXLV gtag('config','G-NEJZD69D78'); AW-18432140000",
                       {"gtm": ["GTM-TKZ6LXLV"], "ga": ["AW-18432140000", "G-NEJZD69D78"]}),
            "nothing": ('"pixelActive": false, "productId": 1234567890123456, "price": 3500', {}),
        }
        for name, (html, want) in cases.items():
            self.assertEqual(pixels.extract(html), want, name)

    def test_cloudflare_script_in_normal_page_is_not_blocked(self):
        page = (f"<script>fbq('init','{FB1}')</script>"
                "<script>var u='/cdn-cgi/challenge-platform/scripts/jsd/main.js'</script>")
        with mock.patch.object(price_fetch, "_get", return_value=price_fetch._Resp(200, page)):
            self.assertEqual(pixels._read("https://s.dz/p", 5)["status"], "ok")
        with mock.patch.object(price_fetch, "_get",
                               return_value=price_fetch._Resp(200, "<title>Just a moment...</title>")):
            self.assertEqual(pixels._read("https://s.dz/p", 5)["status"], "blocked")


class NetworkTest(unittest.TestCase):
    def setUp(self):
        _clean()

    def _scan(self, domain, status="found", **px):
        db.save_pixel_scan(domain, status, {k: v for k, v in px.items()})

    def test_candidates_urls_and_rescans(self):
        db.save_ad(_ad("a1", "shop.dz", page="700"), query="x")
        db.save_ad(_ad("a2", "shop.dz", page="800"), query="x")
        db.save_ad(_ad("a3", "shop.dz", page="800"), query="x")
        db.save_ad(_ad("b1", "other.dz", active=False), query="x")
        self.assertEqual(db.pixel_scan_candidates(), ["shop.dz", "other.dz"])   # active first
        urls = db.pixel_scan_urls("shop.dz")
        self.assertEqual(len(urls), 2)                                           # one per page
        self.assertTrue(all("fbclid" not in u and "color=red" in u for u in urls))
        self._scan("shop.dz", fb=[FB1])
        self._scan("other.dz", "blocked")
        self.assertEqual(db.pixel_scan_candidates(), [])
        later = datetime.now(timezone.utc) + timedelta(days=4)
        self.assertEqual(db.pixel_scan_candidates(now=later), ["other.dz"])     # failed: retried sooner
        self.assertEqual(sorted(db.pixel_scan_candidates(now=later + timedelta(days=11))),
                         ["other.dz", "shop.dz"])

    def test_network_chain_platform_and_shared_hosts(self):
        for i, d in enumerate(("a.dz", "b.dz", "c.dz", "x.dz", "host.dz")):
            db.save_ad(_ad(f"ad{i}", d), query="x")
        self._scan("a.dz", fb=[FB1], gtm=["GTM-PLATFRM"])
        self._scan("b.dz", fb=[FB1, FB2])
        self._scan("c.dz", fb=[FB2])                       # tied to a.dz through b.dz
        self._scan("x.dz", fb=[FB3], gtm=["GTM-PLATFRM"])
        self._scan("host.dz", "shared", fb=[FB1, FB3])     # many merchants: ties nobody
        for i in range(21):                                # a platform's own Facebook pixel
            self._scan(f"p{i}.dz", fb=["9999999999999999"], gtm=["GTM-PLATFRM"])
        self._scan("a.dz", fb=[FB1, "9999999999999999"], gtm=["GTM-PLATFRM"])
        net = db.pixel_network("a.dz")
        self.assertEqual(sorted(s["domain"] for s in net["stores"]), ["a.dz", "b.dz", "c.dz"])
        self.assertTrue(net["stores"][0]["self"])
        gtm = next(p for p in net["pixels"] if p["kind"] == "gtm")
        self.assertFalse(gtm["links"])                      # Google tags are shown, never link
        self.assertEqual([s["domain"] for s in db.pixel_network("host.dz")["stores"]], ["host.dz"])
        nets = db.pixel_networks()
        self.assertEqual(nets["count"], 1)
        self.assertEqual(sorted(s["domain"] for s in nets["networks"][0]["stores"]), ["a.dz", "b.dz", "c.dz"])
        self.assertEqual(nets["coverage"]["found"], 25)
        plat = next(p for p in net["pixels"] if p["pixel_id"] == "9999999999999999")
        self.assertTrue(plat["platform"])

    def test_rescan_replaces_pixels_but_failure_keeps_them(self):
        self._scan("a.dz", fb=[FB1])
        self._scan("a.dz", "blocked")
        self.assertEqual(len(db._query("SELECT * FROM store_pixels WHERE domain = 'a.dz'")), 1)
        self._scan("a.dz", fb=[FB2])
        self.assertEqual([r["pixel_id"] for r in db._query("SELECT pixel_id FROM store_pixels")], [FB2])

    def test_shared_scans_requeued_once(self):
        db.save_ad(_ad("a1", "one.dz"), query="x")
        db.save_pixel_scan("one.dz", "shared", {"fb": [FB1, FB2]})
        self.assertEqual(db.pixel_scan_candidates(), [])
        self.assertEqual(db.requeue_shared_pixel_scans(), 1)
        self.assertEqual(db.pixel_scan_candidates(), ["one.dz"])
        self.assertEqual(db.requeue_shared_pixel_scans(), 0)

    def test_bank_filter_only_stores_sharing_a_pixel(self):
        for i, d in enumerate(("a.dz", "b.dz", "lone.dz", "g1.dz", "g2.dz", "none.dz")):
            db.save_ad(_ad(f"ad{i}", d), query="x")
        self._scan("a.dz", fb=[FB1])
        self._scan("b.dz", fb=[FB1])
        self._scan("lone.dz", fb=[FB2])
        self._scan("g1.dz", gtm=["GTM-SAME1"])     # Google tags never link
        self._scan("g2.dz", gtm=["GTM-SAME1"])
        for i in range(21):                          # platform pixel ties nobody
            self._scan(f"p{i}.dz", fb=["9999999999999999"])
        self._scan("lone.dz", fb=[FB2, "9999999999999999"])
        got = sorted(a["store_domain"] for a in db.get_ads(limit=20, stores_only=True, pixel_network=True))
        self.assertEqual(got, ["a.dz", "b.dz"])
        self.assertEqual(db.count_ads(stores_only=True, pixel_network=True), 2)
        self.assertEqual(db.count_ad_groups(stores_only=True, pixel_network=True), 2)

    def test_search_stores_by_exact_pixel(self):
        for i, d in enumerate(("a.dz", "b.dz", "c.dz")):
            db.save_ad(_ad(f"ad{i}", d, active=d != "c.dz"), query="x")
        self._scan("a.dz", fb=[FB1])
        self._scan("b.dz", fb=[FB1, FB2])
        self._scan("c.dz", fb=[FB2])
        res = db.stores_by_pixel(FB1)
        self.assertEqual((res["kind"], [s["domain"] for s in res["stores"]]), ("fb", ["a.dz", "b.dz"]))
        self.assertFalse(res["platform"])
        self.assertEqual(db.stores_by_pixel("123456789012345")["stores"], [])
        import app as webapp
        from werkzeug.security import generate_password_hash
        db.create_user("s@test.localhost", generate_password_hash("pw-123456"), role="user")
        c = webapp.app.test_client()
        c.post("/api/auth/login", json={"email": "s@test.localhost", "password": "pw-123456"})
        self.assertEqual(c.get(f"/api/pixels/search?pixel={FB2}").get_json()["stores"][0]["domain"], "b.dz")
        self.assertEqual(c.get("/api/pixels/search?pixel=x' OR 1=1").status_code, 400)

    def test_network_filter_lists_ads_of_all_stores(self):
        for i, d in enumerate(("a.dz", "b.dz", "z.dz")):
            db.save_ad(_ad(f"ad{i}", d), query="x")
        got = sorted(a["store_domain"] for a in db.get_ads(limit=10, stores_only=True, store_domain="a.dz,b.dz"))
        self.assertEqual(got, ["a.dz", "b.dz"])

    def test_pixel_per_product_keeps_every_pixel(self):
        pages = {"https://h.dz/1": f"fbq('init','{FB1}')", "https://h.dz/2": f"fbq('init','{FB2}')"}
        with mock.patch.object(price_fetch, "_get",
                               side_effect=lambda u, t, user_agent=None: price_fetch._Resp(200, pages[u])):
            res = pixels.scan_store("h.dz", ["https://h.dz/1", "https://h.dz/2"])
        self.assertEqual((res["status"], res["pixels"]["fb"]), ("found", sorted([FB1, FB2])))


class AlertTest(unittest.TestCase):
    def setUp(self):
        _clean()
        self.admin = db.create_user("boss@test.localhost", "x", role="admin")
        db.set_setting("telegram_token", "t")
        db.set_setting("telegram_chat_id", "c")
        self.sent = []

    def send(self, token, chat, text):
        self.sent.append(text)
        return True

    def test_new_store_of_followed_competitor(self):
        db.add_user_target(self.admin, "domain", "old.dz", label="Okba")
        db.save_ad(_ad("o1", "old.dz"), query="x")
        db.save_ad(_ad("n1", "new.dz", page="900"), query="x")
        db.save_pixel_scan("old.dz", "found", {"fb": [FB1]})
        db.save_pixel_scan("new.dz", "found", {"fb": [FB1]})
        self.assertTrue(pixels.notify_new_store(db, "new.dz", send=self.send))
        self.assertIn("Okba", self.sent[-1])
        self.assertIn("new.dz", self.sent[-1])
        self.assertIn(FB1, self.sent[-1])
        self.assertFalse(pixels.notify_new_store(db, "new.dz", send=self.send))   # once only
        self.assertFalse(pixels.notify_new_store(db, "old.dz", send=self.send))   # the competitor itself

    def test_old_stores_do_not_alert(self):
        db.add_user_target(self.admin, "domain", "old.dz")
        db.save_ad(_ad("o1", "old.dz"), query="x")
        db.save_ad(_ad("n1", "aged.dz"), query="x")
        old = (datetime.now(timezone.utc) - timedelta(days=40)).isoformat()
        db._execute("UPDATE meta_ads SET first_seen = ? WHERE store_domain = 'aged.dz'", (old,))
        db.save_pixel_scan("old.dz", "found", {"fb": [FB1]})
        db.save_pixel_scan("aged.dz", "found", {"fb": [FB1]})
        self.assertFalse(pixels.notify_new_store(db, "aged.dz", send=self.send))
        self.assertEqual(self.sent, [])


if __name__ == "__main__":
    unittest.main()
