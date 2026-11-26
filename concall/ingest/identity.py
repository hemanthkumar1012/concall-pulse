"""One company key across NSE (symbol + ISIN) and BSE (scrip code).

ISIN alone is never trusted: a stock split re-issues it.
"""

from __future__ import annotations

import re
import threading

from ..config import Company
from ..models import Announcement

_SUFFIXES = {"limited", "ltd", "the", "co", "company", "corporation", "corp", "inc", "plc"}


def normalise_name(name: str | None) -> str:
    if not name:
        return ""
    s = name.lower().replace("&", " and ")
    s = re.sub(r"[^a-z0-9 ]+", " ", s)
    words = [w for w in s.split() if w not in _SUFFIXES]
    return " ".join(words)


class CompanyRegistry:
    def __init__(self, companies: list[Company]):
        self.companies = list(companies)
        self._by_key = {c.key: c for c in self.companies}
        self._by_symbol: dict[str, Company] = {}
        self._by_code: dict[str, Company] = {}
        self._by_isin: dict[str, Company] = {}
        self._by_name: dict[str, Company] = {}
        for c in self.companies:
            if c.nse_symbol:
                self._by_symbol[c.nse_symbol.upper()] = c
            if c.bse_code:
                self._by_code[str(c.bse_code)] = c
            if c.isin:
                self._by_isin[c.isin.upper()] = c
            for n in (c.name, *c.aliases):
                if normalise_name(n):
                    self._by_name[normalise_name(n)] = c
        self._learned: dict[str, str] = {}  # normalised name -> key (outside watch-list)
        self._lock = threading.Lock()

    def get(self, key: str) -> Company | None:
        return self._by_key.get(key.upper())

    def match(self, ann: Announcement) -> Company | None:
        if ann.nse_symbol and ann.nse_symbol.upper() in self._by_symbol:
            return self._by_symbol[ann.nse_symbol.upper()]
        if ann.bse_code and str(ann.bse_code) in self._by_code:
            return self._by_code[str(ann.bse_code)]
        if ann.isin and ann.isin.upper() in self._by_isin:
            return self._by_isin[ann.isin.upper()]
        name = normalise_name(ann.company_name)
        if name and name in self._by_name:
            return self._by_name[name]
        return None

    def company_key(self, ann: Announcement) -> str:
        company = self.match(ann)
        if company:
            return company.key
        name = normalise_name(ann.company_name)
        with self._lock:
            if ann.nse_symbol:
                key = ann.nse_symbol.upper()
                if name:
                    self._learned.setdefault(name, key)
                return key
            if ann.bse_code and f"code:{ann.bse_code}" in self._learned:
                return self._learned[f"code:{ann.bse_code}"]
            if name and name in self._learned:
                return self._learned[name]
        if ann.bse_code:
            return f"BSE{ann.bse_code}"
        return re.sub(r"[^A-Z0-9]+", "", (ann.company_name or "UNKNOWN").upper())[:24] or "UNKNOWN"

    def learn_identity(self, nse_symbol: str | None, bse_code: str | None, name: str | None) -> None:
        """Remember that an NSE symbol and a BSE scrip code are the same company (XBRL carries both)."""
        if not nse_symbol:
            return
        key = nse_symbol.upper()
        with self._lock:
            if name and normalise_name(name):
                self._learned.setdefault(normalise_name(name), key)
            if bse_code:
                self._learned.setdefault(f"code:{bse_code}", key)

    def learned_key_for_code(self, bse_code: str | None) -> str | None:
        if not bse_code:
            return None
        with self._lock:
            return self._learned.get(f"code:{bse_code}")

    def in_scope(self, ann: Announcement, scope: str) -> bool:
        return scope == "all" or self.match(ann) is not None

    def watchlist(self) -> list[Company]:
        return list(self.companies)
