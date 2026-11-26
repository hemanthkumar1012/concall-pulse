"""The checks that keep made-up facts out.

1. Quote check: the quote the model gives must line up with one place in the chunk
   (word 3-grams, aligned), so invented or stitched-together quotes fail.
2. Number check: every number in a claim must appear in its quote or right next to it.
   "1,23,456" == "123456", "18.50%" == "18.5", "twelve" == 12, "2027" also counts as "27".
"""

from __future__ import annotations

import re
from decimal import Decimal, InvalidOperation

_TOKEN = re.compile(r"[a-z0-9]+(?:\.[0-9]+)?")
_NUMBER = re.compile(r"(?<!\d)(?<!\d\.)(?<!\d,)(\d+(?:,\d{2,3})*(?:\.\d+)?)")
_NUMBER_WORDS = {
    "zero": 0, "one": 1, "two": 2, "three": 3, "four": 4, "five": 5, "six": 6, "seven": 7, "eight": 8,
    "nine": 9, "ten": 10, "eleven": 11, "twelve": 12, "thirteen": 13, "fourteen": 14, "fifteen": 15,
    "sixteen": 16, "seventeen": 17, "eighteen": 18, "nineteen": 19, "twenty": 20, "thirty": 30, "forty": 40,
    "fifty": 50, "sixty": 60, "seventy": 70, "eighty": 80, "ninety": 90, "hundred": 100,
    "first": 1, "second": 2, "third": 3, "fourth": 4, "fifth": 5, "single": 1, "double": 2,
    "once": 1, "twice": 2, "dozen": 12,
}

_QUOTES = str.maketrans({"‘": "'", "’": "'", "“": '"', "”": '"', "–": "-", "—": "-"})


def normalise(text: str) -> str:
    return (text or "").translate(_QUOTES).lower()


def tokens_with_spans(text: str) -> list[tuple[str, int, int]]:
    return [(m.group(0), m.start(), m.end()) for m in _TOKEN.finditer(normalise(text))]


class TextIndex:
    """3-gram index of a source text for fast, alignment-aware quote matching."""

    def __init__(self, text: str, k: int = 3):
        self.text = text
        self.k = k
        spans = tokens_with_spans(text)
        self.tokens = [t for t, _, _ in spans]
        self.spans = [(s, e) for _, s, e in spans]
        self.grams: dict[tuple[str, ...], list[int]] = {}
        for i in range(len(self.tokens) - k + 1):
            self.grams.setdefault(tuple(self.tokens[i : i + k]), []).append(i)
        self._numbers: set[str] | None = None

    def support(self, quote: str) -> tuple[float, int, int]:
        """Return (score 0..1, char_start, char_end) of the best aligned match."""
        q = [t for t, _, _ in tokens_with_spans(quote)]
        if not q or not self.tokens:
            return 0.0, 0, 0
        k = self.k
        if len(q) < k:
            for i in range(len(self.tokens) - len(q) + 1):
                if self.tokens[i : i + len(q)] == q:
                    return 1.0, self.spans[i][0], self.spans[i + len(q) - 1][1]
            return 0.0, 0, 0
        qgrams = [tuple(q[i : i + k]) for i in range(len(q) - k + 1)]
        pairs: list[tuple[int, int]] = []  # (offset, gram index)
        for gi, g in enumerate(qgrams):
            for pos in self.grams.get(g, ()):
                pairs.append((pos - gi, gi))
        if not pairs:
            return 0.0, 0, 0
        pairs.sort()
        best, best_offset = 0, pairs[0][0]
        window = max(3, len(q) // 8)  # allow a few inserted/missing words
        lo = 0
        seen: dict[int, int] = {}
        for hi in range(len(pairs)):
            seen[pairs[hi][1]] = seen.get(pairs[hi][1], 0) + 1
            while pairs[hi][0] - pairs[lo][0] > window:
                gi = pairs[lo][1]
                seen[gi] -= 1
                if not seen[gi]:
                    del seen[gi]
                lo += 1
            if len(seen) > best:
                best, best_offset = len(seen), pairs[lo][0]
        score = best / len(qgrams)
        start_tok = max(0, best_offset)
        end_tok = min(len(self.tokens) - 1, best_offset + len(q) - 1)
        return score, self.spans[start_tok][0], self.spans[end_tok][1]

    def numbers(self) -> set[str]:
        if self._numbers is None:
            self._numbers = numbers_in(self.text, include_words=True)
        return self._numbers

    def window(self, start: int, end: int, radius: int = 400) -> str:
        return self.text[max(0, start - radius) : end + radius]


def _norm_number(raw: str) -> str | None:
    try:
        value = Decimal(raw.replace(",", ""))
    except InvalidOperation:
        return None
    text = format(value.normalize(), "f")
    if "." in text:
        text = text.rstrip("0").rstrip(".")
    return text or "0"


def numbers_in(text: str, include_words: bool = False) -> set[str]:
    out: set[str] = set()
    for m in _NUMBER.finditer(text or ""):
        n = _norm_number(m.group(1))
        if n is None:
            continue
        out.add(n)
        if re.fullmatch(r"(19|20)\d\d", n):
            out.add(n[2:])  # 2027 -> 27 (FY27)
            out.add(str(int(n[2:])))
    if include_words:
        for word in _TOKEN.findall(normalise(text)):
            if word in _NUMBER_WORDS:
                out.add(str(_NUMBER_WORDS[word]))
    return out


def unsupported_numbers(claim_parts: list[str | None], allowed: set[str]) -> list[str]:
    missing: list[str] = []
    for part in claim_parts:
        for n in numbers_in(part or ""):
            if n not in allowed and n not in missing:
                missing.append(n)
    return missing
