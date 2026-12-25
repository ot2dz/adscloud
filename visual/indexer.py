# -*- coding: utf-8 -*-
"""Resumable backfill and incremental visual indexing pipeline (Task 5)."""
from __future__ import annotations

import ctypes
import gc
import logging
import os
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Callable, Optional

import lifecycle
from visual.embedder import Embedder
from visual.hashing import phash64, sha256_bytes
from visual.media import ImageError, decode_image, fetch_image_bytes, make_thumb
from visual.store import VectorStore

logger = logging.getLogger("adscloud.visual.indexer")

BACKOFF_HOURS = (1, 6, 24, 72)
MAX_TRIES = 5

_LIBC_LOCK = threading.Lock()
_LIBC_LOADED = False
_LIBC_HANDLE = None


def _get_glibc():
    global _LIBC_LOADED, _LIBC_HANDLE
    if _LIBC_LOADED:
        return _LIBC_HANDLE
    with _LIBC_LOCK:
        if not _LIBC_LOADED:
            try:
                libc = ctypes.CDLL("libc.so.6")
                libc.malloc_trim.argtypes = [ctypes.c_size_t]
                libc.malloc_trim.restype = ctypes.c_int
                _LIBC_HANDLE = libc
            except Exception:
                _LIBC_HANDLE = None
            _LIBC_LOADED = True
    return _LIBC_HANDLE


def release_memory() -> bool:
    """Run Python GC and glibc malloc_trim(0) safely (no-op trim on non-glibc)."""
    gc.collect()
    try:
        libc = _get_glibc()
        if libc is not None:
            return bool(libc.malloc_trim(0))
    except Exception:
        pass
    return False


def current_rss_mb() -> float:
    """Return current process resident memory (VmRSS) in MiB."""
    try:
        with open("/proc/self/status", "r", encoding="utf-8") as fh:
            for line in fh:
                if line.startswith("VmRSS:"):
                    parts = line.split()
                    if len(parts) >= 2:
                        return float(parts[1]) / 1024.0
    except Exception:
        pass
    try:
        import resource  # noqa: PLC0415

        ru = float(resource.getrusage(resource.RUSAGE_SELF).ru_maxrss)
        # macOS reports bytes; Linux/BSD report KiB
        return (ru / (1024.0 * 1024.0)) if os.uname().sysname == "Darwin" else (ru / 1024.0)
    except Exception:
        return 0.0


def _now_iso() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


def _set_state(db, key: str, value: str) -> None:
    p = db._ph()
    if getattr(db, "is_postgres", False):
        db._execute(
            f"INSERT INTO visual_index_state (key, value) VALUES ({p}, {p}) "
            f"ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value",
            (str(key), str(value)),
        )
    else:
        db._execute(
            "INSERT OR REPLACE INTO visual_index_state (key, value) VALUES (?, ?)",
            (str(key), str(value)),
        )


def discover(db, limit: int = 500) -> int:
    """Link unindexed dz ads to visual_media (pending) and revive reactivated skipped media."""
    p = db._ph()
    # Revive skipped media whose linked ad became active again.
    db._execute(
        "UPDATE visual_media "
        "SET status = 'pending', fail_reason = NULL, tries = 0, next_try_at = NULL "
        "WHERE status = 'skipped' AND EXISTS ("
        "  SELECT 1 FROM visual_media_ads vma "
        "  JOIN meta_ads m ON m.ad_id = vma.ad_id "
        "  WHERE vma.media_id = visual_media.id AND m.is_active = 1"
        ")"
    )

    rows = db._query(
        f"SELECT m.ad_id, m.preview_image_url, m.video_url, m.video_sd_url "
        f"FROM meta_ads m "
        f"LEFT JOIN visual_media_ads vma ON vma.ad_id = m.ad_id "
        f"WHERE vma.ad_id IS NULL "
        f"  AND (m.market IS NULL OR m.market = 'dz') "
        f"  AND COALESCE(TRIM(m.preview_image_url), '') <> '' "
        f"ORDER BY COALESCE(m.is_active, 0) DESC, COALESCE(m.collected_at, '') DESC "
        f"LIMIT {int(limit)}"
    )
    if not rows:
        return 0

    linked = 0
    conn = db._connect()
    try:
        cur = conn.cursor()
        for r in rows:
            mkey = lifecycle.creative_key(image_url=r.get("preview_image_url") or "")
            if not mkey:
                continue
            has_vid = bool((r.get("video_url") or "").strip() or (r.get("video_sd_url") or "").strip())
            kind = "video_thumb" if has_vid else "image"

            cur.execute(
                f"INSERT INTO visual_media (media_key, kind, status) "
                f"VALUES ({p}, {p}, 'pending') "
                f"ON CONFLICT (media_key) DO NOTHING",
                (mkey, kind),
            )
            cur.execute(
                f"SELECT id, status FROM visual_media WHERE media_key = {p}",
                (mkey,),
            )
            mrow = cur.fetchone()
            if not mrow:
                continue
            media_id = int(mrow[0])
            status = str(mrow[1] or "")
            cur.execute(
                f"INSERT INTO visual_media_ads (media_id, ad_id) VALUES ({p}, {p}) "
                f"ON CONFLICT (media_id, ad_id) DO NOTHING",
                (media_id, str(r["ad_id"])),
            )
            if status == "skipped":
                cur.execute(
                    f"UPDATE visual_media "
                    f"SET status = 'pending', fail_reason = NULL, tries = 0, next_try_at = NULL "
                    f"WHERE id = {p}",
                    (media_id,),
                )
            linked += 1
        conn.commit()
    finally:
        conn.close()
    return linked


def _save_thumb(thumb_dir: str, media_id: int, data: bytes) -> str:
    if not thumb_dir:
        return ""
    bucket = str(int(media_id) // 1000)
    rel = f"{bucket}/{int(media_id)}.jpg"
    full = Path(thumb_dir) / bucket / f"{int(media_id)}.jpg"
    full.parent.mkdir(parents=True, exist_ok=True)
    tmp = full.with_suffix(".jpg.tmp")
    tmp.write_bytes(data)
    tmp.replace(full)
    return rel


def _candidate_urls_for_media(db, media_id: int) -> tuple[list[str], bool]:
    """Return ordered candidate URLs (latest active ad first) and whether any linked ad is active."""
    p = db._ph()
    rows = db._query(
        f"SELECT m.preview_image_url, m.is_active, m.last_seen_active, m.collected_at "
        f"FROM visual_media_ads vma "
        f"JOIN meta_ads m ON m.ad_id = vma.ad_id "
        f"WHERE vma.media_id = {p} AND COALESCE(TRIM(m.preview_image_url), '') <> '' "
        f"ORDER BY COALESCE(m.is_active, 0) DESC, "
        f"         COALESCE(m.last_seen_active, '') DESC, "
        f"         COALESCE(m.collected_at, '') DESC",
        (int(media_id),),
    )
    has_active = any(int(r.get("is_active") or 0) == 1 for r in rows)
    seen: set[str] = set()
    urls: list[str] = []
    for r in rows:
        u = str(r.get("preview_image_url") or "").strip()
        if u and u not in seen:
            seen.add(u)
            urls.append(u)
    if has_active:
        return urls[:2], True
    return urls[:1], False


def _mark_failure(db, media_id: int, tries: int, err_code: str, has_active: bool) -> str:
    """Persist failure/skip state. Returns 'skipped' or 'failed'."""
    p = db._ph()
    if err_code == "expired_link" and not has_active:
        db._execute(
            f"UPDATE visual_media "
            f"SET status = 'skipped', fail_reason = 'expired_link_inactive', "
            f"    tries = {p}, next_try_at = NULL "
            f"WHERE id = {p}",
            (int(tries) + 1, int(media_id)),
        )
        return "skipped"

    new_tries = int(tries) + 1
    if new_tries >= MAX_TRIES:
        next_try = None
    else:
        hrs = BACKOFF_HOURS[min(new_tries - 1, len(BACKOFF_HOURS) - 1)]
        next_try = (datetime.now(timezone.utc) + timedelta(hours=hrs)).replace(microsecond=0).isoformat()
    db._execute(
        f"UPDATE visual_media "
        f"SET status = 'failed', fail_reason = {p}, tries = {p}, next_try_at = {p} "
        f"WHERE id = {p}",
        (str(err_code), new_tries, next_try, int(media_id)),
    )
    return "failed"


def _wait_if_preempted(
    preempt_event: Optional[threading.Event],
    stop_event: Optional[threading.Event] = None,
) -> bool:
    """Pause indexing while an interactive /embed request is active. Returns False if stop requested."""
    while preempt_event is not None and preempt_event.is_set():
        if stop_event is not None and stop_event.is_set():
            return False
        time.sleep(0.01)
    return not (stop_event is not None and stop_event.is_set())


def process_batch(
    db,
    store: VectorStore,
    embedder: Embedder,
    batch: int = 32,
    *,
    thumb_dir: str = "",
    max_bytes: int = 8_000_000,
    fetch_fn: Optional[Callable[[str, int], bytes]] = None,
    preempt_event: Optional[threading.Event] = None,
    stop_event: Optional[threading.Event] = None,
    embed_lock: Optional[threading.Lock] = None,
    sub_batch: int = 8,
    cleanup_fn: Optional[Callable[[], object]] = None,
) -> dict:
    """Fetch, validate, dedupe, thumbnail, and embed one batch of pending/retryable media."""
    p = db._ph()
    now = _now_iso()
    fetcher = fetch_fn or (lambda u, mb: fetch_image_bytes(u, max_bytes=mb))
    cleaner = cleanup_fn or release_memory

    items = db._query(
        f"SELECT vm.id, vm.media_key, vm.tries "
        f"FROM visual_media vm "
        f"WHERE vm.status = 'pending' "
        f"   OR (vm.status = 'failed' AND vm.tries < {MAX_TRIES} "
        f"       AND (vm.next_try_at IS NULL OR vm.next_try_at <= {p})) "
        f"ORDER BY ("
        f"  SELECT MAX(COALESCE(m.is_active, 0)) "
        f"  FROM visual_media_ads vma JOIN meta_ads m ON m.ad_id = vma.ad_id "
        f"  WHERE vma.media_id = vm.id"
        f") DESC, vm.id ASC "
        f"LIMIT {int(batch)}",
        (now,),
    )
    if not items:
        return {"ok": 0, "failed": 0, "skipped": 0, "deduped": 0}

    ok_n = failed_n = skipped_n = deduped_n = 0
    to_embed: list[dict] = []

    for row in items:
        if not _wait_if_preempted(preempt_event, stop_event):
            break
        media_id = int(row["id"])
        tries = int(row.get("tries") or 0)
        urls, has_active = _candidate_urls_for_media(db, media_id)
        if not urls:
            outcome = _mark_failure(db, media_id, tries, "expired_link", has_active)
            skipped_n += int(outcome == "skipped")
            failed_n += int(outcome == "failed")
            continue

        raw: Optional[bytes] = None
        last_err: Optional[ImageError] = None
        for u in urls:
            try:
                raw = fetcher(u, max_bytes)
                last_err = None
                break
            except ImageError as exc:
                last_err = exc
            except Exception as exc:  # noqa: BLE001
                last_err = ImageError("fetch_failed", str(exc))

        if raw is None:
            outcome = _mark_failure(
                db, media_id, tries, last_err.code if last_err else "fetch_failed", has_active
            )
            skipped_n += int(outcome == "skipped")
            failed_n += int(outcome == "failed")
            continue

        try:
            img = decode_image(raw, max_bytes=max_bytes)
        except ImageError as exc:
            outcome = _mark_failure(db, media_id, tries, exc.code, has_active)
            skipped_n += int(outcome == "skipped")
            failed_n += int(outcome == "failed")
            continue

        digest = sha256_bytes(raw)
        del raw
        donor = db._query_one(
            f"SELECT id, phash, thumb_path, width, height FROM visual_media "
            f"WHERE sha256 = {p} AND status = 'ok' AND id <> {p} LIMIT 1",
            (digest, media_id),
        )
        if donor:
            donor_vec = store.get_vector(embedder.model_version, int(donor["id"]))
            if donor_vec is not None:
                width, height = img.width, img.height
                try:
                    img.close()
                except Exception:
                    pass
                store.upsert(embedder.model_version, [(media_id, donor_vec)])
                del donor_vec
                db._execute(
                    f"UPDATE visual_media "
                    f"SET sha256 = {p}, phash = {p}, width = {p}, height = {p}, "
                    f"    thumb_path = {p}, status = 'ok', fail_reason = NULL, "
                    f"    next_try_at = NULL, indexed_at = {p} "
                    f"WHERE id = {p}",
                    (
                        digest,
                        donor.get("phash"),
                        donor.get("width") or width,
                        donor.get("height") or height,
                        donor.get("thumb_path") or "",
                        _now_iso(),
                        media_id,
                    ),
                )
                ok_n += 1
                deduped_n += 1
                continue

        ph = phash64(img)
        tpath = _save_thumb(thumb_dir, media_id, make_thumb(img)) if thumb_dir else ""
        to_embed.append(
            {
                "media_id": media_id,
                "img": img,
                "sha256": digest,
                "phash": ph,
                "width": img.width,
                "height": img.height,
                "thumb_path": tpath,
            }
        )

    step = max(1, min(8, int(sub_batch)))
    cleaned_in_sub = False
    try:
        for i in range(0, len(to_embed), step):
            if not _wait_if_preempted(preempt_event, stop_event):
                break
            chunk = to_embed[i : i + step]
            imgs = [c["img"] for c in chunk]
            vecs = None
            try:
                if embed_lock is not None:
                    with embed_lock:
                        vecs = embedder.embed(imgs)
                else:
                    vecs = embedder.embed(imgs)

                store.upsert(
                    embedder.model_version,
                    [(chunk[j]["media_id"], vecs[j]) for j in range(len(chunk))],
                )
                ts = _now_iso()
                for c in chunk:
                    db._execute(
                        f"UPDATE visual_media "
                        f"SET sha256 = {p}, phash = {p}, width = {p}, height = {p}, "
                        f"    thumb_path = {p}, status = 'ok', fail_reason = NULL, "
                        f"    next_try_at = NULL, indexed_at = {p} "
                        f"WHERE id = {p}",
                        (
                            c["sha256"],
                            c["phash"],
                            c["width"],
                            c["height"],
                            c["thumb_path"],
                            ts,
                            c["media_id"],
                        ),
                    )
                    ok_n += 1
            finally:
                for c in chunk:
                    im_obj = c.get("img")
                    c["img"] = None
                    if im_obj is not None:
                        try:
                            im_obj.close()
                        except Exception:
                            pass
                del imgs, vecs, chunk
                cleaner()
                cleaned_in_sub = True
    finally:
        for c in to_embed:
            im_obj = c.get("img")
            c["img"] = None
            if im_obj is not None:
                try:
                    im_obj.close()
                except Exception:
                    pass
        to_embed.clear()
        if not cleaned_in_sub:
            cleaner()

    _set_state(db, "last_run_at", _now_iso())
    _set_state(db, "model_version", embedder.model_version)
    return {"ok": ok_n, "failed": failed_n, "skipped": skipped_n, "deduped": deduped_n}


def coverage(db) -> dict:
    """Return dz ad and media indexing coverage breakdown."""
    total_row = db._query_one(
        "SELECT COUNT(*) AS c FROM meta_ads WHERE market IS NULL OR market = 'dz'"
    )
    dz_total = int(total_row["c"]) if total_row else 0

    idx_row = db._query_one(
        "SELECT COUNT(DISTINCT vma.ad_id) AS c "
        "FROM visual_media_ads vma "
        "JOIN visual_media vm ON vm.id = vma.media_id "
        "JOIN meta_ads m ON m.ad_id = vma.ad_id "
        "WHERE vm.status = 'ok' AND (m.market IS NULL OR m.market = 'dz')"
    )
    dz_indexed = int(idx_row["c"]) if idx_row else 0

    status_rows = db._query(
        "SELECT status, COUNT(*) AS c FROM visual_media GROUP BY status"
    )
    by_status = {str(r["status"]): int(r["c"]) for r in status_rows}

    reason_rows = db._query(
        "SELECT COALESCE(fail_reason, 'unknown') AS r, COUNT(*) AS c "
        "FROM visual_media WHERE status IN ('failed', 'skipped') GROUP BY fail_reason"
    )
    failed_by_reason = {str(r["r"]): int(r["c"]) for r in reason_rows}

    pct = round((dz_indexed * 100.0 / dz_total), 2) if dz_total else 0.0
    return {
        "dz_ads_total": dz_total,
        "dz_ads_indexed": dz_indexed,
        "coverage_pct": pct,
        "media_total": sum(by_status.values()),
        "by_status": by_status,
        "failed_by_reason": failed_by_reason,
    }


def run_forever(
    db,
    store: VectorStore,
    embedder: Embedder,
    stop_event: threading.Event,
    *,
    poll_sec: int = 300,
    batch: int = 32,
    discover_limit: int = 1000,
    thumb_dir: str = "",
    max_bytes: int = 8_000_000,
    preempt_event: Optional[threading.Event] = None,
    embed_lock: Optional[threading.Lock] = None,
    sub_batch: int = 8,
    inter_batch_delay: float = 0.2,
    fetch_fn: Optional[Callable[[str, int], bytes]] = None,
    cleanup_fn: Optional[Callable[[], object]] = None,
    rss_soft_mb: float = 0.0,
    rss_reader: Optional[Callable[[], float]] = None,
    rss_pause_sec: float = 5.0,
    on_rss_exceeded: Optional[Callable[[float], None]] = None,
) -> None:
    """Continuous resumable discover + process loop until stop_event is set."""
    if hasattr(os, "nice"):
        try:
            os.nice(10)
        except OSError:
            pass

    cleaner = cleanup_fn or release_memory
    read_rss = rss_reader or current_rss_mb

    while not stop_event.is_set():
        try:
            discover(db, limit=discover_limit)
            while not stop_event.is_set():
                res = process_batch(
                    db,
                    store,
                    embedder,
                    batch=batch,
                    thumb_dir=thumb_dir,
                    max_bytes=max_bytes,
                    fetch_fn=fetch_fn,
                    preempt_event=preempt_event,
                    stop_event=stop_event,
                    embed_lock=embed_lock,
                    sub_batch=sub_batch,
                    cleanup_fn=cleaner,
                )
                if res["ok"] + res["failed"] + res["skipped"] == 0:
                    break
                if rss_soft_mb > 0:
                    rss_now = float(read_rss() or 0.0)
                    if rss_now > rss_soft_mb:
                        logger.warning(
                            "Indexer RSS %.1f MiB exceeded soft limit %.1f MiB; pausing to release memory",
                            rss_now,
                            rss_soft_mb,
                        )
                        cleaner()
                        if rss_pause_sec > 0 and stop_event.wait(rss_pause_sec):
                            return
                        cleaner()
                        rss_after = float(read_rss() or 0.0)
                        if rss_after > rss_soft_mb:
                            logger.warning(
                                "Indexer RSS still %.1f MiB > %.1f MiB after trim; recycling indexer",
                                rss_after,
                                rss_soft_mb,
                            )
                            if on_rss_exceeded is not None:
                                on_rss_exceeded(rss_after)
                            return
                if inter_batch_delay > 0:
                    stop_event.wait(inter_batch_delay)
        except Exception:  # noqa: BLE001
            logger.exception("visual indexer cycle failed")
        stop_event.wait(max(1, int(poll_sec)))
