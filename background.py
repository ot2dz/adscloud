import json
import logging
import os
import threading
import time
from datetime import datetime, timezone
from typing import Optional

from db import db
from pages import resolve_target_url
from scrape_manager import (
    manager, job_wakeup, DEFAULT_COUNTRY, MONTH_MODE, MONTH_LANGS, STATUS_MODE, WINNING_MODE,
    EXPAND_MODE, _proxy_setting, check_manager, CHECK_MODES, checks_have_own_line, tablet_lane_busy,
)
from telegram_bot import follow_watch_loop, telegram_bot_supervisor

logger = logging.getLogger("web_app")


def _queue_month_scrape(source: str, start: Optional[str] = None, end: Optional[str] = None,
                        open_ended: bool = False):
    """Queue the whole-market scrape (default: 1st of this month -> today,
    Algeria time). ``open_ended`` = no date: from today back until the active
    ads run out (scrape_manager stops by itself). Returns (job_id, queued)."""
    from datetime import timedelta
    from db import algeria_today
    from scrape_manager import MARKET_ALL_MAX_DAYS, OPEN_SCOPE
    today = algeria_today()
    if open_ended:
        start = (today - timedelta(days=MARKET_ALL_MAX_DAYS - 1)).isoformat()
        end = today.isoformat()
    start = start or today.replace(day=1).isoformat()
    end = end or today.isoformat()
    busy = bool(manager.state.get("running")) or db.has_pending_jobs()
    label = "كل إعلانات السوق (متاجر فقط)" if source == "manual" else "إعادة فحص اليوم والأمس"
    job_id = db.create_job(
        query=f"{label} {start} ← {end}", country=DEFAULT_COUNTRY, exact_phrase=True,
        stores_only=True, sort_mode="relevancy_monthly_grouped", source=source,
        start_date_min=start, start_date_max=end, date_scope=OPEN_SCOPE if open_ended else "launch",
        mode=MONTH_MODE, languages=",".join(MONTH_LANGS))
    job_wakeup.set()
    manager._emit("log", {"text": (f"🗓️ أُضيف سحب كل السوق بلا تاريخ (من {end} إلى الخلف حتى تنفد الإعلانات)"
                                   if open_ended else f"🗓️ أُضيف سحب السوق يوماً بيوم ({start} ← {end})")
                                  + (" إلى قائمة الانتظار." if busy else ".")})
    return job_id, busy


def _queue_status_check(source: str):
    """Queue the "is it still running?" check. Returns (job_id, queued_behind)."""
    busy = bool(manager.state.get("running")) or db.has_pending_jobs()
    job_id = db.create_job(query="فحص حالة الإعلانات (نشط / متوقف)", country=DEFAULT_COUNTRY,
                           stores_only=True, source=source, mode=STATUS_MODE)
    job_wakeup.set()
    manager._emit("log", {"text": "🔎 أُضيف فحص حالة الإعلانات" + (" إلى قائمة الانتظار." if busy else ".")})
    return job_id, busy


WINNING_CHECK_HOURS = float(os.environ.get("WINNING_CHECK_HOURS", "12") or 12)
WINNING_NOTIFY_EVERY_SEC = 120


def _queue_winning_check(source: str):
    """Queue the winning-products check. Returns (job_id, queued_behind)."""
    busy = bool(manager.state.get("running")) or db.has_pending_jobs()
    job_id = db.create_job(query="فحص المنتجات الرابحة (إطلاق / إيقاف)", country=DEFAULT_COUNTRY,
                           stores_only=True, source=source, mode=WINNING_MODE)
    job_wakeup.set()
    manager._emit("log", {"text": "🏆 أُضيف فحص المنتجات الرابحة" + (" إلى قائمة الانتظار." if busy else ".")})
    return job_id, busy


def _winning_check_due(settings: dict) -> bool:
    """Every WINNING_CHECK_HOURS (default 12) while products are saved or the
    admin follows page competitors."""
    if not db.watched_pages():
        return False
    last = (settings.get("winning_check_last") or "").strip()
    if last:
        try:
            age_h = (datetime.now(timezone.utc) - datetime.fromisoformat(last)).total_seconds() / 3600
            if age_h < WINNING_CHECK_HOURS:
                return False
        except ValueError:
            pass
    return not db.has_open_mode_job(WINNING_MODE)


def winning_notify_loop() -> None:
    """Telegram alerts for saved products and followed competitors, a couple
    of minutes after any scan records a launch, stop or resume."""
    import competitor_alerts
    import winning
    time.sleep(30)
    while True:
        try:
            n = winning.notify_new_events(db)
            if n:
                logger.info("winning products: %s Telegram alert(s) sent", n)
        except Exception:
            logger.exception("winning notify failed")
        try:
            n = competitor_alerts.notify_new_events(db)
            if n:
                logger.info("competitors: %s Telegram alert(s) sent", n)
        except Exception:
            logger.exception("competitor notify failed")
        try:
            db.set_setting("alerts_last_run", datetime.now(timezone.utc).isoformat())
        except Exception:  # noqa: BLE001
            pass
        time.sleep(WINNING_NOTIFY_EVERY_SEC)


def _status_check_due(settings: dict) -> bool:
    """Every ``status_check_interval_days`` Algerian days (default 1), after the
    configured hour (default 03:00)."""
    from datetime import datetime as _dt
    from db import ALGERIA_TZ, algeria_today
    if settings.get("status_check_enabled", "true").lower() not in ("1", "true", "yes", "on"):
        return False
    try:
        hour = int(settings.get("status_check_hour", "3") or 3)
    except ValueError:
        hour = 3
    if _dt.now(ALGERIA_TZ).hour < hour:
        return False
    last = settings.get("status_check_last", "")
    today = algeria_today()
    if last == today.isoformat():
        return False
    try:
        interval = max(1, int(settings.get("status_check_interval_days", "1") or 1))
        if last and (today - _dt.fromisoformat(last).date()).days < interval:
            return False
    except ValueError:
        pass
    return not db.has_open_mode_job(STATUS_MODE)


def _month_rescan_due(settings: dict) -> bool:
    """Daily re-scan of today + yesterday: once per Algerian day, after the
    configured hour, unless a market scrape is already queued or running."""
    from datetime import datetime as _dt
    from db import ALGERIA_TZ, algeria_today
    if settings.get("month_rescan_enabled", "true").lower() not in ("1", "true", "yes", "on"):
        return False
    try:
        hour = int(settings.get("month_rescan_hour", "23") or 23)
    except ValueError:
        hour = 23
    if _dt.now(ALGERIA_TZ).hour < hour:
        return False
    if settings.get("month_rescan_last", "") == algeria_today().isoformat():
        return False
    return not db.has_open_mode_job(MONTH_MODE)


def _queue_page_expand(source: str):
    """Queue one page-expansion job. Returns (job_id, queued_behind)."""
    import page_expand
    busy = bool(manager.state.get("running")) or db.has_pending_jobs()
    job_id = db.create_job(query=page_expand.LABEL, country=DEFAULT_COUNTRY, stores_only=True,
                           source=source, mode=EXPAND_MODE)
    job_wakeup.set()
    manager._emit("log", {"text": "🔁 أُضيف توسيع الصفحات" + (" إلى قائمة الانتظار." if busy else ".")})
    return job_id, busy


def _page_expand_due() -> bool:
    """Lowest priority: only when nothing runs or waits and some page is
    still missing ads. No daily cap: batch after batch until none is left."""
    import page_expand
    if not page_expand.config(db.get_settings())["enabled"]:
        return False
    if (manager.state.get("running") or db.has_pending_jobs(skip_modes=CHECK_MODES)
            or db.has_open_mode_job(EXPAND_MODE)):
        return False
    return bool(page_expand.candidates(db, limit=1))


def _auto_schedule_enabled() -> bool:
    """AUTO_SCHEDULE=off (local testing) stops the scheduler from queueing
    automatic jobs: daily status check, daily market re-scan and competitor
    scans. Housekeeping (ad age, stale-job requeue) keeps running."""
    return os.environ.get("AUTO_SCHEDULE", "on").strip().lower() not in ("0", "off", "false", "no")


def scheduler_loop() -> None:
    from datetime import timedelta
    from db import algeria_today
    days_refreshed_for = None
    while True:
        try:
            # Ad age ("Active: X days") keeps counting: recompute it at
            # startup and again each time the date changes in Algeria.
            today_dz = algeria_today()
            if days_refreshed_for != today_dz:
                changed = db.refresh_days_active()
                db.purge_old_sessions()
                db.purge_auth_attempts()
                days_refreshed_for = today_dz
                logger.info("days_active refreshed for %s: %s ads updated", today_dz, changed)

            n = db.requeue_stale_jobs(minutes=20)
            if n:
                manager.events.put({"type": "log", "data": {"text": f"♻️ أُعيد {n} أمر عالق إلى قائمة الانتظار."}})

            if not _auto_schedule_enabled():
                time.sleep(60)
                continue

            s = db.get_settings()
            if _month_rescan_due(s):
                y = (today_dz - timedelta(days=1)).isoformat()
                _queue_month_scrape("daily_rescan", start=y, end=today_dz.isoformat())
                db.set_setting("month_rescan_last", today_dz.isoformat())
            if _status_check_due(s):
                _queue_status_check("daily")
                db.set_setting("status_check_last", today_dz.isoformat())
            if _winning_check_due(s):
                _queue_winning_check("schedule")
                db.set_setting("winning_check_last", datetime.now(timezone.utc).isoformat())
            if _page_expand_due():
                _queue_page_expand("page_expand")
            if s.get("schedule_enabled", "true").lower() in ("1", "true", "yes", "on"):
                targets = [t for t in db.list_targets(market="dz") if t.get("enabled")]
                now_utc = datetime.now(timezone.utc)
                enqueued = 0

                for t in targets:
                    interval_h = float(t.get("interval_hours") or 12.0)
                    last_str = t.get("last_scraped_at") or ""
                    due = True
                    if last_str:
                        try:
                            due = (now_utc - datetime.fromisoformat(last_str)) >= timedelta(hours=interval_h)
                        except Exception:
                            due = True

                    if due and db.has_open_job(t.get("id")):
                        # Still queued / running / waiting to resume: don't
                        # start the same work twice.
                        due = False

                    if due:
                        t_url = resolve_target_url(
                            t.get("type", "keyword"),
                            t.get("target_value", ""),
                            country=t.get("country", "DZ")
                        )
                        db.create_job(
                            query=t.get("target_value", ""),
                            url=t_url,
                            country=t.get("country", "DZ"),
                            stores_only=True,
                            source="schedule",
                            target_id=t.get("id"),
                            incremental=True,
                            market="dz",
                        )
                        db.update_target_scraped(t["id"])
                        enqueued += 1

                if enqueued > 0:
                    db.set_setting("last_scheduled_at", now_utc.isoformat())
                    manager.events.put({
                        "type": "log",
                        "data": {"text": f"⏰ جدولة ذكية: أُضيفت {enqueued} مهمة سحب تزايدي للأهداف المستحقة."}
                    })
        except Exception:
            logger.exception("scheduler error")
        time.sleep(60)


def _reconcile_target_scan(job: dict, outcome: dict, resumed: bool) -> None:
    """After a complete competitor re-scan, mark the ads it no longer returns
    as stopped (with their exact last-seen duration), like the daily check."""
    try:
        if resumed or job.get("mode"):
            return
        # The first scan only builds the baseline: there is nothing to compare.
        if job.get("source") == "new_competitor":
            return
        if outcome.get("status") != "done":
            return
        tid = job.get("target_id")
        if not tid:
            return
        seen = outcome.get("ad_ids") or []
        # An empty answer is a soft-block, not "everything stopped".
        if not seen:
            return
        t = db.get_target(int(tid))
        if not t:
            return
        res = db.reconcile_target_ads(
            t, seen, outcome.get("seen_collations") or [],
            outcome.get("seen_product_keys") or [])
        if res.get("stopped"):
            manager._emit("log", {
                "text": f"⏸ فحص «{t.get('label') or t['target_value']}»: "
                        f"{res['stopped']} إعلان توقف، {res['confirmed']} ما زال نشطاً."})
        logger.info("target %s scan reconcile: checked=%s confirmed=%s stopped=%s",
                    tid, res.get("checked"), res.get("confirmed"), res.get("stopped"))
    except Exception:
        logger.exception("target scan reconcile failed")


def _snapshot_page_target(job: dict, outcome: dict) -> None:
    """After a complete scrape of a page competitor, record how many ads the
    page runs right now, so its activity history grows without the extension."""
    try:
        tid = job.get("target_id")
        t = db.get_target(int(tid)) if tid else None
        if not t or t.get("type") != "page":
            return
        pid = str(t["target_value"])
        db.upsert_tracked_page(page_id=pid, page_name=t.get("label") or "", country=t.get("country") or "DZ",
                               source="server")
        scanned = int(outcome.get("scanned") or 0)
        db.add_page_snapshot(page_id=pid, active_ads_count=scanned, total_ads_count=scanned,
                             ad_ids=outcome.get("ad_ids") or [], source="server_scrape")
    except Exception:
        logger.exception("page snapshot failed")


# Job-level resume: an interrupted job goes back to the queue and continues
# from its checkpoint after these delays (minutes); then it is marked failed.
JOB_RETRY_DELAYS_MIN = (5, 20, 60)
CHECKPOINT_EVERY_SEC = 10
JOB_CONTROL_CHECK_SEC = 3  # how often a running job re-reads its stop / pause flags
INPROC_WORKER_PREFIX = "inproc-"


def run_claimed_job(job: dict, mgr=None, line: str = "") -> None:
    """Run one job claimed from the queue to its end, retry, pause or failure.
    ``mgr``: the scrape manager of the worker that claimed it (the main one by
    default; the check worker passes its own). ``line``: the line a check uses
    (check_lines); a failed line parks the check for another line, and never
    counts as a failed attempt."""
    import check_lines
    mgr = mgr or manager
    is_check = job.get("mode") in CHECK_MODES
    jid = job.get("id")
    if job.get("stop_requested"):
        db.finish_job(jid, status="stopped", result_count=int(job.get("result_count") or 0))
        mgr._emit("log", {"text": f"⏹ المهمة #{jid} أُلغيت قبل البدء."})
        return
    try:
        resume = json.loads(job.get("checkpoint") or "null")
    except ValueError:
        resume = None
    attempts = int(job.get("attempts") or 0)
    # Ads already collected by earlier (interrupted) runs of this job.
    base_count = int(job.get("result_count") or 0) if resume else 0
    # Same for the ads Meta returned and its estimate (asked once, by
    # the first run only).
    base_scanned = int(job.get("scanned_count") or 0) if resume else 0
    base_reported = job.get("reported_count") if resume else None
    d_min, d_max = job.get("start_date_min") or "", job.get("start_date_max") or ""
    logger.info("job %s: in-process scrape start (attempt %s, resume=%s)", jid, attempts + 1, resume)
    db.update_job_progress(jid, 1, "استئناف من آخر نقطة" if resume else "بدء السحب عبر HTTP")
    mgr._emit("log", {
        "text": f"▶ بدء المهمة #{jid}: {job.get('query') or job.get('url') or ''} "
                f"(محاولة {attempts + 1})"})

    last_write = [0.0]

    def persist(cp, _jid=jid):
        # Throttled: a few re-fetched pages after a crash are cheap,
        # a DB write per page is not. The final checkpoint is always
        # written below from the outcome.
        now = time.monotonic()
        # A check saves every batch: its position must survive anything.
        if is_check or now - last_write[0] >= CHECKPOINT_EVERY_SEC:
            last_write[0] = now
            db.save_checkpoint(_jid, json.dumps(cp) if cp else None,
                               result_count=mgr.state.get("scraped", 0))  # cumulative

    started = mgr.start(
        query=job.get("query") or "",
        country=job.get("country") or DEFAULT_COUNTRY,
        exact=bool(job.get("exact_phrase")),
        stores_only=bool(job.get("stores_only")),
        sort_mode=job.get("sort_mode") or "total_impressions",
        url=job.get("url") or "",
        start_date_min=job.get("start_date_min") or "",
        start_date_max=job.get("start_date_max") or "",
        date_label=(f"{d_min or 'البداية'} ← {d_max or 'اليوم'}" if (d_min or d_max) else ""),
        date_scope=job.get("date_scope") or "impressions",
        resume=resume,
        on_checkpoint=persist,
        job_id=jid,
        base_count=base_count,
        mode=job.get("mode") or "",
        languages=[x for x in (job.get("languages") or "").split(",") if x],
        market=job.get("market") or "dz",
        # Every scrape goes out through the work line; the tablet line is
        # kept for the status / winning checks (their own worker).
        egress="scrape",
        base_reported=int(base_reported) if base_reported is not None else None,
    )
    if not started:
        db.release_job(jid)
        time.sleep(5)
        return

    last_stop_check = 0.0
    pause = ""  # '' | 'manual' | 'auto': why this run is being parked
    leave = ""  # why a check left its line
    while mgr.state.get("running"):
        # Re-read the job: the stop / pause flags are set by another request.
        if time.monotonic() - last_stop_check >= JOB_CONTROL_CHECK_SEC:
            last_stop_check = time.monotonic()
            fresh = db.get_job(jid)
            if fresh and fresh.get("stop_requested"):
                mgr.stop()
            elif not pause and fresh and fresh.get("pause_requested"):
                pause = "manual"
                mgr._emit("log", {"text": f"⏸ إيقاف مؤقت للمهمة #{jid} — يُحفظ موضعها لتُستأنف لاحقاً."})
                mgr.stop()
            elif (not pause and job.get("mode") in PREEMPTIBLE_MODES
                  and db.has_priority_pending(above=db_job_priority(job), skip_modes=CHECK_MODES)):
                # Something more urgent waits (a scan the user asked for, a
                # competitor scan, the market before page expansion): let it
                # through, then carry on from the same point.
                pause = "auto"
                what = "توسيع الصفحات" if job.get("mode") == EXPAND_MODE else "سحب السوق"
                mgr._emit("log", {"text": f"⏸ إيقاف مؤقت لـ{what} #{jid} لتنفيذ مهمة أهم أولاً — "
                                          f"سيُكمل تلقائياً من نفس النقطة بعد انتهائها."})
                mgr.stop()
            elif not pause and line:
                leave = check_lines.should_leave(line)
                if leave:
                    pause = "auto"
                    mgr.stop()
        time.sleep(1)

    outcome = mgr.state.get("outcome") or {"status": "done"}
    count = mgr.state.get("scraped", 0)
    cp = outcome.get("checkpoint")
    cp_json = json.dumps(cp) if cp else None
    status = outcome.get("status")
    scanned_total = base_scanned + int(outcome.get("scanned") or 0)
    completed = outcome.get("completed")  # None = not tracked for this mode
    reported = mgr.state.get("reported")
    # Coverage written on every close; a run that did not finish
    # cannot be "completed" whatever the slices said.
    cov = {"scanned_count": scanned_total, "slices_total": outcome.get("slices_total"),
           "slices_ok": outcome.get("slices_ok"),
           "summary": json.dumps(outcome["summary"]) if outcome.get("summary") else None}
    cov_unfinished = {**cov, "completed": False if completed is not None else None}
    parts = ([f"Meta: {reported}"] if reported is not None else []) + \
            ([f"مفحوص: {scanned_total}"] if scanned_total else []) + \
            ([f"شرائح: {cov['slices_ok']}/{cov['slices_total']}"] if cov["slices_total"] else [])
    summary = f" ({' · '.join(parts)})" if parts else ""

    # A stop request that arrived while the run was finishing wins.
    stop_wins = False
    try:
        fresh = db.get_job(jid)
        stop_wins = bool(fresh and fresh.get("stop_requested"))
        if stop_wins and status in ("interrupted", "done"):
            status = "stopped"
    except Exception:
        pass

    if line and outcome.get("progressed"):
        check_lines.worked(line)
    if line and not pause and status == "interrupted" and outcome.get("line_failed"):
        minutes = check_lines.failed(line)
        leave = f"لا يعمل (يُجرَّب من جديد بعد {minutes} دقيقة)"
        pause = "auto"
        if line == check_lines.TABLET:
            _alert_tablet_down(jid, outcome.get("error", ""))

    if pause and not stop_wins and status in ("stopped", "interrupted"):
        # Parked, not finished: same checkpoint, no retry attempt used.
        mgr.state["error"] = ""
        db.pause_job(jid, pause, cp_json, result_count=count, scanned_count=scanned_total)
        mgr._emit("job", {"job_id": jid, "status": "paused" if pause == "manual" else "pending"})
        mgr._emit("log", {"text": (f"⏸ المهمة #{jid} متوقفة مؤقتاً بعد {count} إعلان — اضغط «استئناف» لتكمل."
                                       if pause == "manual" else
                                       f"⏸ الفحص #{jid} ترك {check_lines.LABEL[line]}: {leave} — "
                                       f"موضعه محفوظ ويُكمل منه على الخط المتاح."
                                       if line else
                                       f"⏸ سحب السوق #{jid} ينتظر بعد {count} إعلان، ويُكمل بعد سحبك.")})
        logger.info("job %s: paused (%s) at %s", jid, pause, cp)
        return

    if status == "interrupted" and not is_check:
        check_lines.failed(check_lines.SCRAPE)  # no check through a line that just failed
        _alert_work_line_down(jid, outcome.get("error", ""))
    if status == "interrupted":
        if attempts < len(JOB_RETRY_DELAYS_MIN):
            delay = JOB_RETRY_DELAYS_MIN[attempts]
            db.schedule_retry(jid, delay, cp_json, result_count=count,
                              error=outcome.get("error", ""), scanned_count=scanned_total)
            mgr._emit("paused", {
                "job_id": jid, "scraped": count, "delay_min": delay,
                "attempt": attempts + 1, "max_attempts": len(JOB_RETRY_DELAYS_MIN),
                "error": outcome.get("error", "")})
            mgr._emit("log", {
                "text": f"⏸ انقطع السحب بعد {count} إعلان وسيُستأنف تلقائياً من نفس النقطة بعد {delay} دقيقة "
                        f"(محاولة {attempts + 1}/{len(JOB_RETRY_DELAYS_MIN)})."})
            logger.info("job %s: interrupted, retry in %s min from %s", jid, delay, cp)
        else:
            db.finish_job(jid, status="failed", result_count=count,
                          error=outcome.get("error", ""), checkpoint=cp_json, **cov_unfinished)
            mgr._emit("log", {"text": f"⛔ توقف السحب نهائياً بعد {attempts + 1} محاولات: {outcome.get('error', '')}"})
            logger.warning("job %s: failed after %s attempts", jid, attempts + 1)
    elif status == "failed":
        db.finish_job(jid, status="failed", result_count=count,
                      error=outcome.get("error", ""), checkpoint=cp_json, **cov_unfinished)
        mgr._emit("log", {"text": f"⛔ فشلت المهمة #{jid}: {outcome.get('error', '')}"})
    elif status == "stopped":
        db.finish_job(jid, status="stopped", result_count=count, **cov_unfinished)
        mgr.state["error"] = ""
        mgr._emit("log", {"text": f"⏹ أُوقفت المهمة #{jid}: {count} إعلان{summary}."})
    else:
        # An empty run "ends" too: keep why it brought nothing.
        db.finish_job(jid, status="done", result_count=count, completed=completed,
                      error=(outcome.get("error") or "") if status == "empty" else "", **cov)
        logger.info("job %s: done (%s ads, scanned=%s, reported=%s, completed=%s)",
                    jid, count, scanned_total, reported, completed)
        mgr._emit("log", {"text": f"✅ انتهت المهمة #{jid}: {count} إعلان{summary}."})
        if not resume:  # a resumed run only saw part of the page's ads
            _snapshot_page_target(job, outcome)
            _reconcile_target_scan(job, outcome, resumed=False)


# Jobs a more urgent job may pause (they resume from their checkpoint).
PREEMPTIBLE_MODES = (MONTH_MODE, EXPAND_MODE)


def db_job_priority(job: dict) -> int:
    from db.core import job_priority
    return job_priority(job.get("source") or "", job.get("mode") or "")


def _alert_work_line_down(jid, error: str) -> None:
    """The scrape waits for the work line to come back: tell the user (at
    most once an hour). Never moved onto the tablet line."""
    try:
        import notify
        notify.notify_alert(db.get_settings(), "work_line_down",
                            "⚠️ <b>AdsCloud: خط العمل لا يعمل</b>\n"
                            f"توقف السحب #{jid} (حظر من Meta أو البروكسي لا يعود بعد تغيير الـ IP).\n"
                            "السحوبات تنتظر وتُعاد تلقائياً — لا تنتقل إلى التابلت.\n"
                            f"<code>{str(error or '')[:200]}</code>")
    except Exception:
        logger.exception("work line alert failed")


def _alert_tablet_down(jid, error: str) -> None:
    """Told at most once an hour; the check itself carries on elsewhere."""
    try:
        import check_lines
        import notify
        notify.notify_alert(db.get_settings(), "tablet_down",
                            "⚠️ <b>AdsCloud: خط التابلت لا يعمل</b>\n"
                            + ("الفحص يُكمل من نفس النقطة عبر خط السحب كلما كان فارغاً، ويرجع للتابلت عندما يعود.\n"
                               if check_lines.fallback_enabled() else
                               "الفحص ينتظر عودة التابلت ويُكمل من نفس النقطة.\n")
                            + f"<code>{str(error or '')[:200]}</code>")
    except Exception:
        logger.exception("tablet alert failed")


def job_worker_step(worker_id: str) -> bool:
    """Claim and run one scrape job. False = nothing to do. The scrape line
    lock keeps a check off the line meanwhile (and waits for one to leave)."""
    import check_lines
    with check_lines.scrape_line_lock:
        skip = CHECK_MODES if checks_have_own_line() else None
        job = db.claim_next_job(worker_id, skip_modes=skip)
        if not job:
            return False
        run_claimed_job(job)
        return True


def job_worker_loop() -> None:
    """The scrape worker (work line): every job except the checks when those
    have their own line."""
    worker_id = f"{INPROC_WORKER_PREFIX}{os.getpid()}"
    while True:
        try:
            if not job_worker_step(worker_id):
                job_wakeup.wait(3)
                job_wakeup.clear()
        except Exception:
            logger.exception("job worker loop error")
            time.sleep(5)


def check_worker_step(worker_id: str) -> bool:
    """Run one check on the line available now (tablet first, else the idle
    scrape line). False = nothing to do or no line."""
    import check_lines
    if not checks_have_own_line() or not db.has_pending_jobs(only_modes=CHECK_MODES):
        return False
    line = check_lines.acquire()
    if not line:
        if not check_lines.tablet_ready() and not tablet_lane_busy.is_set():
            _alert_tablet_down(None, "البروكسي لا يجيب")
        return False
    try:
        job = db.claim_next_job(worker_id, only_modes=CHECK_MODES)
        if not job:
            return False
        if line == check_lines.SCRAPE:
            _alert_tablet_down(job.get("id"), "البروكسي لا يجيب أو محجوب")
        check_manager.check_line = line
        check_manager.log_prefix = f"[فحص الحالة · {check_lines.LABEL[line]}] "
        run_claimed_job(job, check_manager, line=line)
        return True
    finally:
        check_manager.check_line = ""
        check_lines.release(line)


def check_worker_loop() -> None:
    """The check worker: status / winning checks, in parallel with the
    scrapes. Idle unless a dedicated status-check proxy is set (otherwise
    the scrape worker runs the checks, one job at a time, as before)."""
    worker_id = f"{INPROC_WORKER_PREFIX}{os.getpid()}-check"
    while True:
        try:
            if not check_worker_step(worker_id):
                time.sleep(5)
        except Exception:
            logger.exception("check worker loop error")
            time.sleep(5)


def _entity_stats_enabled() -> bool:
    # ENTITY_STATS=off disables the counter outright (env wins over the setting).
    if os.environ.get("ENTITY_STATS", "").strip().lower() in ("0", "off", "false", "no"):
        return False
    return db.get_settings().get("entity_stats_enabled", "true").lower() in ("1", "true", "yes", "on")


def entity_stats_loop() -> None:
    """Low-priority background counter: how many ads each page / store domain
    in the bank runs in total on Meta (one request each, refreshed daily).
    Yields to scraping: it only works while no scrape runs or waits."""
    import random
    from engine import entity_ad_count, new_count_client

    def busy() -> bool:
        skip = CHECK_MODES if checks_have_own_line() else None
        return (bool(manager.state.get("running")) or db.has_pending_jobs(skip_modes=skip)
                or check_manager.check_line == "scrape")  # a check is using the scrape line

    while True:
        try:
            if not _entity_stats_enabled():
                time.sleep(300)
                continue
            if busy():
                time.sleep(20)
                continue
            batch = db.stale_entities(limit=20)
            if not batch:
                time.sleep(600)
                continue
            _px = (_proxy_setting() or os.environ.get("META_ADS_PROXY") or "").strip()
            if not _px:
                time.sleep(600)
                continue
            client = new_count_client(proxy=_px)
            errors = 0
            try:
                for kind, key in batch:
                    if busy():
                        break
                    try:
                        n = entity_ad_count(client, kind, key, country=DEFAULT_COUNTRY)
                    except Exception as exc:  # noqa: BLE001
                        logger.debug("entity count %s %s failed: %s", kind, key, exc)
                        n = None
                    db.save_entity_stat(kind, key, n, "ok" if n is not None else "error")
                    errors = errors + 1 if n is None else 0
                    if errors >= 3:
                        logger.warning("entity counts: repeated failures, pausing 10 min")
                        time.sleep(600)
                        break
                    # Keep this background work light: it must never be the
                    # thing that burns the proxy IP before a user scrape.
                    time.sleep(2 + random.random())
            finally:
                try:
                    client.close()
                except Exception:
                    pass
            # A batch just made ~20 requests: rest before the next one so the
            # steady client churn stays well under Meta's block threshold.
            time.sleep(90)
        except Exception:
            logger.exception("entity stats loop error")
            time.sleep(60)


_bg_started = False


class _SseLogHandler(logging.Handler):
    """Forward technical logs (rate limits, challenges, errors) to the live UI."""

    def emit(self, record: logging.LogRecord) -> None:
        try:
            text = self.format(record)
        except Exception:
            return
        item = {"type": "log", "data": {"text": text, "level": record.levelname}}
        for q in list(manager.subscribers):
            try:
                q.put_nowait(item)
            except Exception:
                pass


_sse_log_handler: Optional[logging.Handler] = None


def attach_sse_logging() -> None:
    """Attach the SSE log handler once (idempotent)."""
    global _sse_log_handler
    if _sse_log_handler is not None:
        return
    h = _SseLogHandler()
    h.setLevel(logging.INFO)
    h.setFormatter(logging.Formatter("%(asctime)s [%(levelname)s] %(message)s", "%H:%M:%S"))
    for name in ("meta_ads_collector", "engine", "web_app", "sales_web", "sales_tracker",
                 "ip_rotator"):
        lg = logging.getLogger(name)
        lg.addHandler(h)
        if lg.level == logging.NOTSET or lg.level > logging.INFO:
            lg.setLevel(logging.INFO)
    _sse_log_handler = h


def niches_loop() -> None:
    """Classify ads that have no niche yet (backfill + every new scrape)."""
    while True:
        try:
            n = db.classify_pending(limit=500)
            time.sleep(1 if n else 120)
        except Exception:
            logger.exception("niches loop error")
            time.sleep(30)


def niche_ai_loop() -> None:
    """AI niche classification of new products (OpenRouter), batch after
    batch while there is work and the daily limit allows; idle otherwise."""
    import niche_ai
    time.sleep(45)
    while True:
        try:
            n = niche_ai.run_once(db)
            time.sleep(3 if n else 60)
        except Exception as exc:  # noqa: BLE001 — provider down, bad answer…
            logger.warning("AI niche loop: %s", exc)
            try:
                db.set_setting("ai_niche_error", str(exc)[:300])
            except Exception:
                pass
            time.sleep(300)


GLOBAL_MARKET_EVERY_SEC = float(os.environ.get("GLOBAL_MARKET_EVERY_SEC", "300") or 300)


def global_market_loop() -> None:
    """Foreign market upkeep: product states, "is it in Algeria?" (AI naming
    once, daily recount) and Telegram alerts for products that start scaling."""
    import dz_match
    time.sleep(60)
    while True:
        try:
            n = dz_match.run_once(db)
            time.sleep(20 if n else GLOBAL_MARKET_EVERY_SEC)
        except Exception:  # noqa: BLE001
            logger.exception("foreign market loop failed")
            time.sleep(GLOBAL_MARKET_EVERY_SEC)


def product_profile_loop() -> None:
    """Tag what each product is (type, behavior, season, ad price) for the
    smart search, strongest products first. Busy: a batch every 15 s."""
    import ai_client
    import product_profile
    time.sleep(90)
    while True:
        try:
            n = product_profile.run_once(db)
            time.sleep(15 if n else 600)
        except ai_client.AIError as exc:
            logger.warning("product profiles: %s", str(exc)[:200])
            time.sleep(300)
        except Exception:  # noqa: BLE001
            logger.exception("product profile loop failed")
            time.sleep(600)


def creative_key_backfill_once() -> None:
    """Fill creative_key for ads saved before the column existed (one-shot),
    then rebuild the product summary so the restock signs cover old ads."""
    try:
        n = db.backfill_creative_keys()
        if n:
            logger.info("creative_key backfilled for %s ads", n)
            db.mark_groups_stale()
            db.rebuild_group_summary()
    except Exception:
        logger.exception("creative_key backfill failed")


def hunter_backfill_once() -> None:
    """Fill hunter_score for ads saved before the column existed (one-shot)."""
    try:
        n = db.backfill_hunter_scores()
        if n:
            logger.info("hunter_score backfilled for %s ads", n)
    except Exception:
        logger.exception("hunter_score backfill failed")


SALES_PROBE_EVERY_SEC = float(os.environ.get("SALES_PROBE_EVERY_SEC", "600") or 600)


def sales_probe_loop() -> None:
    """Probe tracked LightFunnels stores when their interval elapsed.

    On by default (``sales_auto_probe`` setting): a tracked store must refresh
    on its own for the numbers to mean anything. Each probe creates one real
    Cash-on-Delivery order at a competitor, so the admin can turn it off.
    """
    from web.sales import probe_store, PROBE_GAP_SEC
    time.sleep(120)
    while True:
        try:
            s = db.get_settings()
            if (s.get("sales_auto_probe") or "true").lower() in ("1", "true", "yes", "on"):
                for store in db.lf_due_stores():
                    try:
                        probe_store(store)
                    except Exception:
                        logger.exception("auto sales probe failed for %s", store.get("store_host"))
                    # Space stores out: LightFunnels refuses a second COD order
                    # from the same egress IP too soon (cod_order_too_soon).
                    time.sleep(PROBE_GAP_SEC)
        except Exception:
            logger.exception("sales probe loop failed")
        time.sleep(SALES_PROBE_EVERY_SEC)


PIXEL_SCAN_EVERY_SEC = float(os.environ.get("PIXEL_SCAN_EVERY_SEC", "300") or 300)


def _pixel_scan_enabled() -> bool:
    raw = str(db.get_settings().get("pixel_scan_enabled") or "true").strip().lower()
    return raw in ("1", "true", "yes", "on")


def pixel_scan_loop() -> None:
    """Read store pixels in small batches (plain page fetches of the stores
    themselves, never Meta), so every store gets read and re-read in time."""
    import pixels
    time.sleep(90)
    try:
        n = db.requeue_shared_pixel_scans()
        if n:
            logger.info("pixel scan: %s shared-host stores queued again", n)
    except Exception:
        logger.exception("pixel requeue failed")
    while True:
        # Batch size and pause come from Settings > المهام التلقائية, read every
        # round so a change applies without a restart.
        batch, interval = _pixel_scan_tuning()
        try:
            if _pixel_scan_enabled():
                counts = pixels.scan_batch(db, limit=batch)
                if counts:
                    db.set_setting("pixel_scan_last", json.dumps(
                        {"at": datetime.now(timezone.utc).isoformat(), **counts}))
                    logger.info("pixel scan: %s", counts)
        except Exception:
            logger.exception("pixel scan loop failed")
        time.sleep(interval)


def _pixel_scan_tuning() -> tuple[int, float]:
    """(stores per round, seconds between rounds) from the settings, env as default."""
    import pixels
    s = db.get_settings()
    try:
        batch = int(s.get("pixel_scan_batch") or 0) or pixels.BATCH
    except (TypeError, ValueError):
        batch = pixels.BATCH
    try:
        interval = float(s.get("pixel_scan_interval_sec") or 0) or PIXEL_SCAN_EVERY_SEC
    except (TypeError, ValueError):
        interval = PIXEL_SCAN_EVERY_SEC
    return max(10, min(2000, batch)), max(60.0, min(3600.0, interval))


def start_background_threads() -> None:
    global _bg_started
    if _bg_started:
        return
    _bg_started = True
    try:
        attach_sse_logging()
    except Exception:
        logger.exception("SSE log handler failed")
    try:
        n = db.migrate_plain_api_tokens()
        if n:
            logger.info("extension tokens moved to hashed storage: %s", n)
    except Exception:
        logger.exception("token migration failed")
    try:
        moved = db.migrate_user_targets()
        if moved:
            logger.info("competitors migrated to per-user lists: %s links", moved)
    except Exception:
        logger.exception("competitor migration failed")
    try:
        n = db.requeue_orphaned_jobs(INPROC_WORKER_PREFIX)
        if n:
            logger.info("requeued %s job(s) left running by a previous process", n)
    except Exception:
        logger.exception("orphaned job requeue failed")
    try:
        n = db.reset_stale_lf_running()
        if n:
            logger.info("cleared %s stalled store-sales probe(s) from a previous run", n)
    except Exception:
        logger.exception("stalled sales probe reset failed")
    if not _auto_schedule_enabled():
        logger.info("AUTO_SCHEDULE=off: no automatic jobs will be queued")
    threading.Thread(target=scheduler_loop, daemon=True).start()
    threading.Thread(target=entity_stats_loop, daemon=True).start()
    # JOB_WORKERS=off (the test suite): jobs are only run by explicit calls,
    # so a job one test leaves queued never runs during another test.
    if os.environ.get("JOB_WORKERS", "on").strip().lower() not in ("0", "off", "false", "no"):
        threading.Thread(target=job_worker_loop, daemon=True).start()
        threading.Thread(target=check_worker_loop, daemon=True).start()
    threading.Thread(target=niches_loop, daemon=True).start()
    threading.Thread(target=niche_ai_loop, daemon=True).start()
    threading.Thread(target=hunter_backfill_once, daemon=True).start()
    threading.Thread(target=creative_key_backfill_once, daemon=True).start()
    if os.environ.get("JOB_WORKERS", "on").strip().lower() not in ("0", "off", "false", "no"):
        threading.Thread(target=global_market_loop, daemon=True).start()
        threading.Thread(target=product_profile_loop, daemon=True).start()
    if os.environ.get("TELEGRAM_BOT", "on").strip().lower() not in ("0", "off", "false", "no"):
        threading.Thread(target=telegram_bot_supervisor, daemon=True).start()
        threading.Thread(target=follow_watch_loop, daemon=True).start()
        threading.Thread(target=winning_notify_loop, daemon=True).start()
    else:
        try:
            manager._emit("log", {"text": "⚠️ بوت تلجرام معطّل (TELEGRAM_BOT=off) — لن يستقبل رسائل."})
        except Exception:
            pass
    threading.Thread(target=sales_probe_loop, daemon=True).start()
    if _auto_schedule_enabled() and os.environ.get("PIXEL_SCAN", "on").strip().lower() not in ("0", "off", "false", "no"):
        threading.Thread(target=pixel_scan_loop, daemon=True).start()



