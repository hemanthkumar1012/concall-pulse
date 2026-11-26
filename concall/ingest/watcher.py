"""Polls NSE and BSE all day and queues every new concall filing.

One asyncio task per source; the HTTP work happens in a thread. Polling is quick
in filing hours, slower at night, and backs off when a source keeps failing.
Every row we have seen is remembered, so the same day's feed can be read over
and over without processing anything twice.
"""

from __future__ import annotations

import asyncio
import dataclasses
import logging
import time
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from typing import Any, Callable

from ..config import Company, Settings
from ..events import EventBus
from ..models import Announcement, Classification, FilingKind
from ..storage import Store
from ..timeutil import IST, date_windows, is_market_hours, now_ist, today_ist
from .classifier import classify
from .identity import CompanyRegistry
from .xbrl import parse_xbrl

log = logging.getLogger(__name__)
EPOCH = datetime.min.replace(tzinfo=IST)


def add_working_days(start: datetime, days: int) -> datetime:
    current, added = start, 0
    while added < days:
        current += timedelta(days=1)
        if current.weekday() < 5:
            added += 1
    return current


def _newest_first(items: list[Announcement]) -> list[Announcement]:
    return sorted(items, key=lambda a: a.filed_at or EPOCH, reverse=True)


@dataclass
class SourceState:
    name: str
    polls: int = 0
    errors: int = 0
    consecutive_errors: int = 0
    last_poll_at: str | None = None
    last_ok_at: str | None = None
    last_error: str | None = None
    last_new: int = 0
    rows_seen: int = 0
    next_poll_in: float | None = None
    durations: list[float] = field(default_factory=list)

    def as_dict(self) -> dict[str, Any]:
        d = dataclasses.asdict(self)
        durations = d.pop("durations")
        d["avg_poll_seconds"] = round(sum(durations) / len(durations), 2) if durations else None
        return d


class Watcher:
    def __init__(self, settings: Settings, store: Store, registry: CompanyRegistry, bus: EventBus,
                 clients: dict[str, Any], submit: Callable[[int], None]):
        self.settings = settings
        self.store = store
        self.registry = registry
        self.bus = bus
        self.clients = clients
        self.submit = submit
        self.state: dict[str, SourceState] = {}
        self._last_catchup: dict[str, float] = {}
        self.backfill_running = False

    # --- turning rows into jobs ---

    def ingest(self, anns: list[Announcement], force: bool = False) -> list[int]:
        """Store new announcements, queue the transcripts, note audio-only filings. Returns queued ids."""
        if not anns:
            return []
        seen = self.store.seen_uids(a.uid for a in anns)
        queued: list[int] = []
        for ann in sorted(anns, key=lambda a: a.filed_at or EPOCH):
            if ann.uid in seen and not force:
                continue
            in_scope = self.registry.in_scope(ann, self.settings.watch_scope)
            cls = classify(ann)
            key = self.registry.company_key(ann)
            transcribe = cls.kind == FilingKind.AUDIO_RECORDING and self.settings.audio_transcribe
            if not in_scope:
                cls = Classification(cls.kind, cls.confidence, cls.reasons + ["out of scope"])
                status = "ignored"
            elif cls.should_process or transcribe:
                status = "queued"
            elif cls.kind == FilingKind.AUDIO_RECORDING:
                status = "awaiting_transcript"
            else:
                status = "seen"
            # keep the raw row only for filings we care about; the rest is just "seen" bookkeeping
            keep_raw = in_scope and cls.kind != FilingKind.OTHER
            ann_id, created = self.store.upsert_announcement(ann if keep_raw else dataclasses.replace(ann, raw={}),
                                                             key, cls, status)
            if not created:
                if force and in_scope and cls.should_process:
                    row = self.store.get_announcement(ann_id)
                    if row and row["status"] in ("seen", "failed", "ignored", "skipped"):
                        self.store.set_status(ann_id, "queued")
                        queued.append(ann_id)
                        self.submit(ann_id)
                continue
            if cls.kind == FilingKind.AUDIO_RECORDING and in_scope:
                self._register_audio(ann, key, ann_id)
            if status == "queued":
                queued.append(ann_id)
                self.bus.publish("filing.detected", {
                    "announcement_id": ann_id, "source": ann.source, "company": ann.company_name,
                    "subject": ann.subject, "kind": cls.kind.value, "confidence": cls.confidence,
                    "filed_at": ann.filed_at.isoformat() if ann.filed_at else None, "url": ann.attachment_url,
                }, company=key)
                self.submit(ann_id)
        return queued

    def _register_audio(self, ann: Announcement, key: str, ann_id: int) -> None:
        filed = ann.filed_at or now_ist()
        due = add_working_days(filed, 5)  # SEBI LODR: transcript within five working days
        if self.store.add_pending(key, ann.uid, ann.audio_url or ann.attachment_url, filed, due):
            self.bus.publish("transcript.pending", {
                "announcement_id": ann_id, "source": ann.source, "company": ann.company_name,
                "subject": ann.subject, "audio_url": ann.audio_url or ann.attachment_url, "due_by": due.isoformat(),
                "message": "Only the audio recording is filed so far; transcript awaited.",
            }, company=key)

    # --- one poll per source ---

    def poll_nse(self) -> int:
        client = self.clients["nse"]
        today = today_ist()
        start = today - timedelta(days=1) if self._needs_catchup("nse") else today
        anns = [client.parse_row(r) for r in client.announcements(from_date=start, to_date=today)]
        self._state("nse").rows_seen += len(anns)
        return len(self.ingest(anns))

    def poll_bse(self) -> int:
        client = self.clients["bse"]
        today = today_ist()
        days = [today, today - timedelta(days=1)] if self._needs_catchup("bse") else [today]

        def all_seen(rows: list[dict]) -> bool:
            uids = [f"BSE:{r.get('NEWSID')}" for r in rows if r.get("NEWSID")]
            return bool(uids) and len(self.store.seen_uids(uids)) == len(uids)

        new = 0
        for day in days:
            anns = [client.parse_row(r) for r in client.iter_announcements(day, day, stop=all_seen, max_pages=60)]
            self._state("bse").rows_seen += len(anns)
            new += len(self.ingest(anns))
        return new

    def poll_nse_xbrl(self) -> int:
        """NSE's analyst-meet XBRL feed: teaches us symbol <-> scrip code pairs, sometimes links a transcript."""
        client = self.clients["nse"]
        today = today_ist()
        seen_ids: list[str] = self.store.kv_get("nse_xbrl_seen", [])
        seen = set(seen_ids)
        found: list[Announcement] = []
        for raw in client.xbrl_announcements(today - timedelta(days=1), today, "analyst"):
            row = client.parse_xbrl_row(raw)
            rid = row["id"] or row["xbrl_url"]
            if not rid or rid in seen:
                continue
            seen.add(rid)
            seen_ids.append(rid)
            meta: dict[str, Any] = {}
            if row["xbrl_url"]:
                try:
                    meta = parse_xbrl(client.fetch_bytes(row["xbrl_url"]))["normalized"]
                except Exception as exc:
                    log.debug("NSE XBRL %s unreadable: %s", row["xbrl_url"], exc)
            symbol = meta.get("nse_symbol") or row["symbol"]
            self.registry.learn_identity(symbol, meta.get("scrip_code"), meta.get("company") or row["company"])
            attachment = row["attachment"] if (row["attachment"] or "").lower().endswith(".pdf") else None
            if not attachment:
                continue
            found.append(Announcement(
                source="NSE", source_id=f"xbrl-{rid}", company_name=meta.get("company") or row["company"] or symbol or "",
                subject=" ".join(x for x in (row["event_type"], meta.get("event_type"), meta.get("subject")) if x),
                description="NSE Announcements XBRL (analyst)",
                category="Analysts/Institutional Investor Meet/Con. Call Updates", filed_at=row["broadcast"],
                attachment_url=attachment, nse_symbol=symbol, bse_code=meta.get("scrip_code"), isin=meta.get("isin"),
                xbrl_url=row["xbrl_url"], raw={"xbrl_row": raw, "xbrl_meta": meta},
            ))
        self.store.kv_set("nse_xbrl_seen", seen_ids[-5000:])
        return len(self.ingest(found))

    def _needs_catchup(self, name: str) -> bool:
        # re-read yesterday on the first poll and then hourly, for filings that land near midnight
        last = self._last_catchup.get(name)
        if last is None or time.monotonic() - last > 3600:
            self._last_catchup[name] = time.monotonic()
            return True
        return False

    def housekeeping(self) -> None:
        for row in self.store.mark_overdue_pending(now_ist()):
            self.bus.publish("transcript.overdue", {"announcement_uid": row["announcement_uid"], "due_by": row["due_by"]},
                             company=row["company_key"])

    # --- backfill (and first-start bootstrap) ---

    def backfill(self, companies: list[Company], start: date, end: date, calls: int | None = 1) -> dict[str, Any]:
        """Fetch past concalls. `calls` = how many of the most recent calls per company (None = all)."""
        report: dict[str, Any] = {"companies": {}, "queued": 0}
        self.backfill_running = True
        try:
            for company in companies:
                try:
                    anns = self._collect_company(company, start, end)
                except Exception as exc:
                    log.warning("backfill %s failed: %s", company.key, exc)
                    report["companies"][company.key] = {"error": str(exc)}
                    continue
                by_kind: dict[FilingKind, list[Announcement]] = {}
                for a in anns:
                    by_kind.setdefault(classify(a).kind, []).append(a)
                transcripts = by_kind.get(FilingKind.TRANSCRIPT, [])
                candidates = by_kind.get(FilingKind.TRANSCRIPT_CANDIDATE, [])
                audio = by_kind.get(FilingKind.AUDIO_RECORDING, [])
                chosen = self._choose(transcripts, candidates, calls)
                if calls and chosen:
                    newest = max((a.filed_at for a in chosen if a.filed_at), default=None)
                    audio = [a for a in audio if a.filed_at and newest and a.filed_at > newest]
                ids = self.ingest(chosen + audio, force=True)
                entry = {"rows": len(anns), "transcripts": len(transcripts), "candidates": len(candidates),
                         "audio": len(audio), "queued": len(ids)}
                report["companies"][company.key] = entry
                report["queued"] += len(ids)
                self.bus.publish("backfill.progress", {"company": company.key, **entry}, company=company.key)
        finally:
            self.backfill_running = False
        return report

    @staticmethod
    def _choose(transcripts: list[Announcement], candidates: list[Announcement], calls: int | None) -> list[Announcement]:
        if not calls:
            return transcripts + candidates
        # filings a few days apart are the same call on NSE and BSE
        groups: list[list[Announcement]] = []
        for a in _newest_first(transcripts):
            anchor = groups[-1][0].filed_at if groups else None
            if groups and a.filed_at and anchor and abs((anchor - a.filed_at).days) <= 4:
                groups[-1].append(a)
            else:
                groups.append([a])
        chosen = [a for g in groups[:calls] for a in g]
        if not chosen:
            return _newest_first(candidates)[: 3 * calls]
        oldest = min((a.filed_at for a in chosen if a.filed_at), default=None)
        extra = [a for a in _newest_first(candidates) if a.filed_at and oldest and a.filed_at > oldest]
        return chosen + extra[: 2 * calls]

    def _collect_company(self, company: Company, start: date, end: date) -> list[Announcement]:
        anns: list[Announcement] = []
        if "nse" in self.clients and company.nse_symbol:
            client = self.clients["nse"]
            for a, b in date_windows(start, end, 31):
                anns.extend(client.parse_row(r) for r in client.announcements(from_date=a, to_date=b,
                                                                               symbol=company.nse_symbol))
        if "bse" in self.clients and company.bse_code:
            client = self.clients["bse"]
            anns.extend(client.parse_row(r) for r in client.iter_announcements(start, end, scrip=company.bse_code,
                                                                               max_pages=40))
        unique: dict[str, Announcement] = {}
        for a in anns:  # neighbouring date windows can return the same row
            unique.setdefault(a.uid, a)
        return list(unique.values())

    async def bootstrap(self, retry_delay: float = 600.0, max_rounds: int = 6) -> None:
        """First start: fetch the latest call(s) for watch-list companies we know nothing about yet."""
        have = self.store.companies_with_summary()
        busy = {r["company_key"] for r in self.store.list_announcements(limit=1000)
                if r["status"] in ("queued", "running", "retry", "done", "duplicate")}
        todo = [c for c in self.registry.watchlist() if c.key not in have and c.key not in busy]
        for round_no in range(1, max_rounds + 1):
            if not todo:
                return
            end = today_ist()
            start = end - timedelta(days=self.settings.bootstrap_days)
            log.info("bootstrap round %d: %s", round_no, ", ".join(c.key for c in todo))
            report = await asyncio.to_thread(self.backfill, todo, start, end, self.settings.bootstrap_calls)
            log.info("bootstrap queued %d filings", report["queued"])
            failed = {k for k, v in report["companies"].items() if "error" in v}
            todo = [c for c in todo if c.key in failed]
            if todo:
                log.info("bootstrap will retry %s in %.0fs", ", ".join(c.key for c in todo), retry_delay)
                await asyncio.sleep(retry_delay)

    # --- the loop ---

    def _state(self, name: str) -> SourceState:
        return self.state.setdefault(name, SourceState(name))

    def _interval(self, failures: int) -> float:
        base = self.settings.poll_interval if is_market_hours() else self.settings.off_hours_poll_interval
        return min(900.0, base * 2 ** min(failures, 5)) if failures else base

    async def _loop(self, name: str, poll: Callable[[], int], stop: asyncio.Event) -> None:
        state = self._state(name)
        while not stop.is_set():
            started = time.monotonic()
            state.polls += 1
            state.last_poll_at = now_ist().isoformat()
            try:
                new = await asyncio.to_thread(poll)
                state.last_new = new
                state.last_ok_at = now_ist().isoformat()
                state.consecutive_errors = 0
                if new:
                    log.info("%s: %d new concall filing(s)", name, new)
            except Exception as exc:
                state.errors += 1
                state.consecutive_errors += 1
                state.last_error = f"{type(exc).__name__}: {exc}"
                log.warning("%s poll failed (%d in a row): %s", name, state.consecutive_errors, exc)
            state.durations = (state.durations + [time.monotonic() - started])[-20:]
            try:
                await asyncio.to_thread(self.housekeeping)
            except Exception as exc:  # pragma: no cover
                log.debug("housekeeping failed: %s", exc)
            state.next_poll_in = self._interval(state.consecutive_errors)
            try:
                await asyncio.wait_for(stop.wait(), timeout=state.next_poll_in)
            except asyncio.TimeoutError:
                pass

    def polls(self) -> dict[str, Callable[[], int]]:
        out: dict[str, Callable[[], int]] = {}
        if "nse" in self.clients:
            out["nse"] = self.poll_nse
            if self.settings.nse_xbrl_feed:
                out["nse_xbrl"] = self.poll_nse_xbrl
        if "bse" in self.clients:
            out["bse"] = self.poll_bse
        return out

    async def run(self, stop: asyncio.Event) -> None:
        tasks = [asyncio.create_task(self._loop(name, fn, stop), name=f"watch-{name}")
                 for name, fn in self.polls().items()]
        if self.settings.bootstrap_on_start:
            tasks.append(asyncio.create_task(self._safe_bootstrap(), name="bootstrap"))
        await asyncio.gather(*tasks)

    async def _safe_bootstrap(self) -> None:
        try:
            await self.bootstrap()
        except Exception as exc:
            log.warning("bootstrap failed: %s", exc)

    def health(self) -> dict[str, Any]:
        return {name: st.as_dict() for name, st in self.state.items()}
