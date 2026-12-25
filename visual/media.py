# -*- coding: utf-8 -*-
"""Safe image fetching, validation, EXIF normalization, and thumbnailing (Task 3)."""
from __future__ import annotations

import io
import socket
import urllib.error
import urllib.parse
import urllib.request
import warnings

from PIL import Image, ImageOps

import url_guard

MAX_IMAGE_PIXELS = 40_000_000
MAX_REDIRECTS = 5
_CHUNK_SIZE = 65536
_META_CDN_SUFFIXES = ("fbcdn.net", "fbsbx.com", "cdninstagram.com", "facebook.com")


class ImageError(ValueError):
    """Typed image fetch/decode error carrying a stable machine code."""

    def __init__(self, code: str, message: str = "") -> None:
        super().__init__(message or code)
        self.code = code


class _LimitedRedirectHandler(urllib.request.HTTPRedirectHandler):
    max_redirections = MAX_REDIRECTS

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        parsed = urllib.parse.urlsplit(newurl)
        if parsed.scheme.lower() not in ("http", "https") or not parsed.hostname:
            raise url_guard.BlockedAddress("redirect scheme not allowed")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


_opener = urllib.request.OpenerDirector()
for _h in (
    url_guard._HTTPHandler(),
    url_guard._HTTPSHandler(),
    _LimitedRedirectHandler(),
    urllib.request.HTTPDefaultErrorHandler(),
    urllib.request.HTTPErrorProcessor(),
):
    _opener.add_handler(_h)


def _open_public_limited(req: urllib.request.Request, timeout: float):
    return _opener.open(req, timeout=timeout)


def _is_meta_cdn(url: str) -> bool:
    host = (urllib.parse.urlsplit(url).hostname or "").lower()
    return any(host == s or host.endswith("." + s) for s in _META_CDN_SUFFIXES)


def has_image_magic(data: bytes) -> bool:
    """Verify real image file signature (JPEG, PNG, WEBP, GIF)."""
    if len(data) < 12:
        return False
    if data.startswith(b"\xff\xd8\xff"):
        return True
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return True
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return True
    if data.startswith((b"GIF87a", b"GIF89a")):
        return True
    return False


def fetch_image_bytes(
    url: str,
    max_bytes: int = 8_000_000,
    timeout: float = 10.0,
) -> bytes:
    """Fetch public HTTP(S) image bytes with SSRF guard, redirect cap, and byte limit."""
    url = str(url or "").strip()
    parsed = urllib.parse.urlsplit(url)
    if parsed.scheme.lower() not in ("http", "https") or not parsed.hostname:
        raise ImageError("blocked_url", "Only public http/https URLs are allowed")

    req = urllib.request.Request(
        url,
        headers={
            "User-Agent": "Mozilla/5.0 (compatible; AdsCloudVisual/1.0)",
            "Accept": "image/avif,image/webp,image/apng,image/*,*/*;q=0.8",
        },
    )
    try:
        resp = _open_public_limited(req, timeout=timeout)
    except url_guard.BlockedAddress as exc:
        raise ImageError("blocked_url", str(exc)) from exc
    except urllib.error.HTTPError as exc:
        code = int(exc.code or 0)
        final_url = getattr(exc, "url", "") or url
        if code in (404, 410) or (code == 403 and (_is_meta_cdn(url) or _is_meta_cdn(final_url))):
            raise ImageError("expired_link", f"HTTP {code}") from exc
        raise ImageError("fetch_failed", f"HTTP {code}") from exc
    except (socket.timeout, TimeoutError) as exc:
        raise ImageError("timeout", str(exc)) from exc
    except urllib.error.URLError as exc:
        reason = exc.reason
        if isinstance(reason, url_guard.BlockedAddress):
            raise ImageError("blocked_url", str(reason)) from exc
        if isinstance(reason, (socket.timeout, TimeoutError)):
            raise ImageError("timeout", str(reason)) from exc
        raise ImageError("fetch_failed", str(reason)) from exc
    except OSError as exc:
        raise ImageError("fetch_failed", str(exc)) from exc

    try:
        cl = resp.headers.get("Content-Length") if resp.headers else None
        if cl and cl.isdigit() and int(cl) > max_bytes:
            raise ImageError("too_large", f"Content-Length {cl} exceeds {max_bytes}")
        buf = bytearray()
        while True:
            chunk = resp.read(_CHUNK_SIZE)
            if not chunk:
                break
            buf.extend(chunk)
            if len(buf) > max_bytes:
                raise ImageError("too_large", f"Response exceeded {max_bytes} bytes")
        return bytes(buf)
    except ImageError:
        raise
    except (socket.timeout, TimeoutError) as exc:
        raise ImageError("timeout", str(exc)) from exc
    except OSError as exc:
        raise ImageError("fetch_failed", str(exc)) from exc
    finally:
        try:
            resp.close()
        except Exception:
            pass


def decode_image(data: bytes, max_bytes: int = 8_000_000) -> Image.Image:
    """Validate signature/size/pixels, apply EXIF orientation, flatten alpha on white RGB."""
    if not isinstance(data, (bytes, bytearray)) or len(data) == 0:
        raise ImageError("invalid_image", "Empty image payload")
    if len(data) > max_bytes:
        raise ImageError("too_large", f"Image size {len(data)} exceeds {max_bytes}")
    if not has_image_magic(bytes(data[:16])):
        raise ImageError("invalid_image", "Unsupported or non-image file signature")

    prev_limit = Image.MAX_IMAGE_PIXELS
    Image.MAX_IMAGE_PIXELS = MAX_IMAGE_PIXELS
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("error", Image.DecompressionBombWarning)
            with io.BytesIO(data) as bio, Image.open(bio) as opened:
                opened.load()
                transposed = ImageOps.exif_transpose(opened)
                try:
                    if transposed.mode in ("RGBA", "LA", "PA") or (
                        transposed.mode == "P" and "transparency" in transposed.info
                    ):
                        rgba = transposed.convert("RGBA")
                        try:
                            bg = Image.new("RGB", rgba.size, (255, 255, 255))
                            bg.paste(rgba, mask=rgba.split()[-1])
                            return bg
                        finally:
                            rgba.close()
                    return transposed.convert("RGB")
                finally:
                    if transposed is not opened:
                        transposed.close()
    except ImageError:
        raise
    except (Image.DecompressionBombError, Image.DecompressionBombWarning) as exc:
        raise ImageError("invalid_image", f"Decompression bomb rejected: {exc}") from exc
    except Exception as exc:
        raise ImageError("invalid_image", f"Failed to decode image: {exc}") from exc
    finally:
        Image.MAX_IMAGE_PIXELS = prev_limit


def make_thumb(img: Image.Image, max_side: int = 384, quality: int = 80) -> bytes:
    """Create an RGB JPEG thumbnail with longest side <= max_side (default 384px q80)."""
    copy = img.copy()
    try:
        if copy.mode != "RGB":
            converted = copy.convert("RGB")
            copy.close()
            copy = converted
        copy.thumbnail((int(max_side), int(max_side)), Image.Resampling.LANCZOS)
        with io.BytesIO() as buf:
            copy.save(buf, format="JPEG", quality=int(quality), optimize=True)
            return buf.getvalue()
    finally:
        copy.close()
