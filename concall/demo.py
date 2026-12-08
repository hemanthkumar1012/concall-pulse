"""Committed samples: replayed by `python -m concall demo`, or loaded once into a live service.

`demo` replays them through the UI and WebSocket, handy without an API key or from
outside India (BSE blocks most foreign IPs). With SEED_SAMPLES=true a live service
loads them into an empty database on start, so a host with no persistent disk shows
real summaries straight away, the first-start bootstrap skips those companies, and
the same transcript filed again is caught by the normal de-duplication (same PDF hash).
"""

from __future__ import annotations

import asyncio
import json
import logging
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .config import PROJECT_ROOT
from .ingest.dedup import sha256_bytes, simhash64
from .models import Turn
from .summarize.render import render_markdown
from .summarize.schema import ConcallSummary

log = logging.getLogger(__name__)

SAMPLES = PROJECT_ROOT / "samples"


@dataclass
class Sample:
    folder: Path
    summary: ConcallSummary


def load_sample_dirs(root: Path | None = None) -> list[Sample]:
    root = root or SAMPLES
    out = []
    for path in sorted(root.glob("*/summary.json")):
        try:
            out.append(Sample(path.parent, ConcallSummary.model_validate(json.loads(path.read_text(encoding="utf-8")))))
        except Exception as exc:
            log.warning("skipping sample %s: %s", path, exc)
    return out


def load_samples(root: Path | None = None) -> list[ConcallSummary]:
    return [s.summary for s in load_sample_dirs(root)]


def _turns(folder: Path) -> list[Turn]:
    path = folder / "turns.json"
    if not path.exists():
        return []
    try:
        rows = json.loads(path.read_text(encoding="utf-8"))
    except ValueError:
        return []
    return [Turn(index=int(r.get("index", i)), speaker=r.get("speaker") or "", role=r.get("role") or "unknown",
                 text=r.get("text") or "", section=r.get("section") or "opening", firm=r.get("firm"))
            for i, r in enumerate(rows)]


def _insert(runtime: Any, sample: Sample) -> int:
    summary, folder = sample.summary, sample.folder
    pdf = folder / "source.pdf"
    text = folder / "transcript.txt"
    data = pdf.read_bytes() if pdf.exists() else None
    fields: dict[str, Any] = {
        "sha256": sha256_bytes(data) if data else f"sample-{summary.id}",
        "company_key": summary.company_key, "kind": "transcript",
        "period_label": summary.quarter, "call_date": summary.call_date,
        "page_count": summary.quality.pages or None, "word_count": summary.quality.words or None,
    }
    if data:
        fields.update(path=str(pdf), size=len(data))
    if text.exists():
        fields.update(text_path=str(text), simhash=format(simhash64(text.read_text(encoding="utf-8")), "016x"))
    doc_id = runtime.store.insert_document(**fields)
    return runtime.store.insert_summary(
        uid=summary.id, document_id=doc_id, company_key=summary.company_key, company_name=summary.company,
        period_label=summary.quarter, call_date=summary.call_date, summary_json=summary.model_dump_json(),
        markdown=render_markdown(summary), tone_label=summary.tone.label, tone_score=summary.tone.score,
        grounding_rate=summary.quality.grounding_rate, model=json.dumps(summary.quality.models),
        prompt_version="sample", provisional=int(summary.provisional),
    )


def seed_store(runtime: Any, root: Path | None = None) -> list[tuple[int, Sample, bool]]:
    """Put every sample that is not in the database yet into it, and index it for search.

    Returns (summary_id, sample, inserted) for every sample. Embeddings are left to the
    background backlog task so start-up never waits on the LLM.
    """
    out = []
    for sample in load_sample_dirs(root):
        existing = runtime.store.get_summary_by_uid(sample.summary.id)
        if existing:
            out.append((existing["id"], sample, False))
            continue
        summary_id = _insert(runtime, sample)
        turns = _turns(sample.folder)
        if turns and getattr(runtime, "search", None) is not None:
            try:
                runtime.search.index_summary(summary_id, sample.summary.company_key, sample.summary.quarter,
                                             sample.summary.call_date, turns, embed=False)
            except Exception as exc:  # pragma: no cover - search is an extra
                log.warning("indexing sample %s failed: %s", sample.summary.id, exc)
        out.append((summary_id, sample, True))
    added = sum(1 for *_, inserted in out if inserted)
    if added:
        log.info("loaded %d sample summaries into the database", added)
    return out


async def run_demo(runtime: Any, interval: float = 6.0) -> None:
    seeded = await asyncio.to_thread(seed_store, runtime)
    if not seeded:
        log.warning("demo mode: no samples found under %s", SAMPLES)
        return
    log.info("demo mode: replaying %d sample summaries every %.0fs", len(seeded), interval)
    await asyncio.sleep(2.0)
    for summary_id, sample, _ in seeded:
        summary = sample.summary
        runtime.bus.publish("filing.detected", {"source": summary.source, "company": summary.company,
                                                "subject": "Transcript of earnings call (demo replay)",
                                                "kind": "transcript", "url": summary.source_url},
                            company=summary.company_key)
        await asyncio.sleep(1.5)
        runtime.bus.publish(
            "summary.ready",
            {"summary_id": summary_id, "uid": summary.id, "company": summary.company, "quarter": summary.quarter,
             "call_date": summary.call_date, "tone": summary.tone.label, "tone_score": summary.tone.score,
             "grounding_rate": summary.quality.grounding_rate, "demo": True,
             "links": {"json": f"/api/summaries/{summary_id}", "v1": f"/api/summaries/{summary_id}?format=v1",
                       "markdown": f"/api/summaries/{summary_id}?format=md"},
             "summary": json.loads(summary.model_dump_json()), "summary_v1": summary.to_v1()},
            company=summary.company_key,
        )
        await asyncio.sleep(interval)
