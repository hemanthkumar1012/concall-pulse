"""Summary schema (v2). A superset of the example schema in the brief; to_v1() gives the original shape."""

from __future__ import annotations

from typing import Any

from pydantic import BaseModel, Field


class Evidence(BaseModel):
    quote: str
    speaker: str | None = None
    turn: int | None = None


class Item(BaseModel):
    text: str
    evidence: list[Evidence] = Field(default_factory=list)


class GuidanceItem(Item):
    metric: str | None = None
    target: str | None = None
    timeframe: str | None = None


class SegmentItem(BaseModel):
    segment: str
    notes: str
    evidence: list[Evidence] = Field(default_factory=list)


class MetricItem(BaseModel):
    metric: str
    value: str
    period: str | None = None
    change: str | None = None
    context: str | None = None
    evidence: list[Evidence] = Field(default_factory=list)


class QAItem(BaseModel):
    question: str
    answer: str
    asked_by: str | None = None
    firm: str | None = None
    answered_by: str | None = None
    evidence: list[Evidence] = Field(default_factory=list)


class LexiconTone(BaseModel):
    prepared_remarks: float | None = None
    qa_answers: float | None = None
    overall: float | None = None
    hedging_per_1k_words: float | None = None
    positive_hits: int = 0
    negative_hits: int = 0


class Tone(BaseModel):
    label: str = "neutral"  # very_positive | positive | neutral | cautious | negative
    score: float = 0.0      # -1..1, blend of LLM and lexicon
    llm_label: str | None = None
    llm_score: float | None = None
    lexicon: LexiconTone = Field(default_factory=LexiconTone)
    rationale: str | None = None
    shift_in_qa: str | None = None
    evidence: list[Evidence] = Field(default_factory=list)


class SourceRef(BaseModel):
    exchange: str
    announcement_id: str | None = None
    url: str | None = None
    filed_at: str | None = None


class Person(BaseModel):
    name: str
    designation: str | None = None
    firm: str | None = None


class Participants(BaseModel):
    management: list[Person] = Field(default_factory=list)
    analysts: list[Person] = Field(default_factory=list)


class Quality(BaseModel):
    pages: int = 0
    words: int = 0
    ocr_used: bool = False
    ocr_pages: list[int] = Field(default_factory=list)
    speaker_turns: int = 0
    chunks: int = 0
    facts_extracted: int = 0
    facts_verified: int = 0
    facts_rejected: int = 0
    final_items: int = 0
    final_items_dropped: int = 0
    grounding_rate: float = 0.0
    reduce_strategy: str = "single"
    models: dict[str, str] = Field(default_factory=dict)
    llm_calls: int = 0
    prompt_version: str = ""
    processing_seconds: float = 0.0
    warnings: list[str] = Field(default_factory=list)


class ConcallSummary(BaseModel):
    schema_version: str = "2.1"
    id: str
    company: str
    company_key: str
    scrip_code: str | None = None
    nse_symbol: str | None = None
    isin: str | None = None
    sector: str | None = None
    quarter: str | None = None
    fiscal_year: str | None = None
    call_date: str | None = None
    source: str | None = None
    source_url: str | None = None
    source_kind: str = "transcript"  # or "audio_transcription" (provisional, until the transcript is filed)
    provisional: bool = False
    sources: list[SourceRef] = Field(default_factory=list)
    tldr: list[Item] = Field(default_factory=list)
    management_commentary: list[Item] = Field(default_factory=list)
    guidance: list[GuidanceItem] = Field(default_factory=list)
    segment_performance: list[SegmentItem] = Field(default_factory=list)
    key_metrics: list[MetricItem] = Field(default_factory=list)
    notable_qa: list[QAItem] = Field(default_factory=list)
    risks: list[Item] = Field(default_factory=list)
    tone: Tone = Field(default_factory=Tone)
    comparison: dict[str, Any] | None = None  # vs the previous call, see summarize/compare.py
    participants: Participants = Field(default_factory=Participants)
    quality: Quality = Field(default_factory=Quality)
    generated_at: str = ""

    def to_v1(self) -> dict[str, Any]:
        """Exactly the example schema from the assignment PDF."""
        return {
            "company": self.company,
            "scrip_code": self.scrip_code,
            "nse_symbol": self.nse_symbol,
            "quarter": self.quarter,
            "call_date": self.call_date,
            "source": self.source,
            "source_url": self.source_url,
            "tldr": [i.text for i in self.tldr],
            "management_commentary": [i.text for i in self.management_commentary],
            "guidance": [i.text for i in self.guidance],
            "segment_performance": [{"segment": s.segment, "notes": s.notes} for s in self.segment_performance],
            "key_metrics": [
                {"metric": m.metric, "value": m.value,
                 "context": "; ".join(x for x in (m.period, m.change, m.context) if x) or None}
                for m in self.key_metrics
            ],
            "notable_qa": [
                {"question": q.question, "answer": q.answer,
                 "asked_by": ", ".join(x for x in (q.asked_by, q.firm) if x) or None}
                for q in self.notable_qa
            ],
            "risks": [r.text for r in self.risks],
        }
