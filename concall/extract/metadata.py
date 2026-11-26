"""Quarter, fiscal year, call date and company name from the transcript text.

Indian fiscal year: FY27 runs from April 2026 to March 2027; Q1 = Apr-Jun ... Q4 = Jan-Mar.
"""

from __future__ import annotations

import re
from collections import Counter
from datetime import date, datetime

_MONTHS = {m: i for i, m in enumerate(
    ["january", "february", "march", "april", "may", "june", "july", "august", "september",
     "october", "november", "december"], start=1)}
_MONTHS.update({k[:3]: v for k, v in list(_MONTHS.items())})
_MONTHS["sept"] = 9

_ORD = {"first": 1, "second": 2, "third": 3, "fourth": 4, "1st": 1, "2nd": 2, "3rd": 3, "4th": 4}

_Q_FY = re.compile(r"\bQ\s*([1-4])\s*[-' ]?\s*(?:of\s+)?F\.?\s*Y\.?\s*'?\s*(\d{2}(?:\d{2})?)(?:\s*[-/]\s*(\d{2,4}))?", re.I)
_FY_Q = re.compile(r"\bF\.?Y\.?\s*'?(\d{2}(?:\d{2})?)(?:\s*[-/]\s*(\d{2,4}))?\s*[-, ]\s*Q\s*([1-4])\b", re.I)
_ORD_Q = re.compile(
    r"\b(first|second|third|fourth|1st|2nd|3rd|4th)\s+quarter\s+(?:of\s+|for\s+|ended\s+)?(?:the\s+)?"
    r"(?:fiscal(?:\s+year)?|financial\s+year|f\.?y\.?)\s*'?(\d{2}(?:\d{2})?)(?:\s*[-/]\s*(\d{2,4}))?",
    re.I,
)
_QUARTER_ENDED = re.compile(
    r"quarter\s+(?:and\s+(?:half|nine\s+months)\s+(?:year\s+)?)?ended\s+(?:on\s+)?"
    r"(?:(\d{1,2})(?:st|nd|rd|th)?\s+([A-Za-z]+),?\s+(\d{4})|([A-Za-z]+)\s+(\d{1,2})(?:st|nd|rd|th)?,?\s+(\d{4}))",
    re.I,
)
_DATE_WORDS = re.compile(
    r"\b(?:(?:mon|tues|wednes|thurs|fri|satur|sun)day,?\s+)?"
    r"(?:(\d{1,2})(?:st|nd|rd|th)?\s+(?:of\s+)?([A-Za-z]{3,9})\.?,?\s+(\d{4})|([A-Za-z]{3,9})\.?\s+(\d{1,2})(?:st|nd|rd|th)?,?\s+(\d{4}))",
    re.I,
)
_DATE_NUM = re.compile(r"\b(\d{1,2})[./-](\d{1,2})[./-](\d{4})\b")
_HELD_ON = re.compile(r"(?:held|conducted|hosted|scheduled)\s+on\s+(.{0,60})", re.I)


def _fy_from_digits(first: str, second: str | None = None) -> int | None:
    """'27' -> 2027, '2027' -> 2027, ('2026', '27') -> 2027 (FY 2026-27)."""
    try:
        if second:
            s = int(second)
            return 2000 + s if s < 100 else s
        v = int(first)
        return 2000 + v if v < 100 else v
    except ValueError:
        return None


def _month(name: str | None) -> int | None:
    if not name:
        return None
    n = name.lower().strip(". ")
    return _MONTHS.get(n) or _MONTHS.get(n[:3])


def quarter_from_period_end(month: int, year: int) -> tuple[int, int] | None:
    """Quarter-end month -> (quarter, fiscal year). Mar 2027 -> (4, 2027); Sep 2026 -> (2, 2027)."""
    mapping = {6: 1, 9: 2, 12: 3, 3: 4}
    if month not in mapping:
        return None
    q = mapping[month]
    return q, (year if q == 4 else year + 1)


def quarter_from_call_date(d: date) -> tuple[int, int]:
    """The quarter whose results a call in month d.month most likely discusses."""
    m, y = d.month, d.year
    if m in (4, 5, 6):
        return 4, y
    if m in (7, 8, 9):
        return 1, y + 1
    if m in (10, 11, 12):
        return 2, y + 1
    return 3, y


def _label(q: int, fy: int) -> tuple[str, str, str]:
    return f"Q{q}", f"FY{fy % 100:02d}", f"Q{q} FY{fy % 100:02d}"


def infer_period(text: str, call_date: date | None = None, filed_at: datetime | None = None
                 ) -> tuple[str | None, str | None, str | None]:
    """Most-mentioned explicit quarter in the opening part of the call, else from dates."""
    window = text[: max(8000, len(text) // 4)]
    votes: Counter[tuple[int, int]] = Counter()
    for m in _Q_FY.finditer(window):
        fy = _fy_from_digits(m.group(2), m.group(3))
        if fy:
            votes[(int(m.group(1)), fy)] += 2
    for m in _FY_Q.finditer(window):
        fy = _fy_from_digits(m.group(1), m.group(2))
        if fy:
            votes[(int(m.group(3)), fy)] += 2
    for m in _ORD_Q.finditer(window):
        fy = _fy_from_digits(m.group(2), m.group(3))
        if fy:
            votes[(_ORD[m.group(1).lower()], fy)] += 2
    for m in _QUARTER_ENDED.finditer(window):
        if m.group(1):
            month, year = _month(m.group(2)), m.group(3)
        else:
            month, year = _month(m.group(4)), m.group(6)
        if month and year:
            res = quarter_from_period_end(month, int(year))
            if res:
                votes[res] += 3

    anchor = call_date or (filed_at.date() if filed_at else None)
    if votes:
        if anchor:
            # discard periods that are far in the future relative to the call
            plausible = {k: v for k, v in votes.items() if k[1] <= anchor.year + 1}
            votes = Counter(plausible) or votes
            expected = quarter_from_call_date(anchor)
            if expected in votes:
                votes[expected] += 1
        (q, fy), _ = votes.most_common(1)[0]
        return _label(q, fy)
    if anchor:
        return _label(*quarter_from_call_date(anchor))
    return None, None, None


def _parse_date_match(m: re.Match) -> date | None:
    try:
        if m.group(1):
            day, mon, year = int(m.group(1)), _month(m.group(2)), int(m.group(3))
        else:
            mon, day, year = _month(m.group(4)), int(m.group(5)), int(m.group(6))
        if not mon:
            return None
        return date(year, mon, day)
    except (ValueError, TypeError):
        return None


def infer_call_date(text: str, filed_at: datetime | None = None) -> date | None:
    """Date the call was held. Prefers 'held on <date>', then the first plausible date."""
    limit = filed_at.date() if filed_at else None
    candidates: list[date] = []
    for m in _HELD_ON.finditer(text):
        dm = _DATE_WORDS.search(m.group(1))
        if dm:
            d = _parse_date_match(dm)
            if d:
                candidates.insert(0, d)
    for m in _DATE_WORDS.finditer(text[:4000]):
        d = _parse_date_match(m)
        if d:
            candidates.append(d)
    for m in _DATE_NUM.finditer(text[:4000]):
        try:
            candidates.append(date(int(m.group(3)), int(m.group(2)), int(m.group(1))))
        except ValueError:
            continue
    for d in candidates:
        if limit is None or (d <= limit and (limit - d).days <= 40):
            return d
    return candidates[0] if candidates and limit is None else (filed_at.date() if filed_at else None)


_COMPANY = re.compile(r"\b([A-Z][A-Za-z&.\-]*(?:\s+[A-Z&][A-Za-z&.\-]*){0,5}\s+(?:Limited|Ltd\.?))", re.M)


def detect_company(head: str) -> str | None:
    names = [m.group(1).strip() for m in _COMPANY.finditer(head)]
    names = [n for n in names if not re.search(r"BSE|National Stock Exchange|Stock Exchange", n, re.I)]
    if not names:
        return None
    return Counter(names).most_common(1)[0][0]
