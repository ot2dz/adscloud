# -*- coding: utf-8 -*-
"""Store platform: detection from the store's domain, and the platform filter.

Run with:  python -m unittest -v test_platform_filter
"""
import os
import tempfile
import unittest

_TMP_DIR = tempfile.mkdtemp(prefix="adscloud-platform-")
os.environ["META_ADS_SQLITE"] = os.path.join(_TMP_DIR, "test.sqlite")
os.environ["DATABASE_URL"] = ""
os.environ.setdefault("ALLOW_INSECURE_SECRET_KEY", "1")
os.environ["SESSION_COOKIE_SECURE"] = "0"
os.environ["AUTO_SCHEDULE"] = "off"
os.environ["TELEGRAM_BOT"] = "off"

from store_filter import extract_store_domain, html_platform, platform_of  # noqa: E402
from db import db  # noqa: E402


def _ad(ad_id, store, platform):
    return {"ad_id": ad_id, "page_name": "P" + ad_id, "page_id": "pg" + ad_id, "start_date": "2026-11-20",
            "is_active": True, "link_url": f"https://{store}/products/p-{ad_id}",
            "store_domain": store, "platform": platform, "body": f"منتج {ad_id}",
            "cta_text": "SHOP_NOW", "collation_count": 1}


class PlatformOfTest(unittest.TestCase):
    def test_hosted_platforms_by_domain(self):
        self.assertEqual(platform_of("alpha.youcan.shop"), "YouCan")
        self.assertEqual(platform_of("beta.myshopify.com"), "Shopify")
        self.assertEqual(platform_of("shop.lightfunnels.com"), "LightFunnels")
        self.assertEqual(platform_of("store.myecomsite.net"), "Ecomsite")

    def test_foorweb_and_flexdz_by_pattern(self):
        self.assertEqual(platform_of("gamma.foorweb.store"), "Foorweb")
        self.assertEqual(platform_of("foorweb.shop"), "Foorweb")
        self.assertEqual(platform_of("delta.flexdz.com"), "FlexDZ")

    def test_unknown_host_is_custom_domain(self):
        self.assertEqual(platform_of("epsilon.dz"), "Custom Domain")
        self.assertEqual(platform_of("notfoorweb.example.com"), "Custom Domain")

    def test_extract_store_domain_keeps_host_and_platform(self):
        host, plat = extract_store_domain("https://alpha.youcan.shop/products/x?utm_source=fb")
        self.assertEqual((host, plat), ("alpha.youcan.shop", "YouCan"))


class PlatformFilterTest(unittest.TestCase):
    def setUp(self):
        for t in ("meta_ads", "ad_keywords", "ad_niches", "ad_events"):
            db._execute(f"DELETE FROM {t}")
        db.save_ad(_ad("a1", "alpha.youcan.shop", "YouCan"), query="x")
        db.save_ad(_ad("a2", "beta.myshopify.com", "Shopify"), query="x")
        db.save_ad(_ad("a3", "beta.myshopify.com", "Shopify"), query="x")
        db.save_ad(_ad("a4", "gamma.foorweb.store", "Foorweb"), query="x")
        db.save_ad(_ad("a5", "epsilon.dz", "Custom Domain"), query="x")

    def ids(self, **kw):
        return sorted(a["ad_id"] for a in db.get_ads(limit=50, stores_only=True, **kw))

    def test_filter_by_platform(self):
        self.assertEqual(self.ids(platform="Shopify"), ["a2", "a3"])
        self.assertEqual(self.ids(platform="Foorweb"), ["a4"])
        self.assertEqual(self.ids(), ["a1", "a2", "a3", "a4", "a5"])

    def test_count_follows_platform(self):
        self.assertEqual(db.count_ads(stores_only=True, platform="Shopify"), 2)
        self.assertEqual(db.count_ads(stores_only=True), 5)

    def test_platform_list_with_counts(self):
        rows = {r["platform"]: r["count"] for r in db.ad_platforms()}
        self.assertEqual(rows, {"YouCan": 1, "Shopify": 2, "Foorweb": 1, "Custom Domain": 1})


class ScanControlsTest(unittest.TestCase):
    """The controls in Settings > المهام التلقائية call these."""

    def setUp(self):
        for t in ("meta_ads", "pixel_scans", "store_pixels"):
            db._execute(f"DELETE FROM {t}")
        # Candidates come from the ads' stores, so each test store has an ad.
        for i, dom in enumerate(("one.dz", "two.dz", "three.dz")):
            db.save_ad(_ad(f"k{i}", dom, "Custom Domain"), query="x")
        db.save_pixel_scan("one.dz", "none", {}, "", "", platform="Shopify")
        db.save_pixel_scan("two.dz", "found", {"fb": ["1"]}, "", "")
        db.save_pixel_scan("three.dz", "blocked", {}, "", "HTTP 403", platform="YouCan")

    def test_count_known_platforms(self):
        self.assertEqual(db.count_pixel_platforms(), 2)

    def test_requeue_all_makes_every_store_due(self):
        self.assertEqual(db.requeue_all_pixel_scans(), 3)
        rows = db._query("SELECT checked_at FROM pixel_scans")
        self.assertTrue(all((r["checked_at"] or "") == "" for r in rows))
        # Due ones come back from the candidate query.
        self.assertEqual(sorted(db.pixel_scan_candidates(limit=10)), ["one.dz", "three.dz", "two.dz"])

    def test_platform_survives_requeue(self):
        db.requeue_all_pixel_scans()
        self.assertEqual(db.count_pixel_platforms(), 2)


class HtmlPlatformTest(unittest.TestCase):
    def test_signatures_in_page(self):
        self.assertEqual(html_platform('<link href="https://cdn.shopify.com/s/x.css">'), "Shopify")
        self.assertEqual(html_platform('<script>window.Shopify = {}</script>'), "Shopify")
        self.assertEqual(html_platform('<script src="https://cdn.foorweb.com/a.js"></script>'), "Foorweb")
        self.assertEqual(html_platform('<script>{"googleSheetName":"foorweb"}</script>'), "Foorweb")
        self.assertEqual(html_platform('<script src="https://cdn.youcan.shop/a.js"></script>'), "YouCan")
        self.assertEqual(html_platform('<div class="flexdz-store"></div>'), "FlexDZ")

    def test_foorweb_store_markers(self):
        # Markers seen on al-bait.foorweb.store (a Foorweb store, Next.js build).
        page = '<img src="https://image.cdnfoorweb.com/p.png">' \
               '<script>{"title":"Foorweb - منصة"}</script>' \
               '<link href="https://foorweb-backend.sfo3.digitaloceanspaces.com/x.css">'
        self.assertEqual(html_platform(page), "Foorweb")
        self.assertEqual(platform_of("al-bait.foorweb.store"), "Foorweb")

    def test_lightfunnels_custom_domain_store(self):
        # Markers seen on bxrrt.com (a custom domain on LightFunnels).
        page = '<body><div id="portalForBuilder"></div><div id="lfTracking"></div>' \
               '<img class="lf-f-img"><link href="/lf-fonts/g/l/font"></body>'
        self.assertEqual(html_platform(page), "LightFunnels")
        self.assertEqual(html_platform('<div id="lfTracking"></div>'), "LightFunnels")

    def test_plain_page_has_no_platform(self):
        self.assertEqual(html_platform("<html><body>boutique</body></html>"), "")
        self.assertEqual(html_platform(""), "")


class _FakeResp:
    def __init__(self, text):
        self.status_code = 200
        self.text = text


class PageScanPlatformTest(unittest.TestCase):
    """A store on its own domain: the platform comes from the page the pixel scan reads."""

    def setUp(self):
        for t in ("meta_ads", "pixel_scans", "store_pixels", "ad_keywords", "ad_niches", "ad_events"):
            db._execute(f"DELETE FROM {t}")
        db.save_ad(_ad("c1", "delta-store.dz", "Custom Domain"), query="x")
        db.save_ad(_ad("c2", "delta-store.dz", "Custom Domain"), query="x")
        db.save_ad(_ad("c3", "other.dz", "Custom Domain"), query="x")

    def test_scan_reads_platform_from_page(self):
        import pixels
        html = '<html><link href="https://cdn.shopify.com/s/theme.css"></html>'
        real = pixels.price_fetch._get
        pixels.price_fetch._get = lambda url, timeout, user_agent=None: _FakeResp(html)
        try:
            res = pixels.scan_store("delta-store.dz", ["https://delta-store.dz/products/a"])
        finally:
            pixels.price_fetch._get = real
        self.assertEqual(res["platform"], "Shopify")

    def test_platform_filter_uses_page_platform(self):
        db.save_pixel_scan("delta-store.dz", "none", {}, "https://delta-store.dz/", "", platform="Shopify")
        ids = sorted(a["ad_id"] for a in db.get_ads(limit=50, stores_only=True, platform="Shopify"))
        self.assertEqual(ids, ["c1", "c2"])
        self.assertEqual(db.count_ads(stores_only=True, platform="Shopify"), 2)
        rows = {r["platform"]: r["count"] for r in db.ad_platforms()}
        self.assertEqual(rows, {"Shopify": 2, "Custom Domain": 1})

    def test_link_platform_wins_over_page(self):
        db.save_ad(_ad("c4", "delta-store.dz", "YouCan"), query="x")
        db.save_pixel_scan("delta-store.dz", "none", {}, "", "", platform="Shopify")
        ids = sorted(a["ad_id"] for a in db.get_ads(limit=50, stores_only=True, platform="YouCan"))
        self.assertEqual(ids, ["c4"])

    def test_failed_read_keeps_known_platform(self):
        db.save_pixel_scan("delta-store.dz", "none", {}, "", "", platform="Shopify")
        db.save_pixel_scan("delta-store.dz", "blocked", {}, "", "HTTP 403", platform="")
        row = db._query_one("SELECT platform FROM pixel_scans WHERE domain = 'delta-store.dz'")
        self.assertEqual(row["platform"], "Shopify")


if __name__ == "__main__":
    unittest.main()
