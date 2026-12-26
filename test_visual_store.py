# -*- coding: utf-8 -*-
"""Tests for visual/embedder.py and visual/store.py (Task 4).

Run with:  python -m unittest -v test_visual_store
"""
from __future__ import annotations

import json
import os
import tempfile
import unittest
from unittest import mock

import httpx
import numpy as np
from PIL import Image, ImageDraw

_TMP_DIR = tempfile.mkdtemp(prefix="adscloud-vstore-")
os.environ["META_ADS_SQLITE"] = os.path.join(_TMP_DIR, "test.sqlite")
os.environ["DATABASE_URL"] = ""
os.environ["DB_CACHE_TTL"] = "0"
os.environ["VISUAL_EMBEDDER"] = "fake"

from db.core import Database  # noqa: E402
from visual.embedder import FakeEmbedder, get_embedder  # noqa: E402
from visual.schema import VisualConfigError, drop_schema, ensure_schema, model_slug  # noqa: E402
from visual.store import LocalStore, PgVectorStore, QdrantStore, get_store  # noqa: E402


def _unit(vals: list[float]) -> np.ndarray:
    v = np.asarray(vals, dtype=np.float32)
    return v / np.linalg.norm(v)


class _MockQdrant:
    """Minimal in-memory Qdrant HTTP handler for testing QdrantStore."""

    def __init__(self) -> None:
        self.collections: dict[str, dict] = {}
        self.points: dict[str, dict[int, list[float]]] = {}
        self.search_requests: list[dict] = []

    def handler(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        parts = [p for p in path.strip("/").split("/") if p]
        # GET /collections/{name}
        if request.method == "GET" and len(parts) == 2 and parts[0] == "collections":
            col = parts[1]
            if col not in self.collections:
                return httpx.Response(404, json={"status": {"error": "Not found"}})
            return httpx.Response(200, json={"result": self.collections[col]})
        # PUT /collections/{name}
        if request.method == "PUT" and len(parts) == 2 and parts[0] == "collections":
            col = parts[1]
            body = json.loads(request.content.decode("utf-8"))
            self.collections[col] = body
            self.points.setdefault(col, {})
            return httpx.Response(200, json={"result": True})
        # PUT /collections/{name}/points
        if request.method == "PUT" and len(parts) == 3 and parts[2] == "points":
            col = parts[1]
            body = json.loads(request.content.decode("utf-8"))
            for pt in body["points"]:
                self.points.setdefault(col, {})[int(pt["id"])] = pt["vector"]
            return httpx.Response(200, json={"result": {"status": "completed"}})
        # POST /collections/{name}/points/search
        if request.method == "POST" and len(parts) == 4 and parts[2] == "points" and parts[3] == "search":
            col = parts[1]
            if col not in self.collections:
                return httpx.Response(404, json={"status": {"error": "Not found"}})
            body = json.loads(request.content.decode("utf-8"))
            self.search_requests.append(body)
            q = np.asarray(body["vector"], dtype=np.float32)
            lim = int(body.get("limit", 10))
            scored = []
            for pid, vec in self.points.get(col, {}).items():
                v = np.asarray(vec, dtype=np.float32)
                sim = float(np.dot(q, v) / (np.linalg.norm(q) * np.linalg.norm(v) + 1e-12))
                scored.append({"id": pid, "score": sim})
            scored.sort(key=lambda r: r["score"], reverse=True)
            return httpx.Response(200, json={"result": scored[:lim]})
        # GET /collections/{name}/points/{id}
        if request.method == "GET" and len(parts) == 4 and parts[2] == "points":
            col, pid = parts[1], int(parts[3])
            vec = self.points.get(col, {}).get(pid)
            if vec is None:
                return httpx.Response(404, json={"status": {"error": "Not found"}})
            return httpx.Response(200, json={"result": {"id": pid, "vector": vec}})
        # POST /collections/{name}/points/count
        if request.method == "POST" and len(parts) == 4 and parts[2] == "points" and parts[3] == "count":
            col = parts[1]
            if col not in self.collections:
                return httpx.Response(404, json={"status": {"error": "Not found"}})
            return httpx.Response(200, json={"result": {"count": len(self.points.get(col, {}))}})
        return httpx.Response(400, json={"status": {"error": f"Unhandled {request.method} {path}"}})


class VisualStoreTest(unittest.TestCase):
    def setUp(self):
        self.db = Database()
        drop_schema(self.db)
        ensure_schema(self.db, store_kind="local")
        self.store = LocalStore(self.db)

    def test_query_returns_nearest_first(self):
        mv = "m@v1"
        v_a = _unit([1.0, 0.0, 0.0, 0.0])
        v_b = _unit([0.8, 0.6, 0.0, 0.0])
        v_c = _unit([0.0, 1.0, 0.0, 0.0])
        self.store.upsert(mv, [(1, v_a), (2, v_b), (3, v_c)])
        hits = self.store.query(mv, v_a, k=3)
        self.assertEqual([h[0] for h in hits], [1, 2, 3])
        self.assertAlmostEqual(hits[0][1], 1.0, places=5)
        self.assertAlmostEqual(hits[1][1], 0.8, places=5)
        self.assertAlmostEqual(hits[2][1], 0.0, places=5)

    def test_model_versions_never_mix(self):
        v1 = _unit([1.0, 0.0, 0.0, 0.0])
        v2 = _unit([0.0, 1.0, 0.0, 0.0])
        self.store.upsert("model@v1", [(10, v1)])
        self.store.upsert("model@v2", [(20, v2)])
        hits_v1 = self.store.query("model@v1", v1, k=5)
        hits_v2 = self.store.query("model@v2", v1, k=5)
        self.assertEqual([h[0] for h in hits_v1], [10])
        self.assertEqual([h[0] for h in hits_v2], [20])
        self.assertEqual(self.store.count("model@v1"), 1)
        self.assertEqual(self.store.count("model@v2"), 1)
        self.assertIsNone(self.store.get_vector("model@v2", 10))

    def test_upsert_replaces_same_media(self):
        mv = "m@v1"
        self.store.upsert(mv, [(5, _unit([1.0, 0.0, 0.0, 0.0]))])
        self.store.upsert(mv, [(5, _unit([0.0, 1.0, 0.0, 0.0]))])
        self.assertEqual(self.store.count(mv), 1)
        vec = self.store.get_vector(mv, 5)
        self.assertIsNotNone(vec)
        self.assertAlmostEqual(float(vec[1]), 1.0, places=5)

    def test_qdrant_store_creates_on_disk_collection_and_queries(self):
        mq = _MockQdrant()
        client = httpx.Client(transport=httpx.MockTransport(mq.handler), base_url="http://qdrant:6333")
        qs = QdrantStore("http://qdrant:6333", client=client, on_disk=True)
        mv = "dinov2-small@v1"
        col = f"adscloud_{model_slug(mv)}"

        qs.upsert(mv, [(101, _unit([1, 0, 0, 0])), (102, _unit([0.6, 0.8, 0, 0]))])
        self.assertIn(col, mq.collections)
        self.assertTrue(mq.collections[col]["vectors"]["on_disk"])
        self.assertTrue(mq.collections[col]["hnsw_config"]["on_disk"])

        hits = qs.query(mv, _unit([1, 0, 0, 0]), k=2)
        self.assertEqual([h[0] for h in hits], [101, 102])
        self.assertEqual(qs.count(mv), 2)
        self.assertIsNotNone(qs.get_vector(mv, 101))
        self.assertIsNone(qs.get_vector(mv, 999))

        # Model version isolation in Qdrant
        self.assertEqual(qs.count("other@v2"), 0)
        self.assertEqual(qs.query("other@v2", _unit([1, 0, 0, 0]), k=5), [])

    def test_qdrant_query_caps_hnsw_ef_at_256(self):
        mq = _MockQdrant()
        client = httpx.Client(transport=httpx.MockTransport(mq.handler), base_url="http://qdrant:6333")
        qs = QdrantStore("http://qdrant:6333", client=client, on_disk=True)
        mv = "siglip@v1"
        qs.upsert(mv, [(1, _unit([1, 0, 0, 0]))])

        qs.query(mv, _unit([1, 0, 0, 0]), k=50)
        qs.query(mv, _unit([1, 0, 0, 0]), k=150)
        qs.query(mv, _unit([1, 0, 0, 0]), k=500)
        qs.query(mv, _unit([1, 0, 0, 0]), k=4000)

        efs = [req["params"]["hnsw_ef"] for req in mq.search_requests]
        lims = [req["limit"] for req in mq.search_requests]
        self.assertEqual(lims, [50, 150, 500, 4000])
        self.assertEqual(efs, [128, 150, 256, 256])

    def test_qdrant_requires_url(self):
        with mock.patch.dict(os.environ, {"VISUAL_STORE": "qdrant", "QDRANT_URL": ""}):
            with self.assertRaises(VisualConfigError) as ctx:
                get_store(self.db)
            self.assertEqual(ctx.exception.code, "qdrant_url_not_configured")

    def test_fake_embedder_deterministic_and_normalized(self):
        emb = get_embedder()
        self.assertIsInstance(emb, FakeEmbedder)
        im1 = Image.new("RGB", (64, 64), (200, 40, 20))
        im2 = Image.new("RGB", (64, 64), (20, 40, 200))
        d = ImageDraw.Draw(im1)
        d.rectangle([10, 10, 50, 50], fill=(255, 255, 255))
        vecs1 = emb.embed([im1, im2])
        vecs2 = emb.embed([im1, im2])
        self.assertEqual(vecs1.shape, (2, emb.dim))
        self.assertEqual(vecs1.dtype, np.float32)
        np.testing.assert_allclose(vecs1, vecs2, atol=1e-6)
        norms = np.linalg.norm(vecs1, axis=1)
        np.testing.assert_allclose(norms, [1.0, 1.0], atol=1e-5)

    @unittest.skipUnless(os.environ.get("TEST_PG_URL"), "TEST_PG_URL not set")
    def test_pgvector_store(self):
        from db.core import Database as _DB
        pg_db = _DB(os.environ["TEST_PG_URL"])
        ensure_schema(pg_db, store_kind="pgvector")
        store = PgVectorStore(pg_db)
        mv = "test_pgv@v1"
        v1 = _unit([1.0, 0.0, 0.0, 0.0])
        v2 = _unit([0.0, 1.0, 0.0, 0.0])
        store.upsert(mv, [(1, v1), (2, v2)])
        hits = store.query(mv, v1, k=2)
        self.assertEqual(hits[0][0], 1)


if __name__ == "__main__":
    unittest.main()
