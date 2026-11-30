# -*- coding: utf-8 -*-
"""Competitor alerts: Telegram message when a followed page or store
launches, stops or brings back ads.

Scans (competitor schedule, daily status check, the 12-hour check of
watched pages, market scrapes) all write ``ad_events``. This module reads
the new events of the competitors the admin follows and sends one message
per competitor, then remembers the last event sent.

An ad seen for the first time but started long ago (first scan of a new
competitor, a late discovery) is not a launch, so only ads that started in
the last ``FRESH_DAYS`` count as new.
"""
from __future__ import annotations

import html
import logging
import os
from datetime import date, timedelta
from typing import Callable, Optional

logger = logging.getLogger("competitor_alerts")

DASHBOARD_URL = os.environ.get("DASHBOARD_URL", "https://ads.botdz.com").rstrip("/")
WATERMARK_KEY = "competitor_notify_last_id"
FRESH_DAYS = 3
MAX_SAMPLES = 3


def _esc(v) -> str:
    return html.escape(str(v or ""))


def _short(text: str, n: int = 70) -> str:
    t = " ".join(str(text or "").split())
    return t[:n] + ("…" if len(t) > n else "")


def _is_fresh_launch(e: dict, today: date) -> bool:
    start = str((e.get("detail") or {}).get("start_date") or "")[:10]
    try:
        return (today - date.fromisoformat(start)).days <= FRESH_DAYS
    except ValueError:
        return True  # no start date: trust the event


def _samples(evs: list[dict]) -> list[str]:
    """Up to MAX_SAMPLES lines, one per product (link or text)."""
    out, seen = [], set()
    for e in evs:
        key = e.get("product_key") or e.get("link_url") or e.get("ad_id")
        if key in seen:
            continue
        seen.add(key)
        text = _short(e.get("body"))
        link = str(e.get("link_url") or "")
        line = "   • " + (f"<i>{_esc(text)}</i>" if text else _esc(e.get("ad_id")))
        if link:
            line += f"\n     🔗 {_esc(link[:200])}"
        out.append(line)
        if len(out) >= MAX_SAMPLES:
            break
    return out


def build_messages(events: list[dict], competitors: dict[int, dict],
                   active_now: Callable[[dict], int], today: Optional[date] = None) -> list[str]:
    """One HTML message per competitor that has something to report."""
    today = today or date.today()
    by_target: dict[int, list[dict]] = {}
    for e in events:
        if (e.get("detail") or {}).get("backfilled"):
            continue  # history rebuilt at startup, not news
        if e.get("target_id") in competitors:
            by_target.setdefault(e["target_id"], []).append(e)
    out = []
    for tid, evs in by_target.items():
        comp = competitors[tid]
        launches = [e for e in evs if e["event"] == "launched"]
        relaunch = [e for e in launches if (e.get("detail") or {}).get("relaunch_of")]
        fresh = [e for e in launches if e not in relaunch and _is_fresh_launch(e, today)]
        resumed = [e for e in evs if e["event"] == "resumed"]
        stopped = [e for e in evs if e["event"] == "stopped"]
        if not (relaunch or fresh or resumed or stopped):
            continue
        name = comp.get("label") or evs[-1].get("page_name") or comp["value"]
        kind = "صفحة" if comp["type"] == "page" else "متجر"
        lines = [f"👁 <b>المنافس: {_esc(name)}</b> ({kind})", ""]
        if fresh:
            lines.append(f"🆕 أطلق <b>{len(fresh)}</b> إعلان جديد")
            lines += _samples(fresh)
        if relaunch:
            days = (relaunch[0].get("detail") or {}).get("downtime_days")
            after = f" بعد توقف {days} يوم" if days not in (None, "") else ""
            lines.append(f"🔁 أعاد إطلاق منتج متوقف{after} ({len(relaunch)} إعلان)")
            lines += _samples(relaunch)
        if resumed:
            lines.append(f"▶️ أعاد تشغيل <b>{len(resumed)}</b> إعلان كان متوقفاً")
            lines += _samples(resumed)
        if stopped:
            lines.append(f"⏸️ أوقف <b>{len(stopped)}</b> إعلان")
            lines += _samples(stopped)
        n = int(active_now(comp) or 0)
        lines.append("")
        lines.append(f"🟢 يعمل الآن: <b>{n}</b> إعلان" if n > 0 else "🔴 <b>كل إعلاناته متوقفة الآن</b>")
        if comp["type"] == "page":
            lines.append(f"📊 {DASHBOARD_URL}/?page_id={_esc(comp['value'])}")
        else:
            lines.append(f"📊 {DASHBOARD_URL}/?tab=targets")
        text = "\n".join(lines)
        out.append(text[:4000])
    return out


def notify_new_events(db, send: Optional[Callable[[str, str, str], bool]] = None,
                      today: Optional[date] = None) -> int:
    """Send alerts for followed competitors' events since the last run.

    The first run only records where "now" is, so following a competitor
    never replays its history. Without Telegram settings the watermark still
    moves, so turning Telegram on later does not flood the chat.
    Returns the number of messages sent.
    """
    if send is None:
        from notify import _telegram_send as send
    s = db.get_settings()
    raw = str(s.get(WATERMARK_KEY) or "").strip()
    if not raw.isdigit():
        db.set_setting(WATERMARK_KEY, str(db.max_ad_event_id()))
        return 0
    top = db.max_ad_event_id()  # read first: later events stay for next run
    competitors = db.alert_competitors()
    events = db.competitor_events_after(int(raw), competitors)
    if not events:
        # Nothing of ours: skip the unrelated events seen so far.
        if top > int(raw):
            db.set_setting(WATERMARK_KEY, str(top))
        return 0
    token = (s.get("telegram_token") or "").strip()
    chat = (s.get("telegram_chat_id") or "").strip()
    sent = failed = 0
    if token and chat:
        by_id = {c["id"]: c for c in competitors}
        for text in build_messages(events, by_id, db.competitor_active_count, today=today):
            ok = bool(send(token, chat, text))
            _record(db, "competitor", text, ok)
            if ok:
                sent += 1
            else:
                failed += 1
    if failed and not sent:
        logger.warning("competitor alerts: Telegram send failed, will retry")
        return 0
    db.set_setting(WATERMARK_KEY, str(events[-1]["id"]))
    return sent


def _record(db, kind: str, text: str, ok: bool) -> None:
    try:
        from notify import record_alert
        record_alert(db, kind, text, ok)
    except Exception:  # noqa: BLE001
        logger.exception("alert log failed")


def test_message(db, days: int = 14, today: Optional[date] = None) -> str:
    """A real-looking alert for the "try it" button: the latest activity
    (last ``days`` days) of the followed competitor that moved most recently,
    marked as a test. Falls back to a short sample when nothing moved."""
    head = "🧪 <b>تجربة تنبيه المنافسين</b> — هكذا تصلك التنبيهات الحقيقية:\n\n"
    comps = db.alert_competitors()
    if not comps:
        return head + "⚠️ لا يوجد منافس تتابعه بحساب الأدمن (صفحة أو متجر)، فلن تصلك تنبيهات منافسين."
    today = today or date.today()
    since = (today - timedelta(days=days)).isoformat()
    events = [e for e in db.competitor_events_after(0, comps, limit=20000, since=since)
              if not (e.get("detail") or {}).get("backfilled")]
    if events:
        last_tid = events[-1]["target_id"]
        mine = [e for e in events if e["target_id"] == last_tid]
        msgs = build_messages(mine, {c["id"]: c for c in comps}, db.competitor_active_count, today=today)
        if msgs:
            return head + msgs[0]
    names = "، ".join(c["label"] for c in comps[:8])
    return head + (f"لم يتغيّر شيء عند منافسيك في آخر {days} يوم.\n"
                   f"👁 تتابع {len(comps)}: {_esc(names)}\n"
                   "ستصلك رسالة هنا عند أي إطلاق أو إيقاف أو إعادة تشغيل.")
