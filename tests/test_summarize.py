"""Stage 3: chunking, grounding, map-reduce with hallucination traps, schema, Gemini client."""

from __future__ import annotations

import json

import pytest

from concall.errors import PermanentError, TransientError
from concall.extract import extract_transcript
from concall.models import Turn
from concall.summarize import Summarizer, SummaryMeta
from concall.summarize.chunking import chunk_turns, estimate_tokens
from concall.summarize.grounding import TextIndex, numbers_in, unsupported_numbers
from concall.summarize.llm import GeminiClient, parse_json_loose
from concall.summarize.render import render_markdown
from concall.summarize.sentiment import blend, label_for, score_text
from fakes import FakeLLM

V1_KEYS = ["company", "scrip_code", "nse_symbol", "quarter", "call_date", "source", "source_url", "tldr",
           "management_commentary", "guidance", "segment_performance", "key_metrics", "notable_qa", "risks"]


@pytest.fixture
def summary(settings, transcript_pdf):
    doc = extract_transcript(transcript_pdf, settings)
    meta = SummaryMeta(summary_id="ACMEWID-Q2FY27-1", company="Acme Widgets Limited", company_key="ACMEWID",
                       nse_symbol="ACMEWID", scrip_code="599999", source="NSE", source_url="https://n/x.pdf",
                       sources=[{"exchange": "NSE", "announcement_id": "NSE:1", "url": "https://n/x.pdf"}])
    llm = FakeLLM()
    return Summarizer(settings, llm).summarize(doc, meta), llm


# ----------------------------------------------------------------- chunking
def test_chunks_respect_budget_and_keep_turns_whole():
    turns = [Turn(i, f"Speaker {i % 3}", "management", "word " * 300) for i in range(12)]
    chunks = chunk_turns(turns, max_tokens=1000, overlap_tokens=50)
    assert len(chunks) > 3
    for c in chunks:
        assert estimate_tokens(c.text) <= 1000 + 60
    assert chunks[1].text.startswith("[CONTEXT]")
    covered = [i for c in chunks for i in range(c.first_turn, c.last_turn + 1)]
    assert sorted(set(covered)) == list(range(12))


def test_overlong_turn_is_split_by_sentence():
    turns = [Turn(0, "CEO", "management", " ".join(f"Sentence number {i} is here." for i in range(800)))]
    chunks = chunk_turns(turns, max_tokens=500, overlap_tokens=0)
    assert len(chunks) > 5
    assert "[T0.1]" in chunks[1].text


# ---------------------------------------------------------------- grounding
SOURCE = ("Arjun Rao: Our revenue from operations for Q2 FY27 stood at Rs. 1,250 crore, a growth of 12.4% over the "
          "same quarter last year. Demand remained robust. We expect revenue growth of twelve to fourteen percent.")


def test_exact_and_fuzzy_quotes_are_supported():
    idx = TextIndex(SOURCE)
    score, start, end = idx.support("revenue from operations for Q2 FY27 stood at Rs. 1,250 crore")
    assert score == 1.0 and SOURCE[start:end].lower().startswith("revenue from operations")
    # punctuation / case / a dropped word still match
    assert idx.support("our revenue from operations for q2 fy27 stood at rs 1250 crore a growth of 12.4%")[0] >= 0.6


def test_fabricated_and_stitched_quotes_score_low():
    idx = TextIndex(SOURCE)
    assert idx.support("revenue grew twenty five percent because of a new government contract")[0] < 0.3
    stitched = "Our revenue from operations for Q2 FY27 Demand remained robust. We expect revenue growth"
    assert idx.support(stitched)[0] < 0.72


def test_number_normalisation():
    assert numbers_in("Rs. 1,23,456.50 crore and 18.50% in FY2027, Rs.500") >= {"123456.5", "18.5", "2027", "27", "500"}
    assert "12" in numbers_in("twelve to fourteen percent", include_words=True)
    assert unsupported_numbers(["margin was 21.5%"], numbers_in(SOURCE)) == ["21.5"]
    assert unsupported_numbers(["revenue Rs 1250 crore, up 12.4%"], numbers_in(SOURCE)) == []


# ---------------------------------------------------------------- map-reduce
def test_hallucinated_facts_are_rejected(summary):
    s, _ = summary
    q = s.quality
    assert q.facts_extracted == q.facts_verified + q.facts_rejected
    assert q.facts_rejected >= 2  # fabricated quote + wrong number
    text = json.dumps(s.model_dump())
    assert "government contract" not in text
    assert "21.5%" not in text


def test_final_check_drops_invented_numbers_and_bad_refs(summary):
    s, _ = summary
    assert s.quality.final_items_dropped >= 2
    text = json.dumps(s.model_dump())
    assert "2,500 crore" not in text
    assert "does not exist" not in text


def test_every_item_carries_verbatim_evidence(summary, transcript_pdf, settings):
    s, _ = summary
    body = " ".join(extract_transcript(transcript_pdf, settings).text.split())
    items = s.tldr + s.management_commentary + s.guidance + s.risks
    assert items
    for it in list(items) + list(s.key_metrics) + list(s.segment_performance) + list(s.notable_qa):
        assert it.evidence, it
        for ev in it.evidence:
            assert ev.quote in body, ev.quote
            assert ev.speaker


def test_sections_and_metadata(summary):
    s, llm = summary
    assert s.quarter == "Q2 FY27" and s.call_date == "2026-10-20"
    assert {m.metric for m in s.key_metrics} >= {"Revenue from operations", "Order book", "EBITDA margin"}
    assert {x.segment for x in s.segment_performance} == {"Industrial Automation", "Consumer Appliances"}
    assert s.notable_qa[0].asked_by == "Rahul Jain" and s.notable_qa[0].firm == "Dolat Capital"
    assert s.notable_qa[0].answered_by == "Arjun Rao"
    assert s.tone.llm_label == "positive" and -1 <= s.tone.score <= 1
    assert s.tone.lexicon.prepared_remarks is not None
    assert s.quality.chunks >= 2 and s.quality.llm_calls == s.quality.chunks + 1
    assert [p.name for p in s.participants.analysts][:2] == ["Rahul Jain", "Priya Mehta"]
    stages = [stage for stage, _ in llm.prompts]
    assert stages.count("reduce") == 1


def test_v1_schema_is_exactly_the_assignment_shape(summary):
    s, _ = summary
    v1 = s.to_v1()
    assert list(v1) == V1_KEYS
    assert all(isinstance(x, str) for x in v1["tldr"] + v1["management_commentary"] + v1["guidance"] + v1["risks"])
    assert set(v1["key_metrics"][0]) == {"metric", "value", "context"}
    assert set(v1["notable_qa"][0]) == {"question", "answer", "asked_by"}
    assert set(v1["segment_performance"][0]) == {"segment", "notes"}


def test_markdown_render(summary):
    s, _ = summary
    md = render_markdown(s)
    assert md.startswith("# Acme Widgets Limited (ACMEWID): Q2 FY27")
    for heading in ("## TL;DR", "## Management commentary", "## Guidance and outlook", "## Key numbers called out",
                    "## Notable Q&A", "## Risks and concerns", "## Management tone"):
        assert heading in md
    assert "| Revenue from operations | Rs. 1,250 crore |" in md


def test_hierarchical_reduce_when_facts_do_not_fit(settings, transcript_pdf):
    settings.reduce_max_tokens = 50
    doc = extract_transcript(transcript_pdf, settings)
    llm = FakeLLM()
    s = Summarizer(settings, llm).summarize(doc, SummaryMeta("id", "Acme Widgets Limited", "ACMEWID"))
    assert s.quality.reduce_strategy == "hierarchical"
    assert s.key_metrics


# ----------------------------------------------------------------- sentiment
def test_lexicon_scoring_with_negation():
    assert score_text("We saw strong growth and robust demand")[0] == 1.0
    assert score_text("We are not seeing any slowdown")[0] == 1.0
    assert score_text("Demand was weak and margins declined")[0] == -1.0
    assert label_for(0.6) == "very_positive" and label_for(-0.3) == "cautious"
    assert blend(0.5, -0.5) == pytest.approx(0.2)


# ------------------------------------------------------------- Gemini client
class FakeHTTP:
    def __init__(self, responses, models=None):
        self.responses = list(responses)
        self.posts = []
        self.models = models

    def get(self, url, params=None, headers=None, timeout=None):
        class R:
            status_code = 200

            def __init__(s, data):
                s._d = data

            def json(s):
                return s._d

            def raise_for_status(s):
                pass

        return R({"models": [{"name": f"models/{m}", "supportedGenerationMethods": ["generateContent"]}
                             for m in (self.models or [])]})

    def post(self, url, headers=None, json=None, timeout=None):
        self.posts.append((url, json))
        status, payload = self.responses.pop(0)

        class R:
            status_code = status

            def json(s):
                return payload

        return R()


def ok(text, finish="STOP"):
    return 200, {"candidates": [{"content": {"parts": [{"text": text}]}, "finishReason": finish}],
                 "usageMetadata": {"promptTokenCount": 10, "candidatesTokenCount": 5}}


def gemini(settings, responses, models=("gemini-2.5-flash",), store=None):
    settings.gemini_api_key = "test-key"
    settings.gemini_map_models = ["gemini-9-flash", "gemini-2.5-flash"]
    settings.gemini_reduce_models = ["gemini-2.5-flash"]
    sleeps = []
    client = GeminiClient(settings, store=store, session=FakeHTTP(responses, list(models)), sleep=sleeps.append)
    return client, sleeps


def test_gemini_skips_unavailable_models_and_parses_json(settings):
    client, _ = gemini(settings, [ok('{"a": 1}')])
    assert client.candidates("map")[0] == "gemini-2.5-flash"
    assert client.generate_json("p", {"type": "OBJECT"}, system="s") == {"a": 1}
    url, body = client.session.posts[0]
    assert "gemini-2.5-flash:generateContent" in url
    assert body["generationConfig"]["responseMimeType"] == "application/json"
    assert body["generationConfig"]["temperature"] == 0.0


def test_gemini_429_uses_retry_delay(settings):
    rate_limited = (429, {"error": {"message": "Resource exhausted", "details": [{"retryDelay": "12s"}]}})
    client, sleeps = gemini(settings, [rate_limited, ok('{"b": 2}')])
    assert client.generate_json("p", {}, system="s") == {"b": 2}
    assert sleeps and sleeps[0] == 12.0


def test_gemini_daily_quota_switches_model(settings):
    exhausted = (429, {"error": {"message": "Quota exceeded for requests per day"}})
    client, _ = gemini(settings, [exhausted, ok('{"c": 3}')], models=("gemini-2.5-flash", "gemini-2.5-flash-lite"))
    settings.gemini_map_models = ["gemini-2.5-flash", "gemini-2.5-flash-lite"]
    assert client.generate_json("p", {}, system="s") == {"c": 3}
    assert "gemini-2.5-flash" in client.stats()["exhausted"]


def test_gemini_schema_rejection_falls_back_to_json_mode(settings):
    bad_schema = (400, {"error": {"message": "Invalid JSON payload: responseSchema field unknown"}})
    client, _ = gemini(settings, [bad_schema, ok('```json\n{"d": 4}\n```')])
    assert client.generate_json("p", {"type": "OBJECT"}, system="s") == {"d": 4}
    assert "responseSchema" not in client.session.posts[1][1]["generationConfig"]


def test_gemini_truncated_output_retries_with_more_tokens(settings):
    client, _ = gemini(settings, [ok('{"e": [1, 2', "MAX_TOKENS"), ok('{"e": [1, 2]}')])
    assert client.generate_json("p", {}, system="s", max_output_tokens=1000) == {"e": [1, 2]}
    assert client.session.posts[1][1]["generationConfig"]["maxOutputTokens"] == 2000


def test_gemini_bad_key_is_permanent(settings):
    client, _ = gemini(settings, [(403, {"error": {"message": "API key not valid"}})])
    with pytest.raises(PermanentError):
        client.generate_json("p", {}, system="s")


def test_gemini_server_errors_become_transient(settings):
    settings.llm_max_retries = 2
    client, _ = gemini(settings, [(503, {})] * 4)
    with pytest.raises(TransientError):
        client.generate_json("p", {}, system="s")


def test_gemini_cache_avoids_repeat_calls(settings):
    from concall.storage import Store

    store = Store(":memory:")
    client, _ = gemini(settings, [ok('{"f": 5}')], store=store)
    assert client.generate_json("p", {}, system="s") == {"f": 5}
    assert client.generate_json("p", {}, system="s") == {"f": 5}
    assert client.calls == 1 and client.cache_hits == 1


def test_missing_key_is_a_clear_error(settings):
    settings.gemini_api_key = None
    with pytest.raises(PermanentError, match="GEMINI_API_KEY"):
        GeminiClient(settings)


def test_parse_json_loose():
    assert parse_json_loose('noise {"a": [1, 2,],} trailing') == {"a": [1, 2]}
