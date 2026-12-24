# -*- coding: utf-8 -*-
"""Schema management and rollback for visual_* tables (Task 1).

Called exclusively by embed_service.py (or tests/tools) — never from db/core.py
so the web dashboard startup path remains untouched.
"""
from __future__ import annotations

import hashlib
import os

VALID_STORES = ("local", "pgvector", "qdrant")
VISUAL_TABLES = (
    "visual_vectors",
    "visual_media_ads",
    "visual_media",
    "visual_index_state",
)


class VisualConfigError(RuntimeError):
    """Raised when visual search configuration is missing or invalid."""

    def __init__(self, message: str, code: str = "invalid_visual_config") -> None:
        super().__init__(message)
        self.code = code


def model_slug(model_version: str) -> str:
    """Short deterministic ASCII slug for index / collection names."""
    mv = str(model_version or "").strip()
    if not mv:
        raise ValueError("model_version must be non-empty")
    return hashlib.sha256(mv.encode("utf-8")).hexdigest()[:12]


def resolve_store_kind(db, env_val: str | None = None) -> str:
    """Resolve and strictly validate VISUAL_STORE.

    In production (DATABASE_URL set or db.is_postgres), VISUAL_STORE must be
    configured explicitly (no silent default) and cannot be 'local'.
    """
    raw = os.environ.get("VISUAL_STORE", "") if env_val is None else str(env_val)
    val = raw.strip().lower()
    is_prod = bool(os.environ.get("DATABASE_URL", "").strip()) or bool(getattr(db, "is_postgres", False))

    if not val:
        if is_prod:
            raise VisualConfigError(
                "VISUAL_STORE must be set explicitly in production ('qdrant' or 'pgvector').",
                code="visual_store_not_configured",
            )
        return "local"

    if val not in VALID_STORES:
        raise VisualConfigError(
            f"Unsupported VISUAL_STORE={val!r}; expected one of {', '.join(VALID_STORES)}.",
            code="invalid_visual_store",
        )

    if val == "local" and is_prod:
        raise VisualConfigError(
            "VISUAL_STORE='local' is only allowed in local development/tests without DATABASE_URL.",
            code="invalid_visual_store",
        )

    return val


def pgvector_hnsw_index_sql(
    model_version: str,
    dim: int,
    m: int = 16,
    ef_construction: int = 64,
) -> str:
    """Build DDL for a partial HNSW cosine index scoped to one model_version."""
    dim_i = int(dim)
    if dim_i <= 0:
        raise ValueError("dim must be positive")
    slug = model_slug(model_version)
    mv_sql = str(model_version).replace("'", "''")
    return (
        f"CREATE INDEX IF NOT EXISTS visual_vectors_hnsw_{slug} "
        f"ON visual_vectors USING hnsw ((embedding::vector({dim_i})) vector_cosine_ops) "
        f"WITH (m={int(m)}, ef_construction={int(ef_construction)}) "
        f"WHERE model_version = '{mv_sql}'"
    )


def ensure_pgvector_hnsw_index(
    db,
    model_version: str,
    dim: int,
    m: int = 16,
    ef_construction: int = 64,
) -> None:
    """Create the partial HNSW index for a registered model_version on Postgres."""
    if not getattr(db, "is_postgres", False):
        return
    sql = pgvector_hnsw_index_sql(model_version, dim, m=m, ef_construction=ef_construction)
    db._execute(sql)


def ensure_schema(db, store_kind: str | None = None) -> str:
    """Idempotently create visual_* tables and indexes. Returns resolved store kind."""
    kind = resolve_store_kind(db, env_val=store_kind)
    is_pg = bool(getattr(db, "is_postgres", False))
    id_col = "SERIAL PRIMARY KEY" if is_pg else "INTEGER PRIMARY KEY AUTOINCREMENT"

    conn = db._connect()
    try:
        cur = conn.cursor()
        cur.execute(
            f"""
            CREATE TABLE IF NOT EXISTS visual_media (
                id {id_col},
                media_key TEXT UNIQUE NOT NULL,
                sha256 TEXT,
                phash BIGINT,
                kind TEXT NOT NULL DEFAULT 'image',
                status TEXT NOT NULL DEFAULT 'pending',
                fail_reason TEXT,
                tries INTEGER NOT NULL DEFAULT 0,
                next_try_at TEXT,
                thumb_path TEXT,
                width INTEGER,
                height INTEGER,
                indexed_at TEXT
            )
            """
        )
        cur.execute(
            "CREATE INDEX IF NOT EXISTS idx_visual_media_sha256 ON visual_media (sha256)"
        )
        cur.execute(
            "CREATE INDEX IF NOT EXISTS idx_visual_media_status_try "
            "ON visual_media (status, next_try_at)"
        )
        cur.execute(
            """
            CREATE TABLE IF NOT EXISTS visual_media_ads (
                media_id INTEGER NOT NULL,
                ad_id TEXT NOT NULL,
                PRIMARY KEY (media_id, ad_id)
            )
            """
        )
        cur.execute(
            "CREATE INDEX IF NOT EXISTS idx_visual_media_ads_ad_id "
            "ON visual_media_ads (ad_id)"
        )
        cur.execute(
            """
            CREATE TABLE IF NOT EXISTS visual_index_state (
                key TEXT PRIMARY KEY,
                value TEXT
            )
            """
        )

        if kind == "local":
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS visual_vectors (
                    media_id INTEGER NOT NULL,
                    model_version TEXT NOT NULL,
                    embedding BLOB NOT NULL,
                    PRIMARY KEY (media_id, model_version)
                )
                """
            )
        elif kind == "pgvector":
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS visual_vectors (
                    media_id INTEGER NOT NULL,
                    model_version TEXT NOT NULL,
                    embedding vector NOT NULL,
                    PRIMARY KEY (media_id, model_version)
                )
                """
            )
        # kind == "qdrant": vectors live in Qdrant collections (adscloud_<slug>),
        # so visual_vectors is intentionally not created in SQL.

        conn.commit()
    finally:
        conn.close()
    return kind


def drop_schema(db) -> None:
    """Rollback: drop ONLY visual_* tables, leaving all existing tables untouched."""
    conn = db._connect()
    try:
        cur = conn.cursor()
        for table in VISUAL_TABLES:
            cur.execute(f"DROP TABLE IF EXISTS {table}")
        conn.commit()
    finally:
        conn.close()
