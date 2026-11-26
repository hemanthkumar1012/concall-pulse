"""De-duplication: SHA-256 for identical files, SimHash + Jaccard for the same text with different bytes
(the other exchange's stamp, a re-signed copy).
"""

from __future__ import annotations

import hashlib
import re

_WORD = re.compile(r"[a-z0-9]+")


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _shingles(text: str, k: int = 4) -> list[str]:
    words = _WORD.findall(text.lower())
    if len(words) < k:
        return [" ".join(words)] if words else []
    return [" ".join(words[i : i + k]) for i in range(len(words) - k + 1)]


def simhash64(text: str) -> int:
    """64-bit SimHash over 4-word shingles."""
    vector = [0] * 64
    shingles = _shingles(text)
    if not shingles:
        return 0
    for sh in shingles:
        h = int.from_bytes(hashlib.blake2b(sh.encode("utf-8"), digest_size=8).digest(), "big")
        for bit in range(64):
            vector[bit] += 1 if (h >> bit) & 1 else -1
    value = 0
    for bit in range(64):
        if vector[bit] > 0:
            value |= 1 << bit
    return value


def hamming(a: int, b: int) -> int:
    return bin(a ^ b).count("1")


def similarity(a: int, b: int) -> float:
    return 1.0 - hamming(a, b) / 64.0


def jaccard(a: str, b: str, k: int = 5) -> float:
    """Exact shingle Jaccard; used to confirm a SimHash hit."""
    sa, sb = set(_shingles(a, k)), set(_shingles(b, k))
    if not sa or not sb:
        return 0.0
    return len(sa & sb) / len(sa | sb)
