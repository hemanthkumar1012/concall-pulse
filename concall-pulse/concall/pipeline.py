"""Job runner: download -> check -> extract -> de-dup -> summarise -> index/compare -> publish.

The announcements table doubles as the job queue, so a crash loses nothing:
jobs left 'running' go back to 'queued' on start. Transient failures (network,
429s, LLM rate limits) back off and retry; permanent ones (404, not a PDF) don't.
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
import shutil
import threading
import traceback
from collections import defaultdict
from datetime import timedelta
from pathlib import Path
from typing import Any

from .config import Settings
from .errors import HttpError, PermanentError, TransientError
from .events import EventBus
from .extract import extract_transcript, transcript_from_text
from .ingest.cache import DownloadCache
from .ingest.dedup import jaccard, sha256_bytes, similarity, simhash64
from .ingest.http import HttpClient, looks_like_pdf, pdf_validator
from .ingest.identity import CompanyRegistry
from .ingest.watcher import add_working_days
from .models import Announcement, Classification, DocumentKind, ExtractedTranscript, FilingKind
from .storage import Store
from .summarize import Summarizer, SummaryMeta
from .summarize.compare import compare, period_key
from .summarize.render import render_markdown
from .summarize.schema import ConcallSummary, SourceRef
from .timeutil import now_utc, parse_any_datetime

log = logging.getLogger(__name__)

MAX_ATTEMPTS = 6
NEAR_DUP_SIMHASH = 0.90
NEAR_DUP_JACCARD = 0.80
AUDIO_TYPES = {".mp3": "audio/mpeg", ".m4a": "audio/mp4", ".mp4": "audio/mp4", ".wav": "audio/wav",
               ".aac": "audio/aac", ".ogg": "audio/ogg", ".flac": "audio/flac", ".wma": "audio/x-ms-wma"}


def slug(text: str | None) -> str:
    return re.sub(r"[^A-Za-z0-9]+", "-", (text or "").strip()).strip("-") or "na"


def audio_type(url: str) -> str | None:
    path = url.lower().split("?")[0]
    return next((mime for ext, mime in AUDIO_TYPES.items() if path.endswith(ext)), None)


class Pipeline:
    def __init__(self, settings: Settings, store: Store, bus: EventBus, registry: CompanyRegistry,
                 clients: dict[str, Any], summarizer: Summarizer | None, llm: Any | None = None,
                 search: Any | None = None, web: HttpClient | None = None, cache: DownloadCache | None = None):
        self.settings = settings
        self.store = store
        self.bus = bus
        self.registry = registry
        self.clients = clients
        self.summarizer = summarizer
        self.llm = llm
        self.search = search
        self.web = web or HttpClient("web", headers={"User-Agent": settings.user_agent, "Accept": "*/*"},
                                     rps=1.0, timeout=max(settings.http_timeout, 120), max_retries=2)
        self.cache = cache or DownloadCache(settings.cache_dir / "downloads")
        self._queue: asyncio.Queue[int] | None = None
        self._in_flight: set[int] = set()
        self._wake: asyncio.Event | None = None
        self._loop: asyncio.AbstractEventLoop | None = None
        self._tasks: list[asyncio.Task] = []
        self.processed = 0
        self.failed = 0
        # one job per company at a time: the NSE and BSE copies of a transcript often arrive together,
        # and without this two workers could both summarise it before either sees the other
        self._company_locks: defaultdict[str, threading.Lock] = defaultdict(threading.Lock)
        self._locks_guard = threading.Lock()

    def _lock_for(self, company_key: str) -> threading.Lock:
        with self._locks_guard:
            return self._company_locks[company_key]

    # --- async plumbing ---

    async def start(self) -> None:
        self._loop = asyncio.get_running_loop()
        self._queue = asyncio.Queue()
        self._wake = asyncio.Event()
        resumed = self.store.requeue_interrupted()
        if resumed:
            log.info("resuming %d interrupted job(s)", resumed)
        self._tasks.append(asyncio.create_task(self._scheduler(), name="pipeline-scheduler"))
        for i in range(max(1, self.settings.workers)):
            self._tasks.append(asyncio.create_task(self._worker(i), name=f"pipeline-worker-{i}"))

    async def stop(self) -> None:
        for t in self._tasks:
            t.cancel()
        await asyncio.gather(*self._tasks, return_exceptions=True)
        self._tasks.clear()

    def submit(self, ann_id: int) -> None:
        # the job is already 'queued' in the DB, this just wakes the scheduler early
        if self._loop is not None and self._wake is not None:
            self._loop.call_soon_threadsafe(self._wake.set)

    async def _scheduler(self) -> None:
        while True:
            try:
                for row in await asyncio.to_thread(self.store.due_jobs, now_utc(), 50):
                    if row["id"] not in self._in_flight:
                        self._in_flight.add(row["id"])
                        await self._queue.put(row["id"])
            except Exception as exc:  # pragma: no cover
                log.warning("scheduler error: %s", exc)
            self._wake.clear()
            try:
                await asyncio.wait_for(self._wake.wait(), timeout=5.0)
            except asyncio.TimeoutError:
                pass

    async def _worker(self, idx: int) -> None:
        while True:
            ann_id = await self._queue.get()
            try:
                await asyncio.to_thread(self.process, ann_id)
            except Exception:
                log.exception("worker %d crashed on job %d", idx, ann_id)
            finally:
                self._in_flight.discard(ann_id)
                self._queue.task_done()

    def queue_depth(self) -> dict[str, int]:
        return {"in_flight": len(self._in_flight), "queued": self._queue.qsize() if self._queue else 0}

    # --- one job ---

    def process(self, ann_id: int) -> str:
        row = self.store.get_announcement(ann_id)
        if not row:
            return "missing"
        self.store.set_status(ann_id, "running", increment_attempts=True)
        attempts = (row.get("attempts") or 0) + 1
        self._status(row, "running", attempt=attempts)
        try:
            with self._lock_for(row.get("company_key") or "UNKNOWN"):
                if row.get("kind") == FilingKind.AUDIO_RECORDING.value:
                    status = self._run_audio(row)
                else:
                    status = self._run(row)
            self.processed += 1
            return status
        except Exception as exc:
            return self._failed(row, attempts, exc)

    def _failed(self, row: dict, attempts: int, exc: BaseException) -> str:
        if isinstance(exc, HttpError):
            exc = exc.as_pipeline_error()
        if isinstance(exc, PermanentError):
            self.store.set_status(row["id"], "failed", error=str(exc)[:1000])
            self._status(row, "failed", error=str(exc))
            self.failed += 1
            return "failed"
        transient = isinstance(exc, TransientError)
        if attempts < (MAX_ATTEMPTS if transient else 2):
            delay = getattr(exc, "retry_after", None) or min(3600, 60 * 2 ** (attempts - 1))
            when = now_utc() + timedelta(seconds=delay)
            self.store.set_status(row["id"], "retry", error=str(exc)[:1000], next_attempt_at=when)
            self._status(row, "retry", error=str(exc), retry_at=when.isoformat())
            if transient:
                log.info("job %s will retry in %ss: %s", row["uid"], int(delay), exc)
            else:
                log.error("job %s hit an unexpected error, will retry: %s\n%s", row["uid"], exc, traceback.format_exc())
            return "retry"
        self.store.set_status(row["id"], "failed", error=str(exc)[:1000])
        self._status(row, "failed", error=str(exc))
        self.failed += 1
        log.warning("job %s failed after %d attempts: %s", row["uid"], attempts, exc)
        return "failed"

    def _status(self, row: dict, status: str, **extra: Any) -> None:
        self.bus.publish("pipeline.status", {"announcement_id": row["id"], "uid": row["uid"],
                                             "company": row.get("company_name"), "subject": row.get("subject"),
                                             "status": status, **extra}, company=row.get("company_key"))

    def download(self, url: str, source: str, expected_size: int | None = None) -> bytes:
        cached = self.cache.get(url)
        if cached and looks_like_pdf(cached):
            return cached
        client = self.clients.get(source.lower())
        if client is not None:
            data = client.download(url, expected_size)
        else:
            data = self.web.get_bytes(url, validate=pdf_validator(expected_size))
        self.cache.put(url, data, source=source)
        return data

    def _run(self, row: dict) -> str:
        if not row.get("attachment_url"):
            raise PermanentError("announcement has no attachment")
        data = self.download(row["attachment_url"], row["source"], row.get("attachment_size"))
        sha = sha256_bytes(data)

        # identical file seen before - usually the same transcript on the other exchange
        known = self.store.find_document_by_sha(sha)
        if known:
            self.store.update_announcement(row["id"], document_id=known["id"])
            summary = self.store.summary_for_document(known["id"])
            if summary:
                return self._duplicate(row, summary, "identical file")
            if known["kind"] != DocumentKind.TRANSCRIPT.value:
                return self._not_a_transcript(row, known["kind"], [])

        filed_at = parse_any_datetime(row.get("filed_at"))
        doc = extract_transcript(data, self.settings, filed_at=filed_at)

        # a covering letter that points at the transcript on the company site: follow it once
        if doc.kind == DocumentKind.LINK_ONLY and self.settings.follow_transcript_links:
            for link in doc.transcript_links[:3]:
                try:
                    linked = self.download(link, "web")
                except Exception as exc:
                    log.info("could not follow transcript link %s: %s", link, exc)
                    continue
                linked_doc = extract_transcript(linked, self.settings, filed_at=filed_at)
                if linked_doc.kind == DocumentKind.TRANSCRIPT:
                    data, doc, sha = linked, linked_doc, sha256_bytes(linked)
                    break

        doc_id = self._save_document(row, sha, data, doc, ".pdf")
        if doc.kind == DocumentKind.AUDIO_ONLY:
            return self._audio_only(row, doc.audio_links)
        if doc.kind != DocumentKind.TRANSCRIPT:
            return self._not_a_transcript(row, doc.kind.value, doc.kind_reasons)

        # same text, different bytes (re-signed copy, other exchange's stamp)
        twin = self._near_duplicate(row.get("company_key") or "UNKNOWN", doc, doc_id)
        if twin:
            return self._duplicate(row, twin, "same transcript text")

        summary = self._summarise(row, doc, doc_id)
        self._persist(row, doc, doc_id, summary, source_bytes=data)
        return "done"

    def _save_document(self, row: dict, sha: str, data: bytes, doc: ExtractedTranscript, ext: str,
                       kind: str | None = None) -> int:
        path = self.settings.raw_dir / sha[:2] / f"{sha}{ext}"
        if not path.exists():
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(data)
        existing = self.store.find_document_by_sha(sha)
        if existing:
            doc_id = existing["id"]
        else:
            doc_id = self.store.insert_document(
                sha256=sha, company_key=row.get("company_key") or "UNKNOWN", path=str(path), size=len(data),
                kind=kind or doc.kind.value, page_count=doc.page_count, ocr_pages=json.dumps(doc.ocr_pages),
                period_label=doc.period_label, call_date=doc.call_date.isoformat() if doc.call_date else None,
                simhash=format(simhash64(doc.text), "016x"), word_count=doc.word_count,
            )
            text_path = self.settings.data_dir / "text" / f"{doc_id}.txt"
            text_path.parent.mkdir(parents=True, exist_ok=True)
            text_path.write_text(doc.text, encoding="utf-8")
            self.store.update_document(doc_id, text_path=str(text_path))
        self.store.update_announcement(row["id"], document_id=doc_id)
        return doc_id

    def _near_duplicate(self, company_key: str, doc: ExtractedTranscript, doc_id: int) -> dict | None:
        mine = simhash64(doc.text)
        for other in self.store.transcript_documents_for_company(company_key):
            if other["id"] == doc_id or not other.get("simhash"):
                continue
            if doc.period_label and other.get("period_label") and doc.period_label != other["period_label"]:
                continue  # different quarter, however similar the boilerplate is
            if similarity(mine, int(other["simhash"], 16)) < NEAR_DUP_SIMHASH:
                continue
            summary = self.store.summary_for_document(other["id"])
            if not summary or summary.get("provisional"):
                continue
            try:
                other_text = Path(other["text_path"]).read_text(encoding="utf-8")
            except (OSError, TypeError):
                other_text = ""
            if other_text and jaccard(doc.text, other_text) < NEAR_DUP_JACCARD:
                continue  # close but materially different, probably a revised transcript
            return summary
        return None

    def _duplicate(self, row: dict, summary_row: dict, reason: str) -> str:
        self._add_source(summary_row, row)
        self.store.set_status(row["id"], "duplicate", summary_id=summary_row["id"])
        self.bus.publish("filing.duplicate", {"announcement_id": row["id"], "source": row["source"],
                                              "duplicate_of": summary_row["uid"], "summary_id": summary_row["id"],
                                              "reason": reason}, company=row.get("company_key"))
        return "duplicate"

    def _add_source(self, summary_row: dict, row: dict) -> None:
        try:
            summary = ConcallSummary.model_validate_json(summary_row["summary_json"])
            if any(s.announcement_id == row["uid"] for s in summary.sources):
                return
            summary.sources.append(SourceRef(exchange=row["source"], announcement_id=row["uid"],
                                             url=row.get("attachment_url"), filed_at=row.get("filed_at")))
            self._save_summary_content(summary_row["id"], summary)
        except Exception as exc:  # cosmetic, never fail the job over it
            log.debug("could not add source to summary: %s", exc)

    def _not_a_transcript(self, row: dict, kind: str, reasons: list[str]) -> str:
        if kind == DocumentKind.AUDIO_ONLY.value:
            return self._audio_only(row, [])
        reason = f"{kind}: {', '.join(reasons)}" if reasons else kind
        self.store.set_status(row["id"], "skipped", error=reason[:1000])
        self._status(row, "skipped", reason=reason)
        return "skipped"

    # --- audio-only filings ---

    def _audio_only(self, row: dict, links: list[str]) -> str:
        filed = parse_any_datetime(row.get("filed_at")) or now_utc()
        audio_url = (links[0] if links else None) or row.get("audio_url") or row.get("attachment_url")
        due = add_working_days(filed, 5)
        if self.store.add_pending(row.get("company_key") or "UNKNOWN", row["uid"], audio_url, filed, due):
            self.bus.publish("transcript.pending", {
                "announcement_id": row["id"], "source": row["source"], "company": row.get("company_name"),
                "subject": row.get("subject"), "audio_url": audio_url, "due_by": due.isoformat(),
                "message": "Only the audio recording is filed so far; transcript awaited.",
            }, company=row.get("company_key"))
        if self._can_transcribe():
            return self._run_audio(row, links)
        self.store.set_status(row["id"], "awaiting_transcript", error="audio recording only")
        self._status(row, "awaiting_transcript")
        return "awaiting_transcript"

    def _can_transcribe(self) -> bool:
        return (self.settings.audio_transcribe and self.summarizer is not None
                and hasattr(self.llm, "transcribe_audio"))

    def _run_audio(self, row: dict, links: list[str] | None = None) -> str:
        """Transcribe the call audio with Gemini and publish a provisional summary."""
        if not self._can_transcribe():
            self.store.set_status(row["id"], "awaiting_transcript", error="audio recording only")
            return "awaiting_transcript"
        candidates = list(links or [])
        if str(row.get("audio_url") or "").startswith("http"):
            candidates.insert(0, row["audio_url"])
        if not candidates and row.get("attachment_url"):
            letter = extract_transcript(self.download(row["attachment_url"], row["source"]), self.settings)
            candidates = letter.audio_links
        url = next((u for u in candidates if audio_type(u)), None)
        if url is None:
            self.store.set_status(row["id"], "awaiting_transcript",
                                  error="audio link is not a downloadable audio file (web page / video site)")
            self._status(row, "awaiting_transcript")
            return "awaiting_transcript"

        limit = int(self.settings.audio_max_mb * 1024 * 1024)

        def check(blob: bytes) -> None:
            if len(blob) > limit:
                raise PermanentError(f"audio file is larger than {self.settings.audio_max_mb:.0f} MB")
            if blob[:200].lstrip().lower().startswith((b"<!doctype", b"<html")):
                raise PermanentError("audio link returned a web page, not audio")

        self._status(row, "transcribing", audio_url=url)
        audio = self.cache.get(url) or self.web.get_bytes(url, validate=check)
        self.cache.put(url, audio, source="audio")
        text = self.llm.transcribe_audio(audio, audio_type(url), name=f"{row.get('company_key')}-call")
        doc = transcript_from_text(text, parse_any_datetime(row.get("filed_at")))
        ext = Path(url.split("?")[0]).suffix.lower() or ".audio"
        doc_id = self._save_document(row, sha256_bytes(audio), audio, doc, ext, kind="audio_transcript")
        summary = self._summarise(row, doc, doc_id, provisional=True)
        self._persist(row, doc, doc_id, summary, source_bytes=None)
        return "done"

    # --- summarise + persist ---

    def _meta(self, row: dict, summary_uid: str) -> SummaryMeta:
        company = self.registry.get(row.get("company_key") or "")
        return SummaryMeta(
            summary_id=summary_uid,
            company=(company.name if company else row.get("company_name")) or row.get("company_key") or "Unknown",
            company_key=row.get("company_key") or "UNKNOWN",
            nse_symbol=(company.nse_symbol if company else None) or row.get("nse_symbol"),
            scrip_code=(company.bse_code if company else None) or row.get("bse_code"),
            isin=(company.isin if company else None) or row.get("isin"),
            sector=company.sector if company else None,
            source=row["source"],
            source_url=row.get("attachment_url"),
            sources=[{"exchange": row["source"], "announcement_id": row["uid"], "url": row.get("attachment_url"),
                      "filed_at": row.get("filed_at")}],
        )

    def _summarise(self, row: dict, doc: ExtractedTranscript, doc_id: int, provisional: bool = False) -> ConcallSummary:
        if self.summarizer is None:
            raise PermanentError("summariser unavailable (set GEMINI_API_KEY)")
        period = (doc.period_label or (doc.call_date.isoformat() if doc.call_date else "")).replace(" ", "")
        uid = f"{row.get('company_key') or 'UNKNOWN'}-{period or 'NA'}-{doc_id}"
        self._status(row, "summarising", words=doc.word_count, turns=len(doc.turns), pages=doc.page_count)
        summary = self.summarizer.summarize(doc, self._meta(row, uid))
        if provisional:
            summary.provisional = True
            summary.source_kind = "audio_transcription"
            summary.quality.warnings.append("built from an audio transcription, not the filed transcript")
        return summary

    def _output_dir(self, summary: ConcallSummary) -> Path:
        period = slug(summary.quarter or summary.call_date or "NA")
        if summary.provisional:
            period += "-provisional"
        return self.settings.output_dir / slug(summary.company_key) / period

    def _write_outputs(self, summary: ConcallSummary, markdown: str) -> Path:
        out = self._output_dir(summary)
        out.mkdir(parents=True, exist_ok=True)
        (out / "summary.json").write_text(summary.model_dump_json(indent=2), encoding="utf-8")
        (out / "summary.v1.json").write_text(json.dumps(summary.to_v1(), indent=2, ensure_ascii=False), encoding="utf-8")
        (out / "summary.md").write_text(markdown, encoding="utf-8")
        if summary.comparison:
            (out / "comparison.json").write_text(json.dumps(summary.comparison, indent=2, ensure_ascii=False),
                                                 encoding="utf-8")
        return out

    def _save_summary_content(self, summary_id: int, summary: ConcallSummary) -> None:
        markdown = render_markdown(summary)
        self.store.update_summary_content(summary_id, summary.model_dump_json(), markdown)
        if self._output_dir(summary).exists():
            self._write_outputs(summary, markdown)

    def _persist(self, row: dict, doc: ExtractedTranscript, doc_id: int, summary: ConcallSummary,
                 source_bytes: bytes | None) -> int:
        markdown = render_markdown(summary)
        out = self._write_outputs(summary, markdown)
        (out / "transcript.txt").write_text(doc.text, encoding="utf-8")
        (out / "transcript_raw.txt").write_text(doc.raw_text, encoding="utf-8")
        if source_bytes:
            (out / "source.pdf").write_bytes(source_bytes)
        turns = [{"index": t.index, "speaker": t.speaker, "role": t.role, "section": t.section, "firm": t.firm,
                  "text": t.text} for t in doc.turns]
        (out / "turns.json").write_text(json.dumps(turns, indent=2, ensure_ascii=False), encoding="utf-8")

        previous = self.store.summary_for_period(summary.company_key, summary.quarter)
        summary_id = self.store.insert_summary(
            uid=summary.id, document_id=doc_id, company_key=summary.company_key, company_name=summary.company,
            period_label=summary.quarter, call_date=summary.call_date, summary_json=summary.model_dump_json(),
            markdown=markdown, tone_label=summary.tone.label, tone_score=summary.tone.score,
            grounding_rate=summary.quality.grounding_rate, model=json.dumps(summary.quality.models),
            prompt_version=self.settings.prompt_version, provisional=int(summary.provisional),
            supersedes=previous["id"] if previous and previous["uid"] != summary.id else None,
        )
        self.store.set_status(row["id"], "done", summary_id=summary_id)
        if not summary.provisional:
            resolved = self.store.resolve_pending(summary.company_key, summary_id)
            if resolved:
                self.bus.publish("transcript.resolved", {"summary_id": summary_id, "pending_resolved": resolved},
                                 company=summary.company_key)
        self.bus.publish("summary.ready", {
            "summary_id": summary_id,
            "uid": summary.id,
            "company": summary.company,
            "quarter": summary.quarter,
            "call_date": summary.call_date,
            "tone": summary.tone.label,
            "tone_score": summary.tone.score,
            "grounding_rate": summary.quality.grounding_rate,
            "provisional": summary.provisional,
            "links": {"json": f"/api/summaries/{summary_id}", "v1": f"/api/summaries/{summary_id}?format=v1",
                      "markdown": f"/api/summaries/{summary_id}?format=md"},
            "summary": json.loads(summary.model_dump_json()),
            "summary_v1": summary.to_v1(),
        }, company=summary.company_key)
        log.info("summary ready: %s %s%s (grounding %.0f%%, %d items)", summary.company_key, summary.quarter,
                 " [provisional]" if summary.provisional else "", 100 * summary.quality.grounding_rate,
                 summary.quality.final_items)
        self._after_summary(summary_id, summary, doc)
        return summary_id

    def _after_summary(self, summary_id: int, summary: ConcallSummary, doc: ExtractedTranscript) -> None:
        # both steps are extras: a failure here must not undo a good summary
        if self.search is not None:
            try:
                self.search.index_summary(summary_id, summary.company_key, summary.quarter, summary.call_date, doc.turns)
            except Exception as exc:
                log.warning("search indexing failed for %s: %s", summary.id, exc)
        if self.settings.compare_with_previous and not summary.provisional:
            try:
                self.compare_for(summary_id)
                self._refresh_newer_comparison(summary)
            except Exception as exc:
                log.warning("comparison failed for %s: %s", summary.id, exc)

    # --- quarter-on-quarter ---

    def _final_summaries(self, company_key: str) -> list[dict]:
        return [r for r in self.store.full_summaries_for_company(company_key)
                if not r.get("provisional") and period_key(r["period_label"])]

    def compare_for(self, summary_id: int) -> dict | None:
        row = self.store.get_summary(summary_id)
        if not row or not period_key(row["period_label"]):
            return None
        here = period_key(row["period_label"])
        earlier = [r for r in self._final_summaries(row["company_key"])
                   if r["id"] != summary_id and period_key(r["period_label"]) < here]
        if not earlier:
            return None
        prev_row = max(earlier, key=lambda r: (period_key(r["period_label"]), r["id"]))
        current = ConcallSummary.model_validate_json(row["summary_json"])
        previous = ConcallSummary.model_validate_json(prev_row["summary_json"])
        result = compare(current, previous, self.llm if self.summarizer else None)
        result["previous_db_id"] = prev_row["id"]
        self.store.put_comparison(summary_id, prev_row["id"], result)
        current.comparison = result
        self._save_summary_content(summary_id, current)
        self.bus.publish("summary.compared", {
            "summary_id": summary_id, "previous_summary_id": prev_row["id"], "quarter": current.quarter,
            "previous_quarter": previous.quarter, "tone_delta": result["tone"]["delta"],
            "changes": len(result["changes"]), "comparison": result,
        }, company=current.company_key)
        return result

    def _refresh_newer_comparison(self, summary: ConcallSummary) -> None:
        """When an older quarter lands after a newer one (backfill), the newer one gets a better baseline."""
        here = period_key(summary.quarter)
        if not here:
            return
        newer = [r for r in self._final_summaries(summary.company_key) if period_key(r["period_label"]) > here]
        if not newer:
            return
        target = min(newer, key=lambda r: period_key(r["period_label"]))
        existing = self.store.get_comparison(target["id"])
        if existing and existing.get("previous_summary_id"):
            prev = self.store.get_summary(existing["previous_summary_id"])
            if prev and period_key(prev["period_label"]) and period_key(prev["period_label"]) >= here:
                return
        self.compare_for(target["id"])

    # --- ad-hoc runs ---

    def process_local_pdf(self, path: Path, company_key: str, source: str = "LOCAL") -> str:
        """Run a PDF from disk through the same pipeline (used by `concall process --pdf`)."""
        company = self.registry.get(company_key)
        data = path.read_bytes()
        target = self.settings.cache_dir / "local" / path.name
        target.parent.mkdir(parents=True, exist_ok=True)
        if path.resolve() != target.resolve():
            shutil.copyfile(path, target)
        url = target.resolve().as_uri()
        self.cache.put(url, data, source=source)
        ann = Announcement(source=source, source_id=sha256_bytes(data)[:16],
                           company_name=company.name if company else company_key, subject="Local transcript file",
                           attachment_url=url, nse_symbol=company.nse_symbol if company else None,
                           bse_code=company.bse_code if company else None)
        ann_id, _ = self.store.upsert_announcement(ann, company_key.upper(),
                                                   Classification(FilingKind.TRANSCRIPT, 1.0, ["local file"]),
                                                   status="queued")
        return self.process(ann_id)
