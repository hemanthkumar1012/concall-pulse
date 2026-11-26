"""Stage 2: PDF extraction, cleaning, speakers, metadata, content verification."""

from __future__ import annotations

from datetime import date, datetime

import pytest

from concall.extract import extract_transcript
from concall.extract.clean import clean_pages, reflow, strip_cover
from concall.extract.metadata import infer_call_date, infer_period, quarter_from_call_date, quarter_from_period_end
from concall.extract.pdf import ocr_available
from concall.extract.speakers import parse_participants, segment_turns
from concall.models import DocumentKind


@pytest.fixture(scope="module")
def doc():
    from pathlib import Path

    data = (Path(__file__).parent / "fixtures" / "acme_q2fy27_transcript.pdf").read_bytes()
    return extract_transcript(data)


def test_transcript_is_recognised(doc):
    assert doc.kind == DocumentKind.TRANSCRIPT
    assert doc.page_count == 3


def test_cover_letter_and_boilerplate_removed(doc):
    assert "Dear Sir" not in doc.text and "Phiroze Jeejeebhoy" not in doc.text
    assert "Page 2 of 3" not in doc.text
    assert "Pune 411019" not in doc.text
    assert doc.removed_boilerplate >= 2
    assert "Dear Sir" in doc.raw_text  # raw text keeps everything


def test_metadata(doc):
    assert doc.period_label == "Q2 FY27"
    assert doc.quarter == "Q2" and doc.fiscal_year == "FY27"
    assert doc.call_date == date(2026, 10, 20)
    assert doc.detected_company == "Acme Widgets Limited"


def test_participants(doc):
    names = [p.name for p in doc.management]
    assert names == ["Arjun Rao", "Kavita Shah", "Vikram Iyer"]
    assert doc.management[1].designation == "Chief Financial Officer"


def test_speaker_turns_and_roles(doc):
    speakers = {t.speaker: t.role for t in doc.turns}
    assert speakers["Moderator"] == "moderator"
    assert speakers["Arjun Rao"] == "management"
    assert speakers["Kavita Shah"] == "management"
    for analyst in ("Rahul Jain", "Priya Mehta", "Sandeep Kumar", "Anita Desai"):
        assert speakers[analyst] == "analyst", analyst  # Anita speaks only once
    firms = {t.speaker: t.firm for t in doc.turns if t.role == "analyst"}
    assert firms["Rahul Jain"] == "Dolat Capital"
    assert firms["Priya Mehta"] == "Kotak Institutional Equities"
    qa_start = next(t.index for t in doc.turns if t.section == "qa")
    assert doc.turns[qa_start - 1].speaker == "Moderator"
    assert all(t.section == "opening" for t in doc.turns[:qa_start])


def test_two_column_page_read_column_by_column(fixtures):
    d = extract_transcript((fixtures / "two_column.pdf").read_bytes())
    assert d.columns_detected == 1
    text = d.raw_text
    assert text.index("Left column sentence number 30") < text.index("Right column sentence number 1 ")


def test_audio_only_letter(fixtures):
    d = extract_transcript((fixtures / "audio_letter.pdf").read_bytes())
    assert d.kind == DocumentKind.AUDIO_ONLY
    assert d.audio_links == ["https://www.acmewidgets.example/investors/q2fy27-earnings-call-audio.mp3"]


@pytest.mark.skipif(not ocr_available(), reason="tesseract not installed")
def test_ocr_fallback_for_scanned_pages(fixtures):
    d = extract_transcript((fixtures / "scanned_page.pdf").read_bytes())
    assert d.ocr_pages == [1]
    assert "1,250 crore" in d.raw_text


def test_unreadable_without_ocr(fixtures, settings):
    settings.ocr_enabled = False
    d = extract_transcript((fixtures / "scanned_page.pdf").read_bytes(), settings)
    assert d.kind == DocumentKind.UNREADABLE


def test_corrupt_pdf_does_not_crash():
    d = extract_transcript(b"%PDF-1.4 this is not really a pdf")
    assert d.kind == DocumentKind.UNREADABLE


# ------------------------------------------------------------- unit helpers
def test_boilerplate_detection():
    body = [[f"Speaker {p}: unique sentence {chr(97 + j)} on page {chr(97 + p)}" for j in range(10)] for p in range(5)]
    pages = [["ACME LTD | Q2 FY27 Earnings Call"] + body[p] + [f"Page {p + 1} of 5"] for p in range(5)]
    cleaned, removed = clean_pages(pages)
    assert cleaned == body
    assert removed == 10


def test_strip_cover_only_when_letter_like():
    letter = ["To, BSE Limited", "Dear Sir", "Sub: transcript"]
    body = ["Moderator: Ladies and gentlemen, welcome"]
    assert strip_cover([letter, body]) == ([body], [0])
    not_letter = ["Some unrelated title page"]
    assert strip_cover([not_letter, body]) == ([not_letter, body], [])


def test_reflow_joins_wrapped_lines_and_dehyphenates():
    lines = ["Arjun Rao: We invested in infra-", "structure and the results", "were good.", "Kavita Shah: Thank you."]
    out = reflow(lines).split("\n")
    assert out == ["Arjun Rao: We invested in infrastructure and the results were good.", "Kavita Shah: Thank you."]


def test_labels_that_are_not_speakers_are_ignored():
    text = "\n".join([
        "Moderator: Welcome everyone.",
        "Note: figures are consolidated.",
        "Revenue: grew strongly.",
        "Mr. Salil Parekh: Thank you.",
        "Moderator: Next question.",
        "Mr. Salil Parekh: Sure.",
    ])
    turns = segment_turns(text)
    assert [t.speaker for t in turns] == ["Moderator", "Salil Parekh", "Moderator", "Salil Parekh"]
    assert "Note: figures" in turns[0].text


def test_participants_block_variants():
    head = "COMPANY PARTICIPANTS:\nMR. SALIL PAREKH - CHIEF EXECUTIVE OFFICER\nJayesh S - CFO\nANALYSTS:\nRavi Menon - XYZ Securities"
    mgmt, analysts = parse_participants(head)
    assert [p.name for p in mgmt] == ["Salil Parekh", "Jayesh S"]
    assert analysts[0].name == "Ravi Menon" and analysts[0].firm == "XYZ Securities"


@pytest.mark.parametrize("text, expected", [
    ("Welcome to the Q2 FY27 earnings call. In Q2 FY27 we grew.", "Q2 FY27"),
    ("results for the quarter ended September 30, 2026", "Q2 FY27"),
    ("results for the quarter ended 31st December, 2026", "Q3 FY27"),
    ("our fourth quarter of fiscal 2026 was strong", "Q4 FY26"),
    ("Q1FY2027 performance", "Q1 FY27"),
    ("FY27 Q3 update", "Q3 FY27"),
])
def test_infer_period(text, expected):
    assert infer_period(text)[2] == expected


def test_period_falls_back_to_call_date():
    assert infer_period("no explicit period here", date(2026, 10, 20))[2] == "Q2 FY27"
    assert quarter_from_call_date(date(2026, 5, 2)) == (4, 2026)
    assert quarter_from_period_end(3, 2027) == (4, 2027)
    assert quarter_from_period_end(6, 2026) == (1, 2027)


def test_infer_call_date_prefers_held_on():
    text = "Letter dated October 24, 2026. The call held on Monday, October 20, 2026 discussed results."
    assert infer_call_date(text, datetime(2026, 10, 24)) == date(2026, 10, 20)
