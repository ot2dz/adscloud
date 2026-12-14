import queue
import os
import csv
import functools
import io
import json
import logging
import secrets
import time
from datetime import datetime, timezone
from typing import Callable, Optional

from flask import Blueprint, Response, g, jsonify, render_template, request, send_file, session
from werkzeug.security import check_password_hash, generate_password_hash

from db import db
from pages import clean_domain, extract_page_id, resolve_target_url
from store_filter import extract_store_domain
from scrape_manager import (
    manager, job_wakeup, DEFAULT_COUNTRY, FIXED_COUNTRY, FIXED_LANGS,
    MONTH_MODE, MONTH_LANGS, MARKET_WILDCARD, STATUS_MODE, SCRAPE_ENABLED,
)
from background import _queue_month_scrape, _queue_status_check
from web.common import (
    SESSION_DAYS, _start_session, _int_arg, _client_ip, _audit,
    _login_blocked, _check_credentials, _registration_open,
    login_required, admin_required, _scope_user_id, _is_primary_admin,
    LOGIN_MAX_PER_EMAIL, LOGIN_MAX_PER_IP, LOGIN_WINDOW_MIN,
    REGISTER_MAX_PER_IP_HOUR, MIN_PASSWORD_LEN,
)

logger = logging.getLogger("web_app")

bp = Blueprint("scrape", __name__)


bp = Blueprint("scrape", __name__)


def _detect_scrape_input(raw: str) -> tuple[str, str]:
    """What the single scrape input holds -> (kind, value):
    link (Ad Library URL) | page (page id) | domain (store) | keyword.
    A Facebook page URL without a numeric id gives ("page", "")."""
    import re as _re
    v = (raw or "").strip()
    low = v.lower()
    if "facebook.com" in low and "/ads/library" in low:
        return "link", v
    if _re.fullmatch(r"\d{9,20}", v):
        return "page", v
    if "facebook.com/" in low or "fb.com/" in low:
        return "page", extract_page_id(v) or ""
    if " " not in v and _re.fullmatch(r"(https?://)?(www\.)?[a-z0-9-]+(\.[a-z0-9-]+)+(/\S*)?", low):
        return "domain", clean_domain(v)
    return "keyword", v


MARKET_MAX_DAYS = 62


@bp.route("/api/scrape/inspect", methods=["GET"])
@admin_required
def api_scrape_inspect():
    """Identify one scrape input and return any known name, ads count, last scrape, and follow state."""
    raw = (request.args.get("q") or "").strip()[:2000]
    if not raw:
        return jsonify({"ok": True, "kind": "", "value": ""})
    kind, value = _detect_scrape_input(raw)
    info = {"ok": True, "kind": kind, "value": value, "name": "", "ads_count": 0,
            "last_scraped": "", "followed": False, "target_id": None}
    p = db._ph()
    if kind == "page" and value:
        row = db._query_one(
            f"SELECT MAX(page_name) AS n, COUNT(*) AS c, MAX(collected_at) AS last FROM meta_ads WHERE page_id = {p}",
            (value,)) or {}
        info["name"] = row.get("n") or ""
        info["ads_count"] = int(row.get("c") or 0)
        info["last_scraped"] = row.get("last") or ""
        tgt = db._query_one(
            f"SELECT id, label, last_scraped_at FROM targets WHERE type = 'page' AND target_value = {p} LIMIT 1",
            (value,))
        if tgt:
            info["followed"] = True
            info["target_id"] = tgt["id"]
            if not info["name"]:
                info["name"] = tgt.get("label") or ""
            if tgt.get("last_scraped_at"):
                info["last_scraped"] = max(info["last_scraped"], tgt["last_scraped_at"])
    elif kind == "domain" and value:
        row = db._query_one(
            f"SELECT COUNT(*) AS c, MAX(collected_at) AS last FROM meta_ads WHERE store_domain = {p}",
            (value,)) or {}
        info["ads_count"] = int(row.get("c") or 0)
        info["last_scraped"] = row.get("last") or ""
        tgt = db._query_one(
            f"SELECT id, label, last_scraped_at FROM targets WHERE type = 'domain' AND target_value = {p} LIMIT 1",
            (value,))
        if tgt:
            info["followed"] = True
            info["target_id"] = tgt["id"]
            info["name"] = tgt.get("label") or ""
            if tgt.get("last_scraped_at"):
                info["last_scraped"] = max(info["last_scraped"], tgt["last_scraped_at"])
    elif kind == "keyword" and value:
        job = db._query_one(
            f"SELECT finished_at, result_count FROM jobs WHERE LOWER(COALESCE(query, '')) = LOWER({p}) "
            f"AND status = 'done' ORDER BY finished_at DESC LIMIT 1", (value,))
        if job:
            info["last_scraped"] = job.get("finished_at") or ""
            info["ads_count"] = int(job.get("result_count") or 0)
        tgt = db._query_one(
            f"SELECT id, label, last_scraped_at FROM targets WHERE type = 'keyword' AND LOWER(target_value) = LOWER({p}) LIMIT 1",
            (value,))
        if tgt:
            info["followed"] = True
            info["target_id"] = tgt["id"]
            if tgt.get("last_scraped_at"):
                info["last_scraped"] = max(info["last_scraped"], tgt["last_scraped_at"])
    return jsonify(info)


@bp.route("/api/start", methods=["POST"])
@admin_required
def api_start():
    """Start a scrape: targeted (keyword / page / store / Ad Library link) or
    the whole Arabic market of Algeria, both limited to a launch-date window."""
    from datetime import date as _date
    from slicing import resolve_date_range
    cfg = request.get_json(force=True, silent=True) or {}
    mode = (cfg.get("mode") or "targeted").strip()
    try:
        d_min, d_max, label = resolve_date_range(cfg.get("date_preset") or "all",
                                                 (cfg.get("start_date_min") or "").strip(),
                                                 (cfg.get("start_date_max") or "").strip())
    except ValueError as exc:
        return jsonify({"ok": False, "error": str(exc)}), 400

    if mode in (MONTH_MODE, "market") and cfg.get("open_ended"):
        job_id, queued = _queue_month_scrape("manual", open_ended=True)
        return jsonify({"ok": True, "queued": queued, "job_id": job_id, "mode": MONTH_MODE,
                        "open_ended": True, "date_label": "كل التواريخ (حتى تنفد الإعلانات)"})

    if mode in (MONTH_MODE, "market"):
        if not d_min:  # the whole market always needs a window
            d_min, d_max, label = resolve_date_range("this_month")
        days = (_date.fromisoformat(d_max) - _date.fromisoformat(d_min)).days + 1
        if days > MARKET_MAX_DAYS:
            return jsonify({"ok": False, "error": f"الفترة طويلة جداً ({days} يوماً). الحد الأقصى {MARKET_MAX_DAYS} يوماً."}), 400
        job_id, queued = _queue_month_scrape("manual", start=d_min, end=d_max)
        return jsonify({"ok": True, "queued": queued, "job_id": job_id, "mode": MONTH_MODE,
                        "start_date_min": d_min, "start_date_max": d_max, "date_label": label, "days": days})

    raw = (cfg.get("query") or cfg.get("url") or "").strip()
    if not raw:
        return jsonify({"ok": False, "error": "اكتب كلمة أو رابط صفحة أو دومين متجر أو رابط مكتبة إعلانات"}), 400
    if len(raw) > 2000:
        return jsonify({"ok": False, "error": "النص طويل جداً"}), 400
    country = (cfg.get("country") or DEFAULT_COUNTRY).strip().upper()
    if country != "ALL" and not (len(country) == 2 and country.isalpha()):
        country = DEFAULT_COUNTRY
    kind, value = _detect_scrape_input(raw)
    query, url, exact = "", "", bool(cfg.get("exact", False))
    if kind == "link":
        url = value
    elif kind == "page":
        if not value:
            return jsonify({"ok": False, "error": "رابط الصفحة لا يحتوي رقمها (ID). الصق رقم الصفحة أو رابط «كل إعلانات الصفحة» من مكتبة الإعلانات."}), 400
        url = resolve_target_url("page", value, country=country)
    elif kind == "domain":
        # Meta matches the destination domain in the ad link; the exact-phrase
        # flag would search the copy only and return nothing for most stores.
        query, exact = value, bool(cfg.get("exact", False))
    else:
        query = value

    date_scope = "launch" if d_min else "impressions"
    sort_mode = "relevancy_monthly_grouped" if d_min else "total_impressions"
    busy = bool(manager.state.get("running")) or db.has_pending_jobs()
    job_id = db.create_job(
        query=query, url=url, country=country, exact_phrase=exact, stores_only=True,
        sort_mode=sort_mode, source="manual",
        start_date_min=d_min, start_date_max=d_max, date_scope=date_scope,
    )
    job_wakeup.set()
    preempts = _market_scan_running()
    if preempts:
        manager._emit("log", {"text": f"⏸ سيُوقَف سحب السوق مؤقتاً ليبدأ «{query or url}» خلال ثوانٍ، ثم يُكمل السوق من حيث توقف."})
    elif busy:
        manager._emit("log", {"text": f"🕒 أُضيف السحب «{query or url}» إلى قائمة الانتظار وسيبدأ بعد انتهاء السحب الحالي."})
    return jsonify({"ok": True, "queued": busy, "preempts": preempts, "job_id": job_id, "kind": kind, "value": value,
                    "start_date_min": d_min, "start_date_max": d_max, "date_label": label, "date_scope": date_scope})


@bp.route("/api/page-expand", methods=["GET"])
@admin_required
def api_page_expand_status():
    import page_expand
    return jsonify(page_expand.status(db))


@bp.route("/api/page-expand/run", methods=["POST"])
@admin_required
def api_page_expand_run():
    """Queue one expansion batch now (the daily cap still applies to the batch size)."""
    from background import _queue_page_expand
    from scrape_manager import EXPAND_MODE
    if db.has_open_mode_job(EXPAND_MODE):
        return jsonify({"ok": False, "error": "توسيع الصفحات يعمل أو ينتظر في القائمة."}), 409
    job_id, queued = _queue_page_expand("manual_expand")
    return jsonify({"ok": True, "job_id": job_id, "queued": queued})


def _market_scan_running() -> bool:
    """True when the running job is a whole-market scan (a manual scan pauses it)."""
    jid = manager.state.get("job_id")
    if not (manager.state.get("running") and jid):
        return False
    job = db.get_job(int(jid))
    return bool(job and job.get("mode") in (MONTH_MODE, "page_expand"))


@bp.route("/api/pause", methods=["POST"])
@admin_required
def api_pause():
    """Pause the running scrape; it resumes from the same point on «استئناف»."""
    jid = manager.state.get("job_id")
    if not (manager.state.get("running") and jid):
        return jsonify({"ok": False, "error": "لا يوجد سحب يعمل الآن."}), 409
    state = db.request_pause(int(jid))
    manager._emit("log", {"text": f"⏸ تم إرسال أمر الإيقاف المؤقت للمهمة #{jid}."})
    return jsonify({"ok": bool(state), "job_id": jid, "status": state})


@bp.route("/api/stop", methods=["POST"])
@admin_required
def api_stop():
    """Stop the running scrape AND cancel manual scrapes waiting to resume."""
    manager.stop()
    jid = manager.state.get("job_id")
    if jid:
        try:
            db.request_stop(int(jid))
        except Exception:
            logger.exception("request_stop failed for job %s", jid)
    cancelled = db.cancel_pending_jobs(source="manual")
    if cancelled:
        manager._emit("log", {"text": f"⏹ أُلغي {cancelled} مهمة في الانتظار."})
    manager._emit("log", {"text": f"⏹ تم إرسال أمر الإيقاف{f' للمهمة #{jid}' if jid else ''}."})
    return jsonify({"ok": True, "job_id": jid, "cancelled": cancelled})


@bp.route("/api/status")
@login_required
def api_status():
    from scrape_manager import check_manager
    cs = check_manager.state
    check = None
    if cs.get("running"):
        log = cs.get("log") or []
        check = {"job_id": cs.get("job_id"), "query": cs.get("query"), "last": log[-1] if log else "",
                 "line": check_manager.check_line}
    state = dict(manager.state)
    if g.user.get("role") != "admin":  # log lines name proxies and exit IPs
        state.update(log=[], error="")
        check = check and {"query": check.get("query"), "last": "", "line": "", "job_id": check.get("job_id")}
    return jsonify({**state, "check": check, "scrape_enabled": SCRAPE_ENABLED, "db": db.get_stats()})


@bp.route("/api/stream")
@admin_required
def api_stream():
    def gen():
        client_q: queue.Queue = queue.Queue()
        manager.subscribers.append(client_q)
        try:
            yield "retry: 3000\n\n"
            while True:
                try:
                    item = client_q.get(timeout=15)
                    yield f"data: {json.dumps(item, ensure_ascii=False)}\n\n"
                except queue.Empty:
                    yield "data: {\"type\": \"ping\"}\n\n"
        finally:
            try:
                manager.subscribers.remove(client_q)
            except ValueError:
                pass

    return Response(gen(), mimetype="text/event-stream",
                    headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no",
                             "Connection": "keep-alive"})


# ── Data Endpoints ────────────────────────────────────────────────────
def _token_matches(provided: str, expected: str) -> bool:
    """Constant-time compare; an unset secret never matches anything."""
    import hmac
    provided, expected = (provided or "").strip(), (expected or "").strip()
    return bool(provided) and bool(expected) and hmac.compare_digest(provided, expected)


def _ingest_token() -> str:
    return (os.environ.get("INGEST_TOKEN") or "").strip()


@bp.route("/api/ingest", methods=["POST"])
def api_ingest():
    """Receive ads pushed from a remote scraper (e.g. worker)."""
    expected = _ingest_token()
    provided = (request.headers.get("X-Ingest-Token", "")
                or request.headers.get("Authorization", "").replace("Bearer ", "")).strip()
    if not expected:
        return jsonify({"error": "ingest disabled (INGEST_TOKEN not set)"}), 503
    if not _token_matches(provided, expected):
        return jsonify({"error": "unauthorized"}), 401

    payload = request.get_json(force=True, silent=True) or {}
    ads = payload.get("ads") or []
    query = payload.get("query", "")
    country = payload.get("country", DEFAULT_COUNTRY)
    stored = 0
    for ad in ads:
        if isinstance(ad, dict) and db.save_ad(ad, query=query, country=country, found_via="ingest"):
            stored += 1
    logger.info("ingest: received=%s stored=%s query=%r", len(ads), stored, query)
    return jsonify({"ok": True, "received": len(ads), "stored": stored})


# ── Remote Job Queue ──────────────────────────────────────────────────
def _worker_token() -> str:
    return (os.environ.get("WORKER_TOKEN") or os.environ.get("INGEST_TOKEN") or "").strip()


def _worker_ok() -> bool:
    """Remote-worker API: closed unless WORKER_TOKEN / INGEST_TOKEN is set."""
    provided = (request.headers.get("X-Worker-Token", "")
                or request.headers.get("X-Ingest-Token", "")
                or request.headers.get("Authorization", "").replace("Bearer ", "")).strip()
    return _token_matches(provided, _worker_token())


def _filter_jobs_for_caller(rows: list[dict], my_target_ids: set[int]) -> list[dict]:
    """Hide other admins' private competitor-target jobs from secondary admins
    while keeping all market-wide jobs (target_id is None) and the caller's own."""
    out = []
    for r in rows or []:
        tid = r.get("target_id")
        if tid is None or int(tid) in my_target_ids:
            out.append(r)
    return out


@bp.route("/api/jobs", methods=["GET"])
@admin_required
def api_jobs():
    """Running jobs, the queue, and one page of one history group."""
    import jobs_view
    from scrape_manager import check_manager
    running, waiting = jobs_view.open_jobs(db)
    hist = jobs_view.history(db, group=request.args.get("group", "mine"), verdict=request.args.get("verdict", ""),
                             q=request.args.get("q", "")[:200], offset=_int_arg("offset", 0),
                             limit=_int_arg("limit", jobs_view.PAGE))
    if not _is_primary_admin():
        my_tids = {int(t["id"]) for t in db.list_competitors(user_id=int(g.user["id"]))}
        running = _filter_jobs_for_caller(running, my_tids)
        waiting = _filter_jobs_for_caller(waiting, my_tids)
        if isinstance(hist, dict) and isinstance(hist.get("jobs"), list):
            hist = dict(hist)
            hist["jobs"] = _filter_jobs_for_caller(hist["jobs"], my_tids)
            hist["total"] = len(hist["jobs"])
    return jsonify({"running": running, "waiting": waiting, "history": hist,
                    "groups": jobs_view.group_badges(db), "live": jobs_view.live(manager, check_manager),
                    "expand_days": jobs_view.expand_days(db) if hist["group"] == "expand" else []})


@bp.route("/api/jobs/<int:job_id>/retry", methods=["POST"])
@admin_required
def api_job_retry(job_id):
    """Run a finished job again (see jobs_view.retry)."""
    import jobs_view
    new, error, resumed = jobs_view.retry(db, job_id)
    if new is None:
        return jsonify({"ok": False, "error": error}), 409
    job_wakeup.set()
    manager.events.put({"type": "job", "data": {"job_id": new, "status": "pending"}})
    return jsonify({"ok": True, "job_id": new, "resumed": resumed})


@bp.route("/api/jobs", methods=["POST"])
@admin_required
def api_create_job():
    cfg = request.get_json(force=True, silent=True) or {}
    url = (cfg.get("url") or "").strip()
    query = (cfg.get("query") or "").strip()
    if not url and query and "facebook.com" in query and "/ads/library" in query:
        url, query = query, ""
    if not url and not query:
        return jsonify({"error": "query or url required"}), 400
    job_id = db.create_job(
        query=query,
        url=url,
        country=cfg.get("country", DEFAULT_COUNTRY),
        exact_phrase=bool(cfg.get("exact", False)),
        stores_only=bool(cfg.get("stores_only", False)),
        sort_mode=cfg.get("sort", "total_impressions"),
        source="manual",
        date_scope=(cfg.get("date_scope") or "impressions"),
    )
    return jsonify({"ok": True, "job_id": job_id})


@bp.route("/api/worker/next")
def api_worker_next():
    if not _worker_ok():
        return jsonify({"error": "unauthorized"}), 401
    worker_id = request.args.get("worker_id", "worker")
    job = db.claim_next_job(worker_id)
    if not job:
        return ("", 204)
    return jsonify({"job": job})


@bp.route("/api/worker/result", methods=["POST"])
def api_worker_result():
    if not _worker_ok():
        return jsonify({"error": "unauthorized"}), 401
    payload = request.get_json(force=True, silent=True) or {}
    job_id = payload.get("job_id")
    status = payload.get("status", "done")
    error = payload.get("error", "")
    ads = payload.get("ads") or []
    query = payload.get("query", "")
    country = payload.get("country", DEFAULT_COUNTRY)

    import ad_source
    try:
        _found_via = ad_source.for_job(db.get_job(int(job_id))) if str(job_id or "").isdigit() else "ingest"
    except Exception:  # noqa: BLE001
        _found_via = "ingest"
    new_ads = []
    for ad in ads:
        if not isinstance(ad, dict):
            continue
        if db.save_ad(ad, query=query, country=country, found_via=_found_via,
                      found_job_id=job_id if str(job_id or "").isdigit() else None):
            new_ads.append(ad)
        manager.events.put({"type": "ad", "data": ad})

    if job_id is not None:
        db.finish_job(int(job_id), status=status, result_count=len(ads), error=error)

    if new_ads:
        try:
            from notify import notify_new_ads
            job = db.get_job(int(job_id)) if job_id is not None else None
            target = query or (job.get("url") if job else "") or ""
            res = notify_new_ads(db.get_settings(), target, new_ads, db.count_ads())
            if res.get("sent"):
                logger.info("notification sent for %s new ads", len(new_ads))
        except Exception:
            logger.exception("notification error")

    manager.events.put({"type": "job", "data": {
        "job_id": job_id, "status": status, "stored": len(ads), "new": len(new_ads)}})
    logger.info("worker result: job=%s status=%s ads=%s new=%s", job_id, status, len(ads), len(new_ads))
    return jsonify({"ok": True, "stored": len(ads), "new": len(new_ads)})


@bp.route("/api/worker/progress", methods=["POST"])
def api_worker_progress():
    if not _worker_ok():
        return jsonify({"error": "unauthorized"}), 401
    payload = request.get_json(force=True, silent=True) or {}
    job_id = payload.get("job_id")
    progress = int(payload.get("progress", 0))
    reported = payload.get("reported")
    note = payload.get("note", "")
    if job_id is not None:
        db.update_job_progress(int(job_id), progress, note)
    stop = False
    if job_id is not None:
        job = db.get_job(int(job_id))
        stop = bool(job and job.get("stop_requested"))
    manager.events.put({"type": "progress",
                        "data": {"job_id": job_id, "progress": progress, "reported": reported, "note": note, "stop": stop}})
    return jsonify({"ok": True, "stop": stop})


@bp.route("/api/jobs/<int:job_id>/stop", methods=["POST"])
@admin_required
def api_job_stop(job_id):
    job = db.get_job(job_id)
    if job and job.get("status") == "paused":
        # Nothing is running to notice the flag: close it here.
        db.finish_job(job_id, status="stopped", result_count=int(job.get("result_count") or 0))
        manager.events.put({"type": "job", "data": {"job_id": job_id, "status": "stopped"}})
        return jsonify({"ok": True})
    db.request_stop(job_id)
    db.cancel_job_if_pending(job_id)  # nobody runs it: closed at once
    manager.events.put({"type": "job", "data": {"job_id": job_id, "status": "stopping"}})
    return jsonify({"ok": True})


@bp.route("/api/jobs/<int:job_id>/pause", methods=["POST"])
@admin_required
def api_job_pause(job_id):
    """Pause a running or queued job; it keeps its checkpoint."""
    state = db.request_pause(job_id)
    if not state:
        return jsonify({"ok": False, "error": "المهمة انتهت أو غير موجودة."}), 404
    manager.events.put({"type": "job", "data": {"job_id": job_id, "status": state}})
    return jsonify({"ok": True, "status": state})


@bp.route("/api/jobs/<int:job_id>/resume", methods=["POST"])
@admin_required
def api_job_resume(job_id):
    """Put a paused job back in the queue; it continues where it stopped."""
    if not db.resume_job(job_id):
        return jsonify({"ok": False, "error": "المهمة ليست متوقفة مؤقتاً."}), 409
    job_wakeup.set()
    busy = bool(manager.state.get("running"))
    manager.events.put({"type": "job", "data": {"job_id": job_id, "status": "pending"}})
    return jsonify({"ok": True, "queued": busy})


# ── Competitors (per user: Pages, Stores, Keywords, Custom URLs) ──────
@bp.route("/api/status-check/start", methods=["POST"])
@admin_required
def api_status_check_start():
    if db.has_open_mode_job(STATUS_MODE):
        return jsonify({"ok": False, "error": "فحص الحالة موجود في القائمة أو يعمل الآن."}), 409
    job_id, queued = _queue_status_check("manual")
    return jsonify({"ok": True, "job_id": job_id, "queued": queued})




