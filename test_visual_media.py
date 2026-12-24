# -*- coding: utf-8 -*-
"""Tests for visual/media.py and visual/hashing.py (Task 3).

Run with:  python -m unittest -v test_visual_media
"""
from __future__ import annotations

import io
import sqlite3
import unittest
import urllib.error
from unittest import mock

from PIL import Image, ImageDraw

from visual.hashing import hamming, phash64, sha256_bytes
from visual.media import ImageError, decode_image, fetch_image_bytes, make_thumb


def _make_jpeg(size=(200, 100), color=(200, 40, 40), exif_orientation: int | None = None) -> bytes:
    img = Image.new("RGB", size, color)
    draw = ImageDraw.Draw(img)
    draw.rectangle([10, 10, size[0] // 2, size[1] // 2], fill=(20, 180, 60))
    draw.ellipse([size[0] // 2, 10, size[0] - 10, size[1] - 10], fill=(30, 80, 220))
    buf = io.BytesIO()
    if exif_orientation is not None:
        exif = img.getexif()
        exif[274] = exif_orientation  # Orientation tag
        img.save(buf, format="JPEG", quality=90, exif=exif.tobytes())
    else:
        img.save(buf, format="JPEG", quality=90)
    return buf.getvalue()


class VisualMediaTest(unittest.TestCase):
    def test_rejects_private_ip_url(self):
        for bad_url in (
            "http://127.0.0.1/x.jpg",
            "http://169.254.169.254/latest/meta-data/",
            "file:///etc/passwd",
            "ftp://example.com/a.jpg",
        ):
            with self.assertRaises(ImageError) as ctx:
                fetch_image_bytes(bad_url, max_bytes=1_000_000, timeout=2.0)
            self.assertEqual(ctx.exception.code, "blocked_url", f"URL={bad_url}")

    def test_fbcdn_403_returns_expired_link(self):
        err = urllib.error.HTTPError(
            "https://scontent.falg1-1.fna.fbcdn.net/v/img.jpg",
            403, "Forbidden", {}, None,
        )
        with mock.patch("visual.media._open_public_limited", side_effect=err):
            with self.assertRaises(ImageError) as ctx:
                fetch_image_bytes("https://scontent.falg1-1.fna.fbcdn.net/v/img.jpg", max_bytes=1_000_000)
        self.assertEqual(ctx.exception.code, "expired_link")

    def test_rejects_html_with_jpg_extension(self):
        html = b"<!DOCTYPE html><html><body>Not an image</body></html>"
        with self.assertRaises(ImageError) as ctx:
            decode_image(html, max_bytes=1_000_000)
        self.assertEqual(ctx.exception.code, "invalid_image")

    def test_rejects_oversize(self):
        data = _make_jpeg((400, 400))
        with self.assertRaises(ImageError) as ctx:
            decode_image(data, max_bytes=100)
        self.assertEqual(ctx.exception.code, "too_large")

    def test_exif_rotation_applied(self):
        # 200x100 with Orientation=6 (rotate 90 CW / 270 CCW) becomes 100x200
        raw = _make_jpeg((200, 100), exif_orientation=6)
        img = decode_image(raw, max_bytes=1_000_000)
        self.assertEqual(img.size, (100, 200))
        self.assertEqual(img.mode, "RGB")

    def test_png_alpha_flattened_white(self):
        rgba = Image.new("RGBA", (40, 40), (0, 0, 0, 0))
        rgba.putpixel((20, 20), (10, 20, 30, 255))
        buf = io.BytesIO()
        rgba.save(buf, format="PNG")
        img = decode_image(buf.getvalue(), max_bytes=1_000_000)
        self.assertEqual(img.mode, "RGB")
        self.assertEqual(img.getpixel((0, 0)), (255, 255, 255))
        self.assertEqual(img.getpixel((20, 20)), (10, 20, 30))

    def test_decompression_bomb_rejected(self):
        # Patch MAX_IMAGE_PIXELS temporarily to a small threshold to trigger real Pillow bomb check
        raw = _make_jpeg((200, 200))
        with mock.patch("visual.media.MAX_IMAGE_PIXELS", 10_000):
            with self.assertRaises(ImageError) as ctx:
                decode_image(raw, max_bytes=1_000_000)
        self.assertEqual(ctx.exception.code, "invalid_image")

    def test_make_thumb_resizes_and_outputs_jpeg(self):
        img = Image.new("RGB", (1000, 500), (120, 80, 40))
        thumb = make_thumb(img)
        self.assertTrue(thumb.startswith(b"\xff\xd8\xff"))
        decoded = Image.open(io.BytesIO(thumb))
        self.assertEqual(decoded.size, (384, 192))
        self.assertEqual(img.size, (1000, 500))  # original not mutated


class VisualHashingTest(unittest.TestCase):
    def test_sha256_bytes(self):
        self.assertEqual(
            sha256_bytes(b"hello"),
            "2cf24dba5fb0a30e26e83b2ac5b9e29e1b161e5c1fa7425e73043362938b9824",
        )

    def test_phash_same_for_resized_copy(self):
        img = Image.new("RGB", (320, 320), (240, 240, 240))
        draw = ImageDraw.Draw(img)
        draw.rectangle([30, 40, 180, 280], fill=(20, 20, 20))
        draw.ellipse([160, 60, 290, 220], fill=(220, 40, 40))
        resized = img.resize((128, 128), Image.Resampling.LANCZOS)
        h1 = phash64(img)
        h2 = phash64(resized)
        self.assertLessEqual(hamming(h1, h2), 4)

    def test_phash_differs_for_different_image(self):
        img1 = Image.new("RGB", (256, 256), (255, 255, 255))
        d1 = ImageDraw.Draw(img1)
        for x in range(0, 256, 32):
            d1.rectangle([x, 0, x + 15, 256], fill=(0, 0, 0))

        img2 = Image.new("RGB", (256, 256), (255, 255, 255))
        d2 = ImageDraw.Draw(img2)
        for y in range(0, 256, 32):
            d2.rectangle([0, y, 256, y + 15], fill=(0, 0, 0))
        d2.ellipse([40, 40, 216, 216], fill=(120, 120, 120))

        self.assertGreater(hamming(phash64(img1), phash64(img2)), 16)

    def test_hamming_negative_phash(self):
        self.assertEqual(hamming(-1, 0), 64)
        self.assertEqual(hamming(-1, -2), 1)
        neg_x = -(1 << 62) - 123456789
        neg_y = -(1 << 63) + 987654321
        self.assertEqual(hamming(neg_x, neg_x), 0)
        # Must match unsigned 64-bit computation
        u_x = neg_x & 0xFFFFFFFFFFFFFFFF
        u_y = neg_y & 0xFFFFFFFFFFFFFFFF
        self.assertEqual(hamming(neg_x, neg_y), bin(u_x ^ u_y).count("1"))

        # Roundtrip through SQLite BIGINT (including negative signed int64)
        img = Image.new("RGB", (128, 128), (10, 10, 10))
        d = ImageDraw.Draw(img)
        d.rectangle([0, 0, 64, 128], fill=(250, 250, 250))
        h = phash64(img)
        self.assertGreaterEqual(h, -(1 << 63))
        self.assertLess(h, 1 << 63)

        conn = sqlite3.connect(":memory:")
        conn.execute("CREATE TABLE t (id INTEGER PRIMARY KEY, p BIGINT)")
        conn.execute("INSERT INTO t VALUES (1, ?), (2, ?)", (h, neg_x))
        r1 = conn.execute("SELECT p FROM t WHERE id = 1").fetchone()[0]
        r2 = conn.execute("SELECT p FROM t WHERE id = 2").fetchone()[0]
        conn.close()
        self.assertEqual(r1, h)
        self.assertEqual(r2, neg_x)
        self.assertEqual(hamming(r1, r2), hamming(h, neg_x))


if __name__ == "__main__":
    unittest.main()
