"""Map-reduce summarisation with a grounding check after each step.

    chunks -> MAP (facts + exact quotes) -> VERIFY quotes and numbers -> REDUCE (sections citing fact ids)
           -> FINAL CHECK (every item must cite real facts and add no new numbers) -> evidence attached

The model never sees the whole transcript at once, and nothing it writes reaches
the output unless it can be traced back to a quote from the source.
"""

from __future__ import annotations

import logging
import re
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from typing import Any

from ..config import Settings
from ..models import ExtractedTranscript, Turn
from ..timeutil import now_ist
from . import prompts
from .chunking import Chunk, chunk_turns, estimate_tokens
from .grounding import TextIndex, numbers_in, unsupported_numbers
from .render import render_markdown
from .schema import (ConcallSummary, Evidence, GuidanceItem, Item, MetricItem, Participants, Person, QAItem,
                     Quality, SegmentItem, SourceRef, Tone)
from .sentiment import blend, label_for, lexicon_tone

log = logging.getLogger(__name__)

_TURN_MARK = re.compile(r"\[T(\d+)(?:\.\d+)?\]")
_TURN_LABEL = re.compile(r"\[T\d+(?:\.\d+)?\][^:\n]{0,120}:\s*")
_REF = re.compile(r"([FC])\s*0*(\d+)", re.I)


@dataclass
class SummaryMeta:
    summary_id: str
    company: str
    company_key: str
    nse_symbol: str | None = None
    scrip_code: str | None = None
    isin: str | None = None
    sector: str | None = None
    source: str | None = None
    source_url: str | None = None
    sources: list[dict] = field(default_factory=list)


@dataclass
class Fact:
    id: str
    category: str
    claim: str
    evidence: list[Evidence]
    chunk: int
    speaker: str | None
    fields: dict[str, Any]
    support: float
    allowed: set[str]                               # numbers this fact may mention
    refs: list[str] = field(default_factory=list)   # set on consolidated facts

    def line(self) -> str:
        extras = [f"{k}: {self.fields[k]}" for k in ("segment", "metric", "value", "period", "change", "target",
                                                       "timeframe", "asked_by", "firm", "answered_by", "polarity")
                  if self.fields.get(k)]
        quote = self.evidence[0].quote if self.evidence else ""
        quote = quote if len(quote) <= 240 else quote[:237] + "..."
        body = (f"Q: {self.fields.get('question', '')} | A: {self.fields.get('answer', '')}"
                if self.category == "qa" else self.claim)
        tail = f" ({'; '.join(extras)})" if extras else ""
        who = f" - speaker: {self.speaker}" if self.speaker else ""
        return f'{self.id} [{self.category}] {body}{tail}{who} - quote: "{quote}"'


class Summarizer:
    def __init__(self, settings: Settings, llm: Any):
        self.settings = settings
        self.llm = llm

    def render(self, summary: ConcallSummary) -> str:
        return render_markdown(summary)

    def summarize(self, doc: ExtractedTranscript, meta: SummaryMeta) -> ConcallSummary:
        started = time.monotonic()
        calls_before = getattr(self.llm, "calls", 0)
        turns = doc.turns or [Turn(index=0, speaker="Transcript", role="unknown", text=doc.text)]
        chunks = chunk_turns(turns, self.settings.chunk_tokens, self.settings.chunk_overlap_tokens)
        if not chunks:
            raise ValueError("transcript has no text to summarise")
        by_index = {t.index: t for t in turns}

        def run_map(chunk: Chunk) -> dict:
            prompt = prompts.map_prompt(meta.company, doc.period_label, chunk.index + 1, len(chunks),
                                        chunk.turn_range, chunk.text)
            return self.llm.generate_json(prompt, prompts.MAP_SCHEMA, system=prompts.MAP_SYSTEM, stage="map")

        workers = max(1, min(self.settings.llm_concurrency, len(chunks)))
        with ThreadPoolExecutor(max_workers=workers, thread_name_prefix="llm-map") as pool:
            results = list(pool.map(run_map, chunks))

        facts: list[Fact] = []
        rejected: list[str] = []
        extracted = 0
        for chunk, result in zip(chunks, results):
            got, n, bad = self._verify_chunk(chunk, result, by_index)
            facts += got
            extracted += n
            rejected += bad
        facts = self._dedupe(facts)
        for i, f in enumerate(facts, start=1):
            f.id = f"F{i:03d}"
        log.info("%s: %d chunks, %d facts extracted, %d verified, %d rejected",
                 meta.company_key, len(chunks), extracted, len(facts), len(rejected))
        warnings = []
        if extracted and len(rejected) > extracted / 2:
            warnings.append(f"{len(rejected)} of {extracted} extracted facts failed grounding")

        reduced, strategy, pool_facts = self._reduce(facts, meta.company, doc.period_label)
        summary = self._assemble(reduced, pool_facts, doc, meta, warnings)

        q = summary.quality
        q.pages, q.words, q.ocr_used, q.ocr_pages = doc.page_count, doc.word_count, doc.ocr_used, list(doc.ocr_pages)
        q.speaker_turns, q.chunks = len(doc.turns), len(chunks)
        q.facts_extracted, q.facts_verified, q.facts_rejected = extracted, len(facts), len(rejected)
        q.grounding_rate = round(len(facts) / extracted, 3) if extracted else 0.0
        q.reduce_strategy = strategy
        used = getattr(self.llm, "models_used", None) or {}
        q.models = {"models": ", ".join(sorted(used))} if used else {}
        q.llm_calls = getattr(self.llm, "calls", 0) - calls_before
        q.prompt_version = self.settings.prompt_version
        q.processing_seconds = round(time.monotonic() - started, 2)
        if not facts:
            q.warnings.append("no verifiable facts were extracted")
        return summary

    # --- verification of map output ---

    def _evidence(self, index: TextIndex, chunk: Chunk, quote: str, turns: dict[int, Turn]
                  ) -> tuple[float, Evidence | None, set[str]]:
        if not quote or not quote.strip():
            return 0.0, None, set()
        score, start, end = index.support(quote)
        if score < self.settings.grounding_threshold:
            return score, None, set()
        raw = chunk.text[start:end]
        # a quote can run across two speaker turns; keep the longer side, never the "[T7] Name (role):" label
        pieces = [p for p in _TURN_LABEL.split(raw) if p.strip()] or [raw]
        best = max(pieces, key=len)
        offset = start + max(raw.find(best), 0)
        text = " ".join(re.sub(r"\[/?CONTEXT\]", "", best).split())
        speaker, turn = self._speaker_at(chunk, offset, turns)
        allowed = numbers_in(quote, include_words=True) | numbers_in(index.window(start, end), include_words=True)
        return score, Evidence(quote=text or quote.strip(), speaker=speaker, turn=turn), allowed

    @staticmethod
    def _speaker_at(chunk: Chunk, pos: int, turns: dict[int, Turn]) -> tuple[str | None, int | None]:
        last = None
        for m in _TURN_MARK.finditer(chunk.text, 0, max(0, pos) + 1):
            last = m
        if not last:
            return None, None
        t = turns.get(int(last.group(1)))
        return (t.speaker if t else None), int(last.group(1))

    def _verify_chunk(self, chunk: Chunk, result: dict, turns: dict[int, Turn]) -> tuple[list[Fact], int, list[str]]:
        # blank out the [CONTEXT] overlap so nothing can be "found" there
        body = chunk.text
        cut = body.find("[/CONTEXT]")
        index = TextIndex(body if cut == -1 else " " * (cut + 10) + body[cut + 10:])
        facts: list[Fact] = []
        rejected: list[str] = []
        count = 0

        def add(category: str, claim: str, quote: str, parts: list[str | None], fields: dict, speaker: str | None):
            score, ev, allowed = self._evidence(index, chunk, quote, turns)
            if ev is None:
                rejected.append(f"{category}: quote not found ({score:.2f}): {claim[:80]}")
                return
            missing = unsupported_numbers(parts, allowed)
            if missing:
                rejected.append(f"{category}: numbers not in source {missing}: {claim[:80]}")
                return
            facts.append(Fact("", category, claim.strip(), [ev], chunk.index, ev.speaker or speaker,
                              {k: v for k, v in fields.items() if v}, score, allowed))

        for it in result.get("commentary") or []:
            count += 1
            add("commentary", it.get("claim", ""), it.get("evidence", ""), [it.get("claim")], {}, it.get("speaker"))
        for it in result.get("guidance") or []:
            count += 1
            add("guidance", it.get("claim", ""), it.get("evidence", ""),
                [it.get("claim"), it.get("target"), it.get("timeframe")],
                {k: it.get(k) for k in ("metric", "target", "timeframe")}, it.get("speaker"))
        for it in result.get("segments") or []:
            count += 1
            add("segment", it.get("claim", ""), it.get("evidence", ""), [it.get("claim")],
                {"segment": it.get("segment")}, it.get("speaker"))
        for it in result.get("metrics") or []:
            count += 1
            add("metric", f"{it.get('metric', '')}: {it.get('value', '')}", it.get("evidence", ""),
                [it.get("value"), it.get("change"), it.get("context")],
                {k: it.get(k) for k in ("metric", "value", "period", "change", "context")}, it.get("speaker"))
        for it in result.get("risks") or []:
            count += 1
            add("risk", it.get("claim", ""), it.get("evidence", ""), [it.get("claim")], {}, it.get("speaker"))
        for it in result.get("tone_signals") or []:
            count += 1
            add("tone", it.get("signal", ""), it.get("evidence", ""), [it.get("signal")],
                {"polarity": it.get("polarity")}, None)

        for it in result.get("qa") or []:
            count += 1
            a_score, a_ev, allowed = self._evidence(index, chunk, it.get("answer_evidence", ""), turns)
            if a_ev is None:
                rejected.append(f"qa: answer quote not found ({a_score:.2f}): {it.get('question', '')[:80]}")
                continue
            evidence = [a_ev]
            _, q_ev, q_allowed = self._evidence(index, chunk, it.get("question_evidence", ""), turns)
            if q_ev is not None:
                evidence.insert(0, q_ev)
                allowed = allowed | q_allowed
            missing = unsupported_numbers([it.get("question"), it.get("answer")], allowed)
            if missing:
                rejected.append(f"qa: numbers not in source {missing}: {it.get('question', '')[:80]}")
                continue
            fields = {k: it.get(k) for k in ("question", "answer", "asked_by", "firm", "answered_by")}
            fields["asked_by"] = fields["asked_by"] or (q_ev.speaker if q_ev else None)
            fields["answered_by"] = fields["answered_by"] or a_ev.speaker
            facts.append(Fact("", "qa", f"{it.get('question', '')} -> {it.get('answer', '')}", evidence, chunk.index,
                              a_ev.speaker, {k: v for k, v in fields.items() if v}, a_score, allowed))
        return facts, count, rejected

    @staticmethod
    def _dedupe(facts: list[Fact]) -> list[Fact]:
        def words(s: str) -> set[str]:
            return set(re.findall(r"[a-z0-9.]+", s.lower()))

        out: list[Fact] = []
        for f in facts:
            mine = words(f.claim)
            twin = next((g for g in out if g.category == f.category and mine and words(g.claim)
                         and len(mine & words(g.claim)) / len(mine | words(g.claim)) >= 0.8), None)
            if twin is None:
                out.append(f)
                continue
            for ev in f.evidence:
                if len(twin.evidence) < 3 and all(ev.quote != e.quote for e in twin.evidence):
                    twin.evidence.append(ev)
            twin.allowed |= f.allowed
        return out

    # --- reduce ---

    def _reduce(self, facts: list[Fact], company: str, period: str | None) -> tuple[dict, str, dict[str, Fact]]:
        pool = {f.id: f for f in facts}
        if not facts:
            return {}, "none", pool
        block = "\n".join(f.line() for f in facts)
        strategy = "single"
        if estimate_tokens(block) > self.settings.reduce_max_tokens:
            strategy = "hierarchical"
            merged = self._consolidate(facts)
            pool.update({c.id: c for c in merged})
            block = "\n".join(c.line() for c in merged)
        reduced = self.llm.generate_json(prompts.reduce_prompt(company, period, block), prompts.REDUCE_SCHEMA,
                                         system=prompts.REDUCE_SYSTEM, stage="reduce",
                                         max_output_tokens=max(12000, self.settings.llm_max_output_tokens))
        return reduced, strategy, pool

    def _consolidate(self, facts: list[Fact]) -> list[Fact]:
        """When the fact list is too long for one reduce call, merge it category by category first."""
        by_cat: dict[str, list[Fact]] = {}
        for f in facts:
            by_cat.setdefault(f.category, []).append(f)
        out: list[Fact] = []
        for cat, items in by_cat.items():
            if len(items) <= 12:
                groups = [{"claim": f.claim, "refs": [f.id]} for f in items]
            else:
                res = self.llm.generate_json(prompts.consolidate_prompt(cat, "\n".join(f.line() for f in items)),
                                             prompts.CONSOLIDATE_SCHEMA, system=prompts.CONSOLIDATE_SYSTEM, stage="map")
                groups = res.get("facts") or []
            lookup = {f.id: f for f in items}
            for g in groups:
                members = [lookup[r] for r in self._ref_ids(g.get("refs") or [], "F") if r in lookup]
                if not members:
                    continue
                allowed: set[str] = set()
                fields: dict[str, Any] = {}
                evidence: list[Evidence] = []
                for m in members:
                    allowed |= m.allowed | numbers_in(m.claim)
                    fields = {**m.fields, **fields}
                    evidence += m.evidence
                claim = g.get("claim") or members[0].claim
                if unsupported_numbers([claim], allowed):
                    claim = members[0].claim  # merging may not introduce numbers either
                out.append(Fact(f"C{len(out) + 1:03d}", cat, claim, evidence[:3], members[0].chunk, members[0].speaker,
                                fields, min(m.support for m in members), allowed, refs=[m.id for m in members]))
        return out

    @staticmethod
    def _ref_ids(refs: list[Any], prefix: str | None = None) -> list[str]:
        out: list[str] = []
        for r in refs:
            for m in _REF.finditer(str(r)):
                if prefix and m.group(1).upper() != prefix:
                    continue
                rid = f"{m.group(1).upper()}{int(m.group(2)):03d}"
                if rid not in out:
                    out.append(rid)
        return out

    # --- final check + assembly ---

    def _assemble(self, reduced: dict, pool: dict[str, Fact], doc: ExtractedTranscript, meta: SummaryMeta,
                  warnings: list[str]) -> ConcallSummary:
        dropped = 0
        period_numbers = numbers_in(doc.period_label or "") | numbers_in(doc.call_date.isoformat() if doc.call_date else "")

        def resolve(refs: list[Any]) -> list[Fact]:
            return [pool[r] for r in self._ref_ids(refs) if r in pool]

        def check(entry: dict, parts: list[str | None]) -> tuple[bool, list[Evidence], list[Fact]]:
            nonlocal dropped
            facts = resolve(entry.get("refs") or [])
            if not facts:
                dropped += 1
                return False, [], []
            allowed = set(period_numbers)
            for f in facts:
                allowed |= f.allowed | numbers_in(f.claim) | numbers_in(" ".join(str(v) for v in f.fields.values()))
            missing = unsupported_numbers(parts, allowed)
            if missing:
                dropped += 1
                log.info("final check dropped an item with numbers %s not in its facts: %s", missing, (parts[0] or "")[:80])
                return False, [], []
            evidence: list[Evidence] = []
            for f in facts:
                for ev in f.evidence:
                    if len(evidence) < 3 and all(ev.quote != e.quote for e in evidence):
                        evidence.append(ev)
            return True, evidence, facts

        def entries(key: str) -> list[dict]:
            value = reduced.get(key) if isinstance(reduced, dict) else None
            return [x for x in value or [] if isinstance(x, dict)]

        simple: dict[str, list[Item]] = {"tldr": [], "management_commentary": [], "risks": []}
        for key, bucket in simple.items():
            for e in entries(key):
                ok, ev, _ = check(e, [e.get("text")])
                if ok and e.get("text"):
                    bucket.append(Item(text=e["text"].strip(), evidence=ev))

        guidance = []
        for e in entries("guidance"):
            ok, ev, _ = check(e, [e.get("text"), e.get("target"), e.get("timeframe")])
            if ok and e.get("text"):
                guidance.append(GuidanceItem(text=e["text"].strip(), metric=e.get("metric") or None,
                                             target=e.get("target") or None, timeframe=e.get("timeframe") or None,
                                             evidence=ev))
        segments = []
        for e in entries("segment_performance"):
            ok, ev, _ = check(e, [e.get("notes")])
            if ok and e.get("segment") and e.get("notes"):
                segments.append(SegmentItem(segment=e["segment"].strip(), notes=e["notes"].strip(), evidence=ev))
        metrics = []
        for e in entries("key_metrics"):
            ok, ev, _ = check(e, [e.get("value"), e.get("change"), e.get("context")])
            if ok and e.get("metric") and e.get("value"):
                metrics.append(MetricItem(metric=e["metric"].strip(), value=str(e["value"]).strip(),
                                          period=e.get("period") or None, change=e.get("change") or None,
                                          context=e.get("context") or None, evidence=ev))
        qa = []
        for e in entries("notable_qa"):
            ok, ev, facts = check(e, [e.get("question"), e.get("answer")])
            if ok and e.get("question") and e.get("answer"):
                src = next((f.fields for f in facts if f.category == "qa"), {})
                qa.append(QAItem(question=e["question"].strip(), answer=e["answer"].strip(),
                                 asked_by=e.get("asked_by") or src.get("asked_by"),
                                 firm=e.get("firm") or src.get("firm"),
                                 answered_by=e.get("answered_by") or src.get("answered_by"), evidence=ev))

        lexicon = lexicon_tone(doc.turns)
        tone_in = reduced.get("tone") if isinstance(reduced, dict) else None
        llm_score = llm_label = rationale = shift = None
        tone_ev: list[Evidence] = []
        if isinstance(tone_in, dict) and tone_in.get("label"):
            try:
                llm_score = max(-1.0, min(1.0, float(tone_in.get("score", 0.0))))
            except (TypeError, ValueError):
                llm_score = None
            llm_label = str(tone_in["label"])
            rationale = tone_in.get("rationale") or None
            shift = tone_in.get("shift_in_qa") or None
            tone_ev = [f.evidence[0] for f in resolve(tone_in.get("refs") or []) if f.evidence][:3]
        score = blend(llm_score, lexicon.overall)
        tone = Tone(label=label_for(score), score=score, llm_label=llm_label, llm_score=llm_score, lexicon=lexicon,
                    rationale=rationale, shift_in_qa=shift, evidence=tone_ev)

        analysts = [Person(name=p.name, firm=p.firm) for p in doc.analysts]
        for t in doc.turns:
            if t.role == "analyst" and not any(a.name == t.speaker for a in analysts):
                analysts.append(Person(name=t.speaker, firm=t.firm))
        participants = Participants(management=[Person(name=p.name, designation=p.designation) for p in doc.management],
                                    analysts=analysts)

        total = sum(len(x) for x in simple.values()) + len(guidance) + len(segments) + len(metrics) + len(qa)
        quality = Quality(final_items=total, final_items_dropped=dropped, warnings=list(warnings))
        if total and len(simple["tldr"]) < 3:
            quality.warnings.append(f"only {len(simple['tldr'])} TL;DR bullets survived the final check")

        return ConcallSummary(
            id=meta.summary_id, company=meta.company, company_key=meta.company_key, scrip_code=meta.scrip_code,
            nse_symbol=meta.nse_symbol, isin=meta.isin, sector=meta.sector, quarter=doc.period_label,
            fiscal_year=doc.fiscal_year, call_date=doc.call_date.isoformat() if doc.call_date else None,
            source=meta.source, source_url=meta.source_url, sources=[SourceRef(**s) for s in meta.sources],
            tldr=simple["tldr"], management_commentary=simple["management_commentary"], guidance=guidance,
            segment_performance=segments, key_metrics=metrics, notable_qa=qa, risks=simple["risks"], tone=tone,
            participants=participants, quality=quality, generated_at=now_ist().isoformat(timespec="seconds"),
        )
