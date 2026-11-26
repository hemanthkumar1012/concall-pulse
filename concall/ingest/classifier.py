"""Guess from the metadata alone whether a filing is a concall transcript.

This only has to be good at not missing transcripts. Filing styles vary a lot (some
banks file them as "Analyst / Investor Meet" with the subject "Intimation attached",
some put audio links under "Earnings Call Transcript"), so anything that looks like
an analyst-meet filing but says nothing specific comes back as a CANDIDATE and the
PDF content check (extract/verify.py) makes the final call.
"""

from __future__ import annotations

import re

from ..models import Announcement, Classification, FilingKind

_TRANSCRIPT = re.compile(r"\btranscripts?\b|\btranscription\b", re.I)
_TRANSCRIPT_FUTURE = re.compile(
    r"transcripts?\s+(?:of\s+the\s+\w+(?:\s+\w+){0,4}\s+)?(?:will|shall|would)\s+be|"
    r"transcripts?\s+(?:is|are)\s+(?:yet|not\s+yet)",
    re.I,
)
_AUDIO = re.compile(r"\baudio\b|\brecordings?\b|\bwebcast\b|\bvideo\b|\baudio[-\s]?visual\b|\bweb\s?link\b", re.I)
_INTIMATION = re.compile(
    r"\bschedule[sd]?\b|\bto\s+be\s+held\b|\bwill\s+be\s+held\b|\bproposed\b|\binvitation\b|"
    r"\bupcoming\b|\bplease\s+join\b|\bdial[-\s]?in\b|\bforthcoming\b",
    re.I,
)
_PRESENTATION = re.compile(r"\bpresentation\b|\binvestor\s+deck\b|\bfact\s?sheet\b", re.I)
_ANALYST_CONTEXT = re.compile(
    r"\banalysts?\b|\binstitutional\s+investors?\b|\binvestors?\s+(?:meet|call|conference)\b|"
    r"\bearnings\s+(?:conference\s+)?call\b|\bconference\s+call\b|\bcon\.?\s?call\b|\bconcall\b|"
    r"\binvestor\s+meet\b|\bearnings\s+call\b",
    re.I,
)
_BSE_TRANSCRIPT_SUBCAT = re.compile(r"earnings\s+call\s+transcript", re.I)


def _filename(ann: Announcement) -> str:
    if not ann.attachment_url:
        return ""
    return ann.attachment_url.rsplit("/", 1)[-1].lower()


def classify(ann: Announcement) -> Classification:
    meta = " | ".join(x for x in (ann.subject, ann.description, ann.category, ann.subcategory) if x)
    # the sub-category is judged separately: "Earnings Call Transcript" is also used for audio links
    free_text = " | ".join(x for x in (ann.subject, ann.description, ann.category) if x)
    fname = _filename(ann)
    reasons: list[str] = []

    has_transcript = bool(_TRANSCRIPT.search(free_text)) or "transcript" in fname
    future_transcript = bool(_TRANSCRIPT_FUTURE.search(meta))
    has_audio = bool(_AUDIO.search(meta)) or bool(ann.audio_url) or any(
        w in fname for w in ("audio", "recording", "webcast")
    )
    has_intimation = bool(_INTIMATION.search(meta))
    has_presentation = bool(_PRESENTATION.search(meta)) or "presentation" in fname
    analyst_context = bool(_ANALYST_CONTEXT.search(meta)) or any(
        w in fname for w in ("concall", "earningscall", "earnings_call", "analyst", "investorcall")
    )
    bse_transcript_subcat = bool(_BSE_TRANSCRIPT_SUBCAT.search(ann.subcategory or ""))

    if has_transcript:
        reasons.append("mentions transcript")
    if has_audio:
        reasons.append("mentions audio/recording")
    if has_intimation:
        reasons.append("schedule/intimation wording")
    if analyst_context:
        reasons.append("analyst/concall context")
    if bse_transcript_subcat:
        reasons.append("BSE sub-category 'Earnings Call Transcript'")

    # 1. explicit transcript wording or the dedicated sub-category
    if has_transcript and not future_transcript:
        if has_audio and not re.search(r"transcript", ann.subject or "", re.I) and "transcript" not in fname:
            # "audio recording ... transcript" only in a long description: keep as candidate
            return Classification(FilingKind.TRANSCRIPT_CANDIDATE, 0.6, reasons)
        return Classification(FilingKind.TRANSCRIPT, 0.95 if bse_transcript_subcat else 0.9, reasons)

    if bse_transcript_subcat:
        if has_audio:
            # seen in the wild: audio links filed under the transcript sub-category
            return Classification(FilingKind.AUDIO_RECORDING, 0.7, reasons)
        return Classification(FilingKind.TRANSCRIPT, 0.85, reasons)

    # 2. analyst-meet filings without explicit wording
    if analyst_context or future_transcript:
        if has_audio:
            return Classification(FilingKind.AUDIO_RECORDING, 0.8, reasons)
        if has_presentation:
            return Classification(FilingKind.PRESENTATION, 0.8, reasons)
        if has_intimation:
            return Classification(FilingKind.MEET_INTIMATION, 0.75, reasons)
        return Classification(FilingKind.TRANSCRIPT_CANDIDATE, 0.5, reasons + ["needs content check"])

    return Classification(FilingKind.OTHER, 0.9, reasons or ["no concall signal"])
