"""Build the synthetic test fixtures in tests/fixtures/.

The transcript is for a FICTIONAL company ("Acme Widgets Limited") so tests never
depend on, or misquote, a real company. It imitates the real thing: a covering
letter to the exchanges, repeated page headers/footers, "Page x of y" numbers, a
participants list, moderator turns and a Q&A session.

    python scripts/make_fixtures.py
"""

from __future__ import annotations

import io
import json
import textwrap
from pathlib import Path

from reportlab.lib.pagesizes import A4
from reportlab.pdfgen import canvas

OUT = Path(__file__).resolve().parent.parent / "tests" / "fixtures"

COVER = [
    "ACME WIDGETS LIMITED",
    "Regd. Office: Plot 12, MIDC Industrial Area, Pune 411019",
    "October 24, 2026",
    "To,",
    "BSE Limited, Phiroze Jeejeebhoy Towers, Dalal Street, Mumbai 400001. Scrip Code: 599999",
    "National Stock Exchange of India Limited, Exchange Plaza, Bandra-Kurla Complex, Mumbai. Symbol: ACMEWID",
    "Dear Sir / Madam,",
    "Sub: Transcript of the Earnings Conference Call for Q2 FY27",
    "Pursuant to Regulation 30 of the SEBI (LODR) Regulations, 2015, please find enclosed the transcript of the",
    "earnings conference call held on Monday, October 20, 2026 to discuss the results for the quarter ended",
    "September 30, 2026. The transcript is also available on the website of the Company.",
    "Yours faithfully, For Acme Widgets Limited",
    "Neha Kulkarni, Company Secretary",
]

TRANSCRIPT = """
Acme Widgets Limited Q2 FY27 Earnings Conference Call
October 20, 2026
MANAGEMENT:
Mr. Arjun Rao - Managing Director and Chief Executive Officer
Ms. Kavita Shah - Chief Financial Officer
Mr. Vikram Iyer - Head, Investor Relations
Moderator: Ladies and gentlemen, good day and welcome to the Acme Widgets Limited Q2 FY27 earnings conference call. As a reminder, all participant lines will be in the listen-only mode and there will be an opportunity for you to ask questions after the presentation concludes. I now hand the conference over to Mr. Arjun Rao, Managing Director and Chief Executive Officer. Thank you and over to you, sir.
Arjun Rao: Thank you. Good afternoon everyone and thank you for joining us. I am pleased to report a strong quarter. Our revenue from operations for Q2 FY27 stood at Rs. 1,250 crore, a growth of 12.4% over the same quarter last year. Demand in our industrial business remained robust, supported by capacity additions in the automotive and electronics sectors. Our order book at the end of the quarter was Rs. 4,800 crore, which gives us good visibility for the next six quarters.
Arjun Rao: The Industrial Automation segment grew 15% year-on-year and now contributes 62% of our revenue. The Consumer Appliances segment, however, declined 3% because of weak rural demand and an extended monsoon. Exports were Rs. 310 crore, up 21% year-on-year, led by orders from Europe and the Middle East. We commissioned the new Hosur plant during the quarter, and it is already running at about 40% utilisation.
Arjun Rao: Looking ahead, we remain confident about the second half. We expect revenue growth of 12% to 14% for the full year FY27, and we plan a capital expenditure of Rs. 600 crore in FY27, mainly for the Hosur expansion and automation of our Pune facility. I will now hand over to Kavita to take you through the financials.
Kavita Shah: Thank you, Arjun. Good afternoon everyone. EBITDA for the quarter was Rs. 231 crore and EBITDA margin was 18.5%, an improvement of 120 basis points year-on-year, helped by better product mix and softer steel prices. Profit after tax was Rs. 142 crore, up 16% year-on-year. Our net debt reduced to Rs. 180 crore from Rs. 260 crore at the end of March. Working capital days improved to 68 days from 75 days a year ago. We continue to target an EBITDA margin in the range of 18% to 19% for FY27. With that, we can open the floor for questions.
Moderator: Thank you very much. We will now begin the question-and-answer session. The first question is from the line of Rahul Jain from Dolat Capital. Please go ahead.
Rahul Jain: Thank you for the opportunity. Congratulations on a good set of numbers. My question is on the consumer segment. When do you expect the decline to reverse, and what is your outlook for the festive season?
Arjun Rao: Thanks, Rahul. We are seeing early signs of recovery in October. Channel inventory has normalised and festive season sell-through has been better than last year. We expect the consumer segment to return to growth in the third quarter, although rural demand remains a key monitorable for us.
Rahul Jain: Understood. And on margins, is the 18.5% margin sustainable given that steel prices may rise again?
Kavita Shah: Rahul, steel is about 30% of our material cost. We have price escalation clauses in most industrial contracts, so a large part of any increase can be passed through. That is why we are comfortable with the 18% to 19% band for the full year.
Moderator: Thank you. The next question is from the line of Priya Mehta from Kotak Institutional Equities. Please go ahead.
Priya Mehta: Hi, thanks for taking my question. Could you give more colour on the order book? What portion is from export customers, and what is the execution timeline?
Arjun Rao: Sure, Priya. Of the Rs. 4,800 crore order book, about 28% is from export customers. Most of these orders will be executed over the next 18 months. We also have a pipeline of tenders worth around Rs. 2,000 crore where we are in advanced discussions.
Priya Mehta: Thank you. A follow-up on the Hosur plant: when do you expect it to reach optimal utilisation?
Arjun Rao: We expect Hosur to reach about 75% utilisation by the fourth quarter of FY27, and full utilisation in FY28.
Moderator: Thank you. The next question is from the line of Sandeep Kumar from Motilal Oswal Financial Services. Please go ahead.
Sandeep Kumar: Good afternoon. My question is on the capex of Rs. 600 crore. How will you fund it, and does it change your leverage targets?
Kavita Shah: Sandeep, we will fund the capex largely through internal accruals. We generated operating cash flow of Rs. 410 crore in the first half. Our net debt to EBITDA is below 0.3 times, and we intend to keep it below 1 times even at peak capex.
Sandeep Kumar: And what are the key risks you see for the second half?
Arjun Rao: The main risks are a slowdown in global electronics demand, volatility in commodity prices, and the pace of rural recovery. We are also watching currency movements closely because exports are growing faster than the domestic business.
Moderator: Thank you. The next question is from the line of Anita Desai from ICICI Securities. Please go ahead.
Anita Desai: Thanks. What is your view on competitive intensity in industrial automation, and are you seeing pricing pressure?
Arjun Rao: Competition has increased from imports, especially in the entry-level products, but our customers value our service network and customisation. We have not taken any price cuts this year, and our win rate in large tenders has actually improved.
Moderator: Thank you. Ladies and gentlemen, that was the last question for today. I now hand the conference back to the management for closing comments.
Arjun Rao: Thank you all for joining us today. We remain optimistic about the year ahead and committed to profitable growth. If you have any further questions, please reach out to Vikram Iyer in our investor relations team. Thank you.
Moderator: Thank you. On behalf of Acme Widgets Limited, that concludes this conference call. Thank you for joining us and you may now disconnect your lines.
"""


def _wrap(text: str, width: int = 95) -> list[str]:
    lines: list[str] = []
    for para in text.strip().split("\n"):
        lines.extend(textwrap.wrap(para, width) or [""])
    return lines


def make_transcript(path: Path) -> None:
    c = canvas.Canvas(str(path), pagesize=A4)
    w, h = A4
    body = _wrap(TRANSCRIPT)
    per_page = 44
    pages = [body[i : i + per_page] for i in range(0, len(body), per_page)]
    total = len(pages) + 1
    # cover letter
    y = h - 60
    c.setFont("Helvetica", 10)
    for line in COVER:
        for sub in textwrap.wrap(line, 100):
            c.drawString(50, y, sub)
            y -= 16
        y -= 4
    c.showPage()
    for n, lines in enumerate(pages, start=2):
        c.setFont("Helvetica-Bold", 9)
        c.drawString(50, h - 35, "Acme Widgets Limited")
        c.drawRightString(w - 50, h - 35, "Q2 FY27 Earnings Conference Call, October 20, 2026")
        c.setFont("Helvetica", 10)
        y = h - 70
        for line in lines:
            c.drawString(50, y, line)
            y -= 15
        c.setFont("Helvetica", 8)
        c.drawCentredString(w / 2, 30, f"Page {n} of {total}")
        c.showPage()
    c.save()


def make_two_column(path: Path) -> None:
    c = canvas.Canvas(str(path), pagesize=A4)
    w, h = A4
    left = [f"Left column sentence number {i} talks about alpha topics." for i in range(1, 31)]
    right = [f"Right column sentence number {i} covers beta matters." for i in range(1, 31)]
    c.setFont("Helvetica", 9)
    y = h - 80
    for a, b in zip(left, right):
        c.drawString(40, y, a[:48])
        c.drawString(w / 2 + 20, y, b[:48])
        y -= 14
    c.showPage()
    c.save()


def make_audio_letter(path: Path) -> None:
    c = canvas.Canvas(str(path), pagesize=A4)
    w, h = A4
    lines = [
        "ACME WIDGETS LIMITED", "October 20, 2026", "To, BSE Limited / National Stock Exchange of India Limited",
        "Sub: Audio recording of the Earnings Conference Call for Q2 FY27",
        "Dear Sir / Madam,",
        "Pursuant to Regulation 30 of the SEBI (LODR) Regulations, 2015, the audio recording of the earnings",
        "conference call held today is available on the website of the Company at:",
        "https://www.acmewidgets.example/investors/q2fy27-earnings-call-audio.mp3",
        "The transcript of the call will be submitted to the exchanges within the prescribed timelines.",
        "Yours faithfully, For Acme Widgets Limited, Neha Kulkarni, Company Secretary",
    ]
    y = h - 70
    c.setFont("Helvetica", 10)
    for line in lines:
        c.drawString(50, y, line)
        y -= 18
    c.showPage()
    c.save()


def make_scanned(path: Path) -> None:
    from PIL import Image, ImageDraw, ImageFont
    from reportlab.lib.utils import ImageReader

    img = Image.new("RGB", (1654, 2339), "white")  # A4 at 200 dpi
    draw = ImageDraw.Draw(img)
    try:
        font = ImageFont.truetype("DejaVuSans.ttf", 34)
    except OSError:
        font = ImageFont.load_default()
    text = (
        "Moderator: Ladies and gentlemen, welcome to the earnings call.\n"
        "Arjun Rao: Revenue for the quarter was Rs. 1,250 crore.\n"
        "Kavita Shah: EBITDA margin was 18.5 percent this quarter.\n"
        "Moderator: The first question is from Rahul Jain from Dolat Capital.\n"
    )
    y = 150
    for line in text.splitlines():
        draw.text((120, y), line, fill="black", font=font)
        y += 70
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    buf.seek(0)
    c = canvas.Canvas(str(path), pagesize=A4)
    w, h = A4
    c.drawImage(ImageReader(buf), 0, 0, width=w, height=h)
    c.showPage()
    c.save()


def make_feeds() -> None:
    nse = [
        {
            "symbol": "ACMEWID", "desc": "Analysts/Institutional Investor Meet/Con. Call Updates",
            "dt": "24102026181502",
            "attchmntFile": "https://nsearchives.nseindia.com/corporate/ACMEWID_24102026181502_Transcript_Q2FY27.pdf",
            "sm_name": "Acme Widgets Limited", "sm_isin": "INE999Z01011", "an_dt": "24-Oct-2026 18:15:02",
            "sort_date": "2026-10-24 18:15:02", "seq_id": "107000001", "smIndustry": "Industrial Machinery",
            "attchmntText": "Acme Widgets Limited has informed the Exchange about Transcript of the earnings conference call held on October 20, 2026.",
            "hasXbrl": True,
        },
        {
            "symbol": "ACMEWID", "desc": "Analysts/Institutional Investor Meet/Con. Call Updates",
            "dt": "20102026200101",
            "attchmntFile": "https://nsearchives.nseindia.com/corporate/ACMEWID_20102026200101_Audio.pdf",
            "sm_name": "Acme Widgets Limited", "sm_isin": "INE999Z01011", "an_dt": "20-Oct-2026 20:01:01",
            "seq_id": "106900001",
            "attchmntText": "Acme Widgets Limited has informed the Exchange about audio recording of the earnings call.",
        },
        {
            "symbol": "OTHERCO", "desc": "Board Meeting Intimation", "an_dt": "24-Oct-2026 10:00:00",
            "attchmntFile": "https://nsearchives.nseindia.com/corporate/OTHERCO_bm.pdf", "sm_name": "Other Company Limited",
            "seq_id": "107000002", "attchmntText": "Other Company Limited has informed the Exchange about board meeting.",
        },
    ]
    bse = {
        "Table": [
            {
                "NEWSID": "aaaa-1111", "SCRIP_CD": 599999, "XML_NAME": "ANN_599999_AAAA",
                "NEWSSUB": "Acme Widgets Ltd - 599999 - Transcript Of Earnings Call For Q2 FY27",
                "DT_TM": "2026-10-24T18:20:11.83", "NEWS_DT": "2026-10-24T18:20:11.83",
                "ATTACHMENTNAME": "1a2b3c4d-transcript.pdf", "HEADLINE": "Transcript of the earnings call held on October 20, 2026",
                "CATEGORYNAME": "Company Update", "SLONGNAME": "ACME WIDGETS LTD.", "Fld_Attachsize": 0,
                "SUBCATNAME": "Earnings Call Transcript", "AUDIO_VIDEO_FILE": None, "DissemDT": "2026-10-24T18:20:11.83",
            },
            {
                "NEWSID": "bbbb-2222", "SCRIP_CD": 588888, "NEWSSUB": "Some Co Ltd - 588888 - Credit Rating",
                "NEWS_DT": "2026-10-24T12:00:00", "ATTACHMENTNAME": "x.pdf", "HEADLINE": "Credit rating reaffirmed",
                "CATEGORYNAME": "Company Update", "SLONGNAME": "SOME CO LTD.", "SUBCATNAME": "Credit Rating",
            },
        ],
        "Table1": [{"ROWCNT": 2}],
    }
    (OUT / "nse_announcements.json").write_text(json.dumps(nse, indent=2))
    (OUT / "bse_announcements.json").write_text(json.dumps(bse, indent=2))
    (OUT / "nse_analyst_xbrl.xml").write_text(
        """<?xml version="1.0" encoding="UTF-8"?>
<xbrli:xbrl xmlns:xbrli="http://www.xbrl.org/2003/instance" xmlns:in-capmkt="http://www.sebi.gov.in/xbrl/in-capmkt">
  <in-capmkt:NameOfTheCompany contextRef="c1">Acme Widgets Limited</in-capmkt:NameOfTheCompany>
  <in-capmkt:NSESymbol contextRef="c1">ACMEWID</in-capmkt:NSESymbol>
  <in-capmkt:ScripCode contextRef="c1">599999</in-capmkt:ScripCode>
  <in-capmkt:ISIN contextRef="c1">INE999Z01011</in-capmkt:ISIN>
  <in-capmkt:TypeOfEvent contextRef="c1">Transcript of analyst / investor call</in-capmkt:TypeOfEvent>
  <in-capmkt:DateOfOccurrenceOfEventOrInformation contextRef="c1">2026-10-20</in-capmkt:DateOfOccurrenceOfEventOrInformation>
  <in-capmkt:WhetherAdvertisingIsRequired contextRef="c1">No</in-capmkt:WhetherAdvertisingIsRequired>
</xbrli:xbrl>
""")


# the previous quarter's call, for the quarter-on-quarter comparison tests
Q1_CHANGES = [
    ("Q2 FY27", "Q1 FY27"), ("October 20, 2026", "July 21, 2026"), ("October 24, 2026", "July 25, 2026"),
    ("September 30, 2026", "June 30, 2026"), ("Rs. 1,250 crore, a growth of 12.4%", "Rs. 1,112 crore, a growth of 10.9%"),
    ("Rs. 4,800 crore", "Rs. 4,450 crore"), ("12% to 14%", "10% to 12%"), ("18.5%", "17.3%"),
    ("120 basis points", "60 basis points"), ("Rs. 231 crore", "Rs. 192 crore"), ("early signs of recovery in October",
    "early signs of recovery in July"),
]


def make_q1_transcript(path: Path) -> None:
    global TRANSCRIPT, COVER
    saved = TRANSCRIPT, COVER
    for old, new in Q1_CHANGES:
        TRANSCRIPT = TRANSCRIPT.replace(old, new)
        COVER = [line.replace(old, new) for line in COVER]
    try:
        make_transcript(path)
    finally:
        TRANSCRIPT, COVER = saved


def main() -> None:
    OUT.mkdir(parents=True, exist_ok=True)
    make_transcript(OUT / "acme_q2fy27_transcript.pdf")
    make_q1_transcript(OUT / "acme_q1fy27_transcript.pdf")
    (OUT / "acme_q2fy27_audio_transcript.txt").write_text(TRANSCRIPT.strip() + "\n", encoding="utf-8")
    make_two_column(OUT / "two_column.pdf")
    make_audio_letter(OUT / "audio_letter.pdf")
    make_scanned(OUT / "scanned_page.pdf")
    make_feeds()
    print("fixtures written to", OUT)


if __name__ == "__main__":
    main()
