import os
import csv
import functools
import io
import json
import logging
import secrets
import threading
import time
from datetime import datetime, timezone
from typing import Callable, Optional

from flask import Blueprint, Response, g, jsonify, render_template, request, send_file, session
from werkzeug.security import check_password_hash, generate_password_hash

from db import db
from pages import clean_domain, extract_page_id, resolve_target_url
from store_filter import extract_store_domain
import scoring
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

bp = Blueprint("ads", __name__)


bp = Blueprint("ads", __name__)


def _profile_args():
    """Smart search filters on what the product is (product_profile.py)."""
    def lst(name):
        return [x.strip() for x in (request.args.get(name) or "").split(",") if x.strip()][:12]
    prof = {"ptypes": lst("ptype"), "behaviors": lst("behavior"), "seasons": lst("season"),
            "exclude_niches": lst("exclude_niche")}
    return prof if any(prof.values()) else None


@bp.route("/api/ads")
@login_required
def api_ads():
    limit = max(1, min(_int_arg("limit", 60), 500))
    offset = max(0, _int_arg("offset", 0))
    search = request.args.get("search", "")
    query = request.args.get("query", "")
    store_domain = request.args.get("store_domain", "")
    page_id = request.args.get("page_id", "")
    stores_only = True
    preset = request.args.get("preset", "")
    active_only = request.args.get("active_only", "0") == "1"
    start_date_min = request.args.get("start_date_min", "")
    start_date_max = request.args.get("start_date_max", "")
    sort_by = request.args.get("sort_by", "collected_at")
    min_days_active = max(0, _int_arg("min_days_active", 0))
    min_product_ads = max(0, _int_arg("min_product_ads", 0))
    price_min = max(0, min(_int_arg("price_min", 0), 1_000_000))
    price_max = max(0, min(_int_arg("price_max", 0), 1_000_000))
    price_state = request.args.get("price_state", "")
    price_state = price_state if price_state in ("has", "none") else ""
    target_id = request.args.get("target_id")
    target_id_val = int(target_id) if target_id and target_id.isdigit() else None
    found_job_id = request.args.get("found_job_id")
    found_job_id_val = int(found_job_id) if found_job_id and found_job_id.isdigit() else None
    keywords = [k.strip() for k in (request.args.get("keywords") or "").split(",") if k.strip()]
    niches = [x.strip() for x in (request.args.get("niche") or "").split(",") if x.strip()]
    import ad_source
    found_via = ad_source.valid(request.args.get("found_via", ""))
    platform = (request.args.get("platform") or "").strip()[:60]
    import lifecycle
    states = [x for x in (request.args.get("state") or "").split(",")
              if (x.strip() in lifecycle.ORDER and x.strip() != "unknown") or x.strip() == "restock"]

    filters = dict(
        search=search, stores_only=stores_only, query=query,
        store_domain=store_domain, page_id=page_id, preset=preset,
        active_only=active_only, start_date_min=start_date_min,
        start_date_max=start_date_max, min_days_active=min_days_active,
        target_id=target_id_val, user_id=_scope_user_id(),
        min_product_ads=min_product_ads, keywords=keywords, niches=niches,
        price_min=price_min, price_max=price_max, price_state=price_state,
        found_via=found_via, pixel_network=request.args.get("pixel_network") == "1",
        platform=platform, states=states, profile=_profile_args(),
        found_job_id=found_job_id_val,
    )
    total_ads = db.count_ads(**filters)
    if request.args.get("group", "0") == "1":
        # One card per product (same advertiser + same product link); paging
        # and ``total`` count products, ``total_ads`` the ads behind them.
        if sort_by == "hunter" and not db.can_use_group_summary(filters):
            # Filtered view: rank the most recent candidates by Hunter Score in
            # Python. (The default view ranks every product straight from the
            # precomputed summary, below.)
            pool = min(600, max(limit * 8, 200))
            rows = scoring.attach(db.attach_entity_stats(
                db.get_ad_groups(limit=pool, offset=0, sort_by="collected_at", **filters)))
            rows.sort(key=lambda r: (r.get("hunter", {}).get("score", 0),
                                     (r.get("group") or {}).get("active", 0)), reverse=True)
            page_rows = db.attach_sparklines(db.attach_prices(rows[offset:offset + limit]))
            return jsonify({"ads": page_rows,
                            "total": db.count_ad_groups(**filters),
                            "total_ads": total_ads, "grouped": True,
                            "ranked": "hunter", "ranked_pool": len(rows)})
        items = scoring.attach(db.attach_entity_stats(
            db.get_ad_groups(limit=limit, offset=offset, sort_by=sort_by, **filters)))
        return jsonify({"ads": db.attach_sparklines(db.attach_prices(items)), "total": db.count_ad_groups(**filters),
                        "total_ads": total_ads, "grouped": True})
    ads = scoring.attach(db.attach_entity_stats(db.get_ads(limit=limit, offset=offset, sort_by=sort_by, **filters)))
    return jsonify({"ads": db.attach_prices(ads), "total": total_ads, "total_ads": total_ads, "grouped": False})


@bp.route("/api/link-stats")
@login_required
def api_link_stats():
    page_id = (request.args.get("page_id") or "").strip()
    if not page_id:
        return jsonify({"error": "page_id required"}), 400
    from link_stats import for_page
    rows = for_page(page_id, limit=20)
    return jsonify({"page_id": page_id, "latest": rows[0] if rows else None, "history": rows})


@bp.route("/api/ads/group")
@login_required
def api_ads_group():
    """Every ad of one product group, for the "show all N ads" view."""
    key = (request.args.get("key") or "").strip()
    if not key:
        return jsonify({"error": "key required"}), 400
    market = (request.args.get("market") or "dz").strip().lower()
    if market == "global":
        ads = db.attach_entity_stats(db.get_group_ads(key, market="global"))
    else:
        ads = db.attach_entity_stats(db.get_group_ads(key, user_id=_scope_user_id()))
    return jsonify({"ads": db.attach_prices(ads)})


@bp.route("/api/ads/<ad_id>/detail")
@login_required
def api_ad_detail(ad_id):
    """Product-level detail metrics for the Phase 4 4-tab modal."""
    detail = db.get_product_detail(ad_id, user_id=_scope_user_id())
    if not detail:
        return jsonify({"error": "not found"}), 404
    return jsonify(detail)


@bp.route("/api/home")
@login_required
def api_home():
    """Phase 5 Home screen feed: market pulse, scaling/comeback rows,
    growing stores, and admin-only scrape status strip."""
    is_adm = bool(getattr(g, "user", None) and g.user.get("role") == "admin")
    data = db.get_home_summary(user_id=_scope_user_id(), include_admin=is_adm)

    def _enrich(rows):
        if not rows:
            return []
        return db.attach_sparklines(db.attach_prices(scoring.attach(db.attach_entity_stats(rows))))

    data["scaling_products"] = _enrich(data.get("scaling_products") or [])
    data["comeback_products"] = _enrich(data.get("comeback_products") or [])

    if is_adm and "admin" in data:
        st = manager.status() if hasattr(manager, "status") else {}
        data["admin"]["running"] = bool(st.get("running"))
        data["admin"]["paused"] = bool(st.get("paused"))
        data["admin"]["current_query"] = st.get("query") or st.get("current_query") or ""
    return jsonify(data)


# Few request threads exist: videos may never take all of them.
_VIDEO_SLOTS = threading.BoundedSemaphore(int(os.environ.get("VIDEO_STREAMS", "4") or 4))
_VIDEO_TYPES = ("video/", "image/", "audio/")
_VIDEO_MAX_HOPS = 3
_REDIRECTS = (301, 302, 303, 307, 308)


def _video_url_ok(raw: str) -> bool:
    from urllib.parse import urlsplit
    try:
        parts = urlsplit(raw)
        host, port = (parts.hostname or "").lower(), parts.port
    except ValueError:
        return False
    return (parts.scheme == "https" and port in (None, 443) and not parts.username
            and (host == "fbcdn.net" or host.endswith(".fbcdn.net")))


@bp.route("/api/video")
@login_required
def api_video():
    """Stream a Facebook video through our own origin (signed fbcdn URLs expire
    / are blocked cross-origin by some browsers). Only Meta's media CDN is
    reachable, redirects are not followed, and only media types are returned."""
    raw = (request.args.get("u") or "").strip()
    if not raw:
        return jsonify({"error": "u required"}), 400
    if not _video_url_ok(raw):
        return jsonify({"error": "host not allowed"}), 400
    if not _VIDEO_SLOTS.acquire(blocking=False):
        return jsonify({"error": "too many videos"}), 503, {"Retry-After": "3"}

    from urllib.parse import urljoin

    from curl_cffi import requests as creq
    up_headers = {}
    rng = request.headers.get("Range")
    if rng:
        up_headers["Range"] = rng
    upstream = None
    handed_over = False
    try:
        # Meta now answers regional links with a 302 to another fbcdn node:
        # follow a few hops by hand, each one checked against the allow-list.
        url = raw
        for hop in range(_VIDEO_MAX_HOPS + 1):
            upstream = creq.get(url, impersonate="chrome", timeout=90, stream=True,
                                headers=up_headers, allow_redirects=False)
            if upstream.status_code not in _REDIRECTS:
                break
            nxt = urljoin(url, upstream.headers.get("Location") or "")
            if hop == _VIDEO_MAX_HOPS or not _video_url_ok(nxt):
                return jsonify({"error": "redirect not allowed"}), 502
            upstream.close()
            url = nxt
        if upstream.status_code not in (200, 206):
            return jsonify({"error": f"upstream {upstream.status_code}"}), 502
        ctype = (upstream.headers.get("Content-Type") or "video/mp4").split(";")[0].strip().lower()
        if ctype == "application/octet-stream":
            ctype = "video/mp4"
        if not ctype.startswith(_VIDEO_TYPES) or "svg" in ctype:
            return jsonify({"error": "not a media file"}), 502

        def gen():
            for chunk in upstream.iter_content(65536):
                if chunk:
                    yield chunk

        # No direct_passthrough: it would skip call_on_close and leak the slot.
        resp = Response(gen(), status=upstream.status_code)
        resp.headers["Content-Type"] = ctype
        for h in ("Content-Length", "Accept-Ranges", "Content-Range"):
            if upstream.headers.get(h):
                resp.headers[h] = upstream.headers[h]
        resp.headers["Cache-Control"] = "private, max-age=1800"

        # call_on_close runs even when the body is never read (HEAD, aborts).
        closed = threading.Event()

        def release():
            if not closed.is_set():
                closed.set()
                try:
                    upstream.close()
                finally:
                    _VIDEO_SLOTS.release()

        resp.call_on_close(release)
        handed_over = True
        return resp
    except Exception as exc:  # noqa: BLE001
        logger.warning("video proxy failed: %s", exc)
        return jsonify({"error": "upstream unavailable"}), 502
    finally:
        if not handed_over:
            if upstream is not None:
                upstream.close()
            _VIDEO_SLOTS.release()


@bp.route("/api/diagnose")
@admin_required
def api_diagnose():
    """One-shot diagnosis: egress IP + a live Meta Ad Library probe.

    Explains why a scrape returns nothing (blocked IP/proxy vs empty results)."""
    from curl_cffi import requests as creq
    from meta_ads_collector.proxy_pool import parse_proxy, _redact_proxy

    saved = _proxy_setting()
    env_spec = (os.environ.get("META_ADS_PROXY") or "").strip()
    spec = saved or env_spec
    use_proxy = request.args.get("proxy", "1") != "0"
    if not use_proxy:
        spec = ""
    out = {"proxy_configured": bool(spec),
           "source": ("settings" if saved else ("env" if env_spec else "none")) if use_proxy else "disabled",
           "using_proxy": bool(spec),
           "proxy": "", "egress_ip": None, "direct_ip": None,
           "proxy_changes_ip": None, "meta_count": None,
           "meta_error": "", "verdict": ""}

    proxies = None
    proxy_arg = None
    if spec:
        parts = [p.strip() for p in spec.split(",") if p.strip()]
        try:
            purl = parse_proxy(parts[0])
            out["proxy"] = _redact_proxy(purl)
        except Exception as exc:  # noqa: BLE001
            out["verdict"] = f"صيغة البروكسي غير صحيحة: {exc}"
            return jsonify(out)
        proxies = {"http": purl, "https": purl}
        try:
            r = creq.get("https://api.ipify.org?format=json", proxies=proxies,
                         impersonate="chrome", timeout=25)
            out["egress_ip"] = (r.json() or {}).get("ip")
        except Exception as exc:  # noqa: BLE001
            out["verdict"] = f"تعذّر الاتصال بالبروكسي: {str(exc)[:180]}"
            return jsonify(out)
        proxy_arg = parts if len(parts) > 1 else parts[0]

    # Direct server IP (never through the proxy), to compare.
    try:
        r0 = creq.get("https://api.ipify.org?format=json", impersonate="chrome", timeout=15)
        out["direct_ip"] = (r0.json() or {}).get("ip")
    except Exception:  # noqa: BLE001
        out["direct_ip"] = None
    out["proxy_changes_ip"] = bool(
        proxies and out["direct_ip"] and out["egress_ip"]
        and out["direct_ip"] != out["egress_ip"])

    # Live Meta Ad Library probe (same path the scraper uses). Any query can be
    # tested: /api/diagnose?proxy=0&q=&country=DZ&min=2026-10-01&max=2026-10-10
    probe_q = request.args.get("q", "livraison")
    probe_country = (request.args.get("country") or "DZ").upper()
    probe_min = request.args.get("min") or None
    probe_max = request.args.get("max") or None
    out["probe"] = {"q": probe_q, "country": probe_country,
                    "min": probe_min, "max": probe_max}
    try:
        from meta_ads_collector import MetaAdsCollector
        c = MetaAdsCollector(proxy=proxy_arg)
        try:
            out["meta_count"] = c.count(
                query=probe_q, country=probe_country, status="ACTIVE",
                sort_by="SORT_BY_RELEVANCY_MONTHLY_GROUPED",
                start_date=probe_min, end_date=probe_max)
        finally:
            try:
                c.close()
            except Exception:
                pass
    except Exception as exc:  # noqa: BLE001
        out["meta_error"] = str(exc)[:200]

    if out.get("meta_count") and int(out["meta_count"]) > 0:
        where = "عبر البروكسي" if proxies else "من IP السيرفر المباشر"
        out["verdict"] = f"✅ يعمل {where}: Meta أعادت نتائج فعلية."
    elif proxies and out.get("direct_ip") and out.get("egress_ip") == out.get("direct_ip"):
        out["verdict"] = ("⛔ البروكسي لا يغيّر عنوان الخروج (egress = IP السيرفر المباشر). "
                          "هذا بروكسي محلي/شفاف ولا يفيد ضد حجب Meta.")
    elif not proxies:
        out["verdict"] = ("⛔ Meta أعادت 0 نتيجة من IP السيرفر المباشر — الـIP محجوب مؤقتًا من "
                          "مكتبة الإعلانات (سيُرفع الحجب تلقائيًا بعد فترة).")
    else:
        out["verdict"] = ("⛔ Meta أعادت 0 نتيجة عبر البروكسي — عنوان خروج البروكسي محجوب مؤقتًا. "
                          "جرّب بروكسي residential/mobile آخر ثم أعد التشخيص.")
    return jsonify(out)


@bp.route("/api/queries")
@admin_required
def api_queries():
    return jsonify({"queries": db.get_queries()})


@bp.route("/api/ad-keywords")
@login_required
def api_ad_keywords():
    """Per-keyword counters for the keyword filter bar."""
    return jsonify({"keywords": db.get_keywords_overview(user_id=_scope_user_id())})


@bp.route("/api/niches")
@login_required
def api_niches():
    """Niche taxonomy with per-niche ad counts (for the filter bar)."""
    return jsonify({"niches": db.niche_counts(user_id=_scope_user_id())})


@bp.route("/api/ads/<ad_id>/niche", methods=["POST"])
@admin_required
def api_set_ad_niche(ad_id):
    """Manual niche override for one ad (method='manual' beats the rules)."""
    cfg = request.get_json(force=True, silent=True) or {}
    slug = (cfg.get("slug") or "").strip()
    if not slug:
        return jsonify({"error": "slug required"}), 400
    ok = db.set_manual_niche(ad_id, slug, add=bool(cfg.get("add", True)))
    return jsonify({"ok": ok})


@bp.route("/api/ads/platforms")
@login_required
def api_ad_platforms():
    """Store platforms that hold ads, for the platform filter."""
    return jsonify({"platforms": db.ad_platforms(user_id=_scope_user_id())})


@bp.route("/api/stores")
@login_required
def api_stores():
    return jsonify({"stores": db.get_stores(search=request.args.get("search", ""), user_id=_scope_user_id())})


@bp.route("/api/stats")
@login_required
def api_stats():
    return jsonify(db.get_stats(user_id=_scope_user_id()))


def _reset_selection() -> dict:
    c = request.get_json(force=True, silent=True) or {}
    return {k: bool(c.get(k)) for k in db.RESET_SECTIONS}


@bp.route("/api/reset/preview", methods=["POST"])
@admin_required
def api_reset_preview():
    """Ads per section and how many the chosen sections would delete."""
    return jsonify(db.reset_counts(_reset_selection()))


@bp.route("/api/reset", methods=["POST"])
@admin_required
def api_reset():
    """Delete only the chosen sections; nothing is deleted without a choice."""
    sel = _reset_selection()
    if not any(sel.values()):
        return jsonify({"error": "اختر ما تريد مسحه"}), 400
    deleted = db.reset_ads(sel)
    _audit("db_reset", ",".join(k for k, v in sel.items() if v) + f" ({deleted} ads)")
    return jsonify({"ok": True, "deleted": deleted})


@bp.route("/api/export/<fmt>")
@login_required
def api_export(fmt: str):
    ads = db.get_ads(limit=100000, stores_only=False, user_id=_scope_user_id())
    if fmt == "csv":
        buf = io.StringIO()
        cols = ["ad_id", "page_name", "page_id", "start_date", "store_domain",
                "platform", "cta_text", "link_url", "keywords", "niches",
                "video_url", "body"]
        w = csv.DictWriter(buf, fieldnames=cols, extrasaction="ignore")
        w.writeheader()
        for ad in ads:
            row = dict(ad)
            row["keywords"] = " | ".join(row.get("keywords") or [])
            row["niches"] = " | ".join(x.get("slug", "") for x in (row.get("niches") or []))
            w.writerow(row)
        data = io.BytesIO(buf.getvalue().encode("utf-8-sig"))
        return send_file(data, mimetype="text/csv", as_attachment=True,
                         download_name=f"meta_ads_{int(datetime.now().timestamp())}.csv")
    if fmt == "json":
        data = io.BytesIO(json.dumps(ads, ensure_ascii=False, indent=2).encode("utf-8"))
        return send_file(data, mimetype="application/json", as_attachment=True,
                         download_name=f"meta_ads_{int(datetime.now().timestamp())}.json")
    return jsonify({"error": "unsupported format"}), 400


@bp.route("/api/maintenance/hunter-score", methods=["POST"])
@admin_required
def api_backfill_hunter_score():
    """Compute hunter_score for ads that predate the column (or recompute all)."""
    force = request.args.get("force", "0") == "1"
    n = db.backfill_hunter_scores(force=force)
    logger.info("hunter-score backfill: force=%s ads=%s", force, n)
    return jsonify({"ok": True, "scored": n, "force": force})


@bp.route("/api/maintenance/reclassify-stores", methods=["POST"])
@admin_required
def api_reclassify_stores():
    rows = db._query("SELECT ad_id, link_url, store_domain FROM meta_ads")
    changed = cleared = 0
    for r in rows:
        dom, plat = extract_store_domain(r.get("link_url") or "")
        new = dom or ""
        old = r.get("store_domain") or ""
        if new != old:
            db._execute(
                f"UPDATE meta_ads SET store_domain={db._ph()}, platform={db._ph()} WHERE ad_id={db._ph()}",
                (new, (plat or ""), r["ad_id"]))
            changed += 1
            if old and not new:
                cleared += 1
    logger.info("reclassify-stores: checked=%s changed=%s cleared=%s", len(rows), changed, cleared)
    return jsonify({"ok": True, "checked": len(rows), "changed": changed, "cleared_non_store": cleared})





