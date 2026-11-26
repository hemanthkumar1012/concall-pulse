"""Stage 4 and end-to-end: watcher -> pipeline -> storage -> REST API -> WebSocket."""

from __future__ import annotations

import asyncio
import json
import time

import pytest
from starlette.testclient import TestClient

from concall.errors import HttpError
from concall.runtime import Runtime
from concall.serve import create_app
from fakes import FakeBSE, FakeLLM, FakeNSE

NSE_URL = "https://nsearchives.nseindia.com/corporate/ACMEWID_24102026181502_Transcript_Q2FY27.pdf"
NSE_AUDIO_URL = "https://nsearchives.nseindia.com/corporate/ACMEWID_20102026200101_Audio.pdf"
BSE_URL = "https://www.bseindia.com/xml-data/corpfiling/AttachLive/1a2b3c4d-transcript.pdf"


@pytest.fixture
def runtime(settings, transcript_pdf, fixtures):
    audio = (fixtures / "audio_letter.pdf").read_bytes()
    clients = {
        "nse": FakeNSE(settings, pdfs={NSE_URL: transcript_pdf, NSE_AUDIO_URL: audio}),
        "bse": FakeBSE(settings, pdfs={BSE_URL: transcript_pdf}),
    }
    rt = Runtime(settings, llm=FakeLLM(), clients=clients)
    yield rt
    rt.close()


def statuses(rt):
    return {r["uid"]: r["status"] for r in rt.store.list_announcements(limit=100)}


def drain(rt):
    from datetime import timedelta

    from concall.timeutil import now_utc

    out = {}
    for row in rt.store.due_jobs(now_utc() + timedelta(days=1)):
        out[row["uid"]] = rt.pipeline.process(row["id"])
    return out


# ------------------------------------------------------------------ pipeline
def test_end_to_end_nse_then_bse_duplicate(runtime, settings):
    events = []
    runtime.bus.subscribe()  # make sure fan-out works without a loop
    assert runtime.watcher.poll_nse() == 1
    st = statuses(runtime)
    assert st["NSE:107000001"] == "queued"
    assert st["NSE:106900001"] == "awaiting_transcript"      # audio-only filing from metadata
    assert "NSE:107000002" not in st                           # other company: ignored (kind other)
    pending = runtime.store.pending_transcripts()
    assert pending and pending[0]["company_key"] == "ACMEWID"

    assert drain(runtime) == {"NSE:107000001": "done"}
    summaries = runtime.store.latest_summaries()
    assert len(summaries) == 1 and summaries[0]["period_label"] == "Q2 FY27"
    out = settings.output_dir / "ACMEWID" / "Q2-FY27"
    for name in ("summary.json", "summary.v1.json", "summary.md", "transcript.txt", "transcript_raw.txt",
                 "source.pdf", "turns.json"):
        assert (out / name).exists(), name
    assert runtime.store.pending_transcripts("awaiting") == []    # resolved by the transcript

    # same transcript on BSE a few minutes later -> one summary, two sources
    assert runtime.watcher.poll_bse() == 1
    assert drain(runtime) == {"BSE:aaaa-1111": "duplicate"}
    assert len(runtime.store.latest_summaries()) == 1
    data = json.loads(runtime.store.get_summary(summaries[0]["id"])["summary_json"])
    assert [s["exchange"] for s in data["sources"]] == ["NSE", "BSE"]

    types = [e["type"] for e in runtime.store.events_since(0)]
    for t in ("filing.detected", "transcript.pending", "pipeline.status", "summary.ready", "transcript.resolved",
              "filing.duplicate"):
        assert t in types, t
    ready = next(e for e in runtime.store.events_since(0) if e["type"] == "summary.ready")
    assert ready["payload"]["summary"]["company_key"] == "ACMEWID"
    assert list(ready["payload"]["summary_v1"])[0] == "company"


def test_rows_are_not_reprocessed(runtime):
    runtime.watcher.poll_nse()
    drain(runtime)
    assert runtime.watcher.poll_nse() == 0
    assert drain(runtime) == {}


def test_near_duplicate_text_with_different_bytes(runtime, transcript_pdf):
    runtime.clients["bse"].pdfs = {BSE_URL: transcript_pdf + b"\n% digitally signed copy\n"}
    runtime.watcher.poll_nse()
    drain(runtime)
    runtime.watcher.poll_bse()
    assert drain(runtime) == {"BSE:aaaa-1111": "duplicate"}
    assert len(runtime.store.latest_summaries()) == 1


def test_candidate_that_is_really_an_audio_letter(runtime, fixtures):
    url = "https://nsearchives.nseindia.com/corporate/ACMEWID_21102026_Intimation.pdf"
    runtime.clients["nse"].pdfs[url] = (fixtures / "audio_letter.pdf").read_bytes()
    runtime.clients["nse"].rows = [{
        "symbol": "ACMEWID", "desc": "Analysts/Institutional Investor Meet/Con. Call Updates",
        "attchmntFile": url, "sm_name": "Acme Widgets Limited", "an_dt": "21-Oct-2026 10:00:00",
        "seq_id": "5", "attchmntText": "Acme Widgets Limited has informed the Exchange about the con. call",
    }]
    runtime.watcher.poll_nse()
    assert drain(runtime) == {"NSE:5": "awaiting_transcript"}
    assert runtime.store.pending_transcripts()[0]["audio_url"].endswith(".mp3")


def test_transient_download_error_schedules_retry(runtime):
    def boom(url, expected_size=None):
        raise HttpError("NSE HTTP 503", 503, url, retryable=True)

    runtime.clients["nse"].download = boom
    runtime.watcher.poll_nse()
    assert drain(runtime) == {"NSE:107000001": "retry"}
    row = runtime.store.get_announcement_by_uid("NSE:107000001")
    assert row["status"] == "retry" and row["next_attempt_at"] and "503" in row["last_error"]


def test_permanent_error_fails_without_retry(runtime):
    def gone(url, expected_size=None):
        raise HttpError("not found", 404, url, retryable=False)

    runtime.clients["nse"].download = gone
    runtime.watcher.poll_nse()
    assert drain(runtime) == {"NSE:107000001": "failed"}


def test_interrupted_jobs_resume(runtime):
    runtime.watcher.poll_nse()
    row = runtime.store.get_announcement_by_uid("NSE:107000001")
    runtime.store.set_status(row["id"], "running")
    assert runtime.store.requeue_interrupted() == 1
    assert runtime.store.get_announcement(row["id"])["status"] == "queued"


def test_backfill_picks_latest_call(runtime, settings):
    company = runtime.registry.get("ACMEWID")
    from datetime import date

    report = runtime.watcher.backfill([company], date(2026, 8, 1), date(2026, 10, 31), calls=1)
    assert report["companies"]["ACMEWID"]["transcripts"] == 2       # NSE + BSE filing of the same call
    assert report["queued"] == 2
    results = drain(runtime)
    assert sorted(results.values()) == ["done", "duplicate"]


def test_watcher_loop_survives_source_errors(runtime, settings):
    calls = {"n": 0}

    def flaky():
        calls["n"] += 1
        if calls["n"] == 1:
            raise RuntimeError("exchange down")
        return 0

    async def go():
        stop = asyncio.Event()
        task = asyncio.create_task(runtime.watcher._loop("flaky", flaky, stop))
        await asyncio.sleep(0.5)
        stop.set()
        await task

    settings.poll_interval = settings.off_hours_poll_interval = 0.01
    asyncio.run(go())
    state = runtime.watcher.state["flaky"]
    assert state.errors == 1 and state.polls >= 2 and state.consecutive_errors == 0


# ----------------------------------------------------------------- REST + WS
@pytest.fixture
def client(runtime, settings):
    settings.sources = []
    runtime.clients_backup = runtime.clients
    runtime.watcher.clients = {}          # no live polling inside API tests
    app = create_app(runtime)
    with TestClient(app) as c:
        yield c


def wait_for(predicate, timeout=15.0):
    end = time.time() + timeout
    while time.time() < end:
        if predicate():
            return True
        time.sleep(0.05)
    raise AssertionError("timed out")


def test_rest_api(client, runtime):
    runtime.watcher.clients = runtime.clients_backup
    runtime.watcher.poll_nse()
    # the app's own pipeline workers pick the job up
    wait_for(lambda: runtime.store.status_counts().get("done") == 1)
    h = client.get("/api/health").json()
    assert h["status"] == "ok" and h["pipeline"]["by_status"]["done"] == 1

    companies = client.get("/api/companies").json()
    acme = next(c for c in companies if c["key"] == "ACMEWID")
    assert acme["latest"]["period_label"] == "Q2 FY27" and acme["awaiting_transcript"] is False

    sid = acme["latest"]["id"]
    full = client.get(f"/api/summaries/{sid}").json()
    assert full["schema_version"] == "2.1" and full["_meta"]["summary_id"] == sid
    v1 = client.get(f"/api/summaries/{sid}?format=v1").json()
    assert list(v1)[:3] == ["company", "scrip_code", "nse_symbol"]
    md = client.get(f"/api/summaries/{sid}?format=md")
    assert md.headers["content-type"].startswith("text/markdown") and "## TL;DR" in md.text
    assert "Ladies and gentlemen" in client.get(f"/api/summaries/{sid}/transcript").text
    assert client.get(f"/api/summaries/{sid}/pdf").content.startswith(b"%PDF")
    assert client.get(f"/api/summaries/{full['id']}").status_code == 200          # by uid
    assert client.get("/api/summaries/99999").status_code == 404

    filings = client.get("/api/filings").json()
    assert {f["status"] for f in filings} >= {"done", "awaiting_transcript"}
    assert client.get("/api/companies/ACMEWID").json()["summaries"]
    assert client.get("/api/events?since=0").json()
    assert "concall_filings{status=\"done\"} 1" in client.get("/metrics").text
    assert client.get("/").text.startswith("<!DOCTYPE html>")
    assert client.get("/static/app.js").status_code == 200

    bad = client.post("/api/backfill", json={"companies": ["NOPE"]})
    assert bad.status_code == 400


def test_retry_endpoint(client, runtime):
    runtime.watcher.clients = runtime.clients_backup
    runtime.watcher.poll_nse()
    row = runtime.store.get_announcement_by_uid("NSE:107000001")
    runtime.store.set_status(row["id"], "failed", error="x")
    assert client.post(f"/api/filings/{row['id']}/retry").json() == {"queued": row["id"]}
    assert runtime.store.get_announcement(row["id"])["status"] in ("queued", "running", "done")


def _until(ws, predicate, limit=50):
    for _ in range(limit):
        msg = ws.receive_json()
        if predicate(msg):
            return msg
    raise AssertionError("expected message not received")


def test_websocket_live_feed_replay_and_filters(client, runtime):
    with client.websocket_connect("/ws") as ws:
        hello = ws.receive_json()
        assert hello["type"] == "hello"
        evt = runtime.bus.publish("summary.ready", {"summary_id": 1, "company": "Acme"}, company="ACMEWID")
        msg = _until(ws, lambda m: m.get("type") == "summary.ready")
        assert msg["seq"] == evt.seq and msg["company"] == "ACMEWID" and msg["data"]["summary_id"] == 1
        ws.send_json({"action": "ping"})
        assert _until(ws, lambda m: m.get("type") in ("pong",))["type"] == "pong"

    # filtered summaries endpoint: other companies are not delivered
    with client.websocket_connect("/ws/summaries?companies=OTHERCO") as ws:
        assert ws.receive_json()["type"] == "hello"
        runtime.bus.publish("summary.ready", {"summary_id": 2}, company="ACMEWID")
        runtime.bus.publish("filing.detected", {"x": 1}, company="OTHERCO")   # wrong type
        ws.send_json({"action": "ping"})
        assert ws.receive_json()["type"] == "pong"
        runtime.bus.publish("summary.ready", {"summary_id": 3}, company="OTHERCO")
        assert ws.receive_json()["data"]["summary_id"] == 3

    # reconnect with ?since= replays what was missed, in order
    with client.websocket_connect(f"/ws?since={evt.seq}&types=summary.*") as ws:
        assert ws.receive_json()["type"] == "hello"
        replayed = [ws.receive_json(), ws.receive_json()]
        assert [m["data"]["summary_id"] for m in replayed] == [2, 3]
        assert all(m["replay"] for m in replayed)

    # change filters at runtime
    with client.websocket_connect("/ws") as ws:
        ws.receive_json()
        ws.send_json({"action": "subscribe", "types": ["transcript.*"]})
        assert _until(ws, lambda m: m.get("type") == "subscribed")["filters"]["types"] == ["transcript.*"]
        runtime.bus.publish("summary.ready", {"summary_id": 4}, company="ACMEWID")
        runtime.bus.publish("transcript.pending", {"due_by": "x"}, company="ACMEWID")
        assert _until(ws, lambda m: "seq" in m)["type"] == "transcript.pending"
        ws.send_json({"action": "nonsense"})
        assert _until(ws, lambda m: m.get("type") == "error")["error"].startswith("unknown action")


def test_slow_consumer_is_flagged(runtime):
    sub = runtime.bus.subscribe()
    sub.queue = asyncio.Queue(maxsize=2)
    for i in range(5):
        runtime.bus.publish("pipeline.status", {"i": i})
    assert sub.overflowed


def test_bootstrap_retries_companies_that_failed(runtime):
    calls = {"n": 0}
    original = runtime.watcher._collect_company

    def flaky(company, start, end):
        calls["n"] += 1
        if calls["n"] == 1:
            raise RuntimeError("NSE down at start-up")
        return original(company, start, end)

    runtime.watcher._collect_company = flaky
    asyncio.run(runtime.watcher.bootstrap(retry_delay=0.01, max_rounds=3))
    assert calls["n"] == 2
    assert drain(runtime)  # the second round queued the transcript
