"""Ask a question across all calls and get an answer that cites the passages it used.

Same rule as the summaries: the model only sees retrieved passages, every point
must cite them, and a point with a number the cited passages do not contain is
thrown away.
"""

from __future__ import annotations

import re
from typing import Any

from ..summarize.grounding import numbers_in, unsupported_numbers

S = {"type": "STRING"}

ASK_SCHEMA = {
    "type": "OBJECT",
    "properties": {
        "answer": {"type": "ARRAY", "items": {"type": "OBJECT", "properties": {
            "text": S, "refs": {"type": "ARRAY", "items": S}}, "required": ["text", "refs"]}},
        "insufficient": {"type": "BOOLEAN"},
    },
    "required": ["answer", "insufficient"],
}

ASK_SYSTEM = """You answer questions about Indian listed companies' earnings calls for an equity analyst.
Use ONLY the numbered passages you are given (P1, P2, ...). Each answer point is one or two sentences and lists
the passages it relies on in "refs". Name the company and quarter in each point. Copy numbers exactly as they appear
in the passages; never calculate or estimate. If the passages do not answer the question, return an empty answer
list and set "insufficient" to true. Do not use outside knowledge."""


def _passage_block(hits: list[dict]) -> str:
    lines = []
    for i, h in enumerate(hits, start=1):
        where = f"{h['company_key']} {h.get('period_label') or ''}".strip()
        lines.append(f"P{i} [{where}; {h.get('speaker') or 'speaker'}, {h.get('role') or ''}]: {h['text']}")
    return "\n".join(lines)


def ask(question: str, index: Any, llm: Any | None, companies: list[str] | None = None, k: int = 12) -> dict:
    hits = index.search(question, companies=companies, limit=k)
    result: dict[str, Any] = {"question": question, "answer": [], "insufficient": not hits, "dropped": 0,
                              "passages": hits}
    if not hits or llm is None:
        if llm is None:
            result["note"] = "LLM not configured; showing matching passages only"
        return result

    prompt = f"Question: {question}\n\nPASSAGES:\n{_passage_block(hits)}\n\nAnswer as JSON."
    raw = llm.generate_json(prompt, ASK_SCHEMA, system=ASK_SYSTEM, stage="reduce")
    for point in raw.get("answer") or []:
        if not isinstance(point, dict) or not point.get("text"):
            continue
        cited = []
        for ref in point.get("refs") or []:
            m = re.search(r"(\d+)", str(ref))
            if m and 1 <= int(m.group(1)) <= len(hits):
                cited.append(hits[int(m.group(1)) - 1])
        allowed: set[str] = set()
        for h in cited:
            allowed |= numbers_in(h["text"], include_words=True) | numbers_in(h.get("period_label") or "")
        if not cited or unsupported_numbers([point["text"]], allowed):
            result["dropped"] += 1
            continue
        result["answer"].append({
            "text": point["text"].strip(),
            "citations": [{"passage_id": h["passage_id"], "summary_id": h["summary_id"], "company_key": h["company_key"],
                           "period_label": h.get("period_label"), "speaker": h.get("speaker"), "turn": h.get("turn"),
                           "quote": h["text"]} for h in cited],
        })
    result["insufficient"] = bool(raw.get("insufficient")) and not result["answer"]
    return result
