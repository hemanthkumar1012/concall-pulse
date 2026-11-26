"""NSE announcements client.

Uses the same endpoints the NSE website calls:
  /api/corporate-announcements?index=equities&from_date=dd-mm-yyyy&to_date=..[&symbol=]
  /api/XBRL-announcements?index=equities&type=analyst&from_date=..&to_date=..
PDFs live on nsearchives.nseindia.com.
"""

from __future__ import annotations

import hashlib
import logging
from datetime import date
from typing import Any

from ..config import Settings
from ..errors import HttpError
from ..models import Announcement
from ..timeutil import parse_any_datetime
from .http import CircuitOpen, HttpClient, pdf_validator

log = logging.getLogger(__name__)

ANNOUNCEMENTS_PAGE = "/companies-listing/corporate-filings-announcements"
NSE_DATE = "%d-%m-%Y"


def _clean(value: Any) -> str:
    if value is None:
        return ""
    s = str(value).strip()
    return "" if s in {"-", "null", "None"} else s


class NSEClient:
    SOURCE = "NSE"

    def __init__(self, settings: Settings, http: HttpClient | None = None):
        self.settings = settings
        self.bases = list(settings.nse_base_urls) or ["https://www.nseindia.com"]
        self._base_idx = 0
        self.http = http or HttpClient(
            "nse",
            headers=self._headers(self.base),
            rps=settings.nse_rps,
            timeout=settings.http_timeout,
            max_retries=settings.http_max_retries,
            warmup_urls=self._warmup_urls(self.base),
        )

    # --- plumbing ---
    @property
    def base(self) -> str:
        return self.bases[self._base_idx].rstrip("/")

    def _headers(self, base: str) -> dict[str, str]:
        return {
            "User-Agent": self.settings.user_agent,
            "Accept": "application/json, text/plain, */*",
            "Accept-Language": "en-US,en;q=0.9,en-IN;q=0.8",
            "Referer": base + ANNOUNCEMENTS_PAGE,
            "X-Requested-With": "XMLHttpRequest",
        }

    @staticmethod
    def _warmup_urls(base: str) -> list[str]:
        return [base + "/", base + ANNOUNCEMENTS_PAGE]

    def _switch_base(self) -> bool:
        if len(self.bases) < 2:
            return False
        self._base_idx = (self._base_idx + 1) % len(self.bases)
        self.http.headers = self._headers(self.base)
        self.http.warmup_urls = self._warmup_urls(self.base)
        self.http.reset_session()
        log.warning("NSE: failing over to %s", self.base)
        return True

    def _api(self, path: str, params: dict[str, Any]) -> Any:
        tried = 0
        while True:
            try:
                return self.http.get_json(self.base + path, params=params)
            except CircuitOpen:
                raise  # the breaker covers every base URL; switching would not help
            except HttpError as exc:
                tried += 1
                if not exc.retryable or tried >= len(self.bases) or not self._switch_base():
                    raise

    # --- endpoints ---
    def announcements(
        self,
        from_date: date | None = None,
        to_date: date | None = None,
        symbol: str | None = None,
        index: str = "equities",
    ) -> list[dict]:
        params: dict[str, Any] = {"index": index}
        if symbol:
            params["symbol"] = symbol.upper()
        if from_date or to_date:
            params["from_date"] = (from_date or to_date).strftime(NSE_DATE)  # type: ignore[union-attr]
            params["to_date"] = (to_date or from_date).strftime(NSE_DATE)  # type: ignore[union-attr]
        data = self._api("/api/corporate-announcements", params)
        if isinstance(data, dict):
            data = data.get("data") or data.get("rows") or []
        return [r for r in data if isinstance(r, dict)]

    def xbrl_announcements(self, from_date: date, to_date: date, type_: str = "analyst") -> list[dict]:
        params = {
            "index": "equities",
            "from_date": from_date.strftime(NSE_DATE),
            "to_date": to_date.strftime(NSE_DATE),
            "type": type_,
        }
        data = self._api("/api/XBRL-announcements", params)
        if isinstance(data, dict):
            data = data.get("data") or data.get("rows") or []
        return [r for r in data if isinstance(r, dict)]

    def fetch_bytes(self, url: str) -> bytes:
        return self.http.get_bytes(url, headers={"Accept": "*/*", "Referer": self.base + "/"})

    def download(self, url: str, expected_size: int | None = None) -> bytes:
        return self.http.get_bytes(
            url,
            headers={"Accept": "application/pdf,*/*", "Referer": self.base + ANNOUNCEMENTS_PAGE},
            validate=pdf_validator(expected_size),
        )

    def health(self) -> dict[str, Any]:
        return {**self.http.health(), "base": self.base}

    # --- parsing ---
    @staticmethod
    def parse_row(row: dict) -> Announcement:
        symbol = _clean(row.get("symbol")).upper() or None
        attachment = _clean(row.get("attchmntFile")) or None
        filed = parse_any_datetime(
            _clean(row.get("an_dt")) or _clean(row.get("sort_date")) or _clean(row.get("exchdisstime"))
            or _clean(row.get("dt"))
        )
        seq = _clean(row.get("seq_id"))
        if not seq:
            basis = f"{symbol}|{row.get('an_dt')}|{attachment}|{row.get('attchmntText')}"
            seq = "h" + hashlib.sha1(basis.encode("utf-8")).hexdigest()[:16]
        size = None
        for key in ("attFileSize", "fileSize"):
            raw = _clean(row.get(key))
            if raw:
                size = _parse_size(raw)
                break
        return Announcement(
            source="NSE",
            source_id=seq,
            company_name=_clean(row.get("sm_name")) or symbol or "",
            subject=_clean(row.get("attchmntText")) or _clean(row.get("desc")),
            description="",
            category=_clean(row.get("desc")),
            subcategory="",
            filed_at=filed,
            attachment_url=attachment,
            attachment_size=size,
            nse_symbol=symbol,
            isin=_clean(row.get("sm_isin")).upper() or None,
            industry=_clean(row.get("smIndustry")) or None,
            raw=row,
        )

    @staticmethod
    def parse_xbrl_row(row: dict) -> dict[str, Any]:
        """Normalise one /api/XBRL-announcements row (field names vary slightly)."""

        def pick(*keys: str) -> str:
            for k in keys:
                v = _clean(row.get(k))
                if v:
                    return v
            return ""

        return {
            "id": pick("appId", "seq_id", "id", "xbrl"),
            "symbol": pick("symbol", "nseSymbol", "sym").upper() or None,
            "company": pick("companyName", "sm_name", "company", "cmName"),
            "event_type": pick("eventType", "subject", "desc"),
            "broadcast": parse_any_datetime(pick("broadcastDateTime", "broadcast_Date", "an_dt")),
            "xbrl_url": pick("xbrl", "xbrlFile", "xbrlLink") or None,
            "attachment": pick("attachment", "attchmntFile", "pdf") or None,
            "raw": row,
        }


def _parse_size(text: str) -> int | None:
    """'409.89 KB' -> 419727 bytes."""
    try:
        parts = text.replace(",", "").split()
        value = float(parts[0])
        unit = parts[1].upper() if len(parts) > 1 else "B"
        mult = {"B": 1, "KB": 1024, "MB": 1024**2, "GB": 1024**3}.get(unit, 1)
        return int(value * mult)
    except (ValueError, IndexError):
        return None
