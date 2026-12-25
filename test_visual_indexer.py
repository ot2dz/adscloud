# -*- coding: utf-8 -*-
"""Tests for visual/indexer.py (Task 5): discovery, dedupe, active URL priority,
inactive expired skip/revive, backoff, resumability, and market filtering.

Run with:  python -m unittest -v test_visual_indexer
"""
from __future__ import annotations

import io
import os
import tempfile
import threading
import unittest
from datetime import datetime, timedelta, timezone
from unittest import mock

from PIL import Image, ImageDraw

_TMP_DIR = tempfile.mkdtemp(prefix="adscloud-vidx-")
os.environ["META_ADS_SQLITE"] = os.path.join(_TMP_DIR, "test.sqlite")
os.environ["DATABASE_URL"] = ""
os.environ["DB_CACHE_TTL"] = "0"
os.environ["VISUAL_EMBEDDER"] = "fake"

from db.core import Database  # noqa: E402
from visual import indexer as vindexer  # noqa: E402
from visual.embedder import FakeEmbedder  # noqa: E402
from visual.indexer import coverage, discover, process_batch, release_memory, run_forever  # noqa: E402
from visual.media import ImageError  # noqa: E402
from visual.schema import drop_schema, ensure_schema  # noqa: E402
from visual.store import LocalStore  # noqa: E402


def _img_bytes(color: tuple[int, int, int], seed: int = 0) -> bytes:
    im = Image.new("RGB", (128, 128), color)
    d = ImageDraw.Draw(im)
    d.rectangle([10 + seed, 10, 80, 90], fill=(255 - color[0], color[1], 40))
    buf = io.BytesIO()
    im.save(buf, format="JPEG", quality=90)
    return buf.getvalue()


def _ad(
    ad_id: str,
    img_url: str,
    *,
    is_active: bool = True,
    market: str = "dz",
    video_url: str = "",
    last_seen_active: str = "",
) -> dict:
    return {
        "ad_id": ad_id,
        "page_name": "Shop",
        "page_id": "p1",
        "start_date": "2026-12-10",
        "is_active": is_active,
        "link_url": f"https://shop.dz/p/{ad_id}",
        "store_domain": "shop.dz",
        "body": f"منتج {ad_id}",
        "cta_text": "SHOP_NOW",
        "collation_count": 1,
        "preview_image_url": img_url,
        "video_url": video_url,
        "market": market,
        "last_seen_active": last_seen_active,
    }


class _CountingEmbedder(FakeEmbedder):
    def __init__(self) -> None:
        super().__init__()
        self.calls = 0
        self.images_embedded = 0

    def embed(self, images):
        self.calls += 1
        self.images_embedded += len(images)
        return super().embed(images)


class VisualIndexerTest(unittest.TestCase):
    def setUp(self):
        self.db = Database()
        drop_schema(self.db)
        ensure_schema(self.db, store_kind="local")
        for t in ("meta_ads", "ad_keywords", "ad_niches"):
            self.db._execute(f"DELETE FROM {t}")
        self.store = LocalStore(self.db)
        self.embedder = _CountingEmbedder()
        self.thumb_dir = tempfile.mkdtemp(prefix="adscloud-thumbs-")

    def _insert_ad(self, ad_dict: dict) -> None:
        mkt = ad_dict.pop("market", "dz")
        lsa = ad_dict.pop("last_seen_active", "")
        self.db.save_ad(ad_dict, query="kw", country="DZ", market=mkt)
        if lsa:
            self.db._execute(
                "UPDATE meta_ads SET last_seen_active = ? WHERE ad_id = ?",
                (lsa, ad_dict["ad_id"]),
            )
        if not ad_dict.get("is_active", True):
            self.db._execute(
                "UPDATE meta_ads SET is_active = 0 WHERE ad_id = ?",
                (ad_dict["ad_id"],),
            )

    def test_discover_links_all_ads_sharing_creative(self):
        for i in range(3):
            self._insert_ad(
                _ad(f"a{i}", f"https://scontent.xx.fbcdn.net/v/same_file.jpg?oe=abc{i}")
            )
        added = discover(self.db, limit=100)
        self.assertEqual(added, 3)
        media = self.db._query("SELECT * FROM visual_media")
        links = self.db._query("SELECT * FROM visual_media_ads")
        self.assertEqual(len(media), 1)
        self.assertEqual(len(links), 3)
        self.assertEqual(media[0]["media_key"], "i:same_file.jpg")
        self.assertEqual(media[0]["kind"], "image")

    def test_sha_dedupe_skips_embedding(self):
        raw = _img_bytes((180, 50, 50), seed=3)
        self._insert_ad(_ad("a1", "https://cdn.example/file_one.jpg"))
        self._insert_ad(_ad("a2", "https://cdn.example/file_two.jpg"))
        discover(self.db, limit=100)

        res1 = process_batch(
            self.db, self.store, self.embedder, batch=1,
            thumb_dir=self.thumb_dir, fetch_fn=lambda url, mb: raw,
        )
        self.assertEqual(res1["ok"], 1)
        self.assertEqual(self.embedder.images_embedded, 1)

        res2 = process_batch(
            self.db, self.store, self.embedder, batch=1,
            thumb_dir=self.thumb_dir, fetch_fn=lambda url, mb: raw,
        )
        self.assertEqual(res2["ok"], 1)
        self.assertEqual(res2["deduped"], 1)
        # Second identical-byte image must NOT invoke embedder again
        self.assertEqual(self.embedder.images_embedded, 1)
        self.assertEqual(self.store.count(self.embedder.model_version), 2)

    def test_failed_media_retries_with_backoff(self):
        self._insert_ad(_ad("a1", "https://cdn.example/flaky.jpg", is_active=True))
        discover(self.db, limit=100)

        def fail_timeout(url, mb):
            raise ImageError("timeout", "timed out")

        res = process_batch(self.db, self.store, self.embedder, batch=10, fetch_fn=fail_timeout)
        self.assertEqual(res["failed"], 1)
        row = self.db._query_one("SELECT status, fail_reason, tries, next_try_at FROM visual_media")
        self.assertEqual(row["status"], "failed")
        self.assertEqual(row["fail_reason"], "timeout")
        self.assertEqual(row["tries"], 1)
        self.assertTrue(row["next_try_at"])

        # Immediate next cycle should NOT retry before next_try_at
        calls = []
        res2 = process_batch(
            self.db, self.store, self.embedder, batch=10,
            fetch_fn=lambda u, mb: (calls.append(u), _img_bytes((10, 20, 30)))[1],
        )
        self.assertEqual(calls, [])
        self.assertEqual(res2["ok"], 0)

        # Move next_try_at to the past → retries and succeeds
        past = (datetime.now(timezone.utc) - timedelta(minutes=5)).isoformat()
        self.db._execute("UPDATE visual_media SET next_try_at = ?", (past,))
        res3 = process_batch(
            self.db, self.store, self.embedder, batch=10,
            fetch_fn=lambda u, mb: (calls.append(u), _img_bytes((10, 20, 30)))[1],
        )
        self.assertEqual(len(calls), 1)
        self.assertEqual(res3["ok"], 1)

    def test_prefers_latest_active_ad_url(self):
        self._insert_ad(
            _ad("old_inact", "https://cdn.fbcdn.net/v/shared.jpg?oe=old_dead",
                is_active=False, last_seen_active="2026-11-01")
        )
        self._insert_ad(
            _ad("act_older", "https://cdn.fbcdn.net/v/shared.jpg?oe=act_1",
                is_active=True, last_seen_active="2026-12-10")
        )
        self._insert_ad(
            _ad("act_newest", "https://cdn.fbcdn.net/v/shared.jpg?oe=act_fresh",
                is_active=True, last_seen_active="2026-12-24")
        )
        discover(self.db, limit=100)
        requested = []

        def fake_fetch(url, mb):
            requested.append(url)
            return _img_bytes((50, 150, 200))

        res = process_batch(self.db, self.store, self.embedder, batch=10, fetch_fn=fake_fetch)
        self.assertEqual(res["ok"], 1)
        self.assertEqual(requested[0], "https://cdn.fbcdn.net/v/shared.jpg?oe=act_fresh")

    def test_dead_link_inactive_skipped_no_retry(self):
        self._insert_ad(_ad("dead1", "https://cdn.fbcdn.net/v/gone.jpg?oe=dead", is_active=False))
        discover(self.db, limit=100)
        attempts = []

        def fail_404(url, mb):
            attempts.append(url)
            raise ImageError("expired_link", "HTTP 404")

        res1 = process_batch(self.db, self.store, self.embedder, batch=10, fetch_fn=fail_404)
        self.assertEqual(res1["skipped"], 1)
        self.assertEqual(len(attempts), 1)

        row = self.db._query_one("SELECT status, fail_reason, next_try_at FROM visual_media")
        self.assertEqual(row["status"], "skipped")
        self.assertEqual(row["fail_reason"], "expired_link_inactive")
        self.assertIsNone(row["next_try_at"])

        # Next cycle must NOT make a second request
        res2 = process_batch(self.db, self.store, self.embedder, batch=10, fetch_fn=fail_404)
        self.assertEqual(len(attempts), 1)
        self.assertEqual(res2["ok"] + res2["failed"] + res2["skipped"], 0)

    def test_skipped_media_revived_when_ad_reactivates(self):
        self._insert_ad(_ad("rev1", "https://cdn.fbcdn.net/v/revive.jpg?oe=dead", is_active=False))
        discover(self.db, limit=100)
        process_batch(
            self.db, self.store, self.embedder, batch=10,
            fetch_fn=lambda u, mb: (_ for _ in ()).throw(ImageError("expired_link", "HTTP 403")),
        )
        row = self.db._query_one("SELECT status FROM visual_media")
        self.assertEqual(row["status"], "skipped")

        # Ad reactivates with a refreshed URL
        self.db._execute(
            "UPDATE meta_ads SET is_active = 1, preview_image_url = ? WHERE ad_id = 'rev1'",
            ("https://cdn.fbcdn.net/v/revive.jpg?oe=fresh",),
        )
        discover(self.db, limit=100)
        row2 = self.db._query_one("SELECT status FROM visual_media")
        self.assertEqual(row2["status"], "pending")

        res = process_batch(
            self.db, self.store, self.embedder, batch=10,
            fetch_fn=lambda u, mb: _img_bytes((90, 90, 210)),
        )
        self.assertEqual(res["ok"], 1)

    def test_resume_after_crash(self):
        for i in range(4):
            self._insert_ad(_ad(f"r{i}", f"https://cdn.example/img_{i}.jpg"))
        discover(self.db, limit=100)
        imgs = {f"https://cdn.example/img_{i}.jpg": _img_bytes((30 * i + 20, 100, 150), seed=i) for i in range(4)}

        # Process 2, stop, then resume for remaining 2
        res1 = process_batch(self.db, self.store, self.embedder, batch=2, fetch_fn=lambda u, mb: imgs[u])
        res2 = process_batch(self.db, self.store, self.embedder, batch=10, fetch_fn=lambda u, mb: imgs[u])
        self.assertEqual(res1["ok"], 2)
        self.assertEqual(res2["ok"], 2)
        self.assertEqual(self.store.count(self.embedder.model_version), 4)
        cov = coverage(self.db)
        self.assertEqual(cov["dz_ads_total"], 4)
        self.assertEqual(cov["dz_ads_indexed"], 4)

    def test_new_ad_indexed_next_cycle(self):
        self._insert_ad(_ad("c1", "https://cdn.example/first.jpg"))
        discover(self.db, limit=100)
        process_batch(self.db, self.store, self.embedder, batch=10, fetch_fn=lambda u, mb: _img_bytes((10, 200, 10)))

        # New ad arrives
        self._insert_ad(_ad("c2", "https://cdn.example/second.jpg"))
        added = discover(self.db, limit=100)
        self.assertEqual(added, 1)
        res = process_batch(self.db, self.store, self.embedder, batch=10, fetch_fn=lambda u, mb: _img_bytes((200, 10, 10)))
        self.assertEqual(res["ok"], 1)
        self.assertEqual(self.store.count(self.embedder.model_version), 2)

    def test_global_market_ignored(self):
        self._insert_ad(_ad("dz1", "https://cdn.example/dz.jpg", market="dz"))
        self._insert_ad(_ad("gl1", "https://cdn.example/gl.jpg", market="global"))
        added = discover(self.db, limit=100)
        self.assertEqual(added, 1)
        links = self.db._query("SELECT ad_id FROM visual_media_ads")
        self.assertEqual([r["ad_id"] for r in links], ["dz1"])

    def test_cleanup_called_between_sub_batches_and_release_memory_safe(self):
        for i in range(5):
            self._insert_ad(_ad(f"mem-{i}", f"https://cdn.example/mem_{i}.jpg"))
        discover(self.db, limit=100)
        imgs = {
            f"https://cdn.example/mem_{i}.jpg": _img_bytes((40 + i * 30, 80, 140), seed=i)
            for i in range(5)
        }
        cleanups = []

        res = process_batch(
            self.db,
            self.store,
            self.embedder,
            batch=5,
            sub_batch=2,
            fetch_fn=lambda u, mb: imgs[u],
            cleanup_fn=lambda: cleanups.append(1),
        )
        self.assertEqual(res["ok"], 5)
        # 5 images with sub_batch=2 -> 3 sub-batches (2, 2, 1), cleanup after each
        self.assertEqual(len(cleanups), 3)

        # release_memory() calls gc.collect() and malloc_trim(0) when glibc is present
        fake_libc = mock.MagicMock()
        fake_libc.malloc_trim.return_value = 1
        with mock.patch.object(vindexer, "_get_glibc", return_value=fake_libc), \
             mock.patch.object(vindexer.gc, "collect") as mock_gc:
            trimmed = release_memory()
        self.assertTrue(trimmed)
        mock_gc.assert_called_once()
        fake_libc.malloc_trim.assert_called_once_with(0)

        # Safe no-op trim on non-glibc platforms
        with mock.patch.object(vindexer, "_get_glibc", return_value=None), \
             mock.patch.object(vindexer.gc, "collect") as mock_gc2:
            trimmed2 = release_memory()
        self.assertFalse(trimmed2)
        mock_gc2.assert_called_once()

    def test_rss_soft_limit_pauses_and_recovers_without_recycle(self):
        for i in range(2):
            self._insert_ad(_ad(f"rss-ok-{i}", f"https://cdn.example/rss_ok_{i}.jpg"))
        imgs = {
            f"https://cdn.example/rss_ok_{i}.jpg": _img_bytes((50 + i * 70, 120, 60), seed=i)
            for i in range(2)
        }
        stop_ev = threading.Event()
        rss_readings = iter([1050.0, 910.0, 900.0])
        recycled = []
        cleanups = []

        def fake_fetch(u, mb):
            return imgs[u]

        def read_rss():
            val = next(rss_readings, 900.0)
            if self.store.count(self.embedder.model_version) >= 2:
                stop_ev.set()
            return val

        run_forever(
            self.db,
            self.store,
            self.embedder,
            stop_ev,
            poll_sec=1,
            batch=1,
            sub_batch=1,
            inter_batch_delay=0.0,
            fetch_fn=fake_fetch,
            cleanup_fn=lambda: cleanups.append(1),
            rss_soft_mb=1000.0,
            rss_reader=read_rss,
            rss_pause_sec=0.0,
            on_rss_exceeded=lambda val: recycled.append(val),
        )
        self.assertEqual(recycled, [])
        self.assertEqual(self.store.count(self.embedder.model_version), 2)
        self.assertGreaterEqual(len(cleanups), 3)

    def test_rss_soft_limit_recycles_when_still_above_and_preserves_progress(self):
        for i in range(3):
            self._insert_ad(_ad(f"rss-hi-{i}", f"https://cdn.example/rss_hi_{i}.jpg"))
        imgs = {
            f"https://cdn.example/rss_hi_{i}.jpg": _img_bytes((20 + i * 60, 40, 190), seed=i)
            for i in range(3)
        }
        stop_ev = threading.Event()
        rss_readings = iter([1080.0, 1060.0])
        recycled = []

        run_forever(
            self.db,
            self.store,
            self.embedder,
            stop_ev,
            poll_sec=1,
            batch=1,
            sub_batch=1,
            inter_batch_delay=0.0,
            fetch_fn=lambda u, mb: imgs[u],
            cleanup_fn=lambda: None,
            rss_soft_mb=1000.0,
            rss_reader=lambda: next(rss_readings, 1060.0),
            rss_pause_sec=0.0,
            on_rss_exceeded=lambda val: recycled.append(val),
        )
        # Recycled right after batch 1 stayed above soft limit
        self.assertEqual(recycled, [1060.0])
        self.assertEqual(self.store.count(self.embedder.model_version), 1)

        # Progress is preserved and resumable for the remaining 2 items
        res = process_batch(
            self.db,
            self.store,
            self.embedder,
            batch=10,
            fetch_fn=lambda u, mb: imgs[u],
        )
        self.assertEqual(res["ok"], 2)
        self.assertEqual(self.store.count(self.embedder.model_version), 3)


if __name__ == "__main__":
    unittest.main()
