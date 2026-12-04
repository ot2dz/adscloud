"""Store pixels: which stores share a Facebook / TikTok pixel (one advertiser)."""
import json
import logging
import threading

from flask import Blueprint, jsonify, request

from db import db
from pages import clean_domain
import pixels
from web.common import admin_required, login_required

logger = logging.getLogger("web_app")

bp = Blueprint("pixels", __name__)
_SCAN_LOCK = threading.BoundedSemaphore(3)


def _domain_arg(raw: str) -> str:
    d = clean_domain(raw or "") or ""
    d = d.strip().lower()
    return d[4:] if d.startswith("www.") else d


@bp.route("/api/pixels/network")
@login_required
def api_pixel_network():
    d = _domain_arg(request.args.get("domain", ""))
    if not d:
        return jsonify({"error": "domain required"}), 400
    net = db.pixel_network(d)
    if not net["stores"] and db.store_first_seen(d) == "":
        # A store host the bank does not know (typed or pasted by hand).
        net["unknown"] = True
    return jsonify(net)


@bp.route("/api/pixels/scan", methods=["POST"])
@admin_required
def api_pixel_scan():
    """Read one store's pixels now (button in the network window)."""
    cfg = request.get_json(force=True, silent=True) or {}
    d = _domain_arg(cfg.get("domain") or request.args.get("domain", ""))
    if not d:
        return jsonify({"error": "domain required"}), 400
    if not _SCAN_LOCK.acquire(blocking=False):
        return jsonify({"error": "busy"}), 429
    try:
        res = pixels.scan_and_save(db, d)
    finally:
        _SCAN_LOCK.release()
    return jsonify({"ok": True, "status": res["status"], "pixels": res["pixels"],
                    "detail": res.get("detail", ""), "network": db.pixel_network(d)})


@bp.route("/api/pixels/search")
@login_required
def api_pixel_search():
    """Stores using one exact pixel id (Facebook / TikTok) or Google tag."""
    import re
    pid = (request.args.get("pixel") or "").strip().upper()
    if not re.fullmatch(r"\d{12,17}|[A-Z0-9]{16,24}|(?:GTM|G|AW)-[A-Z0-9]{4,12}", pid):
        return jsonify({"error": "pixel id required"}), 400
    return jsonify(db.stores_by_pixel(pid))


@bp.route("/api/pixels/networks")
@login_required
def api_pixel_networks():
    try:
        limit = max(1, min(int(request.args.get("limit", 60)), 200))
    except ValueError:
        limit = 60
    out = db.pixel_networks(limit=limit)
    try:
        out["last_run"] = json.loads(db.get_settings().get("pixel_scan_last") or "{}")
    except ValueError:
        out["last_run"] = {}
    out["enabled"] = str(db.get_settings().get("pixel_scan_enabled") or "true").lower() in ("1", "true", "yes", "on")
    return jsonify(out)


@bp.route("/api/pixels/settings", methods=["POST"])
@admin_required
def api_pixel_settings():
    cfg = request.get_json(force=True, silent=True) or {}
    db.set_setting("pixel_scan_enabled", "true" if cfg.get("enabled") else "false")
    return jsonify({"ok": True})


@bp.route("/api/pixels/requeue-all", methods=["POST"])
@admin_required
def api_pixel_requeue_all():
    """Full re-check: every known store is due now; the scan loop works through them in batches."""
    n = db.requeue_all_pixel_scans()
    logger.info("pixel scan: %s stores queued for a full re-check", n)
    return jsonify({"ok": True, "queued": n})
