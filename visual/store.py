# -*- coding: utf-8 -*-
"""Vector storage backends: LocalStore (SQLite), QdrantStore (on_disk), PgVectorStore (Task 4)."""
from __future__ import annotations

import os
from abc import ABC, abstractmethod
from typing import Iterable, Optional

import httpx
import numpy as np

from visual.schema import (
    VisualConfigError,
    ensure_pgvector_hnsw_index,
    model_slug,
    resolve_store_kind,
)


def _as_unit_vec(vec: np.ndarray) -> np.ndarray:
    v = np.asarray(vec, dtype=np.float32).reshape(-1)
    norm = float(np.linalg.norm(v))
    return (v / norm).astype(np.float32, copy=False) if norm > 1e-12 else v


class VectorStore(ABC):
    """Abstract ANN/exact cosine vector store scoped by model_version."""

    @abstractmethod
    def upsert(self, model_version: str, items: list[tuple[int, np.ndarray]]) -> None:
        """Insert or replace (media_id, vector) pairs for model_version."""

    @abstractmethod
    def query(self, model_version: str, vec: np.ndarray, k: int) -> list[tuple[int, float]]:
        """Return top-k (media_id, cosine_similarity) pairs sorted descending."""

    @abstractmethod
    def get_vector(self, model_version: str, media_id: int) -> Optional[np.ndarray]:
        """Return stored float32 vector for (model_version, media_id), or None."""

    @abstractmethod
    def count(self, model_version: str) -> int:
        """Return number of stored vectors for model_version."""


class LocalStore(VectorStore):
    """Exact cosine search over SQLite visual_vectors BLOBs (dev/tests only)."""

    def __init__(self, db) -> None:
        self.db = db

    def upsert(self, model_version: str, items: list[tuple[int, np.ndarray]]) -> None:
        if not items:
            return
        conn = self.db._connect()
        try:
            cur = conn.cursor()
            rows = [
                (int(media_id), str(model_version), _as_unit_vec(vec).tobytes())
                for media_id, vec in items
            ]
            cur.executemany(
                "INSERT OR REPLACE INTO visual_vectors (media_id, model_version, embedding) "
                "VALUES (?, ?, ?)",
                rows,
            )
            conn.commit()
        finally:
            conn.close()

    def query(self, model_version: str, vec: np.ndarray, k: int) -> list[tuple[int, float]]:
        k = max(1, int(k))
        q = _as_unit_vec(vec)
        rows = self.db._query(
            "SELECT media_id, embedding FROM visual_vectors WHERE model_version = ?",
            (str(model_version),),
        )
        if not rows:
            return []
        ids = [int(r["media_id"]) for r in rows]
        mats = [np.frombuffer(r["embedding"], dtype=np.float32) for r in rows]
        mat = np.stack(mats, axis=0)
        sims = mat @ q
        order = np.argsort(-sims)[:k]
        return [(ids[int(i)], float(sims[int(i)])) for i in order]

    def get_vector(self, model_version: str, media_id: int) -> Optional[np.ndarray]:
        row = self.db._query_one(
            "SELECT embedding FROM visual_vectors WHERE model_version = ? AND media_id = ?",
            (str(model_version), int(media_id)),
        )
        if not row or row.get("embedding") is None:
            return None
        return np.frombuffer(row["embedding"], dtype=np.float32).copy()

    def count(self, model_version: str) -> int:
        row = self.db._query_one(
            "SELECT COUNT(*) AS c FROM visual_vectors WHERE model_version = ?",
            (str(model_version),),
        )
        return int(row["c"]) if row else 0


class QdrantStore(VectorStore):
    """Qdrant HTTP vector store with one on-disk collection per model_version."""

    def __init__(
        self,
        url: str,
        *,
        api_key: str = "",
        on_disk: bool = True,
        timeout: float = 15.0,
        client: Optional[httpx.Client] = None,
    ) -> None:
        self.url = url.rstrip("/")
        self.on_disk = bool(on_disk)
        self._ensured: set[str] = set()
        headers = {}
        if api_key:
            headers["api-key"] = api_key
        self._client = client or httpx.Client(
            base_url=self.url, headers=headers, timeout=timeout
        )

    @staticmethod
    def collection_name(model_version: str) -> str:
        return f"adscloud_{model_slug(model_version)}"

    def _ensure_collection(self, model_version: str, dim: int) -> str:
        col = self.collection_name(model_version)
        if col in self._ensured:
            return col
        resp = self._client.get(f"/collections/{col}")
        if resp.status_code == 200:
            self._ensured.add(col)
            return col
        if resp.status_code != 404:
            resp.raise_for_status()
        payload = {
            "vectors": {
                "size": int(dim),
                "distance": "Cosine",
                "on_disk": self.on_disk,
            },
            "hnsw_config": {
                "m": 16,
                "ef_construct": 64,
                "on_disk": self.on_disk,
            },
            "optimizers_config": {
                "memmap_threshold": 1000 if self.on_disk else 20000,
            },
        }
        create = self._client.put(f"/collections/{col}", json=payload)
        if create.status_code not in (200, 201, 409):
            create.raise_for_status()
        self._ensured.add(col)
        return col

    def upsert(self, model_version: str, items: list[tuple[int, np.ndarray]]) -> None:
        if not items:
            return
        dim = int(np.asarray(items[0][1]).reshape(-1).size)
        col = self._ensure_collection(model_version, dim)
        points = [
            {
                "id": int(media_id),
                "vector": _as_unit_vec(vec).tolist(),
                "payload": {"model_version": str(model_version)},
            }
            for media_id, vec in items
        ]
        resp = self._client.put(
            f"/collections/{col}/points",
            params={"wait": "true"},
            json={"points": points},
        )
        resp.raise_for_status()

    def query(self, model_version: str, vec: np.ndarray, k: int) -> list[tuple[int, float]]:
        k = max(1, int(k))
        col = self.collection_name(model_version)
        q = _as_unit_vec(vec).tolist()
        resp = self._client.post(
            f"/collections/{col}/points/search",
            json={
                "vector": q,
                "limit": k,
                "with_payload": False,
                "with_vector": False,
                "params": {"hnsw_ef": min(max(128, k), 256)},
            },
        )
        if resp.status_code == 404:
            return []
        resp.raise_for_status()
        data = resp.json().get("result") or []
        return [(int(hit["id"]), float(hit["score"])) for hit in data]

    def get_vector(self, model_version: str, media_id: int) -> Optional[np.ndarray]:
        col = self.collection_name(model_version)
        resp = self._client.get(
            f"/collections/{col}/points/{int(media_id)}",
            params={"with_vector": "true"},
        )
        if resp.status_code == 404:
            return None
        resp.raise_for_status()
        vec = (resp.json().get("result") or {}).get("vector")
        if vec is None:
            return None
        return np.asarray(vec, dtype=np.float32)

    def count(self, model_version: str) -> int:
        col = self.collection_name(model_version)
        resp = self._client.post(
            f"/collections/{col}/points/count",
            json={"exact": True},
        )
        if resp.status_code == 404:
            return 0
        resp.raise_for_status()
        return int((resp.json().get("result") or {}).get("count") or 0)


class PgVectorStore(VectorStore):
    """pgvector store using a partial HNSW cosine index per model_version."""

    def __init__(self, db) -> None:
        self.db = db
        self._indexed_versions: set[str] = set()

    @staticmethod
    def _vec_literal(vec: np.ndarray) -> str:
        vals = _as_unit_vec(vec).tolist()
        return "[" + ",".join(f"{x:.7g}" for x in vals) + "]"

    def _ensure_index(self, model_version: str, dim: int) -> None:
        if model_version in self._indexed_versions:
            return
        ensure_pgvector_hnsw_index(self.db, model_version, dim)
        self._indexed_versions.add(model_version)

    def upsert(self, model_version: str, items: list[tuple[int, np.ndarray]]) -> None:
        if not items:
            return
        dim = int(np.asarray(items[0][1]).reshape(-1).size)
        self._ensure_index(model_version, dim)
        conn = self.db._connect()
        try:
            cur = conn.cursor()
            for media_id, vec in items:
                lit = self._vec_literal(vec)
                cur.execute(
                    "INSERT INTO visual_vectors (media_id, model_version, embedding) "
                    "VALUES (%s, %s, %s::vector) "
                    "ON CONFLICT (media_id, model_version) "
                    "DO UPDATE SET embedding = EXCLUDED.embedding",
                    (int(media_id), str(model_version), lit),
                )
            conn.commit()
        finally:
            conn.close()

    def query(self, model_version: str, vec: np.ndarray, k: int) -> list[tuple[int, float]]:
        k = max(1, int(k))
        v = _as_unit_vec(vec)
        dim = int(v.size)
        lit = self._vec_literal(v)
        ef = max(200, k)
        conn = self.db._connect()
        try:
            prev_ac = getattr(conn, "autocommit", True)
            conn.autocommit = False
            try:
                cur = conn.cursor()
                cur.execute("SET LOCAL hnsw.ef_search = %s", (ef,))
                try:
                    cur.execute("SET LOCAL hnsw.iterative_scan = relaxed_order")
                except Exception:
                    conn.rollback()
                    cur = conn.cursor()
                    cur.execute("SET LOCAL hnsw.ef_search = %s", (ef,))
                cur.execute(
                    f"SELECT media_id, 1 - ((embedding::vector({dim})) <=> %s::vector({dim})) AS sim "
                    f"FROM visual_vectors "
                    f"WHERE model_version = %s "
                    f"ORDER BY (embedding::vector({dim})) <=> %s::vector({dim}) "
                    f"LIMIT %s",
                    (lit, str(model_version), lit, k),
                )
                rows = cur.fetchall()
                conn.commit()
                return [(int(r[0]), float(r[1])) for r in rows]
            finally:
                conn.autocommit = prev_ac
        finally:
            conn.close()

    def get_vector(self, model_version: str, media_id: int) -> Optional[np.ndarray]:
        row = self.db._query_one(
            "SELECT embedding::text AS emb FROM visual_vectors "
            "WHERE model_version = %s AND media_id = %s",
            (str(model_version), int(media_id)),
        )
        if not row or not row.get("emb"):
            return None
        txt = str(row["emb"]).strip("[]")
        if not txt:
            return None
        return np.fromstring(txt, sep=",", dtype=np.float32)

    def count(self, model_version: str) -> int:
        row = self.db._query_one(
            "SELECT COUNT(*) AS c FROM visual_vectors WHERE model_version = %s",
            (str(model_version),),
        )
        return int(row["c"]) if row else 0


def get_store(
    db,
    *,
    store_kind: Optional[str] = None,
    qdrant_url: Optional[str] = None,
    qdrant_api_key: Optional[str] = None,
    client: Optional[httpx.Client] = None,
) -> VectorStore:
    """Instantiate the configured VectorStore with strict production validation."""
    kind = resolve_store_kind(db, env_val=store_kind)
    if kind == "local":
        return LocalStore(db)
    if kind == "pgvector":
        return PgVectorStore(db)
    if kind == "qdrant":
        url = (
            os.environ.get("QDRANT_URL", "") if qdrant_url is None else qdrant_url
        ).strip()
        if not url:
            raise VisualConfigError(
                "QDRANT_URL is required when VISUAL_STORE=qdrant",
                code="qdrant_url_not_configured",
            )
        key = (
            os.environ.get("QDRANT_API_KEY", "")
            if qdrant_api_key is None
            else qdrant_api_key
        ).strip()
        on_disk = (os.environ.get("QDRANT_ON_DISK", "true").strip().lower() != "false")
        return QdrantStore(url, api_key=key, on_disk=on_disk, client=client)
    raise VisualConfigError(f"Unsupported store kind: {kind}", code="invalid_visual_store")
