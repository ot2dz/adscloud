# -*- coding: utf-8 -*-
"""Product lifecycle state from data the ad bank already stores.

One product = one ``product_key`` (same advertiser + same product). The state
follows the rules of the Algerian COD experts (Haroune, Benz): a stopped ad is
not a failed product, a product that comes back after a pause is the strongest
proof, and age only counts when fresh creatives keep coming.

``state(stats, today)`` is pure: callers pass the per-product counters (see
``STAT_KEYS``) and Algeria's date; nothing here touches the database.
The first rule that matches wins, in the order of ``ORDER``.
"""
from __future__ import annotations

from datetime import date, datetime, timezone, timedelta
from typing import Optional

# Thresholds (days / ads). Tuned after the production dry-run.
COMEBACK_WINDOW = 14      # a relaunch/resume this recent still counts as news
COMEBACK_MIN_DOWNTIME = 5  # shorter pauses are budget noise, not a restock
SCALING_NEW_7D = 3
SCALING_MIN_ACTIVE = 3
FADING_MIN_BEFORE = 3     # active ads a week ago (active now + stopped this week)
FADING_MAX_LEFT = 1
FADING_MIN_AGE = 14       # a young store stopping its first batch is testing, not fading
WINNER_MIN_AGE = 15       # experts: 15+ days running, with a fresh creative
WINNER_FRESH = 30         # the last new ad is at most this old
PAUSED_WINDOW = 30
PAUSED_MIN_RUN = 15
STALE_NO_NEW = 60
STALE_MAX_ACTIVE = 2
TESTING_MAX_AGE = 5       # experts: a test is decided in 3-5 days
# Active from TESTING_MAX_AGE to WINNER_MIN_AGE days: it survived the test
# (the advertiser keeps paying) but is not a confirmed winner yet.
FAILED_MAX_RUN = 5
FAILED_MAX_ADS = 5        # more ads that all died fast is a bulk stop, not one failed test

ORDER = ("comeback", "scaling", "fading", "winner", "paused",
         "stale", "testing", "passed", "steady", "failed", "ended", "unknown")

# Badge per state, for the UI and Telegram.
BADGES = {
    "comeback": "🔁", "scaling": "🔥", "fading": "🏁", "winner": "✅",
    "paused": "⏸️", "stale": "🧓", "testing": "🧪", "passed": "🌱", "steady": "🟡",
    "failed": "❌", "ended": "⏹️", "unknown": "",
}

LABELS_AR = {
    "comeback": "عاد بعد التوقف", "scaling": "يسكايل", "fading": "يخفت",
    "winner": "رابح مستمر", "paused": "رابح متوقف", "stale": "قديم بلا تجديد",
    "testing": "تست", "passed": "نجح في التست", "steady": "شغّال بلا تجديد", "failed": "تست فاشل",
    "ended": "متوقف", "unknown": "",
}

STAT_KEYS = (
    "active",          # ads active now
    "ads_count",       # all ads of the product
    "first_launch",    # MIN(start_date)
    "last_launch",     # MAX(start_date)
    "max_days",        # longest days_active of one ad
    "new_7d",          # ads with start_date in the last 7 days
    "new_30d",         # ads with start_date in the last 30 days
    "stopped_7d",      # ads that stopped in the last 7 days
    "last_stop",       # MAX(stopped_at)
    "comeback_at",     # last relaunch / resume event
    "comeback_days",   # downtime before that comeback
)


def _to_date(value) -> Optional[date]:
    """'YYYY-MM-DD', an ISO timestamp (UTC if naive) or a date -> Algeria date."""
    if isinstance(value, datetime):
        dt = value
    elif isinstance(value, date):
        return value
    else:
        text = str(value or "").strip()
        if not text:
            return None
        if len(text) == 10:
            try:
                return datetime.strptime(text, "%Y-%m-%d").date()
            except ValueError:
                return None
        try:
            dt = datetime.fromisoformat(text.replace("Z", "+00:00"))
        except ValueError:
            return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone(timedelta(hours=1))).date()


def _age(value, today: date) -> Optional[int]:
    d = _to_date(value)
    return None if d is None else max(0, (today - d).days)


def _int(stats: dict, key: str) -> int:
    try:
        return int(stats.get(key) or 0)
    except (TypeError, ValueError):
        return 0


def _result(code: str, since, reason: str) -> dict:
    d = _to_date(since)
    return {
        "code": code,
        "badge": BADGES[code],
        "label": LABELS_AR[code],
        "since": d.isoformat() if d else "",
        "reason": reason,
    }


def state(stats: dict, today: date) -> dict:
    """Return ``{code, badge, label, since, reason}`` for one product."""
    stats = stats or {}
    active = _int(stats, "active")
    ads = _int(stats, "ads_count")
    max_days = _int(stats, "max_days")
    new_7d = _int(stats, "new_7d")
    stopped_7d = _int(stats, "stopped_7d")
    downtime = _int(stats, "comeback_days")

    age = _age(stats.get("first_launch"), today)
    since_launch = _age(stats.get("last_launch"), today)
    since_stop = _age(stats.get("last_stop"), today)
    since_comeback = _age(stats.get("comeback_at"), today)

    if (active > 0 and since_comeback is not None and since_comeback <= COMEBACK_WINDOW
            and downtime >= COMEBACK_MIN_DOWNTIME):
        return _result("comeback", stats.get("comeback_at"),
                       f"عاد {'اليوم' if since_comeback == 0 else f'قبل {since_comeback} يوم'} "
                       f"بعد توقف {downtime} يوم")

    if new_7d >= SCALING_NEW_7D and active >= SCALING_MIN_ACTIVE:
        return _result("scaling", stats.get("last_launch"),
                       f"{new_7d} إعلانات جديدة هذا الأسبوع، {active} نشطة")

    before = active + stopped_7d
    if (before >= FADING_MIN_BEFORE and stopped_7d * 2 >= before and active <= FADING_MAX_LEFT
            and age is not None and age >= FADING_MIN_AGE):
        return _result("fading", stats.get("last_stop"),
                       f"أوقف {stopped_7d} من {before} إعلانات هذا الأسبوع")

    renewed = (since_launch is not None and age is not None
               and since_launch <= WINNER_FRESH and since_launch < age)
    if active > 0 and age is not None and age >= WINNER_MIN_AGE and renewed:
        return _result("winner", stats.get("first_launch"),
                       f"يعمل منذ {age} يوم، وآخر إعلان جديد قبل {since_launch} يوم")

    if (active == 0 and since_stop is not None and since_stop <= PAUSED_WINDOW
            and max_days >= PAUSED_MIN_RUN):
        return _result("paused", stats.get("last_stop"),
                       f"توقف قبل {since_stop} يوم بعد {max_days} يوم تشغيل")

    if (active > 0 and active <= STALE_MAX_ACTIVE and since_launch is not None
            and since_launch >= STALE_NO_NEW):
        return _result("stale", stats.get("last_launch"),
                       f"لا إعلان جديد منذ {since_launch} يوم")

    if active > 0 and age is not None and age < TESTING_MAX_AGE:
        return _result("testing", stats.get("first_launch"), f"أُطلق قبل {age} يوم")

    if active > 0 and age is not None and age < WINNER_MIN_AGE:
        return _result("passed", stats.get("first_launch"),
                       f"ما زال يعمل بعد {age} يوم، {active} نشطة")

    if active > 0 and age is not None:
        last = f"آخر إعلان جديد قبل {since_launch} يوم" if since_launch is not None else "بلا تجديد"
        return _result("steady", stats.get("last_launch"), f"{active} نشطة، {last}")

    if active == 0 and 0 < ads <= FAILED_MAX_ADS and max_days < FAILED_MAX_RUN:
        return _result("failed", stats.get("last_stop"),
                       f"أطول إعلان عاش {max_days} يوم فقط")

    if active == 0 and ads > 0:
        stop = f"توقف قبل {since_stop} يوم" if since_stop is not None else "متوقف"
        return _result("ended", stats.get("last_stop"), f"{stop}، أطول إعلان {max_days} يوم")

    return _result("unknown", "", "")
