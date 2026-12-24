# -*- coding: utf-8 -*-
"""Cryptographic and perceptual image hashing (Task 3)."""
from __future__ import annotations

import hashlib
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from PIL import Image

_MASK64 = 0xFFFFFFFFFFFFFFFF
_SIGN64 = 1 << 63
_MOD64 = 1 << 64


def sha256_bytes(data: bytes) -> str:
    """Hex SHA-256 digest of raw image bytes."""
    return hashlib.sha256(data).hexdigest()


def phash64(img: "Image.Image") -> int:
    """64-bit perceptual hash stored as signed int64 (fits SQL BIGINT)."""
    import imagehash

    h = imagehash.phash(img, hash_size=8)
    val = int(str(h), 16) & _MASK64
    return val - _MOD64 if val >= _SIGN64 else val


def hamming(a: int, b: int) -> int:
    """Bit-exact 64-bit Hamming distance, safe for signed negative int64."""
    return ((int(a) ^ int(b)) & _MASK64).bit_count()
