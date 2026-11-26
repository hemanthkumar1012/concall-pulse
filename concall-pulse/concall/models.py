"""Core data objects passed between the stages."""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from datetime import date, datetime
from enum import Enum
from typing import Any


class FilingKind(str, Enum):
    """What an announcement is, judged from its metadata only."""

    TRANSCRIPT = "transcript"                # metadata clearly says transcript
    TRANSCRIPT_CANDIDATE = "candidate"       # analyst-meet filing, needs the PDF to decide
    AUDIO_RECORDING = "audio_recording"      # audio / video / webcast link only
    MEET_INTIMATION = "meet_intimation"      # schedule of an upcoming call
    PRESENTATION = "presentation"
    OTHER = "other"


class DocumentKind(str, Enum):
    """What a downloaded document really is, judged from its content."""

    TRANSCRIPT = "transcript"
    AUDIO_ONLY = "audio_only"          # covering letter that only points to an audio recording
    LINK_ONLY = "link_only"            # covering letter that points to a transcript elsewhere
    NOT_TRANSCRIPT = "not_transcript"
    UNREADABLE = "unreadable"          # no text layer and OCR unavailable / failed


class JobStatus(str, Enum):
    QUEUED = "queued"
    RUNNING = "running"
    RETRY = "retry"
    DONE = "done"
    DUPLICATE = "duplicate"
    SKIPPED = "skipped"
    AWAITING_TRANSCRIPT = "awaiting_transcript"
    FAILED = "failed"


@dataclass
class Announcement:
    """One exchange disclosure, normalised across NSE and BSE."""

    source: str                      # "NSE" | "BSE"
    source_id: str                   # NSE seq_id / BSE NEWSID
    company_name: str
    subject: str = ""
    description: str = ""
    category: str = ""
    subcategory: str = ""
    filed_at: datetime | None = None
    attachment_url: str | None = None
    attachment_size: int | None = None
    nse_symbol: str | None = None
    bse_code: str | None = None
    isin: str | None = None
    industry: str | None = None
    xbrl_url: str | None = None
    audio_url: str | None = None
    raw: dict[str, Any] = field(default_factory=dict)

    @property
    def uid(self) -> str:
        return f"{self.source}:{self.source_id}"

    def classification_text(self) -> str:
        """All text fields that can tell us what the filing is, including the file name."""
        name = ""
        if self.attachment_url:
            name = self.attachment_url.rsplit("/", 1)[-1]
        return " | ".join(
            x for x in (self.subject, self.description, self.category, self.subcategory, name) if x
        )

    def to_dict(self) -> dict[str, Any]:
        d = asdict(self)
        d["filed_at"] = self.filed_at.isoformat() if self.filed_at else None
        return d


@dataclass
class Classification:
    kind: FilingKind
    confidence: float
    reasons: list[str] = field(default_factory=list)

    @property
    def should_process(self) -> bool:
        return self.kind in (FilingKind.TRANSCRIPT, FilingKind.TRANSCRIPT_CANDIDATE)


@dataclass
class Turn:
    index: int
    speaker: str
    role: str                 # moderator | management | analyst | unknown
    text: str
    section: str = "opening"  # opening | qa
    firm: str | None = None
    page: int | None = None

    def label(self) -> str:
        extra = f", {self.firm}" if self.firm else ""
        return f"{self.speaker} ({self.role}{extra})"


@dataclass
class Participant:
    name: str
    designation: str | None = None   # management
    firm: str | None = None          # analysts


@dataclass
class ExtractedTranscript:
    text: str                                  # clean body text (cover letter removed)
    raw_text: str                              # all pages, before cleaning
    page_count: int
    ocr_pages: list[int] = field(default_factory=list)
    turns: list[Turn] = field(default_factory=list)
    management: list[Participant] = field(default_factory=list)
    analysts: list[Participant] = field(default_factory=list)
    quarter: str | None = None                 # "Q2"
    fiscal_year: str | None = None             # "FY27"
    period_label: str | None = None            # "Q2 FY27"
    call_date: date | None = None
    detected_company: str | None = None
    kind: DocumentKind = DocumentKind.TRANSCRIPT
    kind_reasons: list[str] = field(default_factory=list)
    audio_links: list[str] = field(default_factory=list)
    transcript_links: list[str] = field(default_factory=list)
    removed_boilerplate: int = 0
    columns_detected: int = 0

    @property
    def word_count(self) -> int:
        return len(self.text.split())

    @property
    def ocr_used(self) -> bool:
        return bool(self.ocr_pages)
