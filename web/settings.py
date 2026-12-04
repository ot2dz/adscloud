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
    MONTH_MODE, MONTH_LANGS, MARKET_WILDCARD, STATUS_MODE, SCRAPE_ENABLED, _proxy_setting,
)
from background import _queue_month_scrape, _queue_status_check
from web.common import (
    SESSION_DAYS, _start_session, _int_arg, _client_ip, _audit,
    _login_blocked, _check_credentials, _registration_open,
    login_required, admin_required, _scope_user_id,
    LOGIN_MAX_PER_EMAIL, LOGIN_MAX_PER_IP, LOGIN_WINDOW_MIN,
    REGISTER_MAX_PER_IP_HOUR, MIN_PASSWORD_LEN,
)

logger = logging.getLogger("web_app")

bp = Blueprint("settings", __name__)


bp = Blueprint("settings", __name__)


# Never sent back to the page: an empty field keeps the saved value, "-" erases it.
SECRET_KEYS = ("telegram_token", "notify_webhook", "meta_ads_proxy",
               "status_check_proxy", "status_check_rotate_url")


def _set_secret(key: str, value) -> None:
    v = str(value or "").strip()
    if v:
        db.set_setting(key, "" if v == "-" else v)


@bp.route("/api/settings", methods=["GET"])
@admin_required
def api_get_settings():
    s = db.get_settings()
    return jsonify({
        "schedule_enabled": s.get("schedule_enabled", "true"),
        "interval_hours": s.get("interval_hours", "12"),
        "last_scheduled_at": s.get("last_scheduled_at", ""),
        "notify_enabled": s.get("notify_enabled", "false"),
        **{"has_" + k: bool(s.get(k)) for k in SECRET_KEYS},
        "telegram_chat_id": s.get("telegram_chat_id", ""),
        "entity_stats_enabled": s.get("entity_stats_enabled", "true"),
        "page_expand_enabled": s.get("page_expand_enabled", "true"),
        "page_expand_min_gap": s.get("page_expand_min_gap", "3"),
        "page_expand_cod_only": s.get("page_expand_cod_only", "true"),
        "registration_open": s.get("registration_open", "false"),
        "extension_registration_open": s.get("extension_registration_open", "true"),
        "env_meta_ads_proxy": bool(os.environ.get("META_ADS_PROXY")),
        "blocked_domains": s.get("blocked_domains", ""),
        "cta_filter_enabled": s.get("cta_filter_enabled", "true"),
        "arabic_only": s.get("arabic_only", "true"),
        "cta_allowlist": s.get("cta_allowlist", ",".join(db.DEFAULT_CTA_ALLOWLIST)),
        "month_rescan_enabled": s.get("month_rescan_enabled", "true"),
        "month_rescan_hour": s.get("month_rescan_hour", "23"),
        "month_rescan_last": s.get("month_rescan_last", ""),
        "status_check_enabled": s.get("status_check_enabled", "true"),
        "status_check_hour": s.get("status_check_hour", "3"),
        "status_check_interval_days": s.get("status_check_interval_days", "1"),
        "status_check_last": s.get("status_check_last", ""),
        "status_check_fallback": s.get("status_check_fallback", "true"),
        "status_check_summary": s.get("status_check_summary", ""),
        "pixel_scan_enabled": s.get("pixel_scan_enabled", "true"),
        "pixel_scan_batch": s.get("pixel_scan_batch", "500"),
        "pixel_scan_interval_sec": s.get("pixel_scan_interval_sec", "300"),
        "pixel_html_platform": s.get("pixel_html_platform", "true"),
        "pixel_scan_last": s.get("pixel_scan_last", ""),
        "pixel_platform_stores": db.count_pixel_platforms(),
    })


@bp.route("/api/settings", methods=["POST"])
@admin_required
def api_set_settings():
    cfg = request.get_json(force=True, silent=True) or {}
    if "schedule_enabled" in cfg:
        db.set_setting("schedule_enabled", "true" if cfg["schedule_enabled"] else "false")
    if "interval_hours" in cfg:
        db.set_setting("interval_hours", str(cfg["interval_hours"]))
    if "notify_enabled" in cfg:
        db.set_setting("notify_enabled", "true" if cfg["notify_enabled"] else "false")
    for key in SECRET_KEYS:
        if key in cfg:
            _set_secret(key, cfg[key])
    if "telegram_chat_id" in cfg:
        db.set_setting("telegram_chat_id", str(cfg["telegram_chat_id"]).strip())
    if "entity_stats_enabled" in cfg:
        db.set_setting("entity_stats_enabled", "true" if cfg["entity_stats_enabled"] else "false")
    if "page_expand_enabled" in cfg:
        db.set_setting("page_expand_enabled", "true" if cfg["page_expand_enabled"] else "false")
    if "page_expand_cod_only" in cfg:
        db.set_setting("page_expand_cod_only", "true" if cfg["page_expand_cod_only"] else "false")
    for key, lo, hi in (("page_expand_min_gap", 1, 1000),):
        if key in cfg:
            try:
                db.set_setting(key, str(max(lo, min(hi, int(cfg[key])))))
            except (TypeError, ValueError):
                pass
    if "registration_open" in cfg:
        db.set_setting("registration_open", "true" if cfg["registration_open"] else "false")
    if "extension_registration_open" in cfg:
        db.set_setting("extension_registration_open", "true" if cfg["extension_registration_open"] else "false")
    if "cta_filter_enabled" in cfg:
        db.set_setting("cta_filter_enabled", "true" if cfg["cta_filter_enabled"] else "false")
    if "cta_allowlist" in cfg:
        import re as _re
        items = _re.split(r"[\s,]+", str(cfg["cta_allowlist"] or "").upper())
        db.set_setting("cta_allowlist", ",".join(sorted({x for x in items if _re.fullmatch(r"[A-Z_]{2,40}", x)})))
    if "month_rescan_enabled" in cfg:
        db.set_setting("month_rescan_enabled", "true" if cfg["month_rescan_enabled"] else "false")
    if "month_rescan_hour" in cfg:
        try:
            db.set_setting("month_rescan_hour", str(max(0, min(23, int(cfg["month_rescan_hour"])))))
        except (TypeError, ValueError):
            pass
    if "status_check_enabled" in cfg:
        db.set_setting("status_check_enabled", "true" if cfg["status_check_enabled"] else "false")
    if "status_check_fallback" in cfg:
        db.set_setting("status_check_fallback", "true" if cfg["status_check_fallback"] else "false")
    if "status_check_hour" in cfg:
        try:
            db.set_setting("status_check_hour", str(max(0, min(23, int(cfg["status_check_hour"])))))
        except (TypeError, ValueError):
            pass
    if "status_check_interval_days" in cfg:
        try:
            db.set_setting("status_check_interval_days",
                           str(max(1, min(30, int(cfg["status_check_interval_days"])))))
        except (TypeError, ValueError):
            pass
    if "pixel_scan_enabled" in cfg:
        db.set_setting("pixel_scan_enabled", "true" if cfg["pixel_scan_enabled"] else "false")
    if "pixel_html_platform" in cfg:
        db.set_setting("pixel_html_platform", "true" if cfg["pixel_html_platform"] else "false")
    for key, lo, hi in (("pixel_scan_batch", 10, 2000), ("pixel_scan_interval_sec", 60, 3600)):
        if key in cfg:
            try:
                db.set_setting(key, str(max(lo, min(hi, int(cfg[key])))))
            except (TypeError, ValueError):
                pass
    purged = None
    if "arabic_only" in cfg:
        db.set_setting("arabic_only", "true" if cfg["arabic_only"] else "false")
        if cfg["arabic_only"]:
            n = db.purge_non_arabic_ads()
            if n:
                manager._emit("log", {"text": f"🧹 حُذف {n} إعلانًا غير عربي من القاعدة."})
    if "blocked_domains" in cfg:
        db.set_setting("blocked_domains", str(cfg["blocked_domains"] or "").strip())
        db._load_blocked_domains()
        purged = db.purge_blocked_ads()
        if purged:
            manager._emit("log", {"text": f"🧹 حُذف {purged} إعلانًا لشركات كبرى من القاعدة."})
    _audit("settings_changed", ",".join(sorted(k for k in cfg if k not in ("telegram_token", "meta_ads_proxy"))) +
           (",telegram_token" if "telegram_token" in cfg else "") +
           (",meta_ads_proxy" if "meta_ads_proxy" in cfg else ""))
    return jsonify({"ok": True, "purged": purged})


@bp.route("/api/proxy/test", methods=["POST"])
@admin_required
def api_proxy_test():
    """Try the given (or saved) proxy against a tiny IP endpoint."""
    cfg = request.get_json(force=True, silent=True) or {}
    spec = (str(cfg.get("meta_ads_proxy") or "")).strip() or _proxy_setting() \
        or (os.environ.get("META_ADS_PROXY") or "").strip()
    if not spec:
        return jsonify({"ok": False, "error": "لا يوجد بروكسي مضبوط"}), 400

    from meta_ads_collector.proxy_pool import parse_proxy, _redact_proxy
    from curl_cffi import requests as creq

    results = []
    for raw in [p.strip() for p in spec.split(",") if p.strip()][:5]:
        try:
            purl = parse_proxy(raw)
        except Exception as exc:  # noqa: BLE001
            results.append({"proxy": "proxy", "ok": False, "error": f"صيغة غير صحيحة: {exc}"})
            continue
        label = _redact_proxy(purl)
        try:
            r = creq.get("https://api.ipify.org?format=json",
                         proxies={"http": purl, "https": purl},
                         impersonate="chrome", timeout=25)
            if r.status_code == 200:
                try:
                    ip = (r.json() or {}).get("ip", "")
                except Exception:
                    ip = (r.text or "").strip()
                results.append({"proxy": label, "ok": True, "ip": ip})
            else:
                results.append({"proxy": label, "ok": False, "error": f"HTTP {r.status_code}"})
        except Exception as exc:  # noqa: BLE001
            results.append({"proxy": label, "ok": False, "error": str(exc)[:200]})
    return jsonify({"ok": any(x["ok"] for x in results), "results": results})


@bp.route("/api/telegram/test", methods=["POST"])
@admin_required
def api_telegram_test():
    cfg = request.get_json(force=True, silent=True) or {}
    s = db.get_settings()
    token = (cfg.get("telegram_token") or s.get("telegram_token") or "").strip()
    chat_id = (cfg.get("telegram_chat_id") or s.get("telegram_chat_id") or "").strip()
    from notify import send_telegram_test
    ok, msg = send_telegram_test(token, chat_id)
    try:
        from telegram_bot import bot_diagnostics
        extra = bot_diagnostics(token)
        if extra:
            msg = msg + extra
    except Exception:  # noqa: BLE001
        pass
    return jsonify({"ok": ok, "message": msg})


@bp.route("/api/alerts/test", methods=["POST"])
@admin_required
def api_alerts_test():
    """Send a real competitor alert (marked as a test) to the Telegram chat."""
    import competitor_alerts
    from notify import _telegram_send, record_alert
    s = db.get_settings()
    token = (s.get("telegram_token") or "").strip()
    chat_id = (s.get("telegram_chat_id") or "").strip()
    if not (token and chat_id):
        return jsonify({"ok": False, "message": "احفظ توكن البوت و Chat ID أولاً."}), 400
    text = competitor_alerts.test_message(db)
    ok = _telegram_send(token, chat_id, text)
    record_alert(db, "test", text, ok)
    return jsonify({"ok": ok, "message": "✅ وصلت رسالة التجربة إلى تلجرام." if ok
                    else "❌ تلجرام رفض الرسالة أو لم يُتصل به — راجع التوكن و Chat ID."})


@bp.route("/api/alerts/log", methods=["GET"])
@admin_required
def api_alerts_log():
    """What really went to Telegram, the competitors that are followed and
    when the alert loop last ran."""
    from notify import alert_log
    s = db.get_settings()
    return jsonify({"log": alert_log(db), "competitors": db.alert_competitors(),
                    "winning": len(db.winning_pages()),
                    "last_run": s.get("alerts_last_run") or ""})


@bp.route("/api/schedule/run-now", methods=["POST"])
@admin_required
def api_schedule_run_now():
    targets = [t for t in db.list_targets(market="dz") if t.get("enabled")]
    count = 0
    for t in targets:
        if db.has_open_job(t.get("id")):
            continue
        t_url = resolve_target_url(t.get("type", "keyword"), t.get("target_value", ""), country=t.get("country", "DZ"))
        db.create_job(
            query=t.get("target_value", ""),
            url=t_url,
            country=t.get("country", "DZ"),
            stores_only=True,
            source="schedule_manual",
            target_id=t.get("id"),
            incremental=True,
            market="dz",
        )
        db.update_target_scraped(t["id"])
        count += 1
    manager.events.put({"type": "log", "data": {"text": f"⚡ تم إطلاق فحص شامل لـ {count} أهداف مجدولة الآن."}})
    return jsonify({"ok": True, "enqueued": count})


# ── Chrome Extension (adlibrary) Integration API ───────────────────────



