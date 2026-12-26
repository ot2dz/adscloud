# -*- coding: utf-8 -*-
"""Internal visual embedding & background indexing HTTP service (Task 7).

Runs as a separate internal-only container (`adscloud-embedder`, port 5004):
- GET  /health                  -> unauthenticated status (no secrets/paths)
- POST /embed                   -> Bearer EMBED_SERVICE_TOKEN; in-memory embed with CPU priority
- GET  /internal/thumb/{id}     -> Bearer EMBED_SERVICE_TOKEN; serves JPEG thumbnail for numeric media_id
- Background indexer thread     -> discover + process_batch with preemption and reduced CPU threads
"""
from __future__ import annotations

import argparse
import base64
import binascii
import contextlib
import hmac
import logging
import os
import signal
import sys
import threading
import time
from pathlib import Path
from typing import Callable, Optional

from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from starlette.routing import Route

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import config  # noqa: E402,F401
from visual.embedder import Embedder, get_embedder  # noqa: E402
from visual.hashing import phash64  # noqa: E402
from visual.indexer import current_rss_mb, release_memory, run_forever  # noqa: E402
from visual.media import ImageError, decode_image, fetch_image_bytes  # noqa: E402
from visual.schema import VisualConfigError, ensure_schema, resolve_store_kind  # noqa: E402
from visual.store import VectorStore, get_store  # noqa: E402

logger = logging.getLogger("adscloud.embed_service")


def _strip_data_uri(b64_text: str) -> str:
    s = str(b64_text or "").strip()
    if s.lower().startswith("data:") and "," in s:
        s = s.split(",", 1)[1].strip()
    return s


def _decode_b64_image(b64_text: str, max_bytes: int) -> bytes:
    cleaned = _strip_data_uri(b64_text)
    if not cleaned:
        raise ImageError("invalid_image", "Empty base64 payload")
    # Quick upper-bound check before allocating full decoded buffer
    if (len(cleaned) * 3) // 4 > max_bytes + 64:
        raise ImageError("too_large", f"Base64 payload exceeds {max_bytes} bytes")
    try:
        raw = base64.b64decode(cleaned, validate=True)
    except (binascii.Error, ValueError) as exc:
        raise ImageError("invalid_image", f"Invalid base64: {exc}") from exc
    if len(raw) > max_bytes:
        raise ImageError("too_large", f"Decoded size {len(raw)} exceeds {max_bytes}")
    return raw


def _set_torch_threads(n: int) -> None:
    try:
        import torch  # noqa: PLC0415

        torch.set_num_threads(max(1, int(n)))
    except Exception:
        pass


def _indexer_counts(db_obj) -> dict:
    counts = {"pending": 0, "ok": 0, "failed": 0, "skipped": 0}
    try:
        rows = db_obj._query("SELECT status, COUNT(*) AS c FROM visual_media GROUP BY status")
        for r in rows:
            st = str(r.get("status") or "")
            if st in counts:
                counts[st] = int(r["c"])
    except Exception:
        pass
    return counts


def _authorized(request: Request, token: str) -> bool:
    auth = request.headers.get("authorization", "")
    provided = auth.split(" ", 1)[1].strip() if auth.lower().startswith("bearer ") else ""
    return bool(provided) and hmac.compare_digest(provided, token)


def create_app(
    *,
    db_obj,
    store: VectorStore,
    embedder: Embedder,
    token: str,
    store_kind: str = "local",
    thumb_dir: str = "",
    max_bytes: int = 8_000_000,
    index_enabled: bool = True,
    poll_sec: int = 300,
    batch: int = 32,
    sub_batch: int = 8,
    preempt_event: Optional[threading.Event] = None,
    embed_lock: Optional[threading.Lock] = None,
    rss_soft_mb: float = 0.0,
    on_rss_exceeded: Optional[Callable[[float], None]] = None,
) -> Starlette:
    """Build the Starlette ASGI app for adscloud-embedder."""
    preempt = preempt_event or threading.Event()
    lock = embed_lock or threading.Lock()
    stop_event = threading.Event()
    active_queries = {"count": 0}
    query_state_lock = threading.Lock()
    total_cores = max(1, os.cpu_count() or 2)
    query_threads = int(os.environ.get("VISUAL_QUERY_THREADS") or total_cores)
    indexer_threads = max(1, int(os.environ.get("VISUAL_INDEXER_THREADS") or (total_cores // 2 or 1)))
    indexer_thread: dict = {"thread": None}

    def _graceful_recycle(rss_mb: float) -> None:
        logger.warning(
            "adscloud-embedder RSS %.1f MiB remained above %.1f MiB; waiting for active /embed requests before graceful restart",
            rss_mb,
            rss_soft_mb,
        )
        deadline = time.monotonic() + 10.0
        while time.monotonic() < deadline:
            with query_state_lock:
                if active_queries["count"] == 0:
                    break
            time.sleep(0.05)
        try:
            os.kill(os.getpid(), signal.SIGTERM)
        except Exception:
            os._exit(0)

    rss_exceeded_cb = on_rss_exceeded or (_graceful_recycle if rss_soft_mb > 0 else None)

    async def health(request: Request) -> Response:
        th = indexer_thread.get("thread")
        counts = _indexer_counts(db_obj)
        return JSONResponse(
            {
                "ok": True,
                "model_version": embedder.model_version,
                "dim": embedder.dim,
                "store": store_kind,
                "rss_mb": round(current_rss_mb(), 1),
                "indexer": {
                    "running": bool(th and th.is_alive()),
                    **counts,
                },
            }
        )

    async def embed_endpoint(request: Request) -> Response:
        if not _authorized(request, token):
            return JSONResponse({"error": "unauthorized"}, status_code=401)
        try:
            payload = await request.json()
        except Exception:
            return JSONResponse({"error": "invalid_json"}, status_code=400)
        if not isinstance(payload, dict):
            return JSONResponse({"error": "invalid_json"}, status_code=400)

        url = str(payload.get("image_url") or "").strip()
        b64 = str(payload.get("image_base64") or "").strip()
        if bool(url) == bool(b64):
            return JSONResponse(
                {"error": "exactly one of image_url or image_base64 is required"},
                status_code=400,
            )

        try:
            if url:
                raw = fetch_image_bytes(url, max_bytes=max_bytes)
            else:
                raw = _decode_b64_image(b64, max_bytes=max_bytes)
            img = decode_image(raw, max_bytes=max_bytes)
            del raw
        except ImageError as exc:
            return JSONResponse({"error": exc.code}, status_code=400)

        try:
            ph = phash64(img)
            width, height = int(img.width), int(img.height)
            # Signal indexer to pause between sub-batches and give query full CPU priority
            with query_state_lock:
                active_queries["count"] += 1
                preempt.set()
            try:
                with lock:
                    _set_torch_threads(query_threads)
                    vec = embedder.embed([img])[0]
            finally:
                with query_state_lock:
                    active_queries["count"] = max(0, active_queries["count"] - 1)
                    if active_queries["count"] == 0:
                        _set_torch_threads(indexer_threads)
                        preempt.clear()
        finally:
            try:
                img.close()
            except Exception:
                pass

        return JSONResponse(
            {
                "vector": [float(x) for x in vec.tolist()],
                "phash": int(ph),
                "model_version": embedder.model_version,
                "width": width,
                "height": height,
            }
        )

    async def internal_thumb(request: Request) -> Response:
        if not _authorized(request, token):
            return JSONResponse({"error": "unauthorized"}, status_code=401)
        raw_id = str(request.path_params.get("media_id") or "")
        if not raw_id.isdigit():
            return JSONResponse({"error": "invalid_media_id"}, status_code=400)
        mid = int(raw_id)
        if mid <= 0 or not thumb_dir:
            return JSONResponse({"error": "not_found"}, status_code=404)
        p = db_obj._ph()
        row = db_obj._query_one(
            f"SELECT thumb_path FROM visual_media WHERE id = {p}",
            (mid,),
        )
        rel = str((row or {}).get("thumb_path") or "").strip()
        if not rel:
            return JSONResponse({"error": "not_found"}, status_code=404)
        if "\x00" in rel or "\\" in rel:
            return JSONResponse({"error": "invalid_thumb_path"}, status_code=400)
        rel_path = Path(rel)
        if rel_path.is_absolute() or rel.startswith("/"):
            return JSONResponse({"error": "invalid_thumb_path"}, status_code=400)
        base = Path(thumb_dir).resolve()
        candidate = (base / rel_path).resolve()
        try:
            candidate.relative_to(base)
        except ValueError:
            return JSONResponse({"error": "invalid_thumb_path"}, status_code=400)
        if candidate == base or not candidate.is_file():
            return JSONResponse({"error": "not_found"}, status_code=404)
        return Response(
            content=candidate.read_bytes(),
            media_type="image/jpeg",
            headers={
                "Cache-Control": "private, max-age=3600",
                "X-Content-Type-Options": "nosniff",
            },
        )

    @contextlib.asynccontextmanager
    async def lifespan(_app):
        if index_enabled:
            def _worker() -> None:
                _set_torch_threads(indexer_threads)
                run_forever(
                    db_obj,
                    store,
                    embedder,
                    stop_event,
                    poll_sec=poll_sec,
                    batch=batch,
                    thumb_dir=thumb_dir,
                    max_bytes=max_bytes,
                    preempt_event=preempt,
                    embed_lock=lock,
                    sub_batch=sub_batch,
                    cleanup_fn=release_memory,
                    rss_soft_mb=rss_soft_mb,
                    on_rss_exceeded=rss_exceeded_cb,
                )

            t = threading.Thread(target=_worker, name="visual-indexer", daemon=True)
            indexer_thread["thread"] = t
            t.start()
        try:
            yield
        finally:
            stop_event.set()
            th = indexer_thread.get("thread")
            if th and th.is_alive():
                th.join(timeout=5)

    return Starlette(
        routes=[
            Route("/health", health, methods=["GET"]),
            Route("/embed", embed_endpoint, methods=["POST"]),
            Route("/internal/thumb/{media_id}", internal_thumb, methods=["GET"]),
        ],
        lifespan=lifespan,
    )


def main() -> None:
    ap = argparse.ArgumentParser(description="AdsCloud internal visual embedder & indexer service")
    ap.add_argument("--host", default=os.environ.get("EMBED_HOST", "0.0.0.0"))
    ap.add_argument("--port", type=int, default=int(os.environ.get("EMBED_PORT", "5004")))
    args = ap.parse_args()

    token = (os.environ.get("EMBED_SERVICE_TOKEN") or "").strip()
    if len(token) < 16:
        raise SystemExit("EMBED_SERVICE_TOKEN (>=16 chars) is required")

    from db import db  # noqa: PLC0415

    try:
        store_kind = resolve_store_kind(db)
        ensure_schema(db, store_kind=store_kind)
        store = get_store(db, store_kind=store_kind)
    except VisualConfigError as exc:
        raise SystemExit(f"Startup refused: {exc.code}: {exc}") from exc

    embedder = get_embedder()
    index_enabled = (os.environ.get("VISUAL_INDEX_ENABLED", "on").strip().lower() in ("1", "true", "yes", "on"))
    thumb_dir = (os.environ.get("VISUAL_THUMB_DIR", "/data/visual_thumbs") or "").strip()
    max_bytes = int(os.environ.get("VISUAL_MAX_BYTES", "8000000") or 8_000_000)
    poll_sec = int(os.environ.get("VISUAL_POLL_SEC", "300") or 300)
    batch = int(os.environ.get("VISUAL_BATCH", "32") or 32)
    sub_batch = min(8, max(1, int(os.environ.get("VISUAL_SUB_BATCH", "8") or 8)))
    rss_soft_mb = float(os.environ.get("VISUAL_INDEXER_RSS_SOFT_MB", "1000") or 1000)

    app = create_app(
        db_obj=db,
        store=store,
        embedder=embedder,
        token=token,
        store_kind=store_kind,
        thumb_dir=thumb_dir,
        max_bytes=max_bytes,
        index_enabled=index_enabled,
        poll_sec=poll_sec,
        batch=batch,
        sub_batch=sub_batch,
        rss_soft_mb=rss_soft_mb,
    )

    import uvicorn  # noqa: PLC0415

    uvicorn.run(app, host=args.host, port=args.port, log_level="info")


if __name__ == "__main__":
    main()
