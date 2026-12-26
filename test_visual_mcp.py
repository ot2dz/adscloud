# -*- coding: utf-8 -*-
"""Tests for embed_service.py, MCP search_by_image tool, and signed /visual/thumb route (Task 7).

Run with:  python -m unittest -v test_visual_mcp
"""
from __future__ import annotations

import base64
import io
import json
import os
import tempfile
import threading
import time
import unittest
from unittest import mock

import httpx
import numpy as np
from PIL import Image, ImageDraw
from starlette.testclient import TestClient

_TMP_DIR = tempfile.mkdtemp(prefix="adscloud-vmcp-")
os.environ["META_ADS_SQLITE"] = os.path.join(_TMP_DIR, "test.sqlite")
os.environ["DATABASE_URL"] = ""
os.environ["DB_CACHE_TTL"] = "0"
os.environ["VISUAL_EMBEDDER"] = "fake"

import embed_service  # noqa: E402
import mcp_server  # noqa: E402
from db import db  # noqa: E402
from visual.embedder import FakeEmbedder  # noqa: E402
from visual.schema import drop_schema, ensure_schema  # noqa: E402
from visual.signing import sign_thumb_url, verify_thumb_sig  # noqa: E402
from visual.store import LocalStore  # noqa: E402


def _jpeg_bytes(color=(180, 60, 40)) -> bytes:
    im = Image.new("RGB", (120, 120), color)
    d = ImageDraw.Draw(im)
    d.rectangle([20, 20, 90, 90], fill=(20, 200, 120))
    buf = io.BytesIO()
    im.save(buf, format="JPEG", quality=90)
    return buf.getvalue()


class VisualMcpTest(unittest.TestCase):
    def setUp(self):
        drop_schema(db)
        ensure_schema(db, store_kind="local")
        for t in ("meta_ads", "ad_keywords", "ad_niches", "product_groups"):
            db._execute(f"DELETE FROM {t}")
        self.store = LocalStore(db)
        self.emb = FakeEmbedder()
        self.mv = self.emb.model_version
        mcp_server._VISUAL_RATE_HITS.clear()

        # Seed one indexed ad
        raw = _jpeg_bytes((180, 60, 40))
        im = Image.open(io.BytesIO(raw))
        self.vec = self.emb.embed([im])[0]
        self.raw_b64 = base64.b64encode(raw).decode("ascii")

        db.save_ad({
            "ad_id": "ad-1", "page_name": "Dz Shop", "page_id": "p1",
            "start_date": "2026-12-01", "is_active": True,
            "link_url": "https://dzshop.dz/p/1", "store_domain": "dzshop.dz",
            "body": "خلاط كهربائي ممتاز", "cta_text": "SHOP_NOW",
            "collation_count": 1, "preview_image_url": "https://cdn.example/1.jpg",
        }, query="kw", country="DZ", market="dz")
        db._execute(
            "INSERT INTO visual_media (media_key, phash, kind, status, thumb_path) "
            "VALUES ('i:1.jpg', 12345, 'image', 'ok', '0/1.jpg')"
        )
        mid = int(db._query_one("SELECT id FROM visual_media WHERE media_key='i:1.jpg'")["id"])
        self.mid = mid
        self.store.upsert(self.mv, [(mid, self.vec)])
        db._execute("INSERT INTO visual_media_ads (media_id, ad_id) VALUES (?, 'ad-1')", (mid,))

    def _mock_embed_client(self, vec=None, phash=12345, status=200, fail_exc=None):
        v = (self.vec if vec is None else vec).tolist()

        def handler(request: httpx.Request) -> httpx.Response:
            if fail_exc is not None:
                raise fail_exc
            if request.url.path == "/embed":
                return httpx.Response(
                    status,
                    json={
                        "vector": v,
                        "phash": phash,
                        "model_version": self.mv,
                        "width": 120,
                        "height": 120,
                    },
                )
            return httpx.Response(404)

        return httpx.Client(transport=httpx.MockTransport(handler), base_url="http://embedder:5004")

    def test_url_input(self):
        client = self._mock_embed_client()
        with mock.patch.object(mcp_server, "_visual_http_client", return_value=client), \
             mock.patch.dict(os.environ, {"EMBED_SERVICE_TOKEN": "tok-" + "x" * 20, "VISUAL_STORE": "local"}):
            out = json.loads(mcp_server.search_by_image(image_url="https://example.com/p.jpg"))
        self.assertNotIn("error", out)
        self.assertEqual(len(out["results"]), 1)
        self.assertEqual(out["results"][0]["ad_id"], "ad-1")

    def test_base64_input(self):
        client = self._mock_embed_client()
        with mock.patch.object(mcp_server, "_visual_http_client", return_value=client), \
             mock.patch.dict(os.environ, {"EMBED_SERVICE_TOKEN": "tok-" + "x" * 20, "VISUAL_STORE": "local"}):
            out = json.loads(mcp_server.search_by_image(image_base64=self.raw_b64))
        self.assertEqual(out["results"][0]["ad_id"], "ad-1")

    def test_data_uri_base64(self):
        client = self._mock_embed_client()
        uri = f"data:image/jpeg;base64,{self.raw_b64}"
        with mock.patch.object(mcp_server, "_visual_http_client", return_value=client), \
             mock.patch.dict(os.environ, {"EMBED_SERVICE_TOKEN": "tok-" + "x" * 20, "VISUAL_STORE": "local"}):
            out = json.loads(mcp_server.search_by_image(image_base64=uri))
        self.assertEqual(out["results"][0]["ad_id"], "ad-1")

    def test_ad_id_input(self):
        # Seed a second ad so ad_id search finds a match while excluding self
        db.save_ad({
            "ad_id": "ad-2", "page_name": "Dz Shop 2", "page_id": "p2",
            "start_date": "2026-12-05", "is_active": True,
            "link_url": "https://dzshop2.dz/p/2", "store_domain": "dzshop2.dz",
            "body": "خلاط", "cta_text": "SHOP_NOW",
            "collation_count": 1, "preview_image_url": "https://cdn.example/2.jpg",
        }, query="kw", country="DZ", market="dz")
        db._execute(
            "INSERT INTO visual_media (media_key, phash, kind, status) "
            "VALUES ('i:2.jpg', 12345, 'image', 'ok')"
        )
        mid2 = int(db._query_one("SELECT id FROM visual_media WHERE media_key='i:2.jpg'")["id"])
        self.store.upsert(self.mv, [(mid2, self.vec)])
        db._execute("INSERT INTO visual_media_ads (media_id, ad_id) VALUES (?, 'ad-2')", (mid2,))

        with mock.patch.dict(os.environ, {"VISUAL_STORE": "local", "VISUAL_MODEL_VERSION": self.mv}):
            out = json.loads(mcp_server.search_by_image(ad_id="ad-1"))
        self.assertEqual([r["ad_id"] for r in out["results"]], ["ad-2"])

    def test_requires_exactly_one_source(self):
        out0 = json.loads(mcp_server.search_by_image())
        self.assertEqual(out0["error"], "exactly one of image_url, image_base64, ad_id is required")
        out2 = json.loads(mcp_server.search_by_image(image_url="https://x/a.jpg", ad_id="ad-1"))
        self.assertEqual(out2["error"], "exactly one of image_url, image_base64, ad_id is required")

    def test_invalid_base64(self):
        out = json.loads(mcp_server.search_by_image(image_base64="!!!not-valid-base64!!!"))
        self.assertEqual(out["error"], "invalid_base64")

    def test_embedder_down_returns_error(self):
        client = self._mock_embed_client(fail_exc=httpx.ConnectError("refused"))
        with mock.patch.object(mcp_server, "_visual_http_client", return_value=client), \
             mock.patch.dict(os.environ, {"EMBED_SERVICE_TOKEN": "tok-" + "x" * 20, "VISUAL_STORE": "local"}):
            out = json.loads(mcp_server.search_by_image(image_url="https://example.com/p.jpg"))
        self.assertEqual(out["error"], "embedder_unavailable")
        # Existing tool unaffected
        ov = json.loads(mcp_server.stats_overview())
        self.assertIn("stats", ov)

    def test_rate_limited(self):
        with mock.patch.object(mcp_server, "_visual_http_client", side_effect=lambda: self._mock_embed_client()), \
             mock.patch.dict(os.environ, {
                 "EMBED_SERVICE_TOKEN": "tok-" + "x" * 20,
                 "VISUAL_STORE": "local",
                 "VISUAL_RATE_PER_MIN": "2",
             }):
            for _ in range(2):
                r = json.loads(mcp_server.search_by_image(image_url="https://example.com/p.jpg"))
                self.assertNotIn("error", r)
            r3 = json.loads(mcp_server.search_by_image(image_url="https://example.com/p.jpg"))
        self.assertEqual(r3["error"], "rate_limited")
        self.assertGreaterEqual(r3["retry_after_sec"], 1)

    def test_no_matches_returns_empty_with_summary(self):
        ortho = np.zeros_like(self.vec)
        # Build vector orthogonal to self.vec
        idx = int(np.argmin(np.abs(self.vec)))
        ortho[idx] = 1.0
        ortho = ortho - float(np.dot(ortho, self.vec)) * self.vec
        ortho = ortho / np.linalg.norm(ortho)
        client = self._mock_embed_client(vec=ortho, phash=-1)
        with mock.patch.object(mcp_server, "_visual_http_client", return_value=client), \
             mock.patch.dict(os.environ, {"EMBED_SERVICE_TOKEN": "tok-" + "x" * 20, "VISUAL_STORE": "local"}):
            out = json.loads(mcp_server.search_by_image(image_url="https://example.com/other.jpg"))
        self.assertEqual(out["results"], [])
        self.assertEqual(out["summary"]["matched_ads"], 0)
        self.assertTrue(out["summary"]["note"])


class EmbedServiceAndThumbRouteTest(unittest.TestCase):
    def test_embed_service_auth_and_health_no_secrets(self):
        thumb_dir = tempfile.mkdtemp(prefix="adscloud-es-thumbs-")
        tok = "super-secret-embed-token-123456"
        app = embed_service.create_app(
            db_obj=db,
            store=LocalStore(db),
            embedder=FakeEmbedder(),
            token=tok,
            thumb_dir=thumb_dir,
            index_enabled=False,
        )
        client = TestClient(app)

        # /health unauthenticated and leaks no secrets or paths
        h = client.get("/health")
        self.assertEqual(h.status_code, 200)
        body = h.text
        self.assertNotIn(tok, body)
        self.assertNotIn(thumb_dir, body)
        self.assertTrue(h.json()["ok"])
        self.assertIn("indexer", h.json())

        # /embed rejects missing/wrong token
        b64 = base64.b64encode(_jpeg_bytes()).decode("ascii")
        self.assertEqual(client.post("/embed", json={"image_base64": b64}).status_code, 401)
        self.assertEqual(
            client.post("/embed", json={"image_base64": b64}, headers={"Authorization": "Bearer wrong"}).status_code,
            401,
        )

        # /embed succeeds with valid token
        ok = client.post(
            "/embed",
            json={"image_base64": b64},
            headers={"Authorization": f"Bearer {tok}"},
        )
        self.assertEqual(ok.status_code, 200)
        data = ok.json()
        self.assertEqual(len(data["vector"]), 384)
        self.assertIsInstance(data["phash"], int)
        self.assertEqual(data["width"], 120)

    def test_embed_request_preempts_indexer(self):
        """Interactive /embed must finish within ~1 sub-batch + 1 embed, not full 32-img batch."""
        drop_schema(db)
        ensure_schema(db, store_kind="local")
        db._execute("DELETE FROM meta_ads")
        raw = _jpeg_bytes((40, 80, 160))
        for i in range(24):
            db.save_ad({
                "ad_id": f"pre-{i}", "page_name": "P", "page_id": "p",
                "start_date": "2026-12-01", "is_active": True,
                "link_url": f"https://s.dz/p/{i}", "store_domain": "s.dz",
                "body": f"منتج تجريبي {i}", "cta_text": "SHOP_NOW", "collation_count": 1,
                "preview_image_url": f"https://cdn.example/pre_{i}.jpg",
            }, query="kw", country="DZ", market="dz")

        class SlowFakeEmbedder(FakeEmbedder):
            def embed(self, images):
                time.sleep(0.04 * len(images))  # 40ms/img -> 8-img sub-batch = 0.32s, 24 imgs = 0.96s
                return super().embed(images)

        tok = "preempt-token-1234567890"
        emb = SlowFakeEmbedder()
        store = LocalStore(db)
        preempt_event = threading.Event()
        embed_lock = threading.Lock()
        app = embed_service.create_app(
            db_obj=db, store=store, embedder=emb, token=tok,
            index_enabled=False, preempt_event=preempt_event, embed_lock=embed_lock,
        )
        client = TestClient(app)

        from visual.indexer import discover, process_batch
        discover(db, limit=100)

        # Start indexing 24 images in sub-batches of 4 (4*40ms=160ms per sub-batch; full=960ms)
        t = threading.Thread(
            target=process_batch,
            args=(db, store, emb),
            kwargs={
                "batch": 24,
                "sub_batch": 4,
                "fetch_fn": lambda u, mb: _jpeg_bytes((int(u.split("_")[-1].split(".")[0]) * 9 % 255, 50, 90)),
                "preempt_event": preempt_event,
                "embed_lock": embed_lock,
            },
        )
        t.start()
        time.sleep(0.05)  # let sub-batch 1 start
        t0 = time.perf_counter()
        resp = client.post(
            "/embed",
            json={"image_base64": base64.b64encode(raw).decode("ascii")},
            headers={"Authorization": f"Bearer {tok}"},
        )
        elapsed = time.perf_counter() - t0
        t.join(timeout=10)

        self.assertEqual(resp.status_code, 200)
        # Must be far below full 24-image batch (~0.96s): <= 1 sub-batch (0.16s) + 1 query (0.04s) + margin
        self.assertLess(elapsed, 0.55, f"/embed waited too long ({elapsed:.3f}s) for indexer")

    def test_signed_thumb_url_verify_and_route(self):
        secret = "k" * 40
        url = sign_thumb_url(42, secret=secret, ttl_sec=3600, now=1_700_000_000)
        self.assertTrue(url.startswith("/visual/thumb/42?exp=1700003600&sig="))
        sig = url.split("sig=")[1]
        self.assertTrue(verify_thumb_sig(42, 1_700_003_600, sig, secret=secret, now=1_700_000_100))
        self.assertFalse(verify_thumb_sig(42, 1_700_003_600, sig, secret=secret, now=1_700_004_000))  # expired
        self.assertFalse(verify_thumb_sig(43, 1_700_003_600, sig, secret=secret, now=1_700_000_100))  # wrong id

        # Test actual HTTP route on MCP Starlette app
        thumb_dir = tempfile.mkdtemp(prefix="adscloud-mcp-thumb-")
        os.makedirs(os.path.join(thumb_dir, "0"), exist_ok=True)
        jpg = _jpeg_bytes((20, 120, 220))
        with open(os.path.join(thumb_dir, "0", "42.jpg"), "wb") as f:
            f.write(jpg)

        with mock.patch.dict(os.environ, {
            "VISUAL_THUMB_SIGNING_KEY": secret,
            "VISUAL_THUMB_DIR": thumb_dir,
        }):
            app = mcp_server.build_http_app("mcp-secret-token-1234567890")
            c = TestClient(app)
            valid_url = sign_thumb_url(42, secret=secret, ttl_sec=3600)
            r_ok = c.get(valid_url)
            self.assertEqual(r_ok.status_code, 200)
            self.assertEqual(r_ok.headers["content-type"], "image/jpeg")
            self.assertIn("private", r_ok.headers.get("cache-control", ""))
            self.assertEqual(r_ok.content, jpg)

            # Tampered signature rejected
            r_bad = c.get(valid_url[:-4] + "0000")
            self.assertEqual(r_bad.status_code, 403)

            # Non-numeric / traversal rejected
            r_trav = c.get("/visual/thumb/..%2Fetc%2Fpasswd?exp=9999999999&sig=abc")
            self.assertIn(r_trav.status_code, (400, 401, 403, 404))

    def test_internal_thumb_serves_duplicate_media_via_db_thumb_path(self):
        drop_schema(db)
        ensure_schema(db, store_kind="local")
        thumb_dir = tempfile.mkdtemp(prefix="adscloud-dup-thumb-")
        os.makedirs(os.path.join(thumb_dir, "0"), exist_ok=True)
        jpg = _jpeg_bytes((210, 90, 30))

        db._execute(
            "INSERT INTO visual_media (media_key, kind, status, thumb_path) "
            "VALUES ('i:donor.jpg', 'image', 'ok', '')"
        )
        donor_id = int(db._query_one("SELECT id FROM visual_media WHERE media_key='i:donor.jpg'")["id"])
        donor_rel = f"{donor_id // 1000}/{donor_id}.jpg"
        os.makedirs(os.path.join(thumb_dir, str(donor_id // 1000)), exist_ok=True)
        with open(os.path.join(thumb_dir, str(donor_id // 1000), f"{donor_id}.jpg"), "wb") as f:
            f.write(jpg)
        db._execute("UPDATE visual_media SET thumb_path = ? WHERE id = ?", (donor_rel, donor_id))

        # Duplicate media shares donor's thumb_path; no {dup_id}.jpg file exists on disk
        db._execute(
            "INSERT INTO visual_media (media_key, kind, status, thumb_path) "
            "VALUES ('i:dup.jpg', 'image', 'ok', ?)",
            (donor_rel,),
        )
        dup_id = int(db._query_one("SELECT id FROM visual_media WHERE media_key='i:dup.jpg'")["id"])
        self.assertNotEqual(dup_id, donor_id)

        tok = "dup-thumb-secret-token-123456"
        app = embed_service.create_app(
            db_obj=db,
            store=LocalStore(db),
            embedder=FakeEmbedder(),
            token=tok,
            thumb_dir=thumb_dir,
            index_enabled=False,
        )
        client = TestClient(app)

        # Auth still enforced
        self.assertEqual(client.get(f"/internal/thumb/{dup_id}").status_code, 401)
        self.assertEqual(
            client.get(f"/internal/thumb/{dup_id}", headers={"Authorization": "Bearer wrong"}).status_code,
            401,
        )

        # Duplicate media_id resolves through DB thumb_path and serves donor JPEG
        r_dup = client.get(f"/internal/thumb/{dup_id}", headers={"Authorization": f"Bearer {tok}"})
        self.assertEqual(r_dup.status_code, 200)
        self.assertEqual(r_dup.headers["content-type"], "image/jpeg")
        self.assertEqual(r_dup.content, jpg)

        # Non-existent media_id returns 404
        r_missing = client.get("/internal/thumb/999999", headers={"Authorization": f"Bearer {tok}"})
        self.assertEqual(r_missing.status_code, 404)

    def test_internal_thumb_rejects_path_traversal_in_db_thumb_path(self):
        drop_schema(db)
        ensure_schema(db, store_kind="local")
        parent_dir = tempfile.mkdtemp(prefix="adscloud-trav-parent-")
        thumb_dir = os.path.join(parent_dir, "thumbs")
        os.makedirs(os.path.join(thumb_dir, "0"), exist_ok=True)
        secret_file = os.path.join(parent_dir, "secret.jpg")
        with open(secret_file, "wb") as f:
            f.write(b"TOP-SECRET-BYTES")

        tok = "trav-thumb-secret-token-123456"
        app = embed_service.create_app(
            db_obj=db,
            store=LocalStore(db),
            embedder=FakeEmbedder(),
            token=tok,
            thumb_dir=thumb_dir,
            index_enabled=False,
        )
        client = TestClient(app)

        bad_paths = [
            ("../secret.jpg", 400),
            ("0/../../secret.jpg", 400),
            (secret_file, 400),
            ("/etc/passwd", 400),
            ("..", 400),
            (".", 404),
        ]
        for idx, (bad, expected_status) in enumerate(bad_paths):
            db._execute(
                "INSERT INTO visual_media (media_key, kind, status, thumb_path) "
                "VALUES (?, 'image', 'ok', ?)",
                (f"i:bad-{idx}.jpg", bad),
            )
            mid = int(db._query_one("SELECT id FROM visual_media WHERE media_key = ?", (f"i:bad-{idx}.jpg",))["id"])
            resp = client.get(f"/internal/thumb/{mid}", headers={"Authorization": f"Bearer {tok}"})
            self.assertEqual(resp.status_code, expected_status, f"bad thumb_path={bad!r} returned {resp.status_code}")
            self.assertNotIn(b"TOP-SECRET-BYTES", resp.content)

    def test_signed_mcp_thumb_proxy_duplicate_and_hmac(self):
        drop_schema(db)
        ensure_schema(db, store_kind="local")
        thumb_dir = tempfile.mkdtemp(prefix="adscloud-proxy-thumb-")
        os.makedirs(os.path.join(thumb_dir, "0"), exist_ok=True)
        jpg = _jpeg_bytes((50, 160, 210))

        db._execute(
            "INSERT INTO visual_media (media_key, kind, status, thumb_path) "
            "VALUES ('i:p-donor.jpg', 'image', 'ok', '')"
        )
        donor_id = int(db._query_one("SELECT id FROM visual_media WHERE media_key='i:p-donor.jpg'")["id"])
        donor_rel = f"{donor_id // 1000}/{donor_id}.jpg"
        with open(os.path.join(thumb_dir, str(donor_id // 1000), f"{donor_id}.jpg"), "wb") as f:
            f.write(jpg)
        db._execute("UPDATE visual_media SET thumb_path = ? WHERE id = ?", (donor_rel, donor_id))

        db._execute(
            "INSERT INTO visual_media (media_key, kind, status, thumb_path) "
            "VALUES ('i:p-dup.jpg', 'image', 'ok', ?)",
            (donor_rel,),
        )
        dup_id = int(db._query_one("SELECT id FROM visual_media WHERE media_key='i:p-dup.jpg'")["id"])

        embed_tok = "embed-proxy-secret-token-123456"
        sign_secret = "s" * 40
        embed_app = embed_service.create_app(
            db_obj=db,
            store=LocalStore(db),
            embedder=FakeEmbedder(),
            token=embed_tok,
            thumb_dir=thumb_dir,
            index_enabled=False,
        )
        embed_tc = TestClient(embed_app)

        def proxy_handler(request: httpx.Request) -> httpx.Response:
            r = embed_tc.get(
                str(request.url.path),
                headers={"Authorization": request.headers.get("authorization", "")},
            )
            return httpx.Response(r.status_code, content=r.content, headers=dict(r.headers))

        proxy_client = lambda: httpx.Client(
            transport=httpx.MockTransport(proxy_handler),
            base_url="http://embedder:5004",
            headers={"Authorization": f"Bearer {embed_tok}"},
        )

        with mock.patch.object(mcp_server, "_visual_http_client", side_effect=proxy_client), \
             mock.patch.dict(os.environ, {
                 "VISUAL_THUMB_SIGNING_KEY": sign_secret,
                 "VISUAL_THUMB_DIR": "",
             }):
            mcp_app = mcp_server.build_http_app("mcp-secret-token-1234567890")
            c = TestClient(mcp_app)
            valid_url = sign_thumb_url(dup_id, secret=sign_secret, ttl_sec=3600)
            r_ok = c.get(valid_url)
            self.assertEqual(r_ok.status_code, 200)
            self.assertEqual(r_ok.headers["content-type"], "image/jpeg")
            self.assertEqual(r_ok.content, jpg)

            r_bad = c.get(valid_url[:-4] + "ffff")
            self.assertEqual(r_bad.status_code, 403)


if __name__ == "__main__":
    unittest.main()
