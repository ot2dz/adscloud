import os
import csv
import functools
import io
import json
import logging
import re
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
    login_required, admin_required, _scope_user_id, _token_matches, _target_allowed,
    LOGIN_MAX_PER_EMAIL, LOGIN_MAX_PER_IP, LOGIN_WINDOW_MIN,
    REGISTER_MAX_PER_IP_HOUR, MIN_PASSWORD_LEN,
)

logger = logging.getLogger("web_app")

bp = Blueprint("extension", __name__)


bp = Blueprint("extension", __name__)


@bp.route("/api/v1/<path:path>", methods=["OPTIONS"])
def api_v1_options(path):
    return ("", 200)


@bp.route("/api/v1/health", methods=["GET", "OPTIONS"])
def api_ext_health():
    payload = {"ok": True, "service": "adra-cloud", "version": "1.0.0"}
    return jsonify({"ok": True, "data": payload, **payload})


def _ext_provided_token() -> str:
    return (request.headers.get("X-Ingest-Token", "")
            or request.headers.get("Authorization", "").replace("Bearer ", "")).strip()


def _ext_user():
    """The active user whose personal extension token was sent, else None."""
    user = db.get_user_by_token(_ext_provided_token())
    if user and user.get("is_active"):
        return user
    return None


def _ext_token_ok() -> bool:
    """Accept a personal user token, or (legacy) the shared INGEST_TOKEN.
    Without either the extension API is closed (never open by default)."""
    if _ext_user():
        return True
    return _token_matches(_ext_provided_token(), os.environ.get("INGEST_TOKEN") or "")


_ID_RE = re.compile(r"\d{5,25}")
MAX_SYNC_ITEMS = 500


def _fb_id(value) -> str:
    """A Facebook id (digits only), else "" — ids end up in pages and links."""
    v = str(value or "").strip()
    return v if _ID_RE.fullmatch(v) else ""


def _items(value) -> list:
    return [x for x in (value if isinstance(value, list) else [])[:MAX_SYNC_ITEMS] if isinstance(x, dict)]


def _int(value) -> int:
    try:
        return max(0, min(int(value or 0), 2_000_000_000))
    except (TypeError, ValueError, OverflowError):
        return 0


_CAPS = {"body": 20000, "link_url": 2000, "preview_image_url": 2000, "start_date": 40}


def _save_ext_ad(ad: dict, query: str) -> bool:
    """Save an ad sent by the extension. A regular user may add ads to the
    shared bank but never rewrite one that is already there."""
    user = _ext_user()
    if user and user.get("role") != "admin" and db.ad_exists(ad["ad_id"]):
        return False
    ad = {k: (v if isinstance(v, bool) else str(v or "")[:_CAPS.get(k, 300)]) for k, v in ad.items()}
    return db.save_ad(ad, query=query, country=FIXED_COUNTRY, found_via="extension")


def _upsert_page(page_id: str, **fields) -> None:
    """Same rule for pages: the shared name/link of a known page stays."""
    user = _ext_user()
    if user and user.get("role") != "admin" and db.tracked_page_exists(page_id):
        return
    for k in ("page_name", "page_url", "platform"):
        if k in fields:
            fields[k] = str(fields[k] or "")[:300]
    if not fields.get("page_url", "").startswith(("https://", "http://")):
        fields["page_url"] = ""
    db.upsert_tracked_page(page_id=page_id, country=FIXED_COUNTRY, source="extension", **fields)


def _may_track(page_id: str) -> bool:
    user = _ext_user()
    if not user:  # shared INGEST_TOKEN
        return True
    t = db.find_target("page", page_id)
    return bool(t and db.user_has_target(int(user["id"]), t["id"])) or _target_allowed(user)


def _ext_user_id():
    user = _ext_user()
    return int(user["id"]) if user else None


def _track_page_for(uid, page_id: str, page_name: str = "") -> None:
    """The extension tracks a page: it becomes one of the user's competitors
    (scraped by the server once for everyone who follows it)."""
    if uid:
        db.add_user_target(uid, "page", page_id, label=page_name or page_id,
                           country=FIXED_COUNTRY, source="extension")
    else:
        db.add_target(type="page", target_value=page_id, label=page_name or page_id,
                      country=FIXED_COUNTRY, interval_hours=12.0)


def _drop_tracked_page(page_id) -> None:
    """Remove a page for everyone (no one tracks it any more)."""
    t = db.find_target("page", str(page_id))
    if t:
        db.delete_target_everywhere(t["id"])
    else:
        db.untrack_page(page_id)


def _untrack_for_user(uid: int, page_id) -> None:
    """One user stops tracking; the page is only dropped when nobody else tracks it."""
    t = db.find_target("page", str(page_id))
    if t:
        db.remove_user_target(uid, t["id"])
    elif db.unlink_user_page(uid, str(page_id)) == 0:
        db.untrack_page(page_id)


def _extension_registration_open() -> bool:
    """Signup from the extension. Deliberately independent from the dashboard
    ``registration_open`` switch and ON by default, so invited friends can create
    their account from the popup; an admin can still turn it off in settings."""
    value = db.get_settings().get("extension_registration_open", "true")
    return str(value).strip().lower() in ("1", "true", "yes", "on")


@bp.route("/api/v1/auth/config", methods=["GET", "OPTIONS"])
def api_ext_auth_config():
    """Public: whether the extension may create accounts + password rule."""
    return jsonify({"ok": True, "data": {
        "registration_open": _extension_registration_open(),
        "min_password_length": MIN_PASSWORD_LEN,
    }})


@bp.route("/api/v1/auth/login", methods=["POST"])
def api_ext_login():
    """Extension sign-in with the dashboard email/password -> personal token."""
    data = request.get_json(force=True, silent=True) or {}
    email = str(data.get("email") or "").strip().lower()
    password = str(data.get("password") or "")
    user, err, code = _check_credentials(email, password)
    if not user:
        return jsonify({"ok": False, "error": {"message": err}}), code
    db.update_user_login(user["id"])
    token = db.create_api_token(user["id"])
    _audit("api_token_created", "extension login", user=user)
    return jsonify({"ok": True, "data": {"token": token, "email": user["email"], "role": user["role"]}})


@bp.route("/api/v1/auth/register", methods=["POST"])
def api_ext_register():
    """Create an account from the extension and sign in immediately.

    Mirrors the dashboard register rules (email format, password strength,
    per-IP throttling) and returns a personal token so the user never has to
    sign in twice."""
    if not _extension_registration_open():
        return jsonify({"ok": False, "error": {"message": "التسجيل من الإضافة مغلق حالياً. اطلب من المدير فتحه."}}), 403
    if db.count_attempts("register", 60, _client_ip()) >= REGISTER_MAX_PER_IP_HOUR:
        return jsonify({"ok": False, "error": {"message": "محاولات تسجيل كثيرة من هذا الجهاز. حاول لاحقاً."}}), 429

    data = request.get_json(force=True, silent=True) or {}
    email = str(data.get("email") or "").strip().lower()
    password = str(data.get("password") or "")
    confirm = data.get("password_confirm")

    if not email or not password:
        return jsonify({"ok": False, "error": {"message": "يرجى ملء جميع الحقول المطلوبة"}}), 400
    if confirm is not None and str(confirm) != password:
        return jsonify({"ok": False, "error": {"message": "كلمتا المرور غير متطابقتين"}}), 400
    import re as _re
    if len(email) > 254 or not _re.fullmatch(r"[^@\s<>\"'`]+@[^@\s<>\"'`]+\.[A-Za-z]{2,}", email):
        return jsonify({"ok": False, "error": {"message": "البريد الإلكتروني غير صالح"}}), 400
    if len(password) < MIN_PASSWORD_LEN:
        return jsonify({"ok": False, "error": {"message": f"كلمة المرور يجب أن لا تقل عن {MIN_PASSWORD_LEN} أحرف"}}), 400
    if password.lower() == email or password.lower() in email or len(set(password)) < 4:
        return jsonify({"ok": False, "error": {"message": "كلمة المرور ضعيفة جداً"}}), 400
    db.record_auth_attempt("register", email, _client_ip(), True)

    if db.get_user_by_email(email):
        return jsonify({"ok": False, "error": {"message": "البريد الإلكتروني مسجل مسبقاً"}}), 400

    user_id = db.create_user(
        email=email, password_hash=generate_password_hash(password), role="user", is_active=1)
    if not user_id:
        return jsonify({"ok": False, "error": {"message": "فشل إنشاء الحساب، يرجى المحاولة لاحقاً"}}), 500

    db.update_user_login(user_id)
    token = db.create_api_token(user_id)
    _audit("api_register", "extension signup", user={"id": user_id, "email": email})
    return jsonify({"ok": True, "data": {"token": token, "email": email, "role": "user"}})



@bp.route("/api/v1/auth/me", methods=["GET"])
def api_ext_me():
    user = _ext_user()
    if not user:
        return jsonify({"ok": False, "error": {"message": "unauthorized"}}), 401
    return jsonify({"ok": True, "data": {"email": user["email"], "role": user["role"]}})


@bp.route("/api/v1/ads", methods=["POST"])
def api_ext_save_ad():
    if not _ext_token_ok():
        return jsonify({"ok": False, "error": {"message": "unauthorized"}}), 401
    data = request.get_json(force=True, silent=True) or {}
    ad_id = _fb_id(data.get("facebook_ad_id") or data.get("id"))
    if not ad_id:
        return jsonify({"ok": False, "error": {"message": "facebook_ad_id required"}}), 400

    preview_img = data.get("preview_image_url") or data.get("previewImageUrl") or ""
    link = data.get("landing_url") or ""
    dom, plat = extract_store_domain(link)
    ad_dict = {
        "ad_id": ad_id,
        "page_id": _fb_id(data.get("page_id")),
        "page_name": data.get("page_name") or "",
        "body": data.get("ad_text") or "",
        "link_url": link,
        "store_domain": dom or "",
        "platform": data.get("platform") or plat or "",
        "cta_text": data.get("cta") or "",
        "start_date": data.get("start_date") or "",
        "is_active": True,
        "preview_image_url": preview_img,
    }
    is_new = _save_ext_ad(ad_dict, "chrome_extension")
    uid = _ext_user_id()
    if uid:
        db.link_user_ad(uid, ad_id)
    manager.events.put({"type": "ad", "data": ad_dict})
    return jsonify({"ok": True, "data": {"saved": True, "is_new": is_new, "ad_id": ad_id}})


@bp.route("/api/v1/pages/track", methods=["POST"])
def api_ext_track_page():
    if not _ext_token_ok():
        return jsonify({"ok": False, "error": {"message": "unauthorized"}}), 401
    data = request.get_json(force=True, silent=True) or {}
    page_id = _fb_id(data.get("facebook_page_id") or data.get("pageId"))
    page_name = str(data.get("page_name") or f"صفحة {page_id}")[:120]
    if not page_id:
        return jsonify({"ok": False, "error": {"message": "facebook_page_id required"}}), 400

    if not _may_track(page_id):
        return jsonify({"ok": False, "error": {"message": "وصلت للحد الأقصى من الصفحات"}}), 429
    _upsert_page(page_id, page_name=page_name, page_url=data.get("page_url") or "",
                 page_likes=_int(data.get("page_likes")), platform=data.get("platform") or "")
    _track_page_for(_ext_user_id(), page_id, page_name)
    logger.info("Chrome Extension tracked page: %s (%s)", page_name, page_id)
    return jsonify({"ok": True, "data": {"tracked": True, "page_id": page_id, "page_name": page_name}})


@bp.route("/api/v1/pages/<page_id>/untrack", methods=["POST"])
def api_ext_untrack_page(page_id):
    if not _ext_token_ok():
        return jsonify({"ok": False, "error": {"message": "unauthorized"}}), 401
    uid = _ext_user_id()
    if uid:
        _untrack_for_user(uid, page_id)
    else:
        _drop_tracked_page(page_id)
    return jsonify({"ok": True, "data": {"untracked": True, "page_id": page_id}})


@bp.route("/api/v1/pages", methods=["GET", "OPTIONS"])
def api_ext_list_pages():
    if not _ext_token_ok():
        return jsonify({"ok": False, "error": {"message": "unauthorized"}}), 401
    pages = db.list_tracked_pages(user_id=_ext_user_id())
    for pg in pages:
        pg.pop("snapshots", None)
    return jsonify({"ok": True, "data": {"pages": pages}})


@bp.route("/api/v1/pages/<page_id>/snapshots", methods=["GET", "OPTIONS"])
def api_ext_page_snapshots(page_id):
    if not _ext_token_ok():
        return jsonify({"ok": False, "error": {"message": "unauthorized"}}), 401
    return jsonify({"ok": True, "data": {"page_id": page_id, "snapshots": db.get_page_snapshots(page_id, limit=200)}})


@bp.route("/api/v1/observations/page-snapshot", methods=["POST"])
def api_ext_page_snapshot():
    if not _ext_token_ok():
        return jsonify({"ok": False, "error": {"message": "unauthorized"}}), 401
    data = request.get_json(force=True, silent=True) or {}
    page_id = _fb_id(data.get("facebook_page_id"))
    page_name = str(data.get("page_name") or f"صفحة {page_id}")[:120]
    ads = _items(data.get("ads"))

    if page_id:
        active_count = sum(1 for a in ads if str(a.get("status") or "ACTIVE").upper() == "ACTIVE")
        if not _may_track(page_id):
            return jsonify({"ok": False, "error": {"message": "وصلت للحد الأقصى من الصفحات"}}), 429
        _upsert_page(page_id, page_name=page_name, page_url=data.get("page_url") or "")
        db.add_page_snapshot(
            page_id=page_id,
            active_ads_count=active_count,
            total_ads_count=len(ads),
            ad_ids=[str(a.get("facebook_ad_id") or a.get("id") or "") for a in ads],
            source=data.get("source") or "extension_page_scan")
        _track_page_for(_ext_user_id(), page_id, page_name)

    saved_count = 0
    uid = _ext_user_id()
    for ad in ads:
        aid = _fb_id(ad.get("facebook_ad_id") or ad.get("id"))
        if not aid:
            continue
        link = ad.get("landing_url") or ""
        dom, plat = extract_store_domain(link)
        ad_dict = {
            "ad_id": aid,
            "page_id": page_id or _fb_id(ad.get("page_id")),
            "page_name": page_name or ad.get("page_name") or "",
            "body": ad.get("ad_text") or "",
            "link_url": link,
            "store_domain": dom or "",
            "platform": ad.get("platform") or plat or "",
            "cta_text": ad.get("cta") or "",
            "start_date": ad.get("start_date") or "",
            "is_active": True,
            "preview_image_url": ad.get("preview_image_url") or ad.get("previewImageUrl") or "",
        }
        if _save_ext_ad(ad_dict, f"page:{page_id}"):
            saved_count += 1
        if uid:
            db.link_user_ad(uid, aid)
        manager.events.put({"type": "ad", "data": ad_dict})

    logger.info("Chrome Extension snapshot for page %s: %s ads received, %s new", page_id, len(ads), saved_count)
    return jsonify({
        "ok": True,
        "data": {
            "page_id": page_id,
            "observed_ads_count": len(ads),
            "new_saved": saved_count
        }
    })


@bp.route("/api/v1/sync/ads", methods=["POST"])
def api_ext_sync_ads():
    if not _ext_token_ok():
        return jsonify({"ok": False, "error": {"message": "unauthorized"}}), 401
    data = request.get_json(force=True, silent=True) or {}
    items = _items(data.get("items"))
    uid = _ext_user_id()
    stored = 0
    for ad in items:
        aid = _fb_id(ad.get("facebook_ad_id") or ad.get("id"))
        if not aid:
            continue
        link = ad.get("landing_url") or ""
        dom, plat = extract_store_domain(link)
        ad_dict = {
            "ad_id": aid,
            "page_id": _fb_id(ad.get("page_id")),
            "page_name": ad.get("page_name") or "",
            "body": ad.get("ad_text") or "",
            "link_url": link,
            "store_domain": dom or "",
            "platform": ad.get("platform") or plat or "",
            "cta_text": ad.get("cta") or "",
            "start_date": ad.get("start_date") or "",
            "is_active": True,
        }
        if _save_ext_ad(ad_dict, "sync_history"):
            stored += 1
        if uid:
            db.link_user_ad(uid, aid)
    return jsonify({"ok": True, "data": {"received": len(items), "stored": stored}})


@bp.route("/api/v1/sync/pages", methods=["POST"])
def api_ext_sync_pages():
    if not _ext_token_ok():
        return jsonify({"ok": False, "error": {"message": "unauthorized"}}), 401
    data = request.get_json(force=True, silent=True) or {}
    items = _items(data.get("items"))
    uid = _ext_user_id()
    for page in items:
        pid = _fb_id(page.get("facebook_page_id"))
        if pid and _may_track(pid):
            _upsert_page(pid, page_name=page.get("page_name") or pid,
                         page_url=page.get("page_url") or "", page_likes=_int(page.get("page_likes")))
            _track_page_for(uid, pid, str(page.get("page_name") or pid)[:120])
    return jsonify({"ok": True, "data": {"synced": len(items)}})


# ── Tracked Pages (Dashboard API) ─────────────────────────────────────
@bp.route("/api/tracked-pages", methods=["GET"])
@login_required
def api_tracked_pages():
    return jsonify({"pages": db.list_tracked_pages(user_id=_scope_user_id())})


@bp.route("/api/tracked-pages/<page_id>/snapshots", methods=["GET"])
@login_required
def api_tracked_page_snapshots(page_id):
    uid = _scope_user_id()
    if uid is not None and g.user.get("role") != "admin" and str(page_id) not in db.list_user_page_ids(uid):
        return jsonify({"ok": False, "error": "غير مسموح"}), 403
    return jsonify({"page_id": page_id, "snapshots": db.get_page_snapshots(page_id, limit=200)})


@bp.route("/api/tracked-pages/<page_id>", methods=["DELETE"])
@login_required
def api_untrack_page(page_id):
    uid = _scope_user_id()
    if uid is None:
        _drop_tracked_page(page_id)
    else:
        _untrack_for_user(uid, page_id)
    return jsonify({"ok": True})


@bp.route("/api/tracked-pages", methods=["DELETE"])
@login_required
def api_untrack_all_pages():
    uid = _scope_user_id()
    if uid is None:
        for t in [t for t in db.list_targets() if t.get("type") == "page"]:
            db.delete_target_everywhere(t["id"])
        db.delete_all_tracked_pages()
    else:
        for pid in db.list_user_page_ids(uid):
            _untrack_for_user(uid, pid)
    return jsonify({"ok": True})





