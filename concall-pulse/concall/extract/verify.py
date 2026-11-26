"""Is this PDF really a call transcript? Decided from the content, not the filing's label.

Plenty of "transcript" filings are a one-page letter with an audio link, a
letter pointing to the company website, or a scan with no text layer.
"""

from __future__ import annotations

import re

from ..models import DocumentKind, ExtractedTranscript

_URL = re.compile(r"(?:https?://|www\.)[^\s<>\"')]+", re.I)
_AUDIO = re.compile(r"\baudio\b|\brecording\b|webcast|\.mp3|\.m4a|\.wav|youtube|youtu\.be|vimeo", re.I)
_TRANSCRIPT_WORD = re.compile(r"\btranscripts?\b", re.I)
_CALL_MARKERS = re.compile(
    r"ladies and gentlemen|moderator\s*:|operator\s*:|thank you(?: very much)?\b|next question|"
    r"question[- ]and[- ]answer|good (?:morning|afternoon|evening)", re.I)


def _links(text: str) -> list[str]:
    out: list[str] = []
    for raw in _URL.findall(text):
        url = raw.rstrip(".,;")
        if url.lower().startswith("www."):
            url = "https://" + url
        if url not in out:
            out.append(url)
    return out


def assess(doc: ExtractedTranscript, raw_text: str) -> tuple[DocumentKind, list[str], list[str], list[str]]:
    words = doc.word_count
    turns = len(doc.turns)
    markers = len(_CALL_MARKERS.findall(doc.text))
    analysts = sum(1 for t in doc.turns if t.role == "analyst")
    links = _links(raw_text)
    audio_links = [u for u in links if _AUDIO.search(u)]
    transcript_links = [u for u in links if u.lower().split("?")[0].endswith(".pdf") or "transcript" in u.lower()]
    reasons = [f"{words} words", f"{turns} speaker turns", f"{markers} call markers", f"{analysts} analyst turns"]
    raw_words = len(raw_text.split())

    if turns >= 8 and markers >= 3 and words >= 700:
        return DocumentKind.TRANSCRIPT, reasons, audio_links, transcript_links
    if words >= 1500 and markers >= 8:
        return DocumentKind.TRANSCRIPT, reasons + ["call markers, unclear speaker labels"], audio_links, transcript_links
    if words >= 3000 and turns >= 4:
        return DocumentKind.TRANSCRIPT, reasons + ["long and conversational"], audio_links, transcript_links

    if 8 <= raw_words < 1200:
        if transcript_links and _TRANSCRIPT_WORD.search(raw_text):
            return DocumentKind.LINK_ONLY, reasons + ["short letter linking to a transcript"], audio_links, transcript_links
        if audio_links or _AUDIO.search(raw_text):
            return DocumentKind.AUDIO_ONLY, reasons + ["short letter about an audio recording"], audio_links, transcript_links
    if raw_words < 30:
        return DocumentKind.UNREADABLE, reasons + ["no usable text layer"], audio_links, transcript_links
    return DocumentKind.NOT_TRANSCRIPT, reasons + ["no call structure found"], audio_links, transcript_links
