"""Time helpers. Exchanges publish IST wall-clock times, so naive datetimes are treated as IST."""

from __future__ import annotations

from datetime import date, datetime, time, timedelta, timezone

IST = timezone(timedelta(hours=5, minutes=30), name="IST")


def now_ist() -> datetime:
    return datetime.now(tz=IST)


def now_utc() -> datetime:
    return datetime.now(tz=timezone.utc)


def today_ist() -> date:
    return now_ist().date()


def to_ist(dt: datetime) -> datetime:
    """Treat naive datetimes as IST (both exchanges publish IST wall-clock times)."""
    if dt.tzinfo is None:
        return dt.replace(tzinfo=IST)
    return dt.astimezone(IST)


def iso(dt: datetime | None) -> str | None:
    return dt.isoformat() if dt else None


def parse_any_datetime(value: str | None) -> datetime | None:
    """Parse the date formats NSE and BSE use. Returns an IST-aware datetime or None."""
    if not value:
        return None
    value = str(value).strip()
    formats = (
        "%Y-%m-%dT%H:%M:%S.%f",
        "%Y-%m-%dT%H:%M:%S",
        "%Y-%m-%d %H:%M:%S",
        "%Y-%m-%d",
        "%d-%b-%Y %H:%M:%S",
        "%d-%b-%Y %H:%M",
        "%d-%b-%Y",
        "%d-%m-%Y %H:%M:%S",
        "%d-%m-%Y",
        "%d/%m/%Y %H:%M:%S",
        "%d/%m/%Y",
        "%d%m%Y%H%M%S",
    )
    # BSE sometimes sends 7-digit fractions ("2026-10-20T23:44:22.9500000")
    if "T" in value and "." in value:
        head, frac = value.split(".", 1)
        frac = "".join(ch for ch in frac if ch.isdigit())[:6]
        value = f"{head}.{frac}" if frac else head
    for fmt in formats:
        try:
            return to_ist(datetime.strptime(value, fmt))
        except ValueError:
            continue
    try:
        return to_ist(datetime.fromisoformat(value))
    except ValueError:
        return None


def is_market_hours(dt: datetime | None = None) -> bool:
    """07:00-23:30 IST on weekdays. Wider than trading hours because transcripts get filed late in the evening."""
    dt = to_ist(dt or now_ist())
    if dt.weekday() >= 5:
        return False
    return time(7, 0) <= dt.time() <= time(23, 30)


def date_windows(start: date, end: date, max_days: int) -> list[tuple[date, date]]:
    """Split [start, end] into consecutive windows of at most max_days days."""
    if start > end:
        raise ValueError("start must not be after end")
    out: list[tuple[date, date]] = []
    cur = start
    while cur <= end:
        stop = min(end, cur + timedelta(days=max_days - 1))
        out.append((cur, stop))
        cur = stop + timedelta(days=1)
    return out
