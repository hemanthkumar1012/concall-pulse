"""Public deployment: admin key on write/LLM endpoints, samples loaded on start, keep-awake settings."""

from __future__ import annotations

import asyncio
import shutil

import pytest
from starlette.testclient import TestClient

from concall import demo
from concall.config import Settings
from concall.runtime import Runtime
from concall.serve import create_app
from fakes import FakeBSE, FakeLLM, FakeNSE
from test_service import BSE_URL, NSE_URL, drain


def _runtime(settings, transcript_pdf):
    clients = {"nse": FakeNSE(settings, pdfs={NSE_URL: transcript_pdf}),
               "bse": FakeBSE(settings, pdfs={BSE_URL: transcript_pdf})}
    return Runtime(settings, llm=FakeLLM(), clients=clients)


def _client(rt):
    rt.watcher.clients = {}  # no live polling inside API tests
    return TestClient(create_app(rt))


# ------------------------------------------------------------------ admin key
def test_admin_key_guards_actions_that_write_or_spend_quota(settings, transcript_pdf):
    settings.admin_token = "s3cret-key"
    settings.require_admin = True
    rt = _runtime(settings, transcript_pdf)
    try:
        with _client(rt) as c:
            # reading stays open
            assert c.get("/api/companies").status_code == 200
            assert c.get("/api/search?q=revenue").status_code == 200
            h = c.get("/api/health").json()
            assert h["deployment"]["admin_protected"] is True and h["deployment"]["admin_enabled"] is True

            # no key, wrong key -> 401 with a flag the UI understands
            for headers in ({}, {"X-Admin-Token": "nope"}, {"Authorization": "Bearer nope"}):
                r = c.post("/api/ask", json={"question": "what about margins?"}, headers=headers)
                assert r.status_code == 401 and r.json()["admin_required"] is True
            assert c.post("/api/backfill", json={}).status_code == 401
            assert c.post("/api/filings/1/retry").status_code == 401
            assert c.get("/api/webhooks").status_code == 401
            assert c.post("/api/webhooks", json={"url": "https://example.com/hook"}).status_code == 401
            assert c.delete("/api/webhooks/1").status_code == 401
            assert c.get("/api/webhooks/1/deliveries").status_code == 401

            # right key, either header
            good = {"X-Admin-Token": "s3cret-key"}
            assert c.post("/api/ask", json={"question": "what about margins?"}, headers=good).status_code == 200
            bearer = {"Authorization": "Bearer s3cret-key"}
            assert c.post("/api/backfill", json={"companies": ["NOPE"]}, headers=bearer).status_code == 400
            made = c.post("/api/webhooks", json={"url": "https://example.com/hook"}, headers=good)
            assert made.status_code == 201
            assert c.delete(f"/api/webhooks/{made.json()['id']}", headers=good).status_code == 200
    finally:
        rt.close()


def test_require_admin_without_a_token_turns_actions_off(settings, transcript_pdf):
    settings.require_admin = True
    rt = _runtime(settings, transcript_pdf)
    try:
        with _client(rt) as c:
            r = c.post("/api/ask", json={"question": "q"}, headers={"X-Admin-Token": "anything"})
            assert r.status_code == 403 and r.json()["admin_required"] is True
            assert c.get("/api/companies").status_code == 200
    finally:
        rt.close()


def test_local_run_without_admin_settings_is_unchanged(settings, transcript_pdf):
    rt = _runtime(settings, transcript_pdf)
    try:
        with _client(rt) as c:
            assert c.post("/api/ask", json={"question": "q"}).status_code == 200
            assert c.get("/api/health").json()["deployment"]["admin_protected"] is False
    finally:
        rt.close()


# ------------------------------------------------------------------ samples
def _export_sample(settings, transcript_pdf, dest):
    """Run the real pipeline once and copy its output the way `concall export-samples` does."""
    rt = _runtime(settings, transcript_pdf)
    try:
        rt.watcher.poll_nse()
        assert drain(rt) == {"NSE:107000001": "done"}
    finally:
        rt.close()
    src = settings.output_dir / "ACMEWID" / "Q2-FY27"
    target = dest / "ACMEWID_Q2-FY27"
    shutil.copytree(src, target)
    return target


def _fresh_settings(settings, tmp_path, name):
    s = Settings()
    s.data_dir = tmp_path / name
    s.companies_file = settings.companies_file
    s.gemini_api_key = None
    s.bootstrap_on_start = False
    s.ensure_dirs()
    return s


def test_samples_fill_an_empty_database_and_dedupe_the_same_filing(settings, transcript_pdf, tmp_path):
    samples = tmp_path / "samples"
    _export_sample(settings, transcript_pdf, samples)

    fresh = _fresh_settings(settings, tmp_path, "fresh")
    rt = _runtime(fresh, transcript_pdf)
    try:
        seeded = demo.seed_store(rt, samples)
        assert [inserted for *_, inserted in seeded] == [True]
        assert demo.seed_store(rt, samples)[0][2] is False             # second start: nothing added
        assert rt.store.companies_with_summary() == {"ACMEWID"}       # so the bootstrap skips it
        summary_id = seeded[0][0]
        assert rt.store.get_summary(summary_id)["period_label"] == "Q2 FY27"
        assert rt.search.search("revenue")                              # indexed for search
        assert rt.search.stats()["passages"] > 0

        # the same transcript filed on the exchange later is a duplicate, not a second summary
        rt.watcher.poll_nse()
        assert drain(rt) == {"NSE:107000001": "duplicate"}
        assert len(rt.store.latest_summaries()) == 1

        with _client(rt) as c:
            assert "Ladies and gentlemen" in c.get(f"/api/summaries/{summary_id}/transcript").text
            assert c.get(f"/api/summaries/{summary_id}/pdf").content.startswith(b"%PDF")
    finally:
        rt.close()


def test_runtime_loads_samples_on_start_when_asked(settings, transcript_pdf, tmp_path, monkeypatch):
    samples = tmp_path / "samples"
    _export_sample(settings, transcript_pdf, samples)
    monkeypatch.setattr(demo, "SAMPLES", samples)

    fresh = _fresh_settings(settings, tmp_path, "fresh2")
    fresh.seed_samples = True
    rt = _runtime(fresh, transcript_pdf)
    rt.clients = {}

    async def run():
        await rt.start(watch=False)
        await rt.stop()

    try:
        asyncio.run(run())
        assert rt.seeded_samples == 1
        assert rt.health()["deployment"]["seeded_samples"] == 1
    finally:
        rt.close()


def test_committed_samples_are_valid():
    assert {s.company_key for s in demo.load_samples()} >= {"HDFCBANK", "INFY"}


# ------------------------------------------------------------------ settings
def test_deployment_settings_from_env(monkeypatch, tmp_path):
    for key in ("ADMIN_TOKEN", "REQUIRE_ADMIN", "KEEP_AWAKE", "KEEP_AWAKE_URL", "RENDER_EXTERNAL_URL", "SEED_SAMPLES"):
        monkeypatch.delenv(key, raising=False)
    s = Settings.from_env(tmp_path / "missing.env")
    assert (s.admin_token, s.require_admin, s.keep_awake_url, s.seed_samples) == (None, False, None, False)

    monkeypatch.setenv("ADMIN_TOKEN", "k")
    monkeypatch.setenv("SEED_SAMPLES", "true")
    monkeypatch.setenv("RENDER_EXTERNAL_URL", "https://concall-pulse.onrender.com")
    s = Settings.from_env(tmp_path / "missing.env")
    assert s.require_admin is True and s.seed_samples is True
    assert s.keep_awake_url is None                       # Render's URL alone does not turn pinging on
    monkeypatch.setenv("KEEP_AWAKE", "true")
    assert Settings.from_env(tmp_path / "missing.env").keep_awake_url == "https://concall-pulse.onrender.com"
    monkeypatch.setenv("KEEP_AWAKE_URL", "https://example.org")
    assert Settings.from_env(tmp_path / "missing.env").keep_awake_url == "https://example.org"


@pytest.mark.parametrize("token", ["", "   "])
def test_blank_admin_token_counts_as_unset(monkeypatch, tmp_path, token):
    monkeypatch.setenv("ADMIN_TOKEN", token)
    monkeypatch.delenv("REQUIRE_ADMIN", raising=False)
    s = Settings.from_env(tmp_path / "missing.env")
    assert s.admin_token is None and s.require_admin is False
