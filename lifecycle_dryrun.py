# -*- coding: utf-8 -*-
"""Dry-run of the product lifecycle states on a live database. Writes nothing.

Prints how many products fall in each state, samples per state, and how the
current "winning" products (hunter_score >= 70) split across states, so the
thresholds in lifecycle.py can be tuned before the states go live.

    DATABASE_URL=postgresql://... python lifecycle_dryrun.py [--samples 15] [--json out.json]

The connection is opened read-only (default_transaction_read_only=on), and the
Database object is built without its constructor, so no schema change runs.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from collections import Counter
from urllib.parse import quote

import lifecycle
import scoring
from db.core import Database, algeria_today


def readonly_db(url: str) -> Database:
    db = Database.__new__(Database)       # skip __init__: it migrates the schema
    url = url.strip()
    db.is_postgres = url.startswith(("postgres://", "postgresql://"))
    if not db.is_postgres:
        sys.exit("DATABASE_URL must be a PostgreSQL URL")
    url = url.replace("postgres://", "postgresql://", 1)
    sep = "&" if "?" in url else "?"
    db.db_url = url + sep + "options=" + quote("-c default_transaction_read_only=on")
    return db


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--samples", type=int, default=12, help="examples printed per state")
    ap.add_argument("--json", default="", help="also save every product's state to this file")
    args = ap.parse_args()
    url = os.environ.get("DATABASE_URL", "")
    if not url:
        sys.exit("set DATABASE_URL")
    db = readonly_db(url)
    row = db._query_one("SHOW default_transaction_read_only")
    if str((row or {}).get("default_transaction_read_only")) != "on":
        sys.exit("refusing to run: the connection is not read-only")

    today = algeria_today()
    stats = db.product_lifecycle_stats(None, today)
    results = []
    for pkey, s in stats.items():
        st = lifecycle.state(s, today)
        results.append({**s, **st, "product_key": pkey})

    counts = Counter(r["code"] for r in results)
    total = len(results) or 1
    print(f"\nProducts: {len(results):,}   (date {today}, stores only, dz)\n")
    print(f"{'state':<10} {'badge':<4} {'products':>9} {'share':>7}   {'of them hunter>=70':>18}")
    winners = Counter(r["code"] for r in results
                      if int(r.get("hunter") or 0) >= scoring.WINNING_THRESHOLD)
    for code in lifecycle.ORDER:
        n = counts.get(code, 0)
        print(f"{code:<10} {lifecycle.BADGES[code]:<4} {n:>9,} {n / total:>7.1%}   {winners.get(code, 0):>18,}")
    print(f"\nCurrent winners (hunter >= {scoring.WINNING_THRESHOLD}): {sum(winners.values()):,}")

    for code in lifecycle.ORDER:
        rows = [r for r in results if r["code"] == code]
        if not rows or code == "unknown":
            continue
        rows.sort(key=lambda r: (int(r.get("active") or 0), int(r.get("ads_count") or 0)),
                  reverse=True)
        print(f"\n── {lifecycle.BADGES[code]} {code} ({lifecycle.LABELS_AR[code]}) ──")
        for r in rows[:args.samples]:
            print(f"  {str(r.get('store_domain') or '')[:32]:<32} "
                  f"active {int(r.get('active') or 0):>3}/{int(r.get('ads_count') or 0):<4} "
                  f"hunter {int(r.get('hunter') or 0):>3}  {r['reason']}")

    if args.json:
        with open(args.json, "w", encoding="utf-8") as f:
            json.dump(results, f, ensure_ascii=False, default=str)
        print(f"\nSaved {len(results):,} rows to {args.json}")


if __name__ == "__main__":
    main()
