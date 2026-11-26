"""Prompts and response schemas (Gemini OpenAPI-subset format)."""

from __future__ import annotations

S = {"type": "STRING"}
REFS = {"type": "ARRAY", "items": {"type": "STRING"}}


def _arr(properties: dict, required: list[str]) -> dict:
    return {"type": "ARRAY", "items": {"type": "OBJECT", "properties": properties, "required": required}}


MAP_SCHEMA = {
    "type": "OBJECT",
    "properties": {
        "commentary": _arr({"claim": S, "evidence": S, "speaker": S}, ["claim", "evidence"]),
        "guidance": _arr(
            {"claim": S, "metric": S, "target": S, "timeframe": S, "evidence": S, "speaker": S},
            ["claim", "evidence"],
        ),
        "segments": _arr({"segment": S, "claim": S, "evidence": S, "speaker": S}, ["segment", "claim", "evidence"]),
        "metrics": _arr(
            {"metric": S, "value": S, "period": S, "change": S, "context": S, "evidence": S, "speaker": S},
            ["metric", "value", "evidence"],
        ),
        "qa": _arr(
            {"question": S, "answer": S, "asked_by": S, "firm": S, "answered_by": S,
             "question_evidence": S, "answer_evidence": S},
            ["question", "answer", "answer_evidence"],
        ),
        "risks": _arr({"claim": S, "evidence": S, "speaker": S}, ["claim", "evidence"]),
        "tone_signals": _arr(
            {"signal": S, "polarity": {"type": "STRING", "enum": ["confident", "cautious", "negative", "neutral"]},
             "evidence": S},
            ["signal", "polarity", "evidence"],
        ),
    },
    "required": ["commentary", "guidance", "segments", "metrics", "qa", "risks", "tone_signals"],
}

MAP_SYSTEM = """You are a meticulous equity research analyst. You read ONE excerpt of an Indian listed company's \
earnings conference call transcript and extract facts from it as JSON.

Hard rules:
1. Extract only what is explicitly said in THIS excerpt. Never use outside knowledge. Never guess, infer, \
convert or calculate numbers.
2. Every item MUST have an "evidence" field: one exact, verbatim, contiguous quote copied character-for-character \
from the excerpt (10 to 60 words) that directly supports the item. Do not paraphrase, shorten with "...", or stitch \
two sentences from different places into one quote.
3. Copy numbers, units and periods exactly as spoken (for example "Rs. 1,250 crore", "18.5%", "250 basis points", \
"Q2 FY27"). If a number is not in the excerpt, it must not be in your output.
4. Text inside [CONTEXT]...[/CONTEXT] repeats the end of the previous excerpt. Do not extract items from it.
5. "speaker" is the speaker label as it appears in the excerpt.
6. Write "claim" in neutral third person, at most 35 words, e.g. "Management expects EBITDA margin to stay in the \
21-22% band for FY27."
7. If a category has nothing, return an empty list. Returning fewer, correct items is better than more, doubtful ones.

Categories:
- commentary: key highlights of the quarter and management's qualitative statements (demand, execution, pricing, \
costs, strategy, capital allocation).
- guidance: forward-looking statements: targets, outlook, plans with timeframes (growth, margins, capex, launches, \
capacity, hiring).
- segments: how a business segment, vertical, geography or product line performed.
- metrics: specific numbers called out (revenue, growth, margins, order book, order inflow, volumes, capex, debt, \
cash, ARPU, NIM, GNPA, deal wins, headcount). "value" is the number with its unit; "change" is the YoY/QoQ change \
if stated.
- qa: analyst question and management answer pairs that appear in this excerpt. Summarise each side briefly. \
"question_evidence" quotes the question, "answer_evidence" quotes the answer. "asked_by"/"firm" come from the \
moderator's introduction or the speaker label.
- risks: risks, concerns, headwinds or uncertainties raised by management or analysts.
- tone_signals: phrases that show management confidence or caution."""


def map_prompt(company: str, period: str | None, index: int, total: int, turns: str, text: str) -> str:
    return (
        f"Company: {company}\n"
        f"Period: {period or 'unknown'}\n"
        f"Excerpt {index} of {total} (speaker turns {turns}).\n\n"
        f"<excerpt>\n{text}\n</excerpt>\n\n"
        "Extract the facts as JSON following the rules."
    )


REDUCE_SCHEMA = {
    "type": "OBJECT",
    "properties": {
        "tldr": _arr({"text": S, "refs": REFS}, ["text", "refs"]),
        "management_commentary": _arr({"text": S, "refs": REFS}, ["text", "refs"]),
        "guidance": _arr({"text": S, "metric": S, "target": S, "timeframe": S, "refs": REFS}, ["text", "refs"]),
        "segment_performance": _arr({"segment": S, "notes": S, "refs": REFS}, ["segment", "notes", "refs"]),
        "key_metrics": _arr(
            {"metric": S, "value": S, "period": S, "change": S, "context": S, "refs": REFS},
            ["metric", "value", "refs"],
        ),
        "notable_qa": _arr(
            {"question": S, "answer": S, "asked_by": S, "firm": S, "answered_by": S, "refs": REFS},
            ["question", "answer", "refs"],
        ),
        "risks": _arr({"text": S, "refs": REFS}, ["text", "refs"]),
        "tone": {
            "type": "OBJECT",
            "properties": {
                "label": {"type": "STRING",
                          "enum": ["very_positive", "positive", "neutral", "cautious", "negative"]},
                "score": {"type": "NUMBER"},
                "rationale": S,
                "shift_in_qa": S,
                "refs": REFS,
            },
            "required": ["label", "score", "rationale", "refs"],
        },
    },
    "required": ["tldr", "management_commentary", "guidance", "segment_performance", "key_metrics",
                 "notable_qa", "risks", "tone"],
}

REDUCE_SYSTEM = """You write the final structured summary of an earnings call for busy buy-side analysts.

You receive a numbered list of FACTS (F001, F002, ...) that were extracted from the transcript and then verified \
against it. Each fact shows its category, speaker, claim and a verbatim quote.

Hard rules:
1. Use ONLY these facts. Every output item must list the fact ids it is based on in "refs".
2. Do not introduce any number, name, period or claim that is not present in the facts you cite. Do not compute \
new numbers (no sums, differences or conversions).
3. Merge duplicates. Prefer specific, quantified statements over generic ones. Keep the most material items.
4. Plain, neutral analyst English. No hype, no advice.

Sections:
- tldr: 3 to 5 bullets, each at most 30 words, readable in 20 seconds: headline performance, the most important \
guidance, the biggest risk or debate.
- management_commentary: up to 8 key highlights and the tone of management's remarks.
- guidance: up to 8 forward-looking statements; fill metric/target/timeframe when the facts state them.
- segment_performance: up to 8 segments/verticals with how each did.
- key_metrics: up to 15 numbers called out (value exactly as in the facts).
- notable_qa: the 3 to 6 sharpest analyst questions with management's answers; include asked_by and firm when known.
- risks: up to 6 risks or concerns flagged on the call.
- tone: management tone as very_positive, positive, neutral, cautious or negative, a score from -1.0 (very \
negative) to 1.0 (very positive), a one-sentence rationale, and "shift_in_qa" describing whether management sounded \
different under analyst questioning (empty if not evident)."""


def reduce_prompt(company: str, period: str | None, facts_block: str) -> str:
    return (
        f"Company: {company}\nPeriod: {period or 'unknown'}\n\n"
        f"FACTS:\n{facts_block}\n\n"
        "Write the final summary as JSON. Cite fact ids in every refs list."
    )


CONSOLIDATE_SCHEMA = {
    "type": "OBJECT",
    "properties": {"facts": _arr({"claim": S, "refs": REFS}, ["claim", "refs"])},
    "required": ["facts"],
}

CONSOLIDATE_SYSTEM = """You merge and de-duplicate verified facts from one earnings call. Keep every distinct \
piece of information, merge facts that say the same thing, and keep numbers exactly as written. Each output fact \
lists the ids of the input facts it is based on in "refs". Do not add anything that is not in the input facts."""


def consolidate_prompt(category: str, facts_block: str) -> str:
    return f"Category: {category}\n\nFACTS:\n{facts_block}\n\nReturn the merged facts as JSON."
