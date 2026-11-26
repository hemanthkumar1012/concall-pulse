"""What changed since the previous call of the same company.

The cheap, exact parts are done in code: tone movement and the key numbers put
side by side (matched by metric name, never subtracted or converted). The LLM
only writes the narrative changes (guidance raised or cut, new risks, topics
that disappeared), each citing items from both summaries, and those go through
the same number check as everything else.
"""

from __future__ import annotations

import re
from typing import Any

from .grounding import numbers_in, unsupported_numbers
from .schema import ConcallSummary

S = {"type": "STRING"}
REFS = {"type": "ARRAY", "items": S}

COMPARE_SCHEMA = {
    "type": "OBJECT",
    "properties": {
        "changes": {"type": "ARRAY", "items": {"type": "OBJECT", "properties": {
            "kind": {"type": "STRING", "enum": ["raised", "lowered", "maintained", "new", "dropped", "changed"]},
            "topic": S, "text": S, "current_refs": REFS, "previous_refs": REFS,
        }, "required": ["kind", "topic", "text", "current_refs", "previous_refs"]}},
    },
    "required": ["changes"],
}

COMPARE_SYSTEM = """You compare two earnings-call summaries of the same company: the PREVIOUS call and the CURRENT
call. Items are numbered P1.. (previous) and C1.. (current). Report what changed that an analyst would care about:
guidance raised, lowered or maintained, new or dropped topics and risks, a changed stance. Each change cites the
items it is based on (current_refs and previous_refs; use an empty list for a side that has nothing, e.g. a new
risk). Use only the items given. Copy numbers exactly; never compute differences or growth rates. At most 8 changes,
most important first. Return an empty list if nothing material changed."""

_ORDER = {"Q1": 1, "Q2": 2, "Q3": 3, "Q4": 4}


def period_key(label: str | None) -> tuple[int, int] | None:
    """'Q2 FY27' -> (27, 2), so periods sort in time order."""
    m = re.match(r"Q([1-4])\s*FY(\d{2})", label or "")
    return (int(m.group(2)), int(m.group(1))) if m else None


def _norm(name: str) -> str:
    s = re.sub(r"[^a-z0-9 ]", " ", (name or "").lower())
    s = re.sub(r"\b(the|of|for|total|reported|consolidated|standalone|q[1-4]|fy\d{2})\b", " ", s)
    return " ".join(s.split())


def _items(summary: ConcallSummary, prefix: str) -> list[dict]:
    out = []

    def add(section: str, text: str, evidence: list) -> None:
        out.append({"id": f"{prefix}{len(out) + 1}", "section": section, "text": text, "evidence": evidence})

    for g in summary.guidance:
        add("guidance", g.text + (f" (target: {g.target})" if g.target else ""), g.evidence)
    for m in summary.key_metrics:
        add("metric", f"{m.metric}: {m.value}" + (f" ({m.change})" if m.change else ""), m.evidence)
    for s in summary.segment_performance:
        add("segment", f"{s.segment}: {s.notes}", s.evidence)
    for r in summary.risks:
        add("risk", r.text, r.evidence)
    for c in summary.management_commentary:
        add("commentary", c.text, c.evidence)
    return out


def compare(current: ConcallSummary, previous: ConcallSummary, llm: Any | None = None) -> dict:
    tone = {
        "previous": {"label": previous.tone.label, "score": previous.tone.score},
        "current": {"label": current.tone.label, "score": current.tone.score},
        "delta": round(current.tone.score - previous.tone.score, 3),
    }
    prev_metrics = {_norm(m.metric): m for m in previous.key_metrics}
    metrics = []
    for m in current.key_metrics:
        before = prev_metrics.get(_norm(m.metric))
        if before:
            metrics.append({"metric": m.metric, "previous": before.value, "current": m.value,
                            "previous_period": previous.quarter, "current_period": current.quarter})

    result: dict[str, Any] = {
        "previous_summary_id": previous.id,
        "previous_quarter": previous.quarter,
        "previous_call_date": previous.call_date,
        "tone": tone,
        "metrics": metrics,
        "changes": [],
        "dropped": 0,
    }
    if llm is None:
        return result

    cur_items, prev_items = _items(current, "C"), _items(previous, "P")
    if not cur_items or not prev_items:
        return result
    lookup = {i["id"]: i for i in cur_items + prev_items}
    block = (f"PREVIOUS CALL ({previous.quarter or 'earlier'}):\n"
             + "\n".join(f"{i['id']} [{i['section']}] {i['text']}" for i in prev_items)
             + f"\n\nCURRENT CALL ({current.quarter or 'latest'}):\n"
             + "\n".join(f"{i['id']} [{i['section']}] {i['text']}" for i in cur_items))
    raw = llm.generate_json(f"Company: {current.company}\n\n{block}\n\nList the changes as JSON.",
                            COMPARE_SCHEMA, system=COMPARE_SYSTEM, stage="reduce")

    for ch in raw.get("changes") or []:
        if not isinstance(ch, dict) or not ch.get("text"):
            continue
        cur = [lookup[r] for r in _refs(ch.get("current_refs"), "C") if r in lookup]
        prev = [lookup[r] for r in _refs(ch.get("previous_refs"), "P") if r in lookup]
        allowed: set[str] = numbers_in(f"{current.quarter} {previous.quarter}")
        for item in cur + prev:
            allowed |= numbers_in(item["text"]) | {n for e in item["evidence"] for n in numbers_in(e.quote, True)}
        if not (cur or prev) or unsupported_numbers([ch["text"]], allowed):
            result["dropped"] += 1
            continue
        result["changes"].append({
            "kind": ch.get("kind") or "changed",
            "topic": ch.get("topic") or "",
            "text": ch["text"].strip(),
            "current_evidence": [e.model_dump() for i in cur for e in i["evidence"][:1]][:2],
            "previous_evidence": [e.model_dump() for i in prev for e in i["evidence"][:1]][:2],
        })
    return result


def _refs(refs: Any, prefix: str) -> list[str]:
    out = []
    for r in refs or []:
        m = re.search(rf"{prefix}\s*(\d+)", str(r), re.I)
        if m:
            out.append(f"{prefix}{int(m.group(1))}")
    return out
