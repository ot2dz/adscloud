# -*- coding: utf-8 -*-
"""Visual product search, gradual candidate expansion, diversification, and summary (Task 6)."""
from __future__ import annotations

import os
import threading
import time
import weakref
from typing import Callable, Optional

import numpy as np

from visual.hashing import hamming
from visual.store import VectorStore

PHASH_EXACT_MAX = 6
PHASH_RANK_BOOST = 0.05
DEFAULT_STATS_CACHE_TTL_SEC = 300.0

_monotonic = time.monotonic
_INDEX_STATS_LOCK = threading.Lock()
_INDEX_STATS_CACHE: dict[tuple[int, str, str], tuple[float, object, dict]] = {}


def clear_index_stats_cache() -> None:
    """Clear the in-memory TTL cache for _index_stats()."""
    with _INDEX_STATS_LOCK:
        _INDEX_STATS_CACHE.clear()


def _stats_cache_ttl_sec() -> float:
    raw = (os.environ.get("VISUAL_STATS_CACHE_TTL_SEC") or "").strip()
    if not raw:
        return DEFAULT_STATS_CACHE_TTL_SEC
    try:
        return max(0.0, float(raw))
    except ValueError:
        return DEFAULT_STATS_CACHE_TTL_SEC


def _make_ref(obj):
    try:
        return weakref.ref(obj)
    except TypeError:
        return lambda: obj


def _store_cache_id(store: VectorStore) -> str:
    cls = type(store).__name__
    url = str(getattr(store, "url", "") or "").strip()
    if url:
        return f"{cls}:{url}"
    inner_db = getattr(store, "db", None)
    if inner_db is not None:
        return f"{cls}:db:{id(inner_db)}"
    return f"{cls}:{id(store)}"


def default_thresholds() -> dict[str, float]:
    return {
        "exact": float(os.environ.get("VISUAL_T_EXACT", "0.92") or 0.92),
        "same": float(os.environ.get("VISUAL_T_SAME", "0.88") or 0.88),
        "similar": float(os.environ.get("VISUAL_T_SIMILAR", "0.712") or 0.712),
    }


def _classify(
    sim: float,
    ph_dist: Optional[int],
    thresholds: dict[str, float],
    min_floor: float,
) -> Optional[str]:
    if ph_dist is not None and ph_dist <= PHASH_EXACT_MAX:
        return "exact"
    if sim < min_floor:
        return None
    if sim >= thresholds["exact"]:
        return "exact"
    if sim >= thresholds["same"]:
        return "same_product"
    if sim >= thresholds["similar"]:
        return "similar"
    return None


def _load_media_meta(db, media_ids: list[int]) -> dict[int, dict]:
    if not media_ids:
        return {}
    p = db._ph()
    placeholders = ", ".join([p] * len(media_ids))
    rows = db._query(
        f"SELECT id, phash, thumb_path, kind FROM visual_media WHERE id IN ({placeholders})",
        tuple(int(x) for x in media_ids),
    )
    return {int(r["id"]): r for r in rows}


def _load_prices(db, product_keys: list[str]) -> dict[str, dict]:
    keys = [k for k in dict.fromkeys(product_keys) if k]
    if not keys:
        return {}
    p = db._ph()
    ph = ", ".join([p] * len(keys))
    out: dict[str, dict] = {}
    try:
        for r in db._query(
            f"SELECT product_key, price FROM product_prices "
            f"WHERE price IS NOT NULL AND product_key IN ({ph})",
            tuple(keys),
        ):
            out[str(r["product_key"])] = {"value": int(r["price"]), "source": "product_prices"}
    except Exception:
        pass
    missing = [k for k in keys if k not in out]
    if missing:
        ph2 = ", ".join([p] * len(missing))
        try:
            for r in db._query(
                f"SELECT product_key, ad_price FROM product_profiles "
                f"WHERE ad_price IS NOT NULL AND product_key IN ({ph2})",
                tuple(missing),
            ):
                out[str(r["product_key"])] = {"value": int(r["ad_price"]), "source": "product_profiles"}
        except Exception:
            pass
    return out


def _compute_index_stats(db, store: VectorStore, model_version: str) -> dict:
    dz_row = db._query_one(
        "SELECT COUNT(*) AS c FROM meta_ads WHERE market IS NULL OR market = 'dz'"
    )
    dz_total = int(dz_row["c"]) if dz_row else 0
    idx_ads_row = db._query_one(
        "SELECT COUNT(DISTINCT vma.ad_id) AS c "
        "FROM visual_media_ads vma "
        "JOIN visual_media vm ON vm.id = vma.media_id "
        "JOIN meta_ads m ON m.ad_id = vma.ad_id "
        "WHERE vm.status = 'ok' AND (m.market IS NULL OR m.market = 'dz')"
    )
    indexed_ads = int(idx_ads_row["c"]) if idx_ads_row else 0
    indexed_media = int(store.count(model_version)) if model_version else 0
    pct = round((indexed_ads * 100.0 / dz_total), 2) if dz_total else 0.0
    return {
        "indexed_media": indexed_media,
        "indexed_ads": indexed_ads,
        "coverage_pct_dz_ads": pct,
    }


def _index_stats(db, store: VectorStore, model_version: str) -> dict:
    ttl = _stats_cache_ttl_sec()
    if ttl <= 0.0:
        return _compute_index_stats(db, store, model_version)
    key = (id(db), _store_cache_id(store), str(model_version or ""))
    with _INDEX_STATS_LOCK:
        now = _monotonic()
        entry = _INDEX_STATS_CACHE.get(key)
        if entry is not None:
            expires_at, db_ref, cached = entry
            if now < expires_at and db_ref() is db:
                return dict(cached)
        fresh = _compute_index_stats(db, store, model_version)
        _INDEX_STATS_CACHE[key] = (
            _monotonic() + ttl,
            _make_ref(db),
            dict(fresh),
        )
        return dict(fresh)


def _fetch_ads_for_media(
    db,
    media_ids: list[int],
    *,
    active_only: bool,
    min_days: int,
    niche: str,
    date_from: str,
    date_to: str,
    states: Optional[list[str]],
    exclude_ad_id: str,
) -> tuple[list[dict], int, int]:
    """Return (filtered_ad_rows, before_filter_count, total_ads_considered)."""
    if not media_ids:
        return [], 0, 0
    p = db._ph()
    ph = ", ".join([p] * len(media_ids))

    # Map ad_id -> matched media_ids (an ad typically has 1 media_id).
    links = db._query(
        f"SELECT media_id, ad_id FROM visual_media_ads WHERE media_id IN ({ph})",
        tuple(int(x) for x in media_ids),
    )
    ad_to_media: dict[str, list[int]] = {}
    for lk in links:
        aid = str(lk["ad_id"])
        if exclude_ad_id and aid == exclude_ad_id:
            continue
        ad_to_media.setdefault(aid, []).append(int(lk["media_id"]))

    all_ad_ids = list(ad_to_media.keys())
    if not all_ad_ids:
        return [], 0, 0

    # Base dz scope (before user filters) to report visual_candidates_before_filter accurately.
    ph_ads = ", ".join([p] * len(all_ad_ids))
    base_rows = db._query(
        f"SELECT ad_id FROM meta_ads "
        f"WHERE ad_id IN ({ph_ads}) AND (market IS NULL OR market = 'dz')",
        tuple(all_ad_ids),
    )
    before_count = len(base_rows)
    if before_count == 0:
        return [], 0, 0

    # Apply db._build_ads_filter (same semantics as search_ads; states filtered after _attach_states).
    clause, fparams = db._build_ads_filter(
        market="dz",
        active_only=bool(active_only),
        min_days_active=max(0, int(min_days or 0)),
        start_date_min=(date_from or "").strip(),
        start_date_max=(date_to or "").strip(),
        niches=[niche.strip()] if (niche or "").strip() else None,
    )
    extra = f"ad_id IN ({ph_ads})"
    where = f"{clause} AND {extra}" if clause else f"WHERE {extra}"
    params = list(fparams) + all_ad_ids
    ads = db._query(
        f"SELECT ad_id, page_name, page_id, store_domain, start_date, last_seen_active, "
        f"       days_active, is_active, body, preview_image_url, product_key "
        f"FROM meta_ads {where}",
        tuple(params),
    )
    if not ads:
        return [], before_count, len(all_ad_ids)

    # Attach lifecycle states via db._attach_states (expects ad["group"]["key"]).
    pkeys: list[str] = []
    for ad in ads:
        pk = str(ad.get("product_key") or "")
        ad["group"] = {"key": pk}
        if pk:
            pkeys.append(pk)
    db._attach_states(ads, list(dict.fromkeys(pkeys)), market="dz")

    # Post-attach state filter.
    if states:
        wanted = {str(s).strip() for s in states if str(s).strip()}
        kept = []
        for ad in ads:
            st_code = ((ad.get("group") or {}).get("state") or {}).get("code") or ""
            has_restock = bool((ad.get("group") or {}).get("restock"))
            if st_code in wanted or ("restock" in wanted and has_restock):
                kept.append(ad)
        ads = kept

    for ad in ads:
        ad["_matched_media_ids"] = ad_to_media.get(str(ad["ad_id"]), [])

    return ads, before_count, len(all_ad_ids)


def search(
    db,
    store: VectorStore,
    *,
    model_version: str = "",
    query_vec: Optional[np.ndarray] = None,
    query_phash: Optional[int] = None,
    ad_id: str = "",
    include_self: bool = False,
    limit: int = 20,
    min_similarity: Optional[float] = None,
    active_only: bool = False,
    min_days: int = 0,
    states: Optional[list[str]] = None,
    niche: str = "",
    date_from: str = "",
    date_to: str = "",
    grouped: bool = False,
    max_per_media: int = 3,
    thresholds: Optional[dict[str, float]] = None,
    k_initial: int = 150,
    k_max: Optional[int] = None,
    thumb_url_fn: Optional[Callable[[int], Optional[str]]] = None,
) -> dict:
    """Visual search with gradual candidate expansion, phash boost, diversification, and summary."""
    limit = max(1, min(100, int(limit or 20)))
    max_per_media = max(1, int(max_per_media or 3))
    th = dict(thresholds or default_thresholds())
    min_floor = max(th["similar"], float(min_similarity or 0.0))
    k_cap = int(k_max if k_max is not None else (os.environ.get("VISUAL_K_MAX") or 4000))
    k_cap = max(1, k_cap)
    k = min(max(1, int(k_initial)), k_cap)

    exclude_ad = ""
    if ad_id:
        aid = str(ad_id).strip()
        p = db._ph()
        mrow = db._query_one(
            f"SELECT vm.id, vm.status, vm.fail_reason, vm.phash "
            f"FROM visual_media_ads vma "
            f"JOIN visual_media vm ON vm.id = vma.media_id "
            f"WHERE vma.ad_id = {p} ORDER BY vm.id ASC LIMIT 1",
            (aid,),
        )
        if not mrow:
            return {"error": "ad_media_not_indexed", "ad_id": aid, "reason": "not_discovered"}
        if str(mrow.get("status") or "") != "ok":
            return {
                "error": "ad_media_not_indexed",
                "ad_id": aid,
                "reason": str(mrow.get("fail_reason") or mrow.get("status") or "not_indexed"),
            }
        vec = store.get_vector(model_version, int(mrow["id"]))
        if vec is None:
            return {"error": "ad_media_not_indexed", "ad_id": aid, "reason": "vector_missing"}
        query_vec = vec
        query_phash = mrow.get("phash")
        if not include_self:
            exclude_ad = aid

    if query_vec is None:
        return {"error": "query_vector_required"}

    expanded_times = 0
    reached_k_max = False
    raw_hits: list[tuple[int, float]] = []
    matched_rows: list[dict] = []
    before_filter_count = 0
    ads_considered = 0

    while True:
        raw_hits = store.query(model_version, query_vec, k)
        if not raw_hits:
            matched_rows = []
            before_filter_count = 0
            ads_considered = 0
            break

        media_meta = _load_media_meta(db, [mid for mid, _ in raw_hits])
        # Keep media above threshold OR near-duplicate phash
        kept_media: dict[int, dict] = {}
        for mid, sim in raw_hits:
            meta = media_meta.get(mid) or {}
            mph = meta.get("phash")
            ph_dist = (
                hamming(int(query_phash), int(mph))
                if (query_phash is not None and mph is not None)
                else None
            )
            level = _classify(float(sim), ph_dist, th, min_floor)
            if level is None:
                continue
            score = float(sim) + (
                PHASH_RANK_BOOST if (ph_dist is not None and ph_dist <= PHASH_EXACT_MAX) else 0.0
            )
            kept_media[mid] = {
                "media_id": mid,
                "similarity": float(sim),
                "score": score,
                "match_level": level,
                "phash_distance": ph_dist,
                "thumb_path": meta.get("thumb_path") or "",
            }

        ads, before_filter_count, ads_considered = _fetch_ads_for_media(
            db,
            list(kept_media.keys()),
            active_only=active_only,
            min_days=min_days,
            niche=niche,
            date_from=date_from,
            date_to=date_to,
            states=states,
            exclude_ad_id=exclude_ad,
        )

        # Pair each ad with its best matching media score
        matched_rows = []
        for ad in ads:
            best = max(
                (kept_media[mid] for mid in ad["_matched_media_ids"] if mid in kept_media),
                key=lambda x: (x["score"], x["similarity"]),
                default=None,
            )
            if best is None:
                continue
            matched_rows.append({"ad": ad, "match": best})

        # Decide whether to expand k
        lowest_sim = float(raw_hits[-1][1])
        has_enough = len(matched_rows) >= limit
        store_exhausted = len(raw_hits) < k
        below_similar = lowest_sim < th["similar"]
        if has_enough or store_exhausted or below_similar:
            break
        if k >= k_cap:
            reached_k_max = True
            break
        k = min(k * 2, k_cap)
        expanded_times += 1

    # Sort all matched ads by boosted score desc, raw similarity desc, active desc, days desc
    matched_rows.sort(
        key=lambda item: (
            item["match"]["score"],
            item["match"]["similarity"],
            int(item["ad"].get("is_active") or 0),
            int(item["ad"].get("days_active") or 0),
        ),
        reverse=True,
    )

    # Compute summary over ALL filtered matched ads BEFORE limit/diversification
    by_level = {"exact": 0, "same_product": 0, "similar": 0}
    pages: set[str] = set()
    stores: set[str] = set()
    active_now = 0
    oldest_item: Optional[dict] = None

    for item in matched_rows:
        ad = item["ad"]
        lvl = item["match"]["match_level"]
        if lvl in by_level:
            by_level[lvl] += 1
        pid = str(ad.get("page_id") or "").strip()
        if pid:
            pages.add(pid)
        sd = str(ad.get("store_domain") or "").strip()
        if sd:
            stores.add(sd)
        if int(ad.get("is_active") or 0) == 1:
            active_now += 1
        sdate = str(ad.get("start_date") or "").strip()
        if sdate:
            if oldest_item is None or sdate < oldest_item["start_date"]:
                oldest_item = {
                    "ad_id": str(ad["ad_id"]),
                    "start_date": sdate,
                    "days_active": int(ad.get("days_active") or 0),
                }

    # Diversify or group
    selected: list[dict] = []
    hidden_same_media = 0
    if grouped:
        seen_groups: set[str] = set()
        for item in matched_rows:
            gkey = str(item["ad"].get("product_key") or item["ad"]["ad_id"])
            if gkey in seen_groups:
                continue
            seen_groups.add(gkey)
            selected.append(item)
            if len(selected) >= limit:
                break
    else:
        media_counts: dict[int, int] = {}
        for item in matched_rows:
            mid = item["match"]["media_id"]
            cnt = media_counts.get(mid, 0)
            if cnt >= max_per_media:
                hidden_same_media += 1
                continue
            media_counts[mid] = cnt + 1
            if len(selected) < limit:
                selected.append(item)

    prices = _load_prices(db, [str(it["ad"].get("product_key") or "") for it in selected])
    results: list[dict] = []
    for item in selected:
        ad = item["ad"]
        m = item["match"]
        pk = str(ad.get("product_key") or "")
        grp = ad.get("group") or {}
        st = grp.get("state") or {}
        rst = grp.get("restock") or None
        body = str(ad.get("body") or "")
        turl = None
        if thumb_url_fn is not None and m.get("thumb_path"):
            turl = thumb_url_fn(m["media_id"])
        results.append(
            {
                "ad_id": str(ad["ad_id"]),
                "similarity": round(m["similarity"], 4),
                "match_level": m["match_level"],
                "phash_distance": m["phash_distance"],
                "media_url": ad.get("preview_image_url") or "",
                "thumbnail_url": turl,
                "body": body[:200] + ("…" if len(body) > 200 else ""),
                "page_name": ad.get("page_name") or "",
                "page_id": ad.get("page_id") or "",
                "store_domain": ad.get("store_domain") or "",
                "start_date": ad.get("start_date") or "",
                "last_seen_active": ad.get("last_seen_active") or "",
                "days_active": int(ad.get("days_active") or 0),
                "is_active": bool(int(ad.get("is_active") or 0)),
                "group": {
                    "key": pk or None,
                    "state": st.get("code") or None,
                    "restock": rst.get("reason") if isinstance(rst, dict) else None,
                },
                "price": prices.get(pk),
            }
        )

    notes: list[str] = []
    if not results:
        if before_filter_count > 0:
            notes.append(
                f"0 matches after filters ({before_filter_count} visual candidates before filters)."
            )
        else:
            notes.append("No visual matches above T_SIMILAR in indexed media.")
    if reached_k_max:
        notes.append(
            f"Reached VISUAL_K_MAX={k_cap}; counts reflect the nearest {k_cap} indexed media and are a lower bound."
        )

    summary = {
        "matched_ads": len(matched_rows),
        "distinct_pages": len(pages),
        "distinct_stores": len(stores),
        "active_now": active_now,
        "oldest": oldest_item,
        "by_level": by_level,
        "visual_candidates_before_filter": before_filter_count,
        "hidden_same_media": hidden_same_media,
        "candidate_pool": {
            "k_searched": k,
            "media_considered": len(raw_hits),
            "ads_considered": ads_considered,
            "expanded_times": expanded_times,
            "reached_k_max": reached_k_max,
        },
        "index": _index_stats(db, store, model_version),
        "note": " ".join(notes),
        "thresholds": th,
        "model_version": model_version,
    }
    return {"summary": summary, "results": results}
