"""PDF (or plain text) -> clean, speaker-segmented transcript with metadata."""

from __future__ import annotations

from datetime import datetime

from ..config import Settings
from ..models import DocumentKind, ExtractedTranscript
from .clean import clean_pages, normalise_unicode, reflow, strip_cover
from .metadata import detect_company, infer_call_date, infer_period
from .pdf import extract_pdf
from .speakers import parse_participants, segment_turns
from .verify import assess


def extract_transcript(data: bytes, settings: Settings | None = None,
                       filed_at: datetime | None = None) -> ExtractedTranscript:
    settings = settings or Settings()
    pdf = extract_pdf(data, ocr_enabled=settings.ocr_enabled, ocr_lang=settings.ocr_lang, ocr_dpi=settings.ocr_dpi,
                      min_chars=settings.min_chars_per_page, tesseract_cmd=settings.tesseract_cmd)
    raw_pages = [[normalise_unicode(line) for line in page] for page in pdf.pages]
    raw_text = "\n\n".join("\n".join(p) for p in raw_pages)

    cleaned, removed = clean_pages(raw_pages)
    body_pages, _cover = strip_cover(cleaned)
    text = reflow([line for page in body_pages for line in page])
    head = "\n".join("\n".join(p) for p in cleaned[:4])

    doc = _build(text, raw_text, head, pdf.page_count, filed_at)
    doc.ocr_pages = pdf.ocr_pages
    doc.removed_boilerplate = removed
    doc.columns_detected = pdf.multi_column_pages
    doc.kind, doc.kind_reasons, doc.audio_links, doc.transcript_links = assess(doc, raw_text)
    return doc


def transcript_from_text(text: str, filed_at: datetime | None = None) -> ExtractedTranscript:
    """Same downstream processing for text we did not get from a PDF (audio transcription)."""
    lines = [normalise_unicode(x) for x in text.splitlines() if x.strip()]
    body = reflow(lines)
    doc = _build(body, "\n".join(lines), "\n".join(lines[:60]), 0, filed_at)
    doc.kind = DocumentKind.TRANSCRIPT
    doc.kind_reasons = ["audio transcription"]
    return doc


def _build(text: str, raw_text: str, head: str, pages: int, filed_at: datetime | None) -> ExtractedTranscript:
    management, analysts = parse_participants(head)
    turns = segment_turns(text, management, analysts)
    call_date = infer_call_date(head + "\n" + text[:6000], filed_at)
    quarter, fy, label = infer_period(text, call_date, filed_at)
    return ExtractedTranscript(
        text=text, raw_text=raw_text, page_count=pages, turns=turns, management=management, analysts=analysts,
        quarter=quarter, fiscal_year=fy, period_label=label, call_date=call_date, detected_company=detect_company(head),
    )


__all__ = ["extract_transcript", "transcript_from_text"]
