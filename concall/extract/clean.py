"""Cleaning: repeated headers/footers, page numbers, the cover letter, and wrapped lines."""

from __future__ import annotations

import re
import unicodedata
from collections import Counter
from statistics import median

_PAGE_NUMBER = re.compile(
    r"^\s*(?:page\s*(?:no\.?\s*)?)?[-–(]?\s*\d{1,3}\s*[-–)]?\s*(?:(?:of|/)\s*\d{1,3})?\s*$", re.I
)
_PUNCT = re.compile(r"[^\w#]+")
_SPEAKER_START = re.compile(r"^(?:mr\.?|ms\.?|mrs\.?|dr\.?|shri|smt\.?)?\s*[A-Z][\w.'\-]*(?:\s+[A-Z&][\w.'\-]*){0,5}\s*:\s")

# strong markers that the call itself has started (not just mentioned in a letter)
_TRANSCRIPT_START = re.compile(
    r"ladies and gentlemen|moderator\s*:|operator\s*:|^\s*(?:company\s+)?participants\s*:?\s*$|"
    r"^\s*management\s*:|good (?:morning|afternoon|evening|day)(?:,)?\s+(?:and\s+welcome|everyone|ladies|all)|"
    r"welcome to the [^.]{0,80}(?:call|conference)",
    re.I | re.M,
)
_COVER_LETTER = re.compile(
    r"bse limited|national stock exchange|listing department|dear sir|dear madam|"
    r"\bsub(?:ject)?\s*[:\-]|scrip code|symbol\s*[:\-]|corporate relationship|"
    r"phiroze jeejeebhoy|bandra[- ]kurla|regulation 30",
    re.I,
)

_REPLACEMENTS = {
    "‘": "'", "’": "'", "‚": "'", "‛": "'",
    "“": '"', "”": '"', "„": '"',
    "–": "-", "—": "-", "−": "-",
    " ": " ", " ": " ", " ": " ",
    "•": "-", "●": "-", "·": "-",
    "​": "", "‌": "", "‍": "", "﻿": "",
}


def normalise_unicode(text: str) -> str:
    text = unicodedata.normalize("NFKC", text)
    for src, dst in _REPLACEMENTS.items():
        text = text.replace(src, dst)
    text = "".join(ch for ch in text if ch == "\n" or ch == "\t" or unicodedata.category(ch)[0] != "C")
    return re.sub(r"[ \t]+", " ", text).strip()


def _signature(line: str) -> str:
    s = re.sub(r"\d", "#", line.lower())
    s = _PUNCT.sub(" ", s)
    return " ".join(s.split())


def find_boilerplate(pages: list[list[str]], edge: int = 4, min_ratio: float = 0.4) -> set[str]:
    """Lines near the top/bottom of pages that repeat on many pages (headers/footers)."""
    n = len(pages)
    if n < 3:
        return set()
    counts: Counter[str] = Counter()
    for lines in pages:
        sigs = {_signature(x) for x in lines[:edge] + lines[-edge:] if x.strip()}
        counts.update(s for s in sigs if s)
    threshold = max(2 if n <= 5 else 3, int(min_ratio * n + 0.5))
    return {s for s, c in counts.items() if c >= threshold and len(s) <= 160}


def clean_pages(pages: list[list[str]]) -> tuple[list[list[str]], int]:
    boiler = find_boilerplate(pages)
    removed = 0
    out: list[list[str]] = []
    for lines in pages:
        kept: list[str] = []
        for i, line in enumerate(lines):
            near_edge = i < 4 or i >= len(lines) - 4
            if _PAGE_NUMBER.match(line):
                removed += 1
                continue
            if near_edge and _signature(line) in boiler:
                removed += 1
                continue
            kept.append(line)
        out.append(kept)
    return out, removed


def strip_cover(pages: list[list[str]]) -> tuple[list[list[str]], list[int]]:
    """Drop the covering letter to the exchanges that precedes most transcripts."""
    start = None
    for i, lines in enumerate(pages[:4]):
        if _TRANSCRIPT_START.search("\n".join(lines)):
            start = i
            break
    if not start:
        return pages, []
    cover = [i for i in range(start) if _COVER_LETTER.search(" ".join(pages[i]))]
    if len(cover) != start:  # pages before the start are not all letter-like; keep everything
        return pages, []
    return pages[start:], cover


def reflow(lines: list[str]) -> str:
    """Join wrapped lines into paragraphs; every speaker turn starts on a new line."""
    lines = [x.strip() for x in lines if x.strip()]
    if not lines:
        return ""
    typical = median(len(x) for x in lines)
    paragraphs: list[str] = []
    current = ""
    previous = ""
    for line in lines:
        if not current:
            current = previous = line
            continue
        starts_speaker = bool(_SPEAKER_START.match(line))
        ends_sentence = previous.rstrip().endswith((".", "?", "!", ":", '"'))
        short_line = len(previous) < 0.6 * typical
        if starts_speaker or (ends_sentence and short_line and line[:1].isupper()):
            paragraphs.append(current)
            current = line
        elif current.endswith("-") and line[:1].islower():
            # "infra-/structure" -> "infrastructure", but "year-on-/year" and "mid-/term" keep their hyphen
            fragment = current.rsplit(" ", 1)[-1][:-1]
            current = current + line if "-" in fragment or len(fragment) <= 3 else current[:-1] + line
        else:
            current = f"{current} {line}"
        previous = line
    paragraphs.append(current)
    return "\n".join(p.strip() for p in paragraphs if p.strip())
