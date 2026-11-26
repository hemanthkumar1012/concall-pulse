"""BSE announcements client.

  api.bseindia.com/BseIndiaAPI/api/AnnSubCategoryGetData/w   (paged, newest first, ~50 rows a page)
  www.bseindia.com/xml-data/corpfiling/AttachLive/<file>     (recent PDFs; AttachHis/<file> for older ones)

BSE quirks this file works around:
  - a market-wide query over several days returns HTTP 200 with "{}", so we ask one day at a time
    and treat a missing Table1 as a failure, not as "no announcements"
  - AttachLive/AttachHis sometimes serve an HTML page with HTTP 200, so we only accept real PDFs
  - the API refuses most non-Indian IPs
"""

from __future__ import annotations

import logging
from datetime import date, timedelta
from typing import Any, Callable, Iterator

from ..config import Settings
from ..errors import HttpError
from ..models import Announcement
from ..timeutil import parse_any_datetime
from .http import HttpClient, pdf_validator

log = logging.getLogger(__name__)

BSE_DATE = "%Y%m%d"


def _clean(value: Any) -> str:
    if value is None:
        return ""
    return " ".join(str(value).split())


def _has_tables(data: Any) -> bool:
    return isinstance(data, dict) and "Table" in data and "Table1" in data


class BSEClient:
    SOURCE = "BSE"

    def __init__(self, settings: Settings, http: HttpClient | None = None):
        self.settings = settings
        self.api = settings.bse_api_base.rstrip("/")
        self.site = settings.bse_site.rstrip("/")
        self.http = http or HttpClient(
            "bse",
            headers={
                "User-Agent": settings.user_agent,
                "Accept": "application/json, text/plain, */*",
                "Accept-Language": "en-US,en;q=0.9",
                "Origin": self.site,
                "Referer": self.site + "/",
            },
            rps=settings.bse_rps,
            timeout=settings.http_timeout,
            max_retries=settings.http_max_retries,
        )

    # --- endpoints ---
    def announcements_page(
        self,
        page: int = 1,
        from_date: date | None = None,
        to_date: date | None = None,
        scrip: str | None = None,
        category: str = "-1",
        subcategory: str = "-1",
    ) -> tuple[list[dict], int]:
        from_date = from_date or date.today()
        to_date = to_date or from_date
        params = {
            "pageno": page,
            "strCat": category,
            "subcategory": subcategory,
            "strPrevDate": from_date.strftime(BSE_DATE),
            "strToDate": to_date.strftime(BSE_DATE),
            "strSearch": "P",
            "strScrip": scrip or "",
            "strType": "C",
        }
        data = self.http.get_json(f"{self.api}/AnnSubCategoryGetData/w", params=params, require=_has_tables)
        rows = [r for r in (data.get("Table") or []) if isinstance(r, dict)]
        try:
            total = int((data.get("Table1") or [{}])[0].get("ROWCNT") or len(rows))
        except (TypeError, ValueError, IndexError):
            total = len(rows)
        return rows, total

    def iter_announcements(
        self,
        from_date: date,
        to_date: date,
        scrip: str | None = None,
        stop: Callable[[list[dict]], bool] | None = None,
        max_pages: int = 60,
    ) -> Iterator[dict]:
        """Yield rows newest-first. Market-wide queries are split into single days."""
        if scrip is None and from_date != to_date:
            day = to_date
            while day >= from_date:
                yield from self.iter_announcements(day, day, None, stop, max_pages)
                day -= timedelta(days=1)
            return
        fetched = 0
        for page in range(1, max_pages + 1):
            rows, total = self.announcements_page(page, from_date, to_date, scrip)
            if not rows:
                return
            yield from rows
            fetched += len(rows)
            if stop is not None and stop(rows):
                return
            if fetched >= total:
                return

    def attachment_urls(self, name_or_url: str) -> list[str]:
        name = name_or_url.rsplit("/", 1)[-1]
        live = f"{self.site}/xml-data/corpfiling/AttachLive/{name}"
        his = f"{self.site}/xml-data/corpfiling/AttachHis/{name}"
        if "/AttachHis/" in name_or_url:
            return [his, live]
        return [live, his]

    def download(self, url: str, expected_size: int | None = None) -> bytes:
        """Download an attachment, trying AttachLive and AttachHis, PDFs only."""
        candidates = (
            self.attachment_urls(url)
            if ("/corpfiling/" in url or not url.startswith("http"))
            else [url]
        )
        errors: list[HttpError] = []
        for candidate in candidates:
            try:
                return self.http.get_bytes(
                    candidate,
                    headers={"Accept": "application/pdf,*/*", "Referer": self.site + "/"},
                    validate=pdf_validator(expected_size),
                )
            except HttpError as exc:
                errors.append(exc)
                log.info("BSE download via %s failed: %s", candidate, exc)
        raise HttpError(
            "BSE attachment unavailable: " + "; ".join(str(e) for e in errors),
            url=url,
            retryable=any(e.retryable for e in errors),
        )

    def xbrl_url(self, news_id: str, scrip_code: str) -> str:
        return f"{self.site}/Msource/90D/CorpXbrlGen.aspx?Bsenewid={news_id}&Scripcode={scrip_code}"

    def fetch_bytes(self, url: str) -> bytes:
        return self.http.get_bytes(url, headers={"Accept": "*/*", "Referer": self.site + "/"})

    def health(self) -> dict[str, Any]:
        return self.http.health()

    # --- parsing ---
    def parse_row(self, row: dict) -> Announcement:
        name = _clean(row.get("ATTACHMENTNAME"))
        attachment = f"{self.site}/xml-data/corpfiling/AttachLive/{name}" if name else None
        size = row.get("Fld_Attachsize")
        try:
            size = int(size) if size not in (None, "") else None
        except (TypeError, ValueError):
            size = None
        scrip = _clean(row.get("SCRIP_CD")) or None
        news_id = _clean(row.get("NEWSID"))
        audio = _clean(row.get("AUDIO_VIDEO_FILE")) or None
        filed = parse_any_datetime(
            _clean(row.get("DissemDT")) or _clean(row.get("NEWS_DT")) or _clean(row.get("DT_TM"))
        )
        return Announcement(
            source="BSE",
            source_id=news_id or f"{scrip}-{row.get('NEWS_DT')}",
            company_name=_clean(row.get("SLONGNAME")),
            subject=_clean(row.get("NEWSSUB")),
            description=_clean(row.get("HEADLINE")),
            category=_clean(row.get("CATEGORYNAME")),
            subcategory=_clean(row.get("SUBCATNAME")),
            filed_at=filed,
            attachment_url=attachment,
            attachment_size=size,
            bse_code=scrip,
            audio_url=audio,
            xbrl_url=self.xbrl_url(news_id, scrip) if news_id and scrip else None,
            raw=row,
        )
