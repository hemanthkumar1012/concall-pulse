"""Search + ask, quarter-on-quarter comparison, webhooks and audio transcription."""

from __future__ import annotations

import json
from datetime import timedelta

import pytest
from starlette.testclient import TestClient

from concall.extract import extract_transcript
from concall.runtime import Runtime
from concall.search import SearchIndex, ask, make_passages
from concall.search.index import BM25, rrf, tokenize
from concall.serve import create_app
from concall.storage import Store
from concall.summarize.compare import compare, period_key
from concall.summarize.llm import GeminiClient, pack_vector, unpack_vector
from concall.summarize.schema import ConcallSummary
from concall.timeutil import now_utc
from concall.webhooks import WebhookDispatcher, sign, verify_signature
from fakes import FakeBSE, FakeLLM, FakeNSE

Q2_URL = "https://nsearchives.nseindia.com/corporate/ACMEWID_24102026181502_Transcript_Q2FY27.pdf"
Q1_URL = "https://nsearchives.nseindia.com/corporate/ACMEWID_25072026180000_Transcript_Q1FY27.pdf"
AUDIO_LETTER_URL = "https://nsearchives.nseindia.com/corporate/ACMEWID_20102026_Intimation.pdf"
MP3 = "https://www.acmewidgets.example/investors/q2fy27-earnings-call-audio.mp3"


def nse_row(seq, url, when, text):
    return {"symbol": "ACMEWID", "desc": "Analysts/Institutional Investor Meet/Con. Call Updates", "attchmntFile": url,
            "sm_name": "Acme Widgets Limited", "an_dt": when, "seq_id": seq, "attchmntText": text}


@pytest.fixture
def two_quarters(settings, fixtures):
    rows = [
        nse_row("1", Q1_URL, "25-Jul-2026 18:00:00", "Acme Widgets Limited has informed the Exchange about Transcript"),
        nse_row("2", Q2_URL, "24-Oct-2026 18:15:02", "Acme Widgets Limited has informed the Exchange about Transcript"),
    ]
    pdfs = {Q1_URL: (fixtures / "acme_q1fy27_transcript.pdf").read_bytes(),
            Q2_URL: (fixtures / "acme_q2fy27_transcript.pdf").read_bytes()}
    rt = Runtime(settings, llm=FakeLLM(), clients={"nse": FakeNSE(settings, rows=rows, pdfs=pdfs)})
    yield rt
    rt.close()


def drain(rt, newest_first=True):
    rows = rt.store.due_jobs(now_utc() + timedelta(days=1))
    rows.sort(key=lambda r: r["filed_at"], reverse=newest_first)
    return {r["uid"]: rt.pipeline.process(r["id"]) for r in rows}


# --- search ---

def test_tokenizer_and_bm25():
    assert tokenize("The margins were 18.5% in Q2") == ["margin", "18.5", "q2"]
    bm = BM25()
    bm.add(1, tokenize("order book stood at Rs 4,800 crore"))
    bm.add(2, tokenize("rural demand was weak this quarter"))
    bm.add(3, tokenize("order inflow was strong; the order book is healthy"))
    hits = [doc for doc, _ in bm.search(tokenize("order book"))]
    assert hits[:2] == [3, 1] or hits[:2] == [1, 3]
    assert 2 not in hits
    assert [d for d, _ in rrf([1, 2, 3], [3, 1])][:2] in ([1, 3], [3, 1])


def test_passages_skip_moderator_and_window_long_turns(transcript_pdf, settings):
    doc = extract_transcript(transcript_pdf, settings)
    rows = make_passages(doc.turns)
    assert rows and all(r["role"] != "moderator" for r in rows)
    assert max(len(r["text"].split()) for r in rows) <= 150


def test_hybrid_search_finds_meaning_not_just_words(transcript_pdf, settings):
    store = Store(":memory:")
    llm = FakeLLM()
    index = SearchIndex(store, llm)
    doc = extract_transcript(transcript_pdf, settings)
    assert index.index_summary(1, "ACMEWID", "Q2 FY27", "2026-10-20", doc.turns) > 5
    assert index.stats()["embedded"] == index.stats()["passages"]

    hits = index.search("order book", limit=3)
    assert "order book" in hits[0]["text"].lower() and "keyword" in hits[0]["matched_by"]

    # no word in common with "weak rural demand" except through the (fake) embedding synonyms
    hits = index.search("sluggish countryside consumption", limit=5)
    top = hits[0]
    assert "semantic" in top["matched_by"] and "rural" in top["text"].lower()

    assert index.search("order book", companies=["OTHERCO"]) == []


def test_search_works_without_embeddings(transcript_pdf, settings):
    store = Store(":memory:")
    index = SearchIndex(store, None)
    index.index_summary(1, "ACMEWID", "Q2 FY27", None, extract_transcript(transcript_pdf, settings).turns)
    hits = index.search("Hosur plant utilisation")
    assert hits and hits[0]["matched_by"] == ["keyword"] and "Hosur" in hits[0]["text"]


def test_ask_cites_passages_and_drops_unsupported_points(transcript_pdf, settings):
    store = Store(":memory:")
    llm = FakeLLM()
    index = SearchIndex(store, llm)
    index.index_summary(7, "ACMEWID", "Q2 FY27", None, extract_transcript(transcript_pdf, settings).turns)
    result = ask("What did management say about the order book?", index, llm)
    assert len(result["answer"]) == 1 and result["dropped"] == 2
    point = result["answer"][0]
    assert point["citations"][0]["summary_id"] == 7
    assert "9,999" not in json.dumps(result["answer"])
    assert ask("anything", SearchIndex(Store(":memory:"), None), llm)["insufficient"] is True


def test_vector_packing_roundtrip():
    assert unpack_vector(pack_vector([0.5, -1.25, 3.0])) == [0.5, -1.25, 3.0]


# --- quarter-on-quarter ---

def test_period_key_orders_quarters():
    assert period_key("Q2 FY27") == (27, 2)
    assert sorted(["Q1 FY28", "Q4 FY27", "Q2 FY27"], key=period_key) == ["Q2 FY27", "Q4 FY27", "Q1 FY28"]
    assert period_key("FY27") is None


def test_comparison_is_computed_even_when_older_quarter_arrives_later(two_quarters, settings):
    rt = two_quarters
    rt.watcher.poll_nse()
    assert sorted(drain(rt, newest_first=True).values()) == ["done", "done"]  # Q2 first, then Q1 (backfill order)
    rows = {r["period_label"]: r for r in rt.store.latest_summaries()}
    q2 = ConcallSummary.model_validate_json(rt.store.get_summary(rows["Q2 FY27"]["id"])["summary_json"])
    c = q2.comparison
    assert c and c["previous_quarter"] == "Q1 FY27"
    assert c["tone"]["current"]["label"] and "delta" in c["tone"]
    metrics = {m["metric"]: (m["previous"], m["current"]) for m in c["metrics"]}
    assert metrics["Revenue from operations"] == ("Rs. 1,112 crore", "Rs. 1,250 crore")
    assert metrics["Order book"] == ("Rs. 4,450 crore", "Rs. 4,800 crore")
    assert len(c["changes"]) == 1 and c["dropped"] == 1           # the invented "25%" change is gone
    assert c["changes"][0]["current_evidence"] and c["changes"][0]["previous_evidence"]
    assert "What changed since Q1 FY27" in rt.store.get_summary(rows["Q2 FY27"]["id"])["markdown"]
    assert (settings.output_dir / "ACMEWID" / "Q2-FY27" / "comparison.json").exists()
    assert "summary.compared" in [e["type"] for e in rt.store.events_since(0)]
    q1 = ConcallSummary.model_validate_json(rt.store.get_summary(rows["Q1 FY27"]["id"])["summary_json"])
    assert q1.comparison is None


def test_compare_without_llm_still_gives_tone_and_metrics(two_quarters):
    rt = two_quarters
    rt.watcher.poll_nse()
    drain(rt)
    rows = {r["period_label"]: r for r in rt.store.latest_summaries()}
    cur = ConcallSummary.model_validate_json(rt.store.get_summary(rows["Q2 FY27"]["id"])["summary_json"])
    prev = ConcallSummary.model_validate_json(rt.store.get_summary(rows["Q1 FY27"]["id"])["summary_json"])
    result = compare(cur, prev, llm=None)
    assert result["changes"] == [] and result["metrics"]


def test_compare_and_search_api(two_quarters):
    rt = two_quarters
    rt.watcher.poll_nse()
    drain(rt)
    rt.watcher.clients = {}
    with TestClient(create_app(rt)) as client:
        q2 = next(r for r in rt.store.latest_summaries() if r["period_label"] == "Q2 FY27")
        cmp = client.get(f"/api/summaries/{q2['id']}/compare").json()
        assert cmp["previous_quarter"] == "Q1 FY27"
        q1 = next(r for r in rt.store.latest_summaries() if r["period_label"] == "Q1 FY27")
        assert client.get(f"/api/summaries/{q1['id']}/compare").status_code == 404
        hits = client.get("/api/search", params={"q": "Hosur plant", "companies": "ACMEWID"}).json()["hits"]
        assert hits and {h["period_label"] for h in hits} <= {"Q1 FY27", "Q2 FY27"}
        answer = client.post("/api/ask", json={"question": "What is the order book?"}).json()
        assert answer["answer"] and answer["answer"][0]["citations"]
        assert client.get("/api/search").status_code == 400
        assert client.post("/api/ask", json={}).status_code == 400
        meta = client.get(f"/api/summaries/{q2['id']}").json()["_meta"]
        assert [c["period_label"] for c in meta["other_calls"]] == ["Q1 FY27"]


def test_backfill_latest_two_calls(two_quarters):
    rt = two_quarters
    from datetime import date

    report = rt.watcher.backfill([rt.registry.get("ACMEWID")], date(2026, 6, 1), date(2026, 11, 1), calls=2)
    assert report["queued"] == 2
    report_one = rt.watcher._choose(
        [rt.clients["nse"].parse_row(r) for r in rt.clients["nse"].rows], [], 1)
    assert [a.source_id for a in report_one] == ["2"]


# --- webhooks ---

class Receiver:
    def __init__(self, codes):
        self.codes = list(codes)
        self.requests = []

    def post(self, url, data=None, headers=None, timeout=None):
        self.requests.append((url, data, headers))
        code = self.codes.pop(0) if self.codes else 200

        class R:
            status_code = code

        return R()


def test_signature_helpers():
    import time

    ts = str(int(time.time()))
    sig = sign("s3cret", ts, b'{"a":1}')
    assert verify_signature("s3cret", ts, b'{"a":1}', sig)
    assert not verify_signature("wrong", ts, b'{"a":1}', sig)
    assert not verify_signature("s3cret", ts, b'{"a":2}', sig)
    assert not verify_signature("s3cret", str(int(time.time()) - 3600), b'{"a":1}', sign("s3cret", str(int(time.time()) - 3600), b'{"a":1}'))


def test_webhook_delivery_signing_filtering_and_retry():
    from concall.events import EventBus

    store = Store(":memory:")
    bus = EventBus(store)
    receiver = Receiver([500, 200])
    hooks = WebhookDispatcher(store, bus, session=receiver)
    hook_id = store.add_webhook("https://example.test/hook", "s3cret", ["summary.*"], ["ACMEWID"])
    bus.publish("summary.ready", {"summary_id": 1}, company="ACMEWID")
    bus.publish("summary.ready", {"summary_id": 2}, company="OTHERCO")     # other company
    bus.publish("pipeline.status", {"status": "running"}, company="ACMEWID")  # other type

    assert hooks.deliver_due() == 0                    # first attempt gets a 500
    row = store.deliveries(hook_id)[0]
    assert row["status"] == "pending" and row["attempts"] == 1 and row["next_attempt_at"]
    assert hooks.deliver_due() == 0                    # not due yet
    store.update_delivery(row["id"], next_attempt_at=None)
    assert hooks.deliver_due() == 1
    assert store.deliveries(hook_id)[0]["status"] == "delivered"

    assert len(receiver.requests) == 2
    url, body, headers = receiver.requests[-1]
    assert json.loads(body)["data"] == {"summary_id": 1}
    assert headers["X-Concall-Event"] == "summary.ready"
    assert verify_signature("s3cret", headers["X-Concall-Timestamp"], body, headers["X-Concall-Signature"])


def test_webhook_gives_up_after_max_attempts():
    from concall import webhooks as wh
    from concall.events import EventBus

    store = Store(":memory:")
    bus = EventBus(store)
    hooks = WebhookDispatcher(store, bus, session=Receiver([503] * 20))
    store.add_webhook("https://example.test/down", None, None, None)
    bus.publish("summary.ready", {}, company="X")
    for _ in range(wh.MAX_ATTEMPTS):
        for d in store.deliveries():
            store.update_delivery(d["id"], next_attempt_at=None)
        hooks.deliver_due()
    assert store.deliveries()[0]["status"] == "failed" and hooks.failed == 1


def test_webhook_api(two_quarters):
    rt = two_quarters
    rt.watcher.clients = {}
    with TestClient(create_app(rt)) as client:
        assert client.post("/api/webhooks", json={"url": "ftp://nope"}).status_code == 400
        created = client.post("/api/webhooks", json={"url": "https://example.test/h", "secret": "x",
                                                     "types": ["summary.*"]}).json()
        hooks = client.get("/api/webhooks").json()
        assert hooks[0]["url"] == "https://example.test/h" and hooks[0]["secret"] is True  # not echoed
        assert client.get(f"/api/webhooks/{created['id']}/deliveries").json() == []
        assert client.delete(f"/api/webhooks/{created['id']}").json() == {"deleted": created["id"]}
        assert client.get("/api/webhooks").json() == []


# --- audio-only filings ---

@pytest.fixture
def audio_runtime(settings, fixtures):
    settings.audio_transcribe = True
    rows = [nse_row("50", AUDIO_LETTER_URL, "20-Oct-2026 20:00:00", "Acme Widgets Limited has informed the Exchange about the con. call")]
    pdfs = {AUDIO_LETTER_URL: (fixtures / "audio_letter.pdf").read_bytes(),
            Q2_URL: (fixtures / "acme_q2fy27_transcript.pdf").read_bytes()}
    llm = FakeLLM(audio_text=(fixtures / "acme_q2fy27_audio_transcript.txt").read_text())
    rt = Runtime(settings, llm=llm, clients={"nse": FakeNSE(settings, rows=rows, pdfs=pdfs)})
    rt.pipeline.web.get_bytes = lambda url, validate=None: b"ID3" + b"\x00" * 2048  # pretend mp3
    yield rt
    rt.close()


def test_audio_only_filing_gets_a_provisional_summary_then_the_real_one(audio_runtime, settings):
    rt = audio_runtime
    rt.watcher.poll_nse()
    assert drain(rt) == {"NSE:50": "done"}
    provisional = rt.store.latest_summaries()[0]
    assert provisional["provisional"] == 1
    data = ConcallSummary.model_validate_json(rt.store.get_summary(provisional["id"])["summary_json"])
    assert data.provisional and data.source_kind == "audio_transcription" and data.quarter == "Q2 FY27"
    assert data.key_metrics  # summarised from the transcription
    assert rt.store.pending_transcripts("awaiting")       # still waiting for the official transcript
    assert (settings.output_dir / "ACMEWID" / "Q2-FY27-provisional" / "summary.md").exists()
    assert "Provisional" in rt.store.get_summary(provisional["id"])["markdown"]

    # the official transcript lands a few days later
    rt.clients["nse"].rows.append(nse_row("51", Q2_URL, "24-Oct-2026 18:15:02",
                                          "Acme Widgets Limited has informed the Exchange about Transcript"))
    rt.watcher.poll_nse()
    assert drain(rt) == {"NSE:51": "done"}
    final = next(r for r in rt.store.latest_summaries() if not r["provisional"])
    assert rt.store.get_summary(final["id"])["supersedes"] == provisional["id"]
    assert rt.store.pending_transcripts("awaiting") == []
    rt.watcher.clients = {}
    with TestClient(create_app(rt)) as client:
        acme = next(c for c in client.get("/api/companies").json() if c["key"] == "ACMEWID")
        assert acme["latest"]["id"] == final["id"]            # the final summary wins in the UI


def _letter(link: str) -> bytes:
    import io

    from reportlab.lib.pagesizes import A4
    from reportlab.pdfgen import canvas

    buf = io.BytesIO()
    c = canvas.Canvas(buf, pagesize=A4)
    lines = ["ACME WIDGETS LIMITED", "Sub: Audio recording of the Earnings Conference Call for Q2 FY27",
             "The audio recording of the earnings call held today is available at:", link]
    for i, line in enumerate(lines):
        c.drawString(50, 780 - 20 * i, line)
    c.save()
    return buf.getvalue()


def test_audio_link_that_is_not_a_file_keeps_waiting(audio_runtime):
    rt = audio_runtime
    rt.clients["nse"].pdfs[AUDIO_LETTER_URL] = _letter("https://www.youtube.com/watch?v=acme-q2-call")
    rt.watcher.poll_nse()
    assert drain(rt) == {"NSE:50": "awaiting_transcript"}
    assert "not a downloadable audio file" in rt.store.get_announcement_by_uid("NSE:50")["last_error"]


class FilesAPI:
    """Fake of Gemini's resumable upload + generateContent + delete."""

    def __init__(self, states=("PROCESSING", "ACTIVE")):
        self.states = list(states)
        self.calls = []

    def _resp(self, status=200, payload=None, headers=None):
        class R:
            status_code = status
            def json(s):
                return payload or {}
        r = R()
        r.headers = headers or {}
        return r

    def get(self, url, params=None, headers=None, timeout=None):
        self.calls.append(("GET", url))
        if url.endswith("/models"):
            return self._resp(payload={"models": [{"name": "models/gemini-2.5-flash",
                                                   "supportedGenerationMethods": ["generateContent"]},
                                                  {"name": "models/gemini-embedding-001",
                                                   "supportedGenerationMethods": ["embedContent"]}]})
        return self._resp(payload={"state": self.states.pop(0) if self.states else "ACTIVE"})

    def post(self, url, headers=None, json=None, data=None, timeout=None):
        self.calls.append(("POST", url, headers, json))
        if url.endswith("/upload/v1beta/files"):
            assert headers["X-Goog-Upload-Command"] == "start"
            return self._resp(headers={"X-Goog-Upload-URL": "https://upload.example/session/1"})
        if url.startswith("https://upload.example"):
            assert headers["X-Goog-Upload-Command"] == "upload, finalize" and data
            return self._resp(payload={"file": {"name": "files/abc", "uri": "https://g/files/abc", "state": "PROCESSING"}})
        if url.endswith(":batchEmbedContents"):
            return self._resp(payload={"embeddings": [{"values": [0.1, 0.2]} for _ in json["requests"]]})
        assert json["contents"][0]["parts"][0]["fileData"]["fileUri"] == "https://g/files/abc"
        return self._resp(payload={"candidates": [{"content": {"parts": [{"text": "Moderator: Welcome."}]},
                                                   "finishReason": "STOP"}]})

    def delete(self, url, headers=None, timeout=None):
        self.calls.append(("DELETE", url))
        return self._resp()


def test_gemini_audio_transcription_flow(settings):
    settings.gemini_api_key = "k"
    settings.gemini_reduce_models = ["gemini-2.5-flash"]
    api = FilesAPI()
    client = GeminiClient(settings, session=api, sleep=lambda s: None)
    assert client.transcribe_audio(b"ID3audio", "audio/mpeg") == "Moderator: Welcome."
    assert ("DELETE", "https://generativelanguage.googleapis.com/v1beta/files/abc") in api.calls


def test_gemini_embeddings(settings):
    settings.gemini_api_key = "k"
    client = GeminiClient(settings, session=FilesAPI(), sleep=lambda s: None)
    model, vectors = client.embed(["a", "b", "c"])
    assert model == "gemini-embedding-001" and vectors == [[0.1, 0.2]] * 3
