# -*- coding: utf-8 -*-
"""Store pixels: read the tracking IDs (Facebook / TikTok pixel, Google tags)
from a store's product page, so stores that share one pixel can be grouped
as one advertiser's network.

The page is fetched with a plain HTTP request and an honest User-Agent (same
rules as ``price_fetch``). Sites behind a bot check are NOT bypassed: they are
recorded as ``blocked``.

Platforms write the IDs in many shapes (``fbq('init', ...)``, Shopify web
pixels JSON, YouCan / Flexdz / Foorweb / Hanotify config objects, sometimes
JSON-escaped twice), so the page is decoded first and then searched by key.
"""
from __future__ import annotations

import logging
import os
import re
from concurrent.futures import ThreadPoolExecutor
from typing import Optional
from urllib.parse import urlsplit

import price_fetch
import store_filter

logger = logging.getLogger("pixels")

KIND_LABELS = {"fb": "فيسبوك", "tt": "تيك توك", "gtm": "Google Tag Manager", "ga": "Google"}
# Kinds strong enough to tie stores together. Google tags are only shown:
# platforms put their own GTM / GA id on every store they host.
LINK_KINDS = ("fb", "tt")
# A pixel seen on more stores than this is a platform's own pixel (put on
# every store it hosts) or a big agency's, never one advertiser.
PLATFORM_MAX = {"fb": 20, "tt": 20, "gtm": 8, "ga": 8}

RECHECK_DAYS = 14           # stores re-read every two weeks
RETRY_DAYS = 3              # failed / blocked reads retried sooner
# 500 stores every 5 minutes (~144k reads a day): one full pass over the
# bank in a few hours. 20 parallel reads finish a batch well inside 5 min.
BATCH = int(os.environ.get("PIXEL_SCAN_BATCH", "500") or 500)
WORKERS = int(os.environ.get("PIXEL_SCAN_WORKERS", "20") or 20)
USER_AGENT = "AdsCloud-PixelCheck/1.0 (+store pixel lookup)"

_FBQ_RE = re.compile(r"""fbq\(\s*['"]init['"]\s*,\s*['"]?(\d{12,17})""")
_FB_IMG_RE = re.compile(r"facebook\.com/tr/?\?(?:[^\"'<>\s]*?&)?id=(\d{12,17})")
_TTQ_RE = re.compile(r"""ttq\.load\(\s*['"]([A-Z0-9]{16,24})['"]""")
# "key": value, where the key names a pixel. Value: a string, a number or a
# short list (Hanotify: "facebookPixelsId": ["…", "…"]).
_KEY_RE = re.compile(
    r"""["']?([A-Za-z_]*[Pp]ixel[A-Za-z_]*)["']?\s*[:=]\s*(\[[^\]]{0,600}\]|["'][^"']{0,60}["']|\d{12,17})""")
_FB_NUM_RE = re.compile(r"(?<!\d)(\d{14,17})(?!\d)")
_TT_ID_RE = re.compile(r"(?<![A-Z0-9])([A-Z0-9]{20})(?![A-Z0-9])")
_GTM_RE = re.compile(r"(?<![A-Za-z0-9])(GTM-[A-Z0-9]{4,9})(?![A-Za-z0-9])")
_GA_RE = re.compile(r"(?<![A-Za-z0-9-])((?:G|AW)-[A-Z0-9]{6,12})(?![A-Za-z0-9])")
_OTHER_NETWORKS = ("tiktok", "snap", "pinterest", "twitter", "google", "ttq", "kwai", "bigo", "linkedin")


def _decode(html: str) -> str:
    """Undo the JSON escaping platforms wrap their config in."""
    h = html
    for a, b in (("\\\\u0022", '"'), ("\\u0022", '"'), ('\\\\"', '"'), ('\\"', '"'),
                 ("&quot;", '"'), ("&#34;", '"'), ("\\/", "/"), ("&amp;", "&")):
        h = h.replace(a, b)
    return h


def extract(html: str) -> dict[str, list[str]]:
    """{kind: [ids]} found in a page. Kinds: fb, tt, gtm, ga."""
    h = _decode(html or "")
    fb: set[str] = set(_FBQ_RE.findall(h)) | set(_FB_IMG_RE.findall(h))
    tt: set[str] = set(_TTQ_RE.findall(h))
    for key, value in _KEY_RE.findall(h):
        k = key.lower()
        if "tiktok" in k or k.startswith("tt"):
            tt.update(_TT_ID_RE.findall(value))
        elif not any(n in k for n in _OTHER_NETWORKS):
            fb.update(_FB_NUM_RE.findall(value))
    out = {"fb": fb, "tt": tt, "gtm": set(_GTM_RE.findall(h)), "ga": set(_GA_RE.findall(h))}
    return {k: sorted(v) for k, v in out.items() if v}


def _read(url: str, timeout: float) -> dict:
    """{status: ok|blocked|error|not_found, pixels, detail} for one page."""
    try:
        parts = urlsplit(url)
        if parts.scheme not in ("http", "https") or not parts.netloc:
            return {"status": "error", "detail": "bad url", "pixels": {}}
        r = price_fetch._get(url, timeout, user_agent=USER_AGENT)
        if r.status_code in (403, 429, 503):
            return {"status": "blocked", "detail": f"HTTP {r.status_code}", "pixels": {}}
        if r.status_code >= 400:
            return {"status": "not_found" if r.status_code in (404, 410) else "error",
                    "detail": f"HTTP {r.status_code}", "pixels": {}}
        found = extract(r.text or "")
        # Cloudflare also puts a passive challenge script in normal pages:
        # it only means "blocked" when the page carries nothing else.
        low = (r.text or "")[:20000].lower()
        if not found and any(c in low for c in price_fetch._CHALLENGE):
            return {"status": "blocked", "detail": "bot check", "pixels": {}}
        return {"status": "ok", "detail": "", "pixels": found,
                "platform": store_filter.html_platform(r.text or "")}
    except Exception as e:  # noqa: BLE001 - timeouts, DNS, refused addresses
        return {"status": "error", "detail": type(e).__name__, "pixels": {}}


def scan_store(domain: str, urls: list[str], timeout: float = 15) -> dict:
    """Read up to two product pages of a store (from different Facebook
    pages when possible) plus its home page as a last resort.

    status: found | none | blocked | error. (``shared`` rows from an older
    rule stay in the table until read again; they never link.)
    """
    tried = [u for u in dict.fromkeys(urls) if u][:2] or [f"https://{domain}/"]
    reads = [(u, _read(u, timeout)) for u in tried]
    if not any(r["status"] == "ok" for _, r in reads):
        home = f"https://{domain}/"
        if home not in tried:
            reads.append((home, _read(home, timeout)))
    ok = [(u, r) for u, r in reads if r["status"] == "ok"]
    if not ok:
        first = reads[0][1]
        status = "blocked" if any(r["status"] == "blocked" for _, r in reads) else "error"
        return {"domain": domain, "status": status, "pixels": {}, "url": reads[0][0],
                "detail": first.get("detail", ""), "platform": ""}
    merged: dict[str, set] = {}
    for _, r in ok:
        for k, ids in r["pixels"].items():
            merged.setdefault(k, set()).update(ids)
    pixels = {k: sorted(v) for k, v in merged.items()}
    platform = next((r.get("platform") for _, r in ok if r.get("platform")), "")
    # Different pixels on two product pages are one merchant with a pixel per
    # product (checked on the live bank: every such store was a single
    # merchant). A pixel put on many stores is caught by PLATFORM_MAX instead.
    status = "found" if pixels else "none"
    return {"domain": domain, "status": status, "pixels": pixels, "url": ok[0][0], "detail": "",
            "platform": platform}


def scan_and_save(db, domain: str) -> dict:
    """Scan one store now and store the result (also used by the button)."""
    res = scan_store(domain, db.pixel_scan_urls(domain))
    # Platform from the page only when Settings allow it (the link's own platform always counts).
    html_on = str(db.get_settings().get("pixel_html_platform") or "true").lower() != "false"
    db.save_pixel_scan(domain, res["status"], res["pixels"], res.get("url", ""), res.get("detail", ""),
                       platform=res.get("platform", "") if html_on else "")
    return res


def scan_batch(db, limit: int = BATCH, workers: int = WORKERS) -> dict:
    """Scan the next stores that are due. Returns counts per status."""
    domains = db.pixel_scan_candidates(limit=limit)
    counts: dict[str, int] = {}
    if not domains:
        return counts
    try:
        comp = db.competitor_store_domains()   # once per batch, not per store
    except Exception:  # noqa: BLE001
        logger.exception("competitor stores failed")
        comp = {}
    with ThreadPoolExecutor(max_workers=min(workers, len(domains))) as ex:
        for res in ex.map(lambda d: _safe_scan(db, d, comp), domains):
            counts[res["status"]] = counts.get(res["status"], 0) + 1
    return counts


def _safe_scan(db, domain: str, comp: Optional[dict] = None) -> dict:
    try:
        res = scan_and_save(db, domain)
    except Exception as e:  # noqa: BLE001 - one bad store must not stop the batch
        logger.exception("pixel scan failed for %s", domain)
        res = {"domain": domain, "status": "error", "detail": type(e).__name__}
    try:
        if res.get("status") == "found" and comp:
            notify_new_store(db, domain, comp=comp)
    except Exception:  # noqa: BLE001
        logger.exception("pixel alert failed for %s", domain)
    return res


# ---------------------------------------------------------------- alerts
ALERTED_KEY = "pixel_alerted_domains"
FRESH_STORE_DAYS = 14


def notify_new_store(db, domain: str, send=None, comp: Optional[dict] = None) -> bool:
    """Telegram: a followed competitor opened a new store (same pixel).

    Sent once per new store, and only for stores first seen in our bank in
    the last ``FRESH_STORE_DAYS`` days, so the first full scan of old stores
    never floods the chat.
    """
    import json
    from datetime import datetime, timedelta, timezone

    comp = db.competitor_store_domains() if comp is None else comp
    if not comp or domain in comp:
        return False
    # Cheap checks first: most stores are old or share nothing with a competitor.
    first = db.store_first_seen(domain)
    if not first:
        return False
    try:
        first_dt = datetime.fromisoformat(str(first).replace("Z", "+00:00"))
        if first_dt.tzinfo is None:
            first_dt = first_dt.replace(tzinfo=timezone.utc)
    except ValueError:
        return False
    if datetime.now(timezone.utc) - first_dt > timedelta(days=FRESH_STORE_DAYS):
        return False
    if not (db.pixel_neighbors(domain) & set(comp)):
        return False
    net = db.pixel_network(domain)
    linked = [s for s in net["stores"] if s["domain"] != domain and s["domain"] in comp]
    if not linked:
        return False
    s = db.get_settings()
    try:
        done = json.loads(s.get(ALERTED_KEY) or "[]")
    except ValueError:
        done = []
    if domain in done:
        return False
    token = (s.get("telegram_token") or "").strip()
    chat = (s.get("telegram_chat_id") or "").strip()
    if not (token and chat):
        return False
    text = alert_text(domain, linked, comp, net)
    if send is None:
        from notify import _telegram_send as send
    ok = bool(send(token, chat, text))
    try:
        from notify import record_alert
        record_alert(db, "pixel", text, ok)
    except Exception:  # noqa: BLE001
        logger.exception("alert log failed")
    if ok:
        db.set_setting(ALERTED_KEY, json.dumps((done + [domain])[-500:]))
    return ok


def alert_text(domain: str, linked: list[dict], comp: dict, net: dict) -> str:
    import html
    from competitor_alerts import DASHBOARD_URL
    esc = lambda v: html.escape(str(v or ""))  # noqa: E731
    names = "، ".join(esc(comp[s["domain"]] or s["domain"]) for s in linked[:3])
    shared = [f"{KIND_LABELS.get(p['kind'], p['kind'])} {esc(p['pixel_id'])}" for p in net["pixels"]
              if not p.get("platform") and domain in p.get("domains", [])][:3]
    me = next((s for s in net["stores"] if s["domain"] == domain), {})
    lines = [f"🕸️ <b>المنافس {names} فتح متجراً جديداً</b>", "",
             f"🏪 المتجر الجديد: <b>{esc(domain)}</b>",
             f"📢 إعلاناته عندنا: <b>{int(me.get('ads') or 0)}</b> (نشط {int(me.get('active') or 0)})",
             "🔗 نفس البيكسل: " + ("، ".join(shared) or "—"),
             f"🧩 الشبكة كلها: {len(net['stores'])} متجر", "",
             f"📊 {DASHBOARD_URL}/?pixel_store={esc(domain)}"]
    return "\n".join(lines)[:4000]
