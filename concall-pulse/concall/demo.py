"""`python -m concall demo`: replays the committed samples through the UI and WebSocket.

Handy without an API key or from outside India (BSE blocks most foreign IPs).
"""

from __future__ import annotations

import asyncio
import json
import logging
from pathlib import Path
from typing import Any

from .config import PROJECT_ROOT
from .summarize.render import render_markdown
from .summarize.schema import ConcallSummary

log = logging.getLogger(__name__)

SAMPLES = PROJECT_ROOT / "samples"


def load_samples(root: Path = SAMPLES) -> list[ConcallSummary]:
    out = []
    for path in sorted(root.glob("*/summary.json")):
        try:
            out.append(ConcallSummary.model_validate(json.loads(path.read_text(encoding="utf-8"))))
        except Exception as exc:
            log.warning("skipping sample %s: %s", path, exc)
    return out


async def run_demo(runtime: Any, interval: float = 6.0) -> None:
    samples = load_samples()
    if not samples:
        log.warning("demo mode: no samples found under %s", SAMPLES)
        return
    log.info("demo mode: replaying %d sample summaries every %.0fs", len(samples), interval)
    await asyncio.sleep(2.0)
    for summary in samples:
        existing = runtime.store.get_summary_by_uid(summary.id)
        if existing:
            summary_id = existing["id"]
        else:
            doc_id = runtime.store.insert_document(sha256=f"demo-{summary.id}", company_key=summary.company_key,
                                                   kind="transcript", period_label=summary.quarter)
            summary_id = runtime.store.insert_summary(
                uid=summary.id, document_id=doc_id, company_key=summary.company_key, company_name=summary.company,
                period_label=summary.quarter, call_date=summary.call_date, summary_json=summary.model_dump_json(),
                markdown=render_markdown(summary), tone_label=summary.tone.label, tone_score=summary.tone.score,
                grounding_rate=summary.quality.grounding_rate, model=json.dumps(summary.quality.models),
                prompt_version="sample",
            )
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
