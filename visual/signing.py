# -*- coding: utf-8 -*-
"""Short-lived HMAC-SHA256 signing for protected /visual/thumb/<media_id> URLs."""
from __future__ import annotations

import hashlib
import hmac
import time


def sign_thumb_url(
    media_id: int,
    *,
    secret: str,
    ttl_sec: int = 3600,
    base_url: str = "",
    now: int | None = None,
) -> str:
    """Create a short-lived HMAC-SHA256 signed thumbnail URL for a numeric media_id."""
    sec = str(secret or "").strip()
    if len(sec) < 32:
        raise ValueError("VISUAL_THUMB_SIGNING_KEY must be at least 32 characters")
    mid = int(media_id)
    if mid <= 0:
        raise ValueError("media_id must be a positive integer")
    exp = int(time.time() if now is None else now) + max(60, int(ttl_sec))
    sig = hmac.new(
        sec.encode("utf-8"),
        f"{mid}:{exp}".encode("utf-8"),
        hashlib.sha256,
    ).hexdigest()
    prefix = str(base_url or "").rstrip("/")
    return f"{prefix}/visual/thumb/{mid}?exp={exp}&sig={sig}"


def verify_thumb_sig(
    media_id: int,
    exp: str | int,
    sig: str,
    *,
    secret: str,
    now: int | None = None,
) -> bool:
    """Verify expiration and HMAC-SHA256 signature in constant time."""
    sec = str(secret or "").strip()
    if len(sec) < 32 or not sig:
        return False
    try:
        mid = int(media_id)
        exp_i = int(exp)
    except (TypeError, ValueError):
        return False
    if mid <= 0:
        return False
    cur = int(time.time() if now is None else now)
    if exp_i < cur:
        return False
    expected = hmac.new(
        sec.encode("utf-8"),
        f"{mid}:{exp_i}".encode("utf-8"),
        hashlib.sha256,
    ).hexdigest()
    return hmac.compare_digest(expected, str(sig).strip())
