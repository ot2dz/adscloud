# -*- coding: utf-8 -*-
"""Product "Hunter Score" (0-100) computed only from data we already store.

It mirrors the playbook thresholds of the e-commerce toolkit, but uses what the
Meta ad bank actually knows:

  +25  the product was found by 2+ different scrape keywords  ("two lists")
  +20  healthy number of active ads (5-20)
  +15  enough ads behind the product (>= 10)
  +15  recent activity (collected/launched within 7 days)
  +15  proven age (7-90 days; older evergreen scores slightly lower)
  +10  creative variety (>= 3 distinct texts)

Fields that only PPSPY has (monthly sales, revenue, spend, price) are NOT
guessed here. The label is a language-neutral code; the UI translates it.
"""
from __future__ import annotations

import os
from datetime import date, datetime, timezone

# A product is "winning" when its persisted Hunter Score reaches this bar.
# Stored in ``meta_ads.hunter_score`` so SQL presets can filter on it.
WINNING_THRESHOLD = 70

# v2 never lets these states reach "winning": a product stopping its ads, a
# forgotten old ad, or one with nothing running cannot be a product to copy now.
V2_CAPS = {"fading": 45, "stale": 45, "failed": 30, "ended": 40, "paused": 60}


def hunter_version() -> int:
    """Which formula writes ``hunter_score``: 1 (default) or 2.

    Set ``HUNTER_VERSION=2`` only together with a forced backfill, so every
    product is on the same scale."""
    return 2 if str(os.environ.get("HUNTER_VERSION", "1")).strip() == "2" else 1


def _parse_date(value) -> "datetime | None":
    if not value:
        return None
    text = str(value).strip()
    if not text:
        return None
    # common shapes: 2026-10-30, 2026-10-30T12:00:00, 2026-10-30 12:00:00+00:00
    head = text[:19].replace(" ", "T")
    for fmt in ("%Y-%m-%dT%H:%M:%S", "%Y-%m-%dT%H:%M", "%Y-%m-%d", "%Y/%m/%d"):
        try:
            return datetime.strptime(head[:len(fmt) + 2] if "%S" in fmt else head, fmt)
        except ValueError:
            continue
    try:
        return datetime.fromisoformat(text.replace("Z", "+00:00"))
    except Exception:  # noqa: BLE001
        return None


def _days_since(value, now: datetime) -> "int | None":
    dt = _parse_date(value)
    if dt is None:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return max(0, int((now - dt).total_seconds() // 86400))


def _label(score: int) -> str:
    if score >= WINNING_THRESHOLD:
        return "strong"
    if score >= 40:
        return "medium"
    return "weak"


def hunter(ad: dict, now: "datetime | None" = None) -> dict:
    """Return {score, label, confirmed, parts} for one ad / product group."""
    now = now or datetime.now(timezone.utc)
    g = ad.get("group") or {}

    active = int(g.get("active") or 0)
    if not g and ad.get("is_active") is not None:
        active = 1 if ad.get("is_active") else 0
    total = int(g.get("count") or 0) or 1
    texts = int(g.get("texts") or 0) or 1

    keywords = [k for k in (g.get("keywords") or ad.get("keywords") or []) if k]
    kw_count = len({str(k).strip().lower() for k in keywords})

    first = g.get("first_launch") or ad.get("start_date") or ""
    last = g.get("last_collected") or ad.get("collected_at") or ""
    age = _days_since(first, now)
    recency = _days_since(last, now)

    score = 0
    parts = []

    if kw_count >= 2:
        score += 25
        parts.append({"k": "lists", "pts": 25, "v": kw_count})
    elif kw_count == 1:
        score += 10
        parts.append({"k": "lists", "pts": 10, "v": 1})

    if 5 <= active <= 20:
        score += 20
        parts.append({"k": "active", "pts": 20, "v": active})
    elif 3 <= active < 5:
        score += 12
        parts.append({"k": "active", "pts": 12, "v": active})
    elif active > 20:
        score += 14
        parts.append({"k": "active", "pts": 14, "v": active})
    elif active >= 1:
        score += 5
        parts.append({"k": "active", "pts": 5, "v": active})

    if total >= 10:
        score += 15
        parts.append({"k": "depth", "pts": 15, "v": total})
    elif total >= 5:
        score += 8
        parts.append({"k": "depth", "pts": 8, "v": total})

    if recency is not None:
        if recency <= 7:
            score += 15
            parts.append({"k": "recent", "pts": 15, "v": recency})
        elif recency <= 14:
            score += 10
            parts.append({"k": "recent", "pts": 10, "v": recency})
        elif recency <= 30:
            score += 5
            parts.append({"k": "recent", "pts": 5, "v": recency})

    if age is not None:
        if 7 <= age <= 90:
            score += 15
            parts.append({"k": "age", "pts": 15, "v": age})
        elif age > 90:
            score += 12
            parts.append({"k": "age", "pts": 12, "v": age})
        else:
            score += 4
            parts.append({"k": "age", "pts": 4, "v": age})

    if texts >= 3:
        score += 10
        parts.append({"k": "creative", "pts": 10, "v": texts})
    elif texts == 2:
        score += 5
        parts.append({"k": "creative", "pts": 5, "v": texts})

    return {
        "score": int(score),
        "label": _label(int(score)),
        "confirmed": kw_count >= 2,
        "parts": parts,
    }


def hunter_v2(group: dict, today: "date | None" = None) -> dict:
    """Hunter Score v2: the Algerian COD experts' rules on the same 0-100 scale.

    ``group`` holds the product counters of ``lifecycle.STAT_KEYS`` plus
    ``count`` (ads), ``texts`` (distinct bodies) and ``keywords``. Age only
    scores with fresh creatives; a comeback after a restock and new creatives
    this week are the strongest signals; fading / stale / stopped products are
    capped below the winning bar. Returns {score, label, confirmed, parts, state}.
    """
    import lifecycle
    from datetime import timedelta
    g = group or {}
    today = today or datetime.now(timezone(timedelta(hours=1))).date()

    def num(key):
        try:
            return int(g.get(key) or 0)
        except (TypeError, ValueError):
            return 0

    active, total, texts, new_7d = num("active"), num("count"), num("texts"), num("new_7d")
    kw_count = len({str(k).strip().lower() for k in (g.get("keywords") or []) if k})
    st = lifecycle.state({**g, "ads_count": total}, today)
    age = lifecycle._age(g.get("first_launch"), today)
    since_launch = lifecycle._age(g.get("last_launch"), today)
    renewed = since_launch is not None and age is not None and since_launch < age

    score = 0
    parts = []

    def add(key, pts, value):
        nonlocal score
        score += pts
        parts.append({"k": key, "pts": pts, "v": value})

    # Age counts only with renewal [Haroune]: 15+ days and a new ad in 14 days.
    # Weights tuned on production (7 Dec 2026): winners only in comeback /
    # scaling / winner states.
    if age is not None:
        if age >= lifecycle.WINNER_MIN_AGE and renewed and since_launch <= 14:
            add("age", 25, age)
        elif age >= lifecycle.WINNER_MIN_AGE and renewed and since_launch <= 30:
            add("age", 15, age)
        elif age >= lifecycle.WINNER_MIN_AGE and since_launch is not None and since_launch < 60:
            add("age", 8, age)
        elif age < lifecycle.WINNER_MIN_AGE:
            add("age", 10, age)
        # 60+ days without a new ad: age is worth nothing.

    if st["code"] == "comeback":
        add("comeback", 15, num("comeback_days"))

    if new_7d >= lifecycle.SCALING_NEW_7D:
        add("scaling", 15, new_7d)
    elif new_7d >= 1:
        add("scaling", 8, new_7d)

    if active >= 5:
        add("active", 20, active)
    elif active >= 3:
        add("active", 12, active)
    elif active >= 1:
        add("active", 5, active)

    if total >= 10:
        add("depth", 10, total)
    elif total >= 5:
        add("depth", 5, total)

    if texts >= 3:
        add("creative", 10, texts)
    elif texts == 2:
        add("creative", 5, texts)

    # Most ads come from the broad "whole market" scrape, so keywords are a
    # weak signal now.
    if kw_count >= 2:
        add("lists", 10, kw_count)
    elif kw_count == 1:
        add("lists", 6, 1)

    score = min(100, score)
    cap = V2_CAPS.get(st["code"])
    if cap is not None and score > cap:
        parts.append({"k": "cap", "pts": cap - score, "v": st["code"]})
        score = cap
    return {
        "score": int(score),
        "label": _label(int(score)),
        "confirmed": kw_count >= 2,
        "parts": parts,
        "state": st["code"],
    }


def attach(items: "list[dict]", now: "datetime | None" = None) -> "list[dict]":
    """Attach ``item['hunter']`` to every ad / group row.

    Rows persisted with a ``hunter_score`` keep that value (it is what the
    winning preset filters on, so the badge and the preset always agree)."""
    now = now or datetime.now(timezone.utc)
    for item in items:
        try:
            result = hunter(item, now)
            stored = item.get("hunter_score")
            if stored is not None:
                score = max(0, min(100, int(stored)))
                result["score"] = score
                result["label"] = _label(score)
            item["hunter"] = result
        except Exception:  # noqa: BLE001
            item["hunter"] = {"score": 0, "label": "weak", "confirmed": False, "parts": []}
    return items
