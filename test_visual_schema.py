# -*- coding: utf-8 -*-
"""Tests for visual/schema.py (Task 1): idempotent schema, rollback, store rules.

Run with:  python -m unittest -v test_visual_schema
"""
from __future__ import annotations

import os
import tempfile
import unittest
from unittest import mock

_TMP_DIR = tempfile.mkdtemp(prefix="adscloud-vschema-")
os.environ["META_ADS_SQLITE"] = os.path.join(_TMP_DIR, "test.sqlite")
os.environ["DATABASE_URL"] = ""
os.environ["DB_CACHE_TTL"] = "0"

from db.core import Database  # noqa: E402
from visual.schema import (  # noqa: E402
    VisualConfigError,
    drop_schema,
    ensure_schema,
    model_slug,
    pgvector_hnsw_index_sql,
    resolve_store_kind,
)


class VisualSchemaTest(unittest.TestCase):
    def setUp(self):
        self.db = Database()
        drop_schema(self.db)
        self.db._execute("DELETE FROM meta_ads")

    def _sqlite_tables(self) -> set[str]:
        rows = self.db._query("SELECT name FROM sqlite_master WHERE type='table'")
        return {r["name"] for r in rows}

    def _sqlite_indexes(self) -> set[str]:
        rows = self.db._query("SELECT name FROM sqlite_master WHERE type='index'")
        return {r["name"] for r in rows}

    def test_ensure_schema_idempotent(self):
        ensure_schema(self.db, store_kind="local")
        ensure_schema(self.db, store_kind="local")  # second call must not error
        tables = self._sqlite_tables()
        for t in ("visual_media", "visual_media_ads", "visual_vectors", "visual_index_state"):
            self.assertIn(t, tables)
        idxs = self._sqlite_indexes()
        self.assertIn("idx_visual_media_sha256", idxs)
        self.assertIn("idx_visual_media_status_try", idxs)
        self.assertIn("idx_visual_media_ads_ad_id", idxs)

    def test_ensure_schema_qdrant_skips_visual_vectors_table(self):
        ensure_schema(self.db, store_kind="qdrant")
        tables = self._sqlite_tables()
        for t in ("visual_media", "visual_media_ads", "visual_index_state"):
            self.assertIn(t, tables)
        self.assertNotIn("visual_vectors", tables)

    def test_drop_schema_removes_only_visual_tables(self):
        self.db.save_ad({
            "ad_id": "keep-1", "page_name": "Shop", "page_id": "p1",
            "start_date": "2026-12-01", "is_active": True,
            "link_url": "https://shop.dz/p", "store_domain": "shop.dz",
            "body": "منتج", "cta_text": "SHOP_NOW", "collation_count": 1,
        }, query="kw")
        ensure_schema(self.db, store_kind="local")
        drop_schema(self.db)
        tables = self._sqlite_tables()
        for t in ("visual_media", "visual_media_ads", "visual_vectors", "visual_index_state"):
            self.assertNotIn(t, tables)
        self.assertIn("meta_ads", tables)
        row = self.db._query_one("SELECT ad_id FROM meta_ads WHERE ad_id = ?", ("keep-1",))
        self.assertIsNotNone(row)
        self.assertEqual(row["ad_id"], "keep-1")

    def test_visual_store_requires_explicit_value_in_production(self):
        fake_pg = mock.Mock(is_postgres=True)
        with mock.patch.dict(os.environ, {"DATABASE_URL": "postgresql://u:p@h/db", "VISUAL_STORE": ""}):
            with self.assertRaises(VisualConfigError) as ctx:
                resolve_store_kind(fake_pg)
            self.assertEqual(ctx.exception.code, "visual_store_not_configured")
        with mock.patch.dict(os.environ, {"DATABASE_URL": "postgresql://u:p@h/db", "VISUAL_STORE": "local"}):
            with self.assertRaises(VisualConfigError):
                resolve_store_kind(fake_pg)
        with mock.patch.dict(os.environ, {"DATABASE_URL": "postgresql://u:p@h/db", "VISUAL_STORE": "qdrant"}):
            self.assertEqual(resolve_store_kind(fake_pg), "qdrant")
        with mock.patch.dict(os.environ, {"DATABASE_URL": "", "VISUAL_STORE": ""}):
            self.assertEqual(resolve_store_kind(self.db), "local")

    def test_pgvector_partial_hnsw_index_sql_per_model_version(self):
        mv = "facebook/dinov2-small@v1:rgb384"
        slug = model_slug(mv)
        self.assertTrue(slug.isalnum() and 8 <= len(slug) <= 16)
        sql = pgvector_hnsw_index_sql(mv, 384)
        self.assertIn(f"visual_vectors_hnsw_{slug}", sql)
        self.assertIn("USING hnsw", sql)
        self.assertIn("embedding::vector(384)", sql)
        self.assertIn("vector_cosine_ops", sql)
        self.assertIn(f"WHERE model_version = '{mv}'", sql)


if __name__ == "__main__":
    unittest.main()
