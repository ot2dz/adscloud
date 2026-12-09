# -*- coding: utf-8 -*-
"""Foreign market side tab: manual scans outside Algeria.

Two kinds of targets: a store domain (country=ALL) or a keyword searched in
one country (Egypt, Morocco...), to spot products that win abroad before
they reach Algeria. Ads here live in the same bank with ``market='global'``
and never appear in the Algerian dashboard. Every language and CTA is kept,
and there is no scheduled scanning: the user presses scan.
"""
from __future__ import annotations

import csv
import io
import logging
from datetime import datetime

from flask import Blueprint, g, jsonify, request, send_file

from db import db
import lifecycle
from pages import clean_domain, keyword_url, resolve_target_url
from scrape_manager import job_wakeup, manager
from web.common import login_required, _scan_allowed, _scope_user_id, _target_allowed

logger = logging.getLogger("web_app")

bp = Blueprint("global_market", __name__)

GLOBAL_MARKET = "global"
GLOBAL_COUNTRY = "ALL"

# Countries a keyword can be searched in (Meta Ad Library country codes).
COUNTRIES = {
    "EG": "مصر", "MA": "المغرب", "TN": "تونس", "LY": "ليبيا", "SA": "السعودية",
    "AE": "الإمارات", "IQ": "العراق", "JO": "الأردن", "KW": "الكويت",
    "QA": "قطر", "OM": "عُمان", "FR": "فرنسا", "TR": "تركيا", "US": "أمريكا",
}


def _states_arg() -> list[str]:
    raw = request.args.get("state") or ""
    return [x.strip() for x in raw.split(",")
            if x.strip() in lifecycle.ORDER and x.strip() != "unknown"]


def _access(target_id: int):
    t = db.get_target(target_id)
    uid = _scope_user_id()
    if not t or (t.get("market") or "dz") != GLOBAL_MARKET:
        return None, uid
    if uid is not None and not db.user_has_target(uid, target_id):
        return None, uid
    return t, uid


def _queue_scan(t: dict, source: str):
    if db.has_open_job(t["id"]):
        return None
    if (t.get("type") or "domain") == "keyword":
        # One country, stores only: what sells there now. Exact phrase by
        # default; broad finds the words in any order (other dialects' wording).
        country = (t.get("country") or "EG").upper()
        exact = t.get("exact_phrase") is None or bool(int(t.get("exact_phrase")))
        url = keyword_url(t["target_value"], country=country, exact_phrase=exact)
        job_id = db.create_job(
            query=t["target_value"], url=url, country=country, exact_phrase=exact,
            stores_only=True, source=source, target_id=t["id"],
            incremental=False, market=GLOBAL_MARKET,
        )
    else:
        url = resolve_target_url("domain", t["target_value"], country=GLOBAL_COUNTRY)
        job_id = db.create_job(
            query=t["target_value"], url=url, country=GLOBAL_COUNTRY,
            stores_only=True, source=source, target_id=t["id"],
            incremental=False, market=GLOBAL_MARKET,
        )
    db.update_target_scraped(t["id"])
    job_wakeup.set()
    return job_id


@bp.route("/api/global/targets", methods=["GET"])
@login_required
def api_global_targets():
    return jsonify({"targets": db.list_competitors(user_id=_scope_user_id(), market=GLOBAL_MARKET)})


@bp.route("/api/global/targets", methods=["POST"])
@login_required
def api_add_global_target():
    cfg = request.get_json(force=True, silent=True) or {}
    raw = (cfg.get("value") or cfg.get("target_value") or "").strip()
    if (cfg.get("kind") or "domain") == "keyword":
        return _add_keyword_target(cfg, raw)
    if not raw or len(raw) > 500:
        return jsonify({"ok": False, "error": "اكتب دومين المتجر الخارجي"}), 400
    dom = clean_domain(raw)
    if not dom or "." not in dom:
        return jsonify({"ok": False, "error": "دومين غير صالح"}), 400
    label = (cfg.get("label") or "").strip()[:120] or dom
    if not _target_allowed(g.user):
        return jsonify({"ok": False, "error": "وصلت للحد الأقصى من المنافسين"}), 429
    uid = int(g.user["id"])
    tid, created = db.add_user_target(
        int(uid), "domain", dom, label=label, country=GLOBAL_COUNTRY,
        interval_hours=0, source="global_dashboard", market=GLOBAL_MARKET)
    if not created:
        return jsonify({"ok": False, "error": "هذا المتجر مضاف بالفعل في السوق الخارجي"}), 400
    return jsonify({"ok": True, "target_id": tid})


def _add_keyword_target(cfg: dict, raw: str):
    kw = " ".join(raw.split())
    if len(kw) < 2 or len(kw) > 80:
        return jsonify({"ok": False, "error": "اكتب كلمة بحث (2 إلى 80 حرفاً)"}), 400
    country = str(cfg.get("country") or "").strip().upper()
    if country not in COUNTRIES:
        return jsonify({"ok": False, "error": "اختر دولة من القائمة"}), 400
    if not _target_allowed(g.user):
        return jsonify({"ok": False, "error": "وصلت للحد الأقصى من المنافسين"}), 429
    exact = str(cfg.get("match") or "exact").lower() != "broad"
    default_label = f"{kw} — {COUNTRIES[country]}" + ("" if exact else " (بحث واسع)")
    label = (cfg.get("label") or "").strip()[:120] or default_label
    tid, created = db.add_user_target(
        int(g.user["id"]), "keyword", kw, label=label, country=country,
        interval_hours=0, source="global_dashboard", market=GLOBAL_MARKET, exact_phrase=exact)
    if not created:
        mode = "المطابق" if exact else "الواسع"
        return jsonify({"ok": False, "error": f"هذه الكلمة مضافة بالفعل لهذه الدولة بالبحث {mode}"}), 400
    return jsonify({"ok": True, "target_id": tid})


# States shown in the quick strip above the foreign product cards.
QUICK_STATES = ("comeback", "scaling", "winner", "passed", "testing")
STRONG_STATES = ("comeback", "scaling", "winner")


@bp.route("/api/global/countries", methods=["GET"])
@login_required
def api_global_countries():
    return jsonify({"countries": [{"code": c, "name": n} for c, n in COUNTRIES.items()]})


@bp.route("/api/global/targets/<int:target_id>", methods=["DELETE"])
@login_required
def api_delete_global_target(target_id):
    t, uid = _access(target_id)
    if not t:
        return jsonify({"ok": False, "error": "غير موجود"}), 404
    if uid is None:
        db.delete_target_everywhere(target_id)
    else:
        db.remove_user_target(uid, target_id)
    return jsonify({"ok": True})


@bp.route("/api/global/targets/<int:target_id>/scan", methods=["POST"])
@login_required
def api_scan_global_target(target_id):
    t, _uid = _access(target_id)
    if not t:
        return jsonify({"error": "target not found"}), 404
    if not _scan_allowed(g.user):
        return jsonify({"ok": False, "error": "وصلت لحد الفحوص في الساعة. حاول لاحقاً."}), 429
    job_id = _queue_scan(t, "manual_global")
    if job_id is None:
        return jsonify({"ok": True, "already_queued": True})
    manager.events.put({"type": "log", "data": {
        "text": f"🌍 أُضيف فحص «{t.get('label') or t['target_value']}» (السوق الخارجي) إلى قائمة الانتظار."}})
    return jsonify({"ok": True, "job_id": job_id})


@bp.route("/api/global/targets/<int:target_id>/activity", methods=["GET"])
@login_required
def api_global_target_activity(target_id):
    t, _uid = _access(target_id)
    if not t:
        return jsonify({"error": "target not found"}), 404
    return jsonify(db.target_activity(t, limit=200))


@bp.route("/api/global/scan-all", methods=["POST"])
@login_required
def api_scan_all_global():
    count = 0
    for t in db.list_competitors(user_id=_scope_user_id(), market=GLOBAL_MARKET):
        if db.has_open_job(t["id"]):
            continue
        if not _scan_allowed(g.user):
            break
        if _queue_scan(t, "manual_global_all") is not None:
            count += 1
    return jsonify({"ok": True, "enqueued": count})


@bp.route("/api/global/stores", methods=["GET"])
@login_required
def api_global_stores():
    return jsonify({"stores": db.global_stores(search=request.args.get("search", ""))})


@bp.route("/api/global/products", methods=["GET"])
@login_required
def api_global_products():
    store = (request.args.get("store") or "").strip()
    search = (request.args.get("search") or "").strip()
    sort = request.args.get("sort", "most_collated")
    if sort == "ads":
        sort = "most_collated"
    def _int(name, default):
        try:
            return int(request.args.get(name, default) or default)
        except (TypeError, ValueError):
            return default
    limit = max(1, min(_int("limit", 60), 200))
    offset = max(0, _int("offset", 0))
    min_ads = max(0, _int("min_ads", 0))
    country = (request.args.get("country") or "").strip().upper()
    country = country if country in COUNTRIES or country == GLOBAL_COUNTRY else ""
    keyword = (request.args.get("keyword") or "").strip()
    states = _states_arg()
    dz = (request.args.get("dz") or "").strip().lower()
    db.refresh_global_states()
    filters = dict(
        market=GLOBAL_MARKET, store_domain=store, search=search,
        sort_by=sort, min_product_ads=min_ads,
    )
    if country:
        filters["country"] = country
    if keyword:
        filters["keywords"] = [keyword]
    if states:
        filters["states"] = states
    if dz in db._DZ_PRESENCE:
        filters["dz_presence"] = dz
    rows = db.attach_entity_stats(db.get_ad_groups(limit=limit, offset=offset, **filters))
    dzm = db.dz_match_for([r["group"]["key"] for r in rows if r.get("group")])
    for r in rows:
        r["dz"] = dzm.get((r.get("group") or {}).get("key"))
    total_groups = db.count_ad_groups(**{k: v for k, v in filters.items() if k != "sort_by"})
    total_ads = db.count_ads(**{k: v for k, v in filters.items()
                                if k not in ("sort_by", "min_product_ads")})
    out = {"products": rows, "total": total_groups, "total_ads": total_ads, "market": GLOBAL_MARKET}
    if offset == 0:
        # The quick strip: how many products in each strong state, same
        # filters except the state itself (first page only).
        base = {k: v for k, v in filters.items() if k not in ("sort_by", "states", "dz_presence")}
        out["state_counts"] = {code: db.count_ad_groups(states=[code], **base)
                               for code in QUICK_STATES}
        out["state_counts"]["all"] = db.count_ad_groups(**base)
        # Opportunities: strong abroad and no Algerian store sells it yet.
        out["state_counts"]["opportunity"] = db.count_ad_groups(
            states=list(STRONG_STATES), dz_presence="none", **base)
    return jsonify(out)


@bp.route("/api/global/products.csv")
@login_required
def api_global_products_csv():
    store = (request.args.get("store") or "").strip()
    country = (request.args.get("country") or "").strip().upper()
    keyword = (request.args.get("keyword") or "").strip()
    states = _states_arg()
    db.refresh_global_states()
    extra = {}
    if country in COUNTRIES or country == GLOBAL_COUNTRY:
        extra["country"] = country
    if keyword:
        extra["keywords"] = [keyword]
    if states:
        extra["states"] = states
    dz = (request.args.get("dz") or "").strip().lower()
    if dz in db._DZ_PRESENCE:
        extra["dz_presence"] = dz
    rows = db.attach_entity_stats(db.get_ad_groups(
        limit=2000, offset=0, sort_by="most_collated", market=GLOBAL_MARKET,
        store_domain=store, **extra))
    buf = io.StringIO()
    cols = ["product_key", "page_name", "store_domain", "body", "link_url",
            "ads_count", "active_ads", "first_launch", "last_launch",
            "max_days", "texts", "hunter_score", "state", "state_reason",
            "country", "product_name", "dz_stores", "dz_examples"]
    w = csv.DictWriter(buf, fieldnames=cols, extrasaction="ignore")
    w.writeheader()
    dzm = db.dz_match_for([(r.get("group") or {}).get("key") for r in rows if r.get("group")])
    for r in rows:
        g = r.get("group") or {}
        m = dzm.get(g.get("key")) or {}
        w.writerow({
            "product_key": g.get("key", ""),
            "page_name": r.get("page_name", ""),
            "store_domain": r.get("store_domain", ""),
            "body": (r.get("body") or "").replace("\n", " "),
            "link_url": r.get("link_url", ""),
            "ads_count": g.get("count", 0),
            "active_ads": g.get("active", 0),
            "first_launch": g.get("first_launch", ""),
            "last_launch": g.get("last_launch", ""),
            "max_days": g.get("max_days", 0),
            "texts": g.get("texts", 0),
            "hunter_score": r.get("hunter_score", 0),
            "state": (g.get("state") or {}).get("label", ""),
            "state_reason": (g.get("state") or {}).get("reason", ""),
            "country": r.get("country", ""),
            "product_name": m.get("name", ""),
            "dz_stores": "" if m.get("stores") is None else m.get("stores"),
            "dz_examples": " ".join(m.get("examples") or []),
        })
    data = io.BytesIO(buf.getvalue().encode("utf-8-sig"))
    return send_file(data, mimetype="text/csv", as_attachment=True,
                     download_name=f"global_products_{int(datetime.now().timestamp())}.csv")
