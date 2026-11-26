"""Markdown version of a summary."""

from __future__ import annotations

from .schema import ConcallSummary, Evidence

CHANGE_LABEL = {"raised": "Raised", "lowered": "Lowered", "maintained": "Maintained", "new": "New",
                "dropped": "No longer mentioned", "changed": "Changed"}


def _quote(evidence: list[Evidence] | list[dict], indent: str = "    ") -> str:
    if not evidence:
        return ""
    e = evidence[0] if isinstance(evidence[0], dict) else evidence[0].model_dump()
    quote = e["quote"] if len(e["quote"]) <= 220 else e["quote"][:217].rstrip() + "..."
    who = f" ({e['speaker']})" if e.get("speaker") else ""
    turn = f" [T{e['turn']}]" if e.get("turn") is not None else ""
    return f"\n{indent}> \"{quote}\"{who}{turn}"


def _cell(text: str | None) -> str:
    return (text or "").replace("|", "\\|").replace("\n", " ")


def tone_text(label: str) -> str:
    return label.replace("_", " ")


def render_markdown(s: ConcallSummary, with_evidence: bool = True) -> str:
    lines: list[str] = []
    add = lines.append
    ticker = s.nse_symbol or s.scrip_code or s.company_key
    add(f"# {s.company} ({ticker}): {s.quarter or 'Earnings'} earnings call summary")
    add("")
    if s.provisional:
        add("> **Provisional.** Built from Gemini's transcription of the call audio because the official "
            "transcript was not filed yet. It will be replaced when the transcript arrives.")
        add("")
    sources = ", ".join(f"[{r.exchange}]({r.url})" if r.url else r.exchange for r in s.sources) or "-"
    add("| | |\n|---|---|")
    add(f"| **Call date** | {s.call_date or '-'} |")
    add(f"| **Quarter** | {s.quarter or '-'} |")
    add(f"| **NSE / BSE** | {s.nse_symbol or '-'} / {s.scrip_code or '-'} |")
    add(f"| **Sector** | {_cell(s.sector) or '-'} |")
    add(f"| **Management tone** | {tone_text(s.tone.label)} ({s.tone.score:+.2f}) |")
    add(f"| **Sources** | {sources} |")
    add("")

    def section(title: str, items, fmt) -> None:
        if not items:
            return
        add(f"## {title}")
        add("")
        for it in items:
            add(f"- {fmt(it)}{_quote(it.evidence) if with_evidence else ''}")
        add("")

    def guidance_line(g) -> str:
        extra = "; ".join(x for x in (g.metric and f"metric: {g.metric}", g.target and f"target: {g.target}",
                                      g.timeframe and f"timeframe: {g.timeframe}") if x)
        return g.text + (f" _({extra})_" if extra else "")

    section("TL;DR", s.tldr, lambda i: i.text)
    section("Management commentary", s.management_commentary, lambda i: i.text)
    section("Guidance and outlook", s.guidance, guidance_line)
    section("Segment / vertical performance", s.segment_performance, lambda x: f"**{x.segment}**: {x.notes}")

    if s.key_metrics:
        add("## Key numbers called out")
        add("")
        add("| Metric | Value | Period | Change | Context |")
        add("|---|---|---|---|---|")
        for m in s.key_metrics:
            add(f"| {_cell(m.metric)} | {_cell(m.value)} | {_cell(m.period)} | {_cell(m.change)} | {_cell(m.context)} |")
        add("")

    if s.notable_qa:
        add("## Notable Q&A")
        add("")
        for q in s.notable_qa:
            who = ", ".join(x for x in (q.asked_by, q.firm) if x)
            add(f"**Q{f' ({who})' if who else ''}:** {q.question}")
            add("")
            add(f"**A{f' ({q.answered_by})' if q.answered_by else ''}:** {q.answer}")
            if with_evidence and q.evidence:
                add(_quote(q.evidence, indent=""))
            add("")

    section("Risks and concerns", s.risks, lambda i: i.text)

    if s.comparison:
        c = s.comparison
        add(f"## What changed since {c.get('previous_quarter') or 'the previous call'}")
        add("")
        t = c.get("tone") or {}
        if t:
            add(f"- **Tone:** {tone_text(t['previous']['label'])} ({t['previous']['score']:+.2f}) -> "
                f"{tone_text(t['current']['label'])} ({t['current']['score']:+.2f})")
        for ch in c.get("changes") or []:
            add(f"- **{CHANGE_LABEL.get(ch['kind'], ch['kind'])}** ({ch.get('topic') or 'general'}): {ch['text']}"
                + (_quote(ch.get("current_evidence") or ch.get("previous_evidence") or []) if with_evidence else ""))
        if c.get("metrics"):
            add("")
            add(f"| Metric | {c.get('previous_quarter') or 'Previous'} | {s.quarter or 'Current'} |")
            add("|---|---|---|")
            for m in c["metrics"]:
                add(f"| {_cell(m['metric'])} | {_cell(m['previous'])} | {_cell(m['current'])} |")
        add("")

    t = s.tone
    add("## Management tone")
    add("")
    llm = t.llm_score if t.llm_score is not None else "-"
    lex = t.lexicon.overall if t.lexicon.overall is not None else "-"
    add(f"- **Overall:** {tone_text(t.label)}, score {t.score:+.2f} (LLM {llm}, lexicon {lex})")
    if t.rationale:
        add(f"- **Why:** {t.rationale}")
    if t.shift_in_qa:
        add(f"- **Under questioning:** {t.shift_in_qa}")
    add(f"- **Lexicon:** prepared remarks {t.lexicon.prepared_remarks}, Q&A answers {t.lexicon.qa_answers}, "
        f"hedging {t.lexicon.hedging_per_1k_words} per 1,000 words")
    add("")

    mgmt, analysts = s.participants.management, s.participants.analysts
    if mgmt or analysts:
        add("## Participants")
        add("")
        if mgmt:
            add("**Management:** " + "; ".join(p.name + (f" ({p.designation})" if p.designation else "") for p in mgmt))
            add("")
        if analysts:
            add("**Analysts:** " + "; ".join(p.name + (f" ({p.firm})" if p.firm else "") for p in analysts))
            add("")

    q = s.quality
    ocr = f"OCR used on pages {q.ocr_pages}" if q.ocr_used else "no OCR needed"
    models = ", ".join(f"{k}={v}" for k, v in q.models.items()) or "-"
    add("---")
    add(f"_Grounding: {q.facts_verified}/{q.facts_extracted} extracted facts verified against the transcript "
        f"({q.grounding_rate:.0%}); {q.final_items} summary items, {q.final_items_dropped} dropped by the final check. "
        f"{q.pages} pages, {q.words:,} words, {q.chunks} chunks, {ocr}. Models: {models}. Generated {s.generated_at}._")
    if q.warnings:
        add("")
        add("_Warnings: " + "; ".join(q.warnings) + "_")
    add("")
    return "\n".join(lines)
