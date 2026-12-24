# -*- coding: utf-8 -*-
"""Evaluation & threshold calibration for visual search (Task 8).

Builds a real local SQLite + LocalStore visual index from cached AdsCloud ads,
runs >= 100 evaluation queries (in-bank cross-image, wholesale white-bg slice,
optional user photos in eval/queries/, and out-of-bank non-existent products),
and computes:
  - Precision@5, Precision@10, Recall@10 (overall & wholesale slice)
  - Confusion rate (same_product matches that are actually different products)
  - Calibrated thresholds: T_EXACT, T_SAME (confusion <= 5%), T_SIMILAR (Recall@10 >= 0.90)
  - Latency p50/p95 for search (post-embedding) and embedding alone
  - 3 real search_by_image example outputs for docs/visual_search.md
"""
from __future__ import annotations

import argparse
import io
import json
import os
import random
import statistics
import sys
import tempfile
import time
from collections import defaultdict
from pathlib import Path

import numpy as np
from PIL import Image, ImageEnhance

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from visual.embedder import get_embedder  # noqa: E402
from visual.hashing import hamming, phash64, sha256_bytes  # noqa: E402
from visual.media import decode_image, make_thumb  # noqa: E402
from visual.schema import drop_schema, ensure_schema  # noqa: E402
from visual.search import search  # noqa: E402
from visual.store import LocalStore  # noqa: E402


def _make_near_duplicate(img: Image.Image) -> Image.Image:
    """Create a realistic resized + JPEG-recompressed + slight-brightness copy."""
    w, h = img.size
    im = img.resize((max(64, int(w * 0.72)), max(64, int(h * 0.72))), Image.Resampling.LANCZOS)
    im = ImageEnhance.Brightness(im).enhance(1.04)
    buf = io.BytesIO()
    im.save(buf, format="JPEG", quality=75)
    return Image.open(io.BytesIO(buf.getvalue())).convert("RGB")


def calibrate_thresholds(
    pos_top_sims: list[float],
    neg_sims: list[float],
    near_dup_sims: list[float],
    query_top10_pos_sims: list[float],
) -> dict:
    """Calibrate T_EXACT, T_SAME (confusion <= 5%), and T_SIMILAR (Recall@10 >= 0.90)."""
    # T_EXACT: 10th percentile of near-duplicate distribution (high precision for exact copies)
    t_exact = round(float(np.percentile(near_dup_sims, 10)), 3) if near_dup_sims else 0.95
    t_exact = max(0.88, min(0.99, t_exact))

    # T_SAME: lowest threshold where confusion rate (FP / (TP + FP)) <= 5%
    t_same = t_exact
    curve = []
    for cand in np.linspace(0.50, 0.98, 49):
        c = round(float(cand), 3)
        tp = sum(1 for s in pos_top_sims if s >= c)
        fp = sum(1 for s in neg_sims if s >= c)
        conf = (fp / (tp + fp)) if (tp + fp) else 0.0
        rec = (tp / len(pos_top_sims)) if pos_top_sims else 0.0
        curve.append({"threshold": c, "tp": tp, "fp": fp, "confusion_pct": round(conf * 100, 2), "recall_pct": round(rec * 100, 2)})
        if conf <= 0.05 and tp > 0 and t_same == t_exact:
            t_same = c

    # T_SIMILAR: highest threshold keeping Recall@10 >= 0.90 on in-bank positives
    if query_top10_pos_sims:
        # Sort descending; 90th percent recall = 10th percentile of each query's best true match sim
        t_sim = round(float(np.percentile(query_top10_pos_sims, 10)), 3)
    else:
        t_sim = 0.65
    t_sim = min(t_sim, round(t_same - 0.05, 3))
    t_sim = max(0.45, t_sim)

    return {
        "exact": t_exact,
        "same": max(t_same, round(t_sim + 0.05, 3)),
        "similar": t_sim,
        "curve": curve,
    }


def run_evaluation(
    dataset: dict,
    model_spec: str,
    *,
    audit_labels: dict[str, str] | None = None,
    queries_dir: Path | None = None,
    cpu_threads: int = 3,
    seed: int = 42,
) -> dict:
    import torch

    torch.set_num_threads(max(1, int(cpu_threads)))
    rng = random.Random(seed)

    # Set up isolated temp SQLite DB with real AdsCloud ads
    tmp = tempfile.mkdtemp(prefix="adscloud-eval-")
    os.environ["META_ADS_SQLITE"] = os.path.join(tmp, "eval.sqlite")
    os.environ["DATABASE_URL"] = ""
    os.environ["DB_CACHE_TTL"] = "0"
    os.environ["VISUAL_EMBEDDER"] = "model"

    from db.core import Database  # noqa: PLC0415

    db = Database()
    drop_schema(db)
    ensure_schema(db, store_kind="local")
    store = LocalStore(db)
    emb = get_embedder(model_spec)
    mv = emb.model_version

    all_ads = list(dataset["ads"])
    by_pk: dict[str, list[dict]] = defaultdict(list)
    for a in all_ads:
        by_pk[a["product_key"]].append(a)

    # Pick 10 out-of-bank products (held completely out of the index!)
    single_pks = [pk for pk, items in by_pk.items() if len(items) == 1]
    rng.shuffle(single_pks)
    oob_pks = set(single_pks[:10])
    oob_queries = [by_pk[pk][0] for pk in single_pks[:10]]

    # Build in-bank queries from multi-image products (hold out query ad from index or exclude self)
    # 1. Wholesale slice: white-bg query vs cluttered ad in index
    ws_pairs = list(dataset.get("wholesale_pairs") or [])
    ws_query_ads = []
    seen_q_ad: set[str] = set()
    for p in ws_pairs[:40]:
        if p["ad_a"] not in seen_q_ad:
            seen_q_ad.add(p["ad_a"])
            ws_query_ads.append((p["ad_a"], p["product_key"], p["path_a"], "wholesale_white_bg"))

    # 2. General in-bank cross-image queries (target >= 60)
    inbank_queries = []
    multi_pks = [pk for pk, items in by_pk.items() if len(items) >= 2]
    rng.shuffle(multi_pks)
    for pk in multi_pks:
        for item in by_pk[pk]:
            if item["ad_id"] not in seen_q_ad:
                seen_q_ad.add(item["ad_id"])
                inbank_queries.append((item["ad_id"], pk, item["local_path"], "in_bank_cross_image"))
                break
        if len(inbank_queries) >= 80:
            break

    # Index all ads EXCEPT the 10 out-of-bank products
    indexed_ads = [a for a in all_ads if a["product_key"] not in oob_pks]
    # Keep up to 1600 indexed ads (always including all multi-image products)
    must_keep = {a["ad_id"] for a in indexed_ads if len(by_pk[a["product_key"]]) >= 2}
    extras = [a for a in indexed_ads if a["ad_id"] not in must_keep]
    rng.shuffle(extras)
    bank_ads = [a for a in indexed_ads if a["ad_id"] in must_keep] + extras[: max(0, 1600 - len(must_keep))]

    # Embed all bank ads in batches of 32
    imgs_bank = [Image.open(a["local_path"]).convert("RGB") for a in bank_ads]
    vecs_list = []
    for i in range(0, len(imgs_bank), 32):
        vecs_list.append(emb.embed(imgs_bank[i : i + 32]))
    vecs_bank = np.concatenate(vecs_list, axis=0)

    # Populate SQLite meta_ads + visual_media + visual_media_ads + LocalStore in one transaction
    ad_to_media: dict[str, int] = {}
    upsert_items: list[tuple[int, np.ndarray]] = []
    conn = db._connect()
    try:
        cur = conn.cursor()
        for idx, (a, im) in enumerate(zip(bank_ads, imgs_bank), start=1):
            cur.execute(
                "INSERT OR REPLACE INTO meta_ads "
                "(ad_id, page_name, page_id, start_date, is_active, link_url, store_domain, "
                " body, cta_text, collation_count, query, country, collected_at, first_seen, "
                " preview_image_url, market, product_key, days_active, last_seen_active) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'SHOP_NOW', 1, 'eval', 'DZ', '2026-12-24', "
                "        '2026-12-01', ?, 'dz', ?, ?, ?)",
                (
                    a["ad_id"],
                    a["page_name"] or "Shop",
                    a["page_id"] or f"p_{idx}",
                    a["start_date"] or "2026-12-01",
                    1 if a["is_active"] else 0,
                    f"https://{a['store_domain'] or 'shop.dz'}/p/{a['ad_id']}",
                    a["store_domain"] or "",
                    a["body"] or "منتج جزائري",
                    a["preview_image_url"],
                    a["product_key"],
                    int(a["days_active"] or 1),
                    a["last_seen_active"] or "2026-12-24",
                ),
            )
            if a.get("price"):
                try:
                    cur.execute(
                        "INSERT OR REPLACE INTO product_prices (product_key, price, source, status) "
                        "VALUES (?, ?, 'page', 'ok')",
                        (a["product_key"], int(a["price"])),
                    )
                except Exception:
                    pass
            ph = phash64(im)
            cur.execute(
                "INSERT INTO visual_media (id, media_key, phash, kind, status, thumb_path, width, height) "
                "VALUES (?, ?, ?, 'image', 'ok', ?, ?, ?)",
                (idx, f"eval:{a['ad_id']}", ph, f"{idx // 1000}/{idx}.jpg", im.width, im.height),
            )
            cur.execute(
                "INSERT INTO visual_media_ads (media_id, ad_id) VALUES (?, ?)",
                (idx, a["ad_id"]),
            )
            ad_to_media[a["ad_id"]] = idx
            upsert_items.append((idx, vecs_bank[idx - 1]))
        conn.commit()
    finally:
        conn.close()
    store.upsert(mv, upsert_items)

    # Also build near-duplicate distribution on 40 bank images for T_EXACT
    near_dup_sims = []
    near_dup_phash = []
    for i in range(min(40, len(imgs_bank))):
        dup = _make_near_duplicate(imgs_bank[i])
        v_dup = emb.embed([dup])[0]
        near_dup_sims.append(float(np.dot(v_dup, vecs_bank[i])))
        near_dup_phash.append(hamming(phash64(dup), phash64(imgs_bank[i])))

    # Measure single-image embed latency on 50 queries
    embed_times_ms = []
    for a in bank_ads[:50]:
        im = Image.open(a["local_path"]).convert("RGB")
        t0 = time.perf_counter()
        _ = emb.embed([im])
        embed_times_ms.append((time.perf_counter() - t0) * 1000.0)

    # Run all queries (in-bank + wholesale + OOB) at wide floor to collect scores & calibrate
    wide_th = {"exact": 0.99, "same": 0.95, "similar": 0.30}
    pos_top_sims: list[float] = []
    neg_top_sims: list[float] = []
    query_records: list[dict] = []
    search_times_ms: list[float] = []

    def _run_one(q_id: str, pk: str, path: str, slice_name: str, exclude_ad: str = ""):
        im = Image.open(path).convert("RGB")
        q_vec = emb.embed([im])[0]
        q_ph = phash64(im)
        t0 = time.perf_counter()
        res = search(
            db, store, model_version=mv, query_vec=q_vec, query_phash=q_ph,
            limit=10, thresholds=wide_th, k_initial=500, k_max=2000,
        )
        dt_ms = (time.perf_counter() - t0) * 1000.0
        search_times_ms.append(dt_ms)
        rows = [r for r in res["results"] if r["ad_id"] != exclude_ad][:10]
        best_pos = None
        for r in rows:
            is_pos = bool(pk) and (r["group"]["key"] == pk)
            if is_pos:
                if best_pos is None:
                    best_pos = r["similarity"]
                pos_top_sims.append(r["similarity"])
            else:
                neg_top_sims.append(r["similarity"])
        query_records.append({
            "query_id": q_id,
            "product_key": pk,
            "slice": slice_name,
            "best_pos_sim": best_pos,
            "rows": rows,
        })

    for q_ad, pk, path, sl in inbank_queries:
        _run_one(q_ad, pk, path, sl, exclude_ad=q_ad)
    for q_ad, pk, path, sl in ws_query_ads:
        _run_one(q_ad, pk, path, sl, exclude_ad=q_ad)
    for oob in oob_queries:
        _run_one(oob["ad_id"], "", oob["local_path"], "out_of_bank", exclude_ad="")

    # Calibrate thresholds!
    # Also include audited negative pair scores (batched) so T_SAME controls cross-product confusion accurately
    audited_neg_sims = list(neg_top_sims)
    if audit_labels:
        neg_list = [p for p in (dataset.get("neg_pairs") or []) if audit_labels.get(p["pair_id"]) == "different"]
        if neg_list:
            imgs_a = [Image.open(p["path_a"]).convert("RGB") for p in neg_list]
            imgs_b = [Image.open(p["path_b"]).convert("RGB") for p in neg_list]
            va = np.concatenate([emb.embed(imgs_a[i:i+32]) for i in range(0, len(imgs_a), 32)], axis=0)
            vb = np.concatenate([emb.embed(imgs_b[i:i+32]) for i in range(0, len(imgs_b), 32)], axis=0)
            audited_neg_sims.extend(float(x) for x in np.sum(va * vb, axis=1))

    # Use top-10 positive match sims per positive query for T_SIMILAR (Recall@10 >= 0.90)
    pos_query_best = [
        q["best_pos_sim"]
        for q in query_records
        if q["slice"] in ("in_bank_cross_image", "wholesale_white_bg") and q["best_pos_sim"] is not None
    ]
    cal = calibrate_thresholds(pos_top_sims, audited_neg_sims, near_dup_sims, pos_query_best)
    th = {"exact": cal["exact"], "same": cal["same"], "similar": cal["similar"]}

    # Compute P@5, P@10, Recall@10, confusion rate under calibrated thresholds per slice
    def _score_slice(records: list[dict]) -> dict:
        p5_list, p10_list, r10_list = [], [], []
        same_total = same_wrong = 0
        for q in records:
            pk = q["product_key"]
            kept = [r for r in q["rows"] if r["similarity"] >= th["similar"] or (r["phash_distance"] is not None and r["phash_distance"] <= 6)]
            if pk:
                top5 = kept[:5]
                top10 = kept[:10]
                hits5 = sum(1 for r in top5 if r["group"]["key"] == pk)
                hits10 = sum(1 for r in top10 if r["group"]["key"] == pk)
                p5_list.append(hits5 / max(1, len(top5)) if top5 else 0.0)
                p10_list.append(hits10 / max(1, len(top10)) if top10 else 0.0)
                r10_list.append(1.0 if hits10 > 0 else 0.0)
            for r in kept:
                if r["similarity"] >= th["same"]:
                    same_total += 1
                    if not pk or r["group"]["key"] != pk:
                        same_wrong += 1
        return {
            "queries": len(records),
            "precision_at_5": round(statistics.mean(p5_list), 4) if p5_list else None,
            "precision_at_10": round(statistics.mean(p10_list), 4) if p10_list else None,
            "recall_at_10": round(statistics.mean(r10_list), 4) if r10_list else None,
            "same_product_predicted": same_total,
            "same_product_confused": same_wrong,
            "confusion_rate_pct": round((same_wrong * 100.0 / same_total), 2) if same_total else 0.0,
        }

    inbank_recs = [q for q in query_records if q["slice"] == "in_bank_cross_image"]
    ws_recs = [q for q in query_records if q["slice"] == "wholesale_white_bg"]
    oob_recs = [q for q in query_records if q["slice"] == "out_of_bank"]
    all_pos_recs = inbank_recs + ws_recs

    # Build 3 real examples using calibrated thresholds
    ex1 = None
    for q in inbank_recs:
        if q["best_pos_sim"] and q["best_pos_sim"] >= th["same"]:
            im = Image.open(next(p for aid, _, p, _ in inbank_queries if aid == q["query_id"])).convert("RGB")
            ex1 = search(db, store, model_version=mv, query_vec=emb.embed([im])[0], query_phash=phash64(im),
                         limit=3, thresholds=th)
            ex1["example_query_ad_id"] = q["query_id"]
            break

    ex2 = None
    for oob in oob_queries:
        im = Image.open(oob["local_path"]).convert("RGB")
        cand = search(db, store, model_version=mv, query_vec=emb.embed([im])[0], query_phash=phash64(im),
                      limit=3, thresholds=th)
        if cand["summary"]["by_level"]["same_product"] == 0 and cand["summary"]["by_level"]["exact"] == 0:
            ex2 = cand
            ex2["example_query_ad_id"] = oob["ad_id"]
            break
    if ex2 is None and oob_queries:
        im = Image.open(oob_queries[0]["local_path"]).convert("RGB")
        ex2 = search(db, store, model_version=mv, query_vec=emb.embed([im])[0], query_phash=phash64(im),
                     limit=3, thresholds=th)
        ex2["example_query_ad_id"] = oob_queries[0]["ad_id"]

    ex3_ad = inbank_recs[0]["query_id"] if inbank_recs else bank_ads[0]["ad_id"]
    ex3 = search(db, store, model_version=mv, ad_id=ex3_ad, limit=3, thresholds=th)
    ex3["example_query_ad_id"] = ex3_ad

    return {
        "model_spec": model_spec,
        "model_version": mv,
        "indexed_bank_ads": len(bank_ads),
        "total_queries": len(query_records),
        "thresholds": th,
        "near_dup_sim_p10": round(float(np.percentile(near_dup_sims, 10)), 4) if near_dup_sims else None,
        "near_dup_sim_med": round(statistics.median(near_dup_sims), 4) if near_dup_sims else None,
        "near_dup_phash_max": max(near_dup_phash) if near_dup_phash else None,
        "latency_search_p50_ms": round(float(np.percentile(search_times_ms, 50)), 2),
        "latency_search_p95_ms": round(float(np.percentile(search_times_ms, 95)), 2),
        "latency_embed_p50_ms": round(float(np.percentile(embed_times_ms, 50)), 2),
        "latency_embed_p95_ms": round(float(np.percentile(embed_times_ms, 95)), 2),
        "metrics_overall_pos": _score_slice(all_pos_recs),
        "metrics_in_bank": _score_slice(inbank_recs),
        "metrics_wholesale_white_bg": _score_slice(ws_recs),
        "metrics_out_of_bank": _score_slice(oob_recs),
        "calibration_curve_sample": [c for c in cal["curve"] if int(round(c["threshold"] * 100)) % 5 == 0],
        "examples": {
            "product_with_matches": ex1,
            "product_no_matches": ex2,
            "search_by_ad_id": ex3,
        },
    }


def main() -> None:
    ap = argparse.ArgumentParser(description="Evaluate visual search & calibrate thresholds (Task 8).")
    ap.add_argument("--dataset", required=True, help="Path to dataset.json from visual_bench.py")
    ap.add_argument("--model", default="facebook/dinov2-small")
    ap.add_argument("--audit-labels", default="")
    ap.add_argument("--cpu-threads", type=int, default=3)
    ap.add_argument("--out", default="eval/eval_report.json")
    args = ap.parse_args()

    dataset = json.loads(Path(args.dataset).read_text(encoding="utf-8"))
    audit = json.loads(Path(args.audit_labels).read_text(encoding="utf-8")) if args.audit_labels and Path(args.audit_labels).is_file() else None
    report = run_evaluation(dataset, args.model, audit_labels=audit, cpu_threads=args.cpu_threads)
    out_path = Path(args.out)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    summary = {k: v for k, v in report.items() if k not in ("examples", "calibration_curve_sample")}
    print(json.dumps(summary, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
