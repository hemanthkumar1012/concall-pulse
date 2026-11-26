"""Stage 1: HTTP resilience, exchange parsing, classification, identity, de-dup, XBRL."""

from __future__ import annotations

import json
from datetime import date

import pytest

from concall.errors import HttpError
from concall.ingest.bse import BSEClient
from concall.ingest.classifier import classify
from concall.ingest.dedup import jaccard, sha256_bytes, similarity, simhash64
from concall.ingest.http import CircuitBreaker, CircuitOpen, HttpClient, RateLimiter, pdf_validator
from concall.ingest.identity import CompanyRegistry, normalise_name
from concall.ingest.nse import NSEClient
from concall.ingest.xbrl import parse_xbrl
from concall.models import Announcement, FilingKind
from conftest import ACME


# ------------------------------------------------------------------ HTTP layer
class FakeResp:
    def __init__(self, status=200, body=b"", headers=None):
        self.status_code = status
        self.content = body if isinstance(body, bytes) else body.encode()
        self.text = self.content.decode("utf-8", "replace")
        self.headers = headers or {}


class ScriptedSession:
    def __init__(self, responses):
        self.responses = list(responses)
        self.calls = []

    def get(self, url, params=None, headers=None, timeout=None):
        self.calls.append(url)
        r = self.responses.pop(0)
        if isinstance(r, Exception):
            raise r
        return r

    def close(self):
        pass


def make_client(responses, **kw):
    session = ScriptedSession(responses)
    sleeps = []
    client = HttpClient("test", headers={}, rps=1000, max_retries=kw.pop("max_retries", 3),
                        session_factory=lambda: session, sleep=sleeps.append, **kw)
    return client, session, sleeps


def test_rate_limiter_spaces_requests():
    t = [0.0]
    waits = []
    rl = RateLimiter(2.0, burst=1, clock=lambda: t[0], sleep=waits.append)
    assert rl.acquire() == 0.0
    assert rl.acquire() == pytest.approx(0.5)
    assert waits == [pytest.approx(0.5)]


def test_circuit_breaker_opens_and_half_opens():
    t = [0.0]
    cb = CircuitBreaker("x", failure_threshold=2, reset_after=10, clock=lambda: t[0])
    cb.record_failure()
    cb.check()
    cb.record_failure()
    with pytest.raises(CircuitOpen):
        cb.check()
    t[0] = 11
    assert cb.state == "half_open"
    cb.check()  # probe allowed
    cb.record_success()
    assert cb.state == "closed"


def test_retries_on_429_and_honours_retry_after():
    client, session, sleeps = make_client([FakeResp(429, headers={"Retry-After": "7"}), FakeResp(200, b'{"ok": 1}')])
    assert client.get_json("https://x/api") == {"ok": 1}
    assert 7.0 in sleeps
    assert client.stats.retries == 1


def test_rewarms_session_on_403_then_succeeds():
    warm = FakeResp(200, b"<html>home</html>")
    client, session, sleeps = make_client(
        [warm, FakeResp(403), warm, FakeResp(200, b"[1, 2]")], warmup_urls=["https://x/"]
    )
    assert client.get_json("https://x/api") == [1, 2]
    assert client.stats.rewarms == 1
    assert all(s < 0.1 for s in sleeps)  # re-warm retries immediately, no back-off


def test_html_instead_of_json_is_retried():
    client, _, _ = make_client([FakeResp(200, b"<html>Access denied</html>"), FakeResp(200, b'{"a": 1}')])
    assert client.get_json("https://x/api") == {"a": 1}


def test_404_is_not_retried():
    client, session, _ = make_client([FakeResp(404)])
    with pytest.raises(HttpError) as exc:
        client.get("https://x/missing")
    assert exc.value.status == 404 and not exc.value.retryable
    assert len(session.calls) == 1


def test_network_errors_exhaust_retries():
    client, session, sleeps = make_client([ConnectionError("boom")] * 3, max_retries=2)
    with pytest.raises(HttpError) as exc:
        client.get("https://x/")
    assert exc.value.retryable
    assert len([s for s in sleeps if s >= 0.5]) == 2


def test_pdf_validator_rejects_html_and_size_mismatch():
    pdf_validator()(b"%PDF-1.7 ...")
    with pytest.raises(HttpError) as exc:
        pdf_validator()(b"<html>error</html>")
    assert not exc.value.retryable
    with pytest.raises(HttpError):
        pdf_validator(expected_size=100_000)(b"%PDF" + b"x" * 50_000)


# ------------------------------------------------------------- exchange rows
def test_nse_row_parsing(settings, fixtures):
    rows = json.loads((fixtures / "nse_announcements.json").read_text())
    ann = NSEClient.parse_row(rows[0])
    assert ann.source == "NSE" and ann.source_id == "107000001"
    assert ann.nse_symbol == "ACMEWID" and ann.isin == "INE999Z01011"
    assert ann.filed_at.isoformat().startswith("2026-10-24T18:15:02")
    assert ann.attachment_url.endswith("Transcript_Q2FY27.pdf")


def test_bse_row_parsing(settings, fixtures):
    payload = json.loads((fixtures / "bse_announcements.json").read_text())
    ann = BSEClient(settings).parse_row(payload["Table"][0])
    assert ann.source == "BSE" and ann.bse_code == "599999"
    assert ann.subcategory == "Earnings Call Transcript"
    assert ann.attachment_url == "https://www.bseindia.com/xml-data/corpfiling/AttachLive/1a2b3c4d-transcript.pdf"
    assert "CorpXbrlGen" in ann.xbrl_url


def test_bse_missing_table1_is_a_retryable_failure(settings):
    client = BSEClient(settings)
    client.http, _, _ = make_client([FakeResp(200, b"{}")] * 2, max_retries=1)
    with pytest.raises(HttpError) as exc:
        client.announcements_page(1, date(2026, 10, 24), date(2026, 10, 24))
    assert exc.value.retryable


def test_bse_pagination_stops_at_seen_page(settings):
    client = BSEClient(settings)
    pages = {
        1: [{"NEWSID": "a"}, {"NEWSID": "b"}],
        2: [{"NEWSID": "c"}, {"NEWSID": "d"}],
        3: [{"NEWSID": "e"}],
    }
    client.announcements_page = lambda page, *a, **k: (pages.get(page, []), 5)
    seen = {"c", "d"}
    rows = list(client.iter_announcements(date(2026, 10, 24), date(2026, 10, 24),
                                          stop=lambda rs: all(r["NEWSID"] in seen for r in rs)))
    assert [r["NEWSID"] for r in rows] == ["a", "b", "c", "d"]


def test_bse_market_wide_multi_day_is_split_into_days(settings):
    client = BSEClient(settings)
    asked = []

    def page(p, f, t, scrip=None, *a):
        asked.append((f, t))
        return [], 0

    client.announcements_page = page
    list(client.iter_announcements(date(2026, 10, 22), date(2026, 10, 24)))
    assert asked == [(date(2026, 10, 24),) * 2, (date(2026, 10, 23),) * 2, (date(2026, 10, 22),) * 2]


def test_bse_download_falls_back_to_attachhis(settings):
    client = BSEClient(settings)
    client.http, session, _ = make_client([FakeResp(404), FakeResp(200, b"%PDF-1.4 real file")], max_retries=0)
    data = client.download("https://www.bseindia.com/xml-data/corpfiling/AttachLive/x.pdf")
    assert data.startswith(b"%PDF")
    assert session.calls[0].endswith("/AttachLive/x.pdf") and session.calls[1].endswith("/AttachHis/x.pdf")


def test_nse_fails_over_to_second_base(settings):
    settings.nse_base_urls = ["https://a.example", "https://b.example"]
    client = NSEClient(settings)
    calls = []

    def get_json(url, params=None, headers=None, require=None):
        calls.append(url)
        if url.startswith("https://a.example"):
            raise HttpError("blocked", 403, url, retryable=True)
        return [{"symbol": "X"}]

    client.http.get_json = get_json
    assert client.announcements() == [{"symbol": "X"}]
    assert client.base == "https://b.example"
    assert calls[-1].startswith("https://b.example/api/corporate-announcements")


# ------------------------------------------------------------- classification
def ann(**kw) -> Announcement:
    base = dict(source="BSE", source_id="1", company_name="X Ltd")
    base.update(kw)
    return Announcement(**base)


@pytest.mark.parametrize("kwargs, expected", [
    (dict(subject="Transcript of Earnings Call for Q2 FY27"), FilingKind.TRANSCRIPT),
    (dict(subject="Intimation", subcategory="Earnings Call Transcript"), FilingKind.TRANSCRIPT),
    (dict(subject="Analysts/Institutional Investor Meet/Con. Call Updates",
          description="X has informed the Exchange about Transcript of the conference call"), FilingKind.TRANSCRIPT),
    (dict(subject="Analysts/Institutional Investor Meet/Con. Call Updates",
          attachment_url="https://n/corporate/HDFCBANK_1_SEintimationTranscriptofearningscall17oct2026.pdf"),
     FilingKind.TRANSCRIPT),
    (dict(subject="Audio recording of the earnings call", subcategory="Analyst / Investor Meet"), FilingKind.AUDIO_RECORDING),
    (dict(subject="Earnings call", subcategory="Earnings Call Transcript", audio_url="https://x/a.mp3"),
     FilingKind.AUDIO_RECORDING),
    (dict(subject="Schedule of Analyst / Investor meet to be held on 20 Oct"), FilingKind.MEET_INTIMATION),
    (dict(subject="Investor Presentation", subcategory="Analyst / Investor Meet"), FilingKind.PRESENTATION),
    (dict(subject="Intimation attached", subcategory="Analyst / Investor Meet"), FilingKind.TRANSCRIPT_CANDIDATE),
    (dict(subject="Board Meeting Intimation", category="Board Meeting"), FilingKind.OTHER),
    (dict(subject="Credit Rating", subcategory="Credit Rating"), FilingKind.OTHER),
])
def test_classifier(kwargs, expected):
    assert classify(ann(**kwargs)).kind == expected


def test_future_transcript_wording_is_not_a_transcript():
    c = classify(ann(subject="Audio recording of earnings call; transcript will be uploaded within 5 days",
                     subcategory="Analyst / Investor Meet"))
    assert c.kind == FilingKind.AUDIO_RECORDING


# ------------------------------------------------------------ identity/de-dup
def test_registry_matches_across_exchanges():
    reg = CompanyRegistry([ACME])
    nse = ann(source="NSE", nse_symbol="ACMEWID", company_name="Acme Widgets Limited")
    bse = ann(source="BSE", bse_code="599999", company_name="ACME WIDGETS LTD.")
    by_name = ann(company_name="Acme Widgets Ltd")
    assert reg.company_key(nse) == reg.company_key(bse) == reg.company_key(by_name) == "ACMEWID"
    assert reg.in_scope(bse, "watchlist") and not reg.in_scope(ann(company_name="Other"), "watchlist")


def test_registry_learns_unknown_companies_for_all_scope():
    reg = CompanyRegistry([])
    reg.learn_identity("NEWCO", "512345", "New Co Limited")
    assert reg.company_key(ann(source="BSE", bse_code="512345", company_name="NEW CO LTD")) == "NEWCO"
    assert reg.company_key(ann(source="NSE", nse_symbol="ZETA", company_name="Zeta Ltd")) == "ZETA"
    assert reg.company_key(ann(source="BSE", bse_code="1", company_name="ZETA LIMITED")) == "ZETA"


def test_normalise_name():
    assert normalise_name("Larsen & Toubro Ltd.") == normalise_name("LARSEN AND TOUBRO LIMITED") == "larsen and toubro"


def test_simhash_detects_near_duplicates():
    base = " ".join(f"word{i} appears in this transcript sentence number {i}." for i in range(400))
    stamped = "Digitally signed by the Company Secretary on 24-10-2026. " + base
    other = " ".join(f"completely different content item {i} about something else." for i in range(400))
    assert similarity(simhash64(base), simhash64(stamped)) > 0.9
    assert jaccard(base, stamped) > 0.9
    assert similarity(simhash64(base), simhash64(other)) < 0.8
    assert sha256_bytes(b"a") != sha256_bytes(b"b")


# ------------------------------------------------------------------- XBRL
def test_xbrl_parser_extracts_identity(fixtures):
    meta = parse_xbrl((fixtures / "nse_analyst_xbrl.xml").read_bytes())["normalized"]
    assert meta["nse_symbol"] == "ACMEWID"
    assert meta["scrip_code"] == "599999"
    assert meta["isin"] == "INE999Z01011"          # not confused by "WhetherAdvertisingIsRequired"
    assert meta["company"] == "Acme Widgets Limited"
    assert meta["event_date"] == "2026-10-20"
    assert "Transcript" in meta["event_type"]


def test_xbrl_parser_is_safe_against_xxe():
    evil = b"""<?xml version="1.0"?><!DOCTYPE r [<!ENTITY x SYSTEM "file:///etc/passwd">]><r><Symbol>&x;</Symbol></r>"""
    out = parse_xbrl(evil)
    assert "root:" not in json.dumps(out)
