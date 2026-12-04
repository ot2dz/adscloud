# -*- coding: utf-8 -*-
"""Store-domain extraction and platform detection.

Only genuine e-commerce / website links count as a "store". Messaging apps,
social networks, app stores, link-in-bio pages and URL shorteners are rejected.
"""
from __future__ import annotations

import re as _re
from typing import Optional
from urllib.parse import urlparse

# Hosts (and their subdomains) that are NEVER a store.
_NON_STORE_HOSTS = {
    # messaging / chat
    "wa.me", "whatsapp.com", "whatsapp.net", "whatsapp.link", "wa.link",
    "chat.whatsapp.com", "m.me", "messenger.com", "fb.com", "facebook.com",
    "fb.me", "fb.watch", "facebook.net", "t.me", "telegram.me", "telegram.org",
    "telegram.dog", "discord.gg", "discord.com", "viber.com", "line.me",
    "snapchat.com", "wechat.com",
    # social
    "instagram.com", "threads.net", "tiktok.com", "twitter.com", "x.com",
    "linkedin.com", "pinterest.com", "reddit.com", "tumblr.com", "vk.com",
    # video / audio
    "youtube.com", "youtu.be", "vimeo.com", "spotify.com", "soundcloud.com",
    # app stores
    "play.google.com", "apps.apple.com", "itunes.apple.com",
    "appgallery.huawei.com", "aptoide.com", "apkpure.com", "apkcombo.com",
    "apkmirror.com", "uptodown.com",
    # link-in-bio / URL shorteners
    "linktr.ee", "linktree", "beacons.ai", "bio.link", "taplink.cc",
    "milkshake.app", "bit.ly", "tinyurl.com", "goo.gl", "t.co", "shorturl.at",
    "cutt.ly", "rb.gy", "is.gd", "rebrand.ly", "s.id", "ow.ly", "buff.ly",
    "adf.ly",
    # google / misc hosting
    "google.com", "googleusercontent.com", "gstatic.com", "g.co",
    "maps.app.goo.gl", "g.page", "forms.gle", "docs.google.com",
    "sites.google.com", "blogspot.com", "wordpress.com", "medium.com",
    "wixsite.com", "gmail.com",
}

# Non-web schemes that are never a store.
_BAD_SCHEMES = {"mailto", "tel", "sms", "javascript", "intent", "market", "fb", "whatsapp"}

# Large global marketplaces: their ads are purged and never stored again.
# An entry ending with "." matches every TLD and subdomain (amazon., ebay.).
BIG_MARKETPLACES = (
    "alibaba.com", "temu.com", "aliexpress.com", "amazon.", "shein.com",
    "ebay.", "wish.com", "banggood.com", "dhgate.com", "made-in-china.com",
    "joom.com",
)


def is_big_marketplace(domain: str, extra: Optional[list] = None) -> bool:
    """True when the host belongs to a big marketplace (or an extra entry)."""
    d = (domain or "").strip().lower().lstrip(".")
    if not d:
        return False
    for raw in list(extra or []) + list(BIG_MARKETPLACES):
        b = str(raw or "").strip().lower().lstrip(".")
        if not b:
            continue
        if b.endswith("."):
            base = b[:-1]
            if d == base or d.startswith(b) or ("." + b) in ("." + d):
                return True
        elif d == b or d.endswith("." + b):
            return True
    return False


# Drama / short-video / web-novel apps: a word at the start of a host label
# (fb.netshort.com, m.mydramawave.com, w2a.reelshort.com, hotsdrama.com …).
_DRAMA_HOST = _re.compile(
    r"(?:^|[.\-0-9])[a-z]{0,6}?(drama|reels?|shorts?|novels?|episodes?|stor(?:y|ies))", _re.I)
# Unambiguous drama words in the brand itself ("reel"/"story" also appear in
# store names such as dareeliterie.online, so they are left out here).
_DRAMA_BRAND = _re.compile(r"drama|short|novel|episode", _re.I)
_DRAMA_TEXT = _re.compile(r"مدبلج|دراما|مسلسل|بقية القصة|episode|drama", _re.I)
_SHOP_CTAS = {"SHOP_NOW", "BUY_NOW", "ORDER_NOW", "GET_OFFER"}
# Country TLDs of other markets: never an Algerian store.
_FOREIGN_TLD = _re.compile(
    r"\.(?:in|ma|tn|eg|sa|ae|pk|ph|id|ng|tr|br|qa|kw|jo|iq|om|bh|co\.uk|us)$", _re.I)
# SQL LIKE prefilters matching every host the two rules above could flag.
JUNK_LIKE_PATTERNS = (
    ["%drama%", "%reel%", "%short%", "%novel%", "%episode%", "%story%", "%stories%"]
    + ["%." + t for t in ("in", "ma", "tn", "eg", "sa", "ae", "pk", "ph", "id", "ng", "tr",
                          "br", "qa", "kw", "jo", "iq", "om", "bh", "co.uk", "us")])


# Arabic-only bank: an ad whose letters are (almost) all Latin is French /
# English / Latin-script Darija. Mixed ads with real Arabic text stay, and an
# ad without any text cannot be judged, so it stays too.
ARABIC_MIN_RATIO = 0.15
_AR_LETTER = _re.compile(r"[\u0600-\u06FF\u0750-\u077F\uFB50-\uFDFF\uFE70-\uFEFF]")
_LATIN_LETTER = _re.compile(r"[A-Za-z\u00C0-\u024F]")


def is_non_arabic(text: str) -> bool:
    t = text or ""
    ar = len(_AR_LETTER.findall(t))
    la = len(_LATIN_LETTER.findall(t))
    if ar + la == 0:
        return False
    return ar / (ar + la) < ARABIC_MIN_RATIO


def junk_reason(domain: str, cta: str = "", body: str = "") -> str:
    """Why an ad is not an Algerian store ad ("" = keep it).

    A drama word in the brand itself (reelshort.com, hotsdrama.com) is always
    junk, whatever the button says. Elsewhere in the host it is only junk when
    the ad is not selling (watch / download CTA) or its text talks about
    drama: stores such as urstory.a.ayor.ai (SHOP_NOW) stay.
    """
    d = (domain or "").strip().lower()
    if not d:
        return ""
    if _FOREIGN_TLD.search(d):
        return "foreign"
    if _DRAMA_HOST.search(d):
        labels = d.split(".")
        brand = labels[-2] if len(labels) >= 2 else d
        if _DRAMA_BRAND.search(brand) or (cta or "").strip().upper() not in _SHOP_CTAS \
                or _DRAMA_TEXT.search(body or ""):
            return "drama"
    return ""


def host_of(url: str) -> str:
    """Return the bare lowercase host of a URL (no scheme, no www, no port)."""
    if not url or not isinstance(url, str):
        return ""
    u = url.strip()
    if not u:
        return ""
    # Reject non-web schemes early.
    if ":" in u.split("//", 1)[0] and "://" not in u:
        scheme = u.split(":", 1)[0].lower()
        if scheme in _BAD_SCHEMES:
            return ""
    if "://" not in u:
        u = "https://" + u
    try:
        parsed = urlparse(u)
    except Exception:
        return ""
    if parsed.scheme.lower() not in ("http", "https"):
        return ""
    netloc = parsed.netloc.lower().split("@")[-1].split(":")[0]
    if netloc.startswith("www."):
        netloc = netloc[4:]
    return netloc


def is_store_domain(domain: str) -> bool:
    """True when *domain* is a real store/site host (not messaging/social/app-store)."""
    d = (domain or "").strip().lower().lstrip(".")
    if "." not in d or len(d) < 4:
        return False
    for bad in _NON_STORE_HOSTS:
        if d == bad or d.endswith("." + bad):
            return False
    return True


# Hosted store platforms by their domain. A host belongs to a platform when it
# IS one of these roots or ends with ".<root>". The name is what the platform
# filter shows.
PLATFORM_ROOTS = (
    ("YouCan", ("youcan.shop", "youcan.store")),
    ("Shopify", ("myshopify.com", "shopify.com")),
    ("LightFunnels", ("lightfunnels.com", "mylightfunnels.com")),
    ("Ecomsite", ("myecomsite.net",)),
    ("Orderlek", ("myorderlek.com",)),
    ("Storeino", ("storeino.com",)),
    ("EcomManager", ("ecomanager.dz",)),
    ("Ecwid", ("ecwid.com",)),
    ("Zid", ("zid.store",)),
    ("Wix", ("wixsite.com",)),
)
# Platforms whose domain is not fixed (same hosts the browser extension uses).
PLATFORM_HOST_PATTERNS = (
    ("Foorweb", _re.compile(r"(^|\.)foorweb\.(store|shop|app|com)$")),
    ("FlexDZ", _re.compile(r"(^|\.)flexdz\.(com|app|shop|store)$")),
)


# Platform signatures found in a store's page (same rules as the browser
# extension's ADRA_PLATFORM_RULES). Checked in order; the first match wins.
HTML_PLATFORM_RULES = (
    ("Shopify", (
        r"\bShopify\.theme\b", r"cdn\.shopify\.com", r"shopify-section", r"x-shopify-",
        r"shopify_pay", r"shopify-features", r"shopifycloud", r"window\.Shopify", r"myshopify\.com",
    )),
    ("Foorweb", (
        r"foorweb", r"cdn\.foorweb", r"foorweb\.(?:store|shop|app|com)", r"foorweb-app",
        r"foorweb-store", r"foorweb-backend", r"\"googleSheetName\"\s*:\s*\"foorweb\"",
        r"\"title\"\s*:\s*\"Foorweb",
    )),
    ("YouCan", (
        r"youcan", r"cdn\.youcan", r"youcan\.shop", r"youcan\.store", r"youcan\.app",
        r"youcan-pay", r"youcanjs",
    )),
    # LightFunnels: custom-domain stores (e.g. bxrrt.com). Checked on a live product
    # page and on the platform's own "set a default funnel" page: all four present.
    ("LightFunnels", (
        r'id="lfTracking"', r'id="portalForBuilder"', r"lf-f-img", r"/lf-fonts/",
    )),
    ("FlexDZ", (
        r"flexdz", r"cdn\.flexdz", r"flexdz\.(?:com|app|shop|store)", r"flex-dz", r"flexdz-store",
    )),
)
_HTML_PLATFORM_RES = tuple(
    (name, _re.compile("|".join(f"(?:{p})" for p in pats), _re.IGNORECASE))
    for name, pats in HTML_PLATFORM_RULES
)


def html_platform(html: str) -> str:
    """Platform name found in a store page's HTML ("" when no signature matches)."""
    if not html:
        return ""
    for name, rx in _HTML_PLATFORM_RES:
        if rx.search(html):
            return name
    return ""


def platform_of(host: str, url: str = "") -> str:
    """Platform name for a store host ("Custom Domain" when none is known)."""
    h = (host or "").lower()
    for name, roots in PLATFORM_ROOTS:
        if any(h == r or h.endswith("." + r) for r in roots):
            return name
    for name, rx in PLATFORM_HOST_PATTERNS:
        if rx.search(h):
            return name
    low = (url or "").lower()
    if "shopify" in low:
        return "Shopify"
    if "woocommerce" in low:
        return "WooCommerce"
    return "Custom Domain"


def extract_store_domain(url: str) -> tuple[Optional[str], Optional[str]]:
    """Return (clean_domain, platform) for a store URL, else (None, None)."""
    host = host_of(url)
    if not host or not is_store_domain(host):
        return None, None
    return host, platform_of(host, url)


# Query parameters that only track the click, never identify the product.
_TRACKING_PARAMS = ("utm_", "fbclid", "gclid", "ttclid", "ref", "source", "campaign",
                    "ad_id", "adset", "fbc", "fbp", "mc_", "_ga")


def product_key(page_id: str, link_url: str, body: str = "", store_domain: str = "") -> str:
    """Stable key for "the same product from the same advertiser".

    Ads of one advertiser pointing to the same product page (host + path,
    tracking parameters dropped) share a key. When the link is only the store
    homepage, the ad text tells products apart instead.
    """
    import hashlib
    from urllib.parse import parse_qsl, unquote, urlsplit

    owner = str(page_id or "").strip() or (store_domain or "").strip().lower() or "?"
    path = ""
    host = ""
    query = ""
    try:
        parts = urlsplit((link_url or "").strip())
        host = parts.netloc.lower().split("@")[-1].split(":")[0]
        if host.startswith("www."):
            host = host[4:]
        path = unquote(parts.path or "").rstrip("/").lower()
        kept = sorted((k.lower(), v) for k, v in parse_qsl(parts.query, keep_blank_values=False)
                      if not k.lower().startswith(_TRACKING_PARAMS))
        query = "&".join(f"{k}={v}" for k, v in kept)
    except Exception:
        pass
    if host and (path or query):
        return f"{owner}|u:{host}{path}{('?' + query) if query else ''}"
    # Homepage link (or no link): fall back to the ad text.
    text = " ".join((body or "").split())[:200].lower()
    digest = hashlib.sha1(text.encode("utf-8")).hexdigest()[:16]
    return f"{owner}|t:{host}:{digest}"
