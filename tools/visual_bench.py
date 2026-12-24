# -*- coding: utf-8 -*-
"""Model benchmark & negative-pair audit harness (Task 2).

Compares candidate open-source CPU vision models on real AdsCloud product pairs:
  1. facebook/dinov2-small (384d)
  2. facebook/dinov2-base (768d)
  3. google/siglip-base-patch16-224 (768d)
  4. open_clip:ViT-B-32@laion2b_s34b_b79k (512d)

Features:
  - Fetches read-only real active dz ads from AdsCloud API (never prints/stores secrets).
  - Builds positive pairs (same product_key, different media_key), hard negative pairs
    (same niche, different product_key/advertiser), and a wholesale-style slice
    (white-background catalog photo vs cluttered ad creative of the same product).
  - Exports HTML audit page (via tools/eval_review.py) and PNG contact sheets for
    manual auditing of >= 100 negative pairs (excluding same-product cross-advertiser pairs).
  - Measures Recall@10, ROC AUC, wholesale-slice Recall@10 & AUC, CPU ms/img
    (batch 32 and batch 1 with configurable thread count), peak RSS RAM, and model size.
"""
from __future__ import annotations

import argparse
import concurrent.futures
import gc
import io
import json
import os
import random
import statistics
import sys
import time
from collections import defaultdict
from pathlib import Path

import httpx
import numpy as np
from PIL import Image, ImageDraw

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import lifecycle  # noqa: E402
from tools.eval_review import generate_review_html  # noqa: E402
from visual.embedder import get_embedder  # noqa: E402
from visual.media import decode_image  # noqa: E402

CANDIDATE_MODELS = [
    ("dinov2-small", "facebook/dinov2-small"),
    ("dinov2-base", "facebook/dinov2-base"),
    ("siglip-base", "google/siglip-base-patch16-224"),
    ("clip-vit-b-32", "open_clip:ViT-B-32@laion2b_s34b_b79k"),
]


def is_white_bg_catalog(img: Image.Image) -> bool:
    """Detect wholesale/catalog-style white-background images via border whiteness."""
    arr = np.asarray(img.convert("RGB").resize((128, 128), Image.Resampling.BILINEAR), dtype=np.float32)
    b = 12
    border = np.concatenate([
        arr[:b, :, :].reshape(-1, 3),
        arr[-b:, :, :].reshape(-1, 3),
        arr[:, :b, :].reshape(-1, 3),
        arr[:, -b:, :].reshape(-1, 3),
    ], axis=0)
    white_frac = float(np.mean(np.all(border >= 230.0, axis=1)))
    center = arr[24:-24, 24:-24, :]
    center_std = float(np.std(center))
    return white_frac >= 0.72 and center_std >= 18.0


def roc_auc(pos_scores: list[float], neg_scores: list[float]) -> float:
    """Exact ROC AUC via Mann-Whitney U (no sklearn dependency)."""
    if not pos_scores or not neg_scores:
        return 0.0
    p = np.asarray(pos_scores, dtype=np.float64)[:, None]
    n = np.asarray(neg_scores, dtype=np.float64)[None, :]
    wins = np.sum(p > n) + 0.5 * np.sum(p == n)
    return float(wins / (len(pos_scores) * len(neg_scores)))


def fetch_ads_from_api(base_url: str, email: str, password: str, max_ads: int = 3500) -> list[dict]:
    """Read-only fetch of active dz ads from AdsCloud dashboard API."""
    client = httpx.Client(base_url=base_url.rstrip("/"), timeout=30.0, follow_redirects=True)
    r = client.post("/api/auth/login", json={"email": email, "password": password})
    r.raise_for_status()

    ads_by_id: dict[str, dict] = {}
    # Fetch across multiple pages sorted by collected_at & longest_running to get rich multi-ad groups
    for sort_by in ("collected_at", "longest_running"):
        for offset in range(0, max_ads // 2, 500):
            resp = client.get(
                "/api/ads",
                params={
                    "limit": 500,
                    "offset": offset,
                    "active_only": 1,
                    "group": 0,
                    "sort_by": sort_by,
                },
            )
            resp.raise_for_status()
            batch = resp.json().get("ads") or []
            if not batch:
                break
            for a in batch:
                aid = str(a.get("ad_id") or "")
                url = str(a.get("preview_image_url") or "").strip()
                if aid and url:
                    ads_by_id[aid] = {
                        "ad_id": aid,
                        "product_key": str(a.get("product_key") or (a.get("group") or {}).get("key") or ""),
                        "page_id": str(a.get("page_id") or ""),
                        "page_name": str(a.get("page_name") or ""),
                        "store_domain": str(a.get("store_domain") or ""),
                        "start_date": str(a.get("start_date") or ""),
                        "last_seen_active": str(a.get("last_seen_active") or ""),
                        "days_active": int(a.get("days_active") or 0),
                        "is_active": bool(a.get("is_active")),
                        "body": str(a.get("body") or "")[:240],
                        "preview_image_url": url,
                        "img_key": lifecycle.creative_key(image_url=url),
                        "niches": [
                            n.get("slug") if isinstance(n, dict) else str(n)
                            for n in (a.get("niches") or [])
                        ],
                        "price": a.get("price"),
                    }
            if len(batch) < 500:
                break
    client.close()
    return list(ads_by_id.values())


def download_and_cache(ads: list[dict], cache_dir: Path, max_workers: int = 12) -> list[dict]:
    """Download unique live images to local cache_dir, keeping metadata for live ads only."""
    cache_dir.mkdir(parents=True, exist_ok=True)
    # Dedupe downloads by img_key
    by_key: dict[str, dict] = {}
    for a in ads:
        k = a.get("img_key") or ""
        if k and k not in by_key:
            by_key[k] = a

    def _fetch(item: tuple[str, dict]) -> tuple[str, dict | None]:
        k, ad = item
        safe = "".join(c if c.isalnum() or c in "-_." else "_" for c in k)[:100]
        fpath = cache_dir / f"{safe}.jpg"
        if fpath.is_file() and fpath.stat().st_size > 100:
            try:
                im = Image.open(fpath)
                im.load()
                return k, {"path": str(fpath), "white_bg": is_white_bg_catalog(im)}
            except Exception:
                pass
        try:
            r = httpx.get(
                ad["preview_image_url"],
                timeout=10.0,
                headers={"User-Agent": "Mozilla/5.0"},
                follow_redirects=True,
            )
            if r.status_code != 200 or len(r.content) > 8_000_000:
                return k, None
            im = decode_image(r.content, max_bytes=8_000_000)
            wbg = is_white_bg_catalog(im)
            im_copy = im.copy()
            im_copy.thumbnail((512, 512), Image.Resampling.LANCZOS)
            im_copy.save(fpath, format="JPEG", quality=85)
            return k, {"path": str(fpath), "white_bg": wbg}
        except Exception:
            return k, None

    live_meta: dict[str, dict] = {}
    with concurrent.futures.ThreadPoolExecutor(max_workers=max_workers) as ex:
        for k, meta in ex.map(_fetch, by_key.items()):
            if meta:
                live_meta[k] = meta

    live_ads = []
    for a in ads:
        m = live_meta.get(a.get("img_key") or "")
        if m:
            live_ads.append({**a, "local_path": m["path"], "white_bg": m["white_bg"]})
    return live_ads


def build_pairs(live_ads: list[dict], *, seed: int = 42, max_pos: int = 300, max_neg: int = 300) -> dict:
    """Build positive pairs, hard negative pairs (same niche), and wholesale-style pairs."""
    rng = random.Random(seed)
    by_pk: dict[str, list[dict]] = defaultdict(list)
    by_niche: dict[str, list[dict]] = defaultdict(list)

    # Dedupe ads by (product_key, img_key)
    seen_pk_img: set[tuple[str, str]] = set()
    unique_ads: list[dict] = []
    for a in live_ads:
        pk = a.get("product_key") or ""
        ik = a.get("img_key") or ""
        if not pk or not ik or (pk, ik) in seen_pk_img:
            continue
        seen_pk_img.add((pk, ik))
        unique_ads.append(a)
        by_pk[pk].append(a)
        for n in a.get("niches") or []:
            if n:
                by_niche[n].append(a)

    # Positive pairs: same product_key, different img_key
    pos_pairs: list[dict] = []
    wholesale_pairs: list[dict] = []
    pks = [pk for pk, items in by_pk.items() if len(items) >= 2]
    rng.shuffle(pks)
    for pk in pks:
        items = by_pk[pk]
        whites = [x for x in items if x.get("white_bg")]
        cluttered = [x for x in items if not x.get("white_bg")]
        if whites and cluttered:
            wa, cb = whites[0], cluttered[0]
            wholesale_pairs.append({
                "pair_id": f"ws_{len(wholesale_pairs)}",
                "product_key": pk,
                "niche": (wa.get("niches") or [""])[0],
                "ad_a": wa["ad_id"], "ad_b": cb["ad_id"],
                "path_a": wa["local_path"], "path_b": cb["local_path"],
                "store_a": wa["store_domain"], "store_b": cb["store_domain"],
                "body_a": wa["body"], "body_b": cb["body"],
            })
        if len(pos_pairs) < max_pos:
            a, b = rng.sample(items, 2)
            pos_pairs.append({
                "pair_id": f"pos_{len(pos_pairs)}",
                "product_key": pk,
                "niche": (a.get("niches") or [""])[0],
                "ad_a": a["ad_id"], "ad_b": b["ad_id"],
                "path_a": a["local_path"], "path_b": b["local_path"],
                "store_a": a["store_domain"], "store_b": b["store_domain"],
                "body_a": a["body"], "body_b": b["body"],
            })

    # Hard negative pairs: same niche, different product_key & different advertiser
    neg_pairs: list[dict] = []
    niches = [n for n, items in by_niche.items() if len(items) >= 4]
    seen_neg: set[tuple[str, str]] = set()
    attempts = 0
    while len(neg_pairs) < max_neg and niches and attempts < max_neg * 20:
        attempts += 1
        n = rng.choice(niches)
        a, b = rng.sample(by_niche[n], 2)
        if (a["product_key"] == b["product_key"]
                or a["page_id"] == b["page_id"]
                or (a["store_domain"] and a["store_domain"] == b["store_domain"])
                or a["img_key"] == b["img_key"]):
            continue
        key = tuple(sorted((a["ad_id"], b["ad_id"])))
        if key in seen_neg:
            continue
        seen_neg.add(key)
        neg_pairs.append({
            "pair_id": f"neg_{len(neg_pairs)}",
            "niche": n,
            "ad_a": a["ad_id"], "ad_b": b["ad_id"],
            "path_a": a["local_path"], "path_b": b["local_path"],
            "img_a": a["local_path"], "img_b": b["local_path"],
            "store_a": a["store_domain"], "store_b": b["store_domain"],
            "body_a": a["body"], "body_b": b["body"],
        })

    return {
        "stats": {
            "live_ads": len(live_ads),
            "unique_pk_img": len(unique_ads),
            "multi_img_products": len(pks),
            "pos_pairs": len(pos_pairs),
            "neg_pairs": len(neg_pairs),
            "wholesale_pairs": len(wholesale_pairs),
        },
        "pos_pairs": pos_pairs,
        "neg_pairs": neg_pairs,
        "wholesale_pairs": wholesale_pairs,
        "ads": unique_ads,
    }


def render_contact_sheets(pairs: list[dict], out_dir: Path, *, per_sheet: int = 10, limit: int = 120) -> list[str]:
    """Render numbered side-by-side contact sheets (10 pairs/sheet) for manual audit."""
    out_dir.mkdir(parents=True, exist_ok=True)
    subset = pairs[:limit]
    paths: list[str] = []
    cell_w, cell_h = 200, 180
    cols = 2  # 2 pairs per row -> 5 rows = 10 pairs/sheet
    rows = (per_sheet + 1) // 2
    sheet_w = cols * (cell_w * 2 + 24) + 20
    sheet_h = rows * (cell_h + 36) + 20

    for s_idx in range(0, len(subset), per_sheet):
        chunk = subset[s_idx : s_idx + per_sheet]
        canvas = Image.new("RGB", (sheet_w, sheet_h), (28, 32, 42))
        draw = ImageDraw.Draw(canvas)
        for i, p in enumerate(chunk):
            r = i // cols
            c = i % cols
            x0 = 10 + c * (cell_w * 2 + 24)
            y0 = 10 + r * (cell_h + 36)
            label = f"{p['pair_id']} [{p.get('niche','')}]"
            draw.text((x0 + 4, y0 + 2), label, fill=(250, 220, 100))
            for j, key in enumerate(("path_a", "path_b")):
                try:
                    im = Image.open(p[key]).convert("RGB")
                    im.thumbnail((cell_w - 6, cell_h - 6), Image.Resampling.LANCZOS)
                    bg = Image.new("RGB", (cell_w - 4, cell_h - 4), (255, 255, 255))
                    ox = (bg.width - im.width) // 2
                    oy = (bg.height - im.height) // 2
                    bg.paste(im, (ox, oy))
                    canvas.paste(bg, (x0 + j * (cell_w + 4), y0 + 20))
                except Exception:
                    pass
        out = out_dir / f"neg_sheet_{s_idx // per_sheet:02d}.png"
        canvas.save(out, format="PNG")
        paths.append(str(out))
    return paths


def _dir_size_mb(path: Path) -> float:
    if not path.exists():
        return 0.0
    total = sum(f.stat().st_size for f in path.rglob("*") if f.is_file())
    return round(total / (1024 * 1024), 1)


def _model_disk_mb(spec: str) -> float:
    hf_cache = Path(os.environ.get("HF_HOME", Path.home() / ".cache" / "huggingface")) / "hub"
    if spec.startswith("open_clip:"):
        # Look for open_clip weights in HF hub
        matches = list(hf_cache.glob("models--laion--CLIP-ViT-B-32*"))
        return round(sum(_dir_size_mb(m) for m in matches), 1)
    slug = "models--" + spec.replace("/", "--")
    return _dir_size_mb(hf_cache / slug)


def run_benchmark(
    dataset: dict,
    audit_labels: dict[str, str],
    *,
    models: list[tuple[str, str]] = CANDIDATE_MODELS,
    cpu_threads: int = 3,
    batch_size: int = 32,
) -> dict:
    """Benchmark all candidate models using ONLY audited negative pairs + positive + wholesale slices."""
    import psutil
    import torch

    torch.set_num_threads(max(1, int(cpu_threads)))

    pos_pairs = list(dataset["pos_pairs"])
    wholesale_pairs = list(dataset["wholesale_pairs"])
    raw_negs = list(dataset["neg_pairs"])

    audited_negs: list[dict] = []
    false_negs_found: list[dict] = []
    for p in raw_negs:
        lbl = audit_labels.get(p["pair_id"])
        if lbl == "different":
            audited_negs.append(p)
        elif lbl == "same_product":
            false_negs_found.append(p)

    # Also build distractor gallery (all unique images referenced in dataset)
    all_paths: list[str] = []
    seen_p: set[str] = set()
    for grp in (pos_pairs, audited_negs, wholesale_pairs):
        for p in grp:
            for k in ("path_a", "path_b"):
                if p[k] not in seen_p:
                    seen_p.add(p[k])
                    all_paths.append(p[k])
    # Add extra gallery distractors up to 1000 images for realistic Recall@10
    for a in dataset.get("ads") or []:
        lp = a.get("local_path")
        if lp and lp not in seen_p and len(all_paths) < 1000:
            seen_p.add(lp)
            all_paths.append(lp)

    path_to_idx = {p: i for i, p in enumerate(all_paths)}
    imgs = [Image.open(p).convert("RGB") for p in all_paths]
    proc = psutil.Process(os.getpid())

    results = []
    for short_name, spec in models:
        gc.collect()
        rss_before = proc.memory_info().rss / (1024 * 1024)
        t_load = time.perf_counter()
        os.environ["VISUAL_EMBEDDER"] = "model"
        emb = get_embedder(spec)
        load_s = time.perf_counter() - t_load
        rss_after_load = proc.memory_info().rss / (1024 * 1024)

        # Warmup
        _ = emb.embed(imgs[:4])

        # Batch-32 throughput timing on up to 128 images
        bench_n = min(128, len(imgs))
        t0 = time.perf_counter()
        batch_ms_per_img = 0.0
        vecs_list = []
        peak_rss = rss_after_load
        for i in range(0, len(imgs), batch_size):
            chunk = imgs[i : i + batch_size]
            vecs_list.append(emb.embed(chunk))
            cur_rss = proc.memory_info().rss / (1024 * 1024)
            if cur_rss > peak_rss:
                peak_rss = cur_rss
            done = i + len(chunk)
            if batch_ms_per_img == 0.0 and done >= bench_n:
                batch_ms_per_img = ((time.perf_counter() - t0) * 1000.0) / done
        if batch_ms_per_img == 0.0:
            batch_ms_per_img = ((time.perf_counter() - t0) * 1000.0) / max(1, len(imgs))
        vecs = np.concatenate(vecs_list, axis=0)

        # Single-query latency (batch=1, 10 runs)
        q_times = []
        for qim in imgs[:10]:
            tq = time.perf_counter()
            _ = emb.embed([qim])
            q_times.append((time.perf_counter() - tq) * 1000.0)

        def pair_sims(plist):
            return [float(np.dot(vecs[path_to_idx[p["path_a"]]], vecs[path_to_idx[p["path_b"]]])) for p in plist]

        pos_s = pair_sims(pos_pairs)
        neg_s = pair_sims(audited_negs)
        ws_s = pair_sims(wholesale_pairs)

        def recall_at_10(plist):
            if not plist:
                return 0.0
            hits = 0
            for p in plist:
                ia, ib = path_to_idx[p["path_a"]], path_to_idx[p["path_b"]]
                sims = vecs @ vecs[ia]
                sims[ia] = -2.0  # exclude self
                top10 = np.argpartition(-sims, min(10, len(sims) - 1))[:10]
                if ib in top10:
                    hits += 1
            return round(hits / len(plist), 4)

        active_backfill_hrs = round((77329 * batch_ms_per_img) / (1000.0 * 3600.0), 2)
        row = {
            "name": short_name,
            "spec": spec,
            "model_version": emb.model_version,
            "dim": emb.dim,
            "disk_mb": _model_disk_mb(spec),
            "load_sec": round(load_s, 2),
            "rss_delta_mb": round(max(0.0, peak_rss - rss_before), 1),
            "peak_rss_mb": round(peak_rss, 1),
            "batch32_ms_per_img": round(batch_ms_per_img, 1),
            "query_p50_ms": round(statistics.median(q_times), 1),
            "est_active_backfill_hrs": active_backfill_hrs,
            "recall_at_10": recall_at_10(pos_pairs),
            "auc": round(roc_auc(pos_s, neg_s), 4),
            "pos_sim_med": round(statistics.median(pos_s), 4) if pos_s else 0.0,
            "neg_sim_med": round(statistics.median(neg_s), 4) if neg_s else 0.0,
            "neg_sim_p95": round(float(np.percentile(neg_s, 95)), 4) if neg_s else 0.0,
            "wholesale_n": len(wholesale_pairs),
            "wholesale_recall_at_10": recall_at_10(wholesale_pairs),
            "wholesale_auc": round(roc_auc(ws_s, neg_s), 4) if ws_s else 0.0,
            "wholesale_sim_med": round(statistics.median(ws_s), 4) if ws_s else 0.0,
        }
        results.append(row)
        print(json.dumps(row, ensure_ascii=False), flush=True)
        del emb
        gc.collect()

    return {
        "cpu_threads": cpu_threads,
        "gallery_size": len(imgs),
        "pos_pairs_count": len(pos_pairs),
        "neg_pairs_audited": len(audited_negs) + len(false_negs_found),
        "neg_pairs_confirmed_diff": len(audited_negs),
        "neg_pairs_false_negative": len(false_negs_found),
        "false_negative_rate_pct": round(
            (len(false_negs_found) * 100.0 / max(1, len(audited_negs) + len(false_negs_found))),
            2,
        ),
        "wholesale_pairs_count": len(wholesale_pairs),
        "models": results,
    }


def main() -> None:
    ap = argparse.ArgumentParser(description="Benchmark open-source vision models on AdsCloud ads.")
    ap.add_argument("--work-dir", default="eval/bench", help="Working directory for cache/results")
    ap.add_argument("--fetch-api", action="store_true", help="Fetch real active dz ads via dashboard API")
    ap.add_argument("--api-url", default="https://ads.botdz.com")
    ap.add_argument("--email", default="must2dz@gmail.com")
    ap.add_argument("--password-file", default="", help="Path to password file (never printed)")
    ap.add_argument("--max-ads", type=int, default=3500)
    ap.add_argument("--render-audit", action="store_true", help="Render HTML + PNG sheets for negative audit")
    ap.add_argument("--audit-labels", default="", help="Path to audited negative labels JSON")
    ap.add_argument("--run-bench", action="store_true", help="Run 4-model benchmark")
    ap.add_argument("--cpu-threads", type=int, default=3)
    args = ap.parse_args()

    work = Path(args.work_dir)
    work.mkdir(parents=True, exist_ok=True)
    ds_path = work / "dataset.json"

    if args.fetch_api:
        pw = os.environ.get("ADSCLOUD_ADMIN_PASSWORD", "")
        if not pw and args.password_file:
            pw = Path(args.password_file).read_text(encoding="utf-8").strip()
        if not pw:
            raise SystemExit("Provide ADSCLOUD_ADMIN_PASSWORD or --password-file")
        ads = fetch_ads_from_api(args.api_url, args.email, pw, max_ads=args.max_ads)
        live = download_and_cache(ads, work / "cache")
        dataset = build_pairs(live)
        ds_path.write_text(json.dumps(dataset, ensure_ascii=False, indent=2), encoding="utf-8")
        print("DATASET_STATS", json.dumps(dataset["stats"], ensure_ascii=False))

    if args.render_audit:
        dataset = json.loads(ds_path.read_text(encoding="utf-8"))
        negs = dataset["neg_pairs"][:120]
        generate_review_html(negs, work / "neg_audit.html", mode="neg-audit")
        sheets = render_contact_sheets(negs, work / "sheets", per_sheet=10, limit=120)
        print(f"RENDERED {len(sheets)} sheets in {work / 'sheets'}")

    if args.run_bench:
        dataset = json.loads(ds_path.read_text(encoding="utf-8"))
        if not args.audit_labels or not Path(args.audit_labels).is_file():
            raise SystemExit("--audit-labels JSON is required (Task 2 Step 1b: audited negatives only)")
        labels = json.loads(Path(args.audit_labels).read_text(encoding="utf-8"))
        report = run_benchmark(dataset, labels, cpu_threads=args.cpu_threads)
        out = work / "bench_report.json"
        out.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
        print(f"Wrote {out}")


if __name__ == "__main__":
    main()
