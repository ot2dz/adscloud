# -*- coding: utf-8 -*-
"""Where an ad was first found: market scrape, page expansion, a check, the
admin's own search, a competitor scan or the browser extension.

The code is written once, on the ad's first save (``meta_ads.found_via``),
and never changes, so the dashboard can say which job brought each ad in.
"""
from __future__ import annotations

from typing import Optional

MARKET_DAILY = "market_daily"
MARKET = "market"
EXPAND = "expand"
CHECK = "check"
WINNING = "winning"
SEARCH = "search"
TARGET = "target"
EXTENSION = "extension"
INGEST = "ingest"
UNKNOWN = "unknown"

LABELS = {
    MARKET_DAILY: "سحب السوق اليومي",
    MARKET: "سحب كل السوق",
    EXPAND: "توسيع الصفحات",
    CHECK: "فحص الحالة",
    WINNING: "فحص المنتجات الرابحة",
    SEARCH: "بحثك اليدوي",
    TARGET: "جدولة المنافسين",
    EXTENSION: "الإضافة",
    INGEST: "عامل خارجي",
    UNKNOWN: "غير معروف",
}
CODES = tuple(LABELS)

# Job sources the user started by hand (same list as the jobs history).
_USER_SOURCES = ("manual", "manual_target", "new_competitor", "manual_global", "manual_global_all",
                 "manual_all", "schedule_manual")
# Tags the extension saves with ("page:<id>" too).
_EXTENSION_TAGS = ("chrome_extension", "sync_history")


def for_job(job: Optional[dict]) -> str:
    """The code for ads first stored by this job."""
    if not job:
        return UNKNOWN
    mode = str(job.get("mode") or "")
    source = str(job.get("source") or "")
    if mode == "month_days":
        return MARKET_DAILY if source == "daily_rescan" else MARKET
    if mode == "page_expand":
        return EXPAND
    if mode == "status_check":
        return CHECK
    if mode == "winning_check":
        return WINNING
    return SEARCH if source in _USER_SOURCES else TARGET


def for_extension_tag(query: str) -> bool:
    q = str(query or "")
    return q in _EXTENSION_TAGS or q.startswith("page:")


def valid(code: str) -> str:
    code = str(code or "").strip()
    return code if code in LABELS else ""
