# Concall Pulse

Concall Pulse watches **NSE and BSE** for new **earnings-call (concall) transcripts**. When one is filed it is downloaded, cleaned up and turned into a **structured AI summary that cannot quote what the call did not say**: every line carries the exact sentence it came from, and code (not the model) checks that the sentence and its numbers are really in the transcript. Summaries show up in a live web UI and are pushed to any service listening on the **WebSocket feed** or a **signed webhook**.

```
python -m concall up        # watcher + pipeline + UI + WebSocket + webhooks, one command
```

Built for the Finosauras Tech Software Engineer Intern take-home. Everything in the brief is done, including every bonus item. On top of that:

* **Ask across all calls**: hybrid keyword + semantic search over every transcript, and answers to questions like "who is worried about rural demand?" with citations to the exact passages.
* **What changed since last quarter**: each summary is compared with the company's previous call (guidance raised/cut, new risks, tone movement, the same metrics side by side).
* **Signed webhooks** with a persistent outbox and retries, for services that prefer a POST to a socket.
* **Audio-only filings** can be transcribed by Gemini to give a provisional summary on the day of the call, replaced automatically when the official transcript is filed.

---

## Contents

1. [Quick start](#1-quick-start)
2. [How it fits together](#2-how-it-fits-together)
3. [Stage 1: watch and ingest](#3-stage-1-watch-and-ingest)
4. [Stage 2: extract](#4-stage-2-extract)
5. [Stage 3: AI summary](#5-stage-3-ai-summary)
6. [Stage 4: real-time serving](#6-stage-4-real-time-serving)
7. [Beyond the brief](#7-beyond-the-brief)
8. [Output schema (and why it differs)](#8-output-schema-and-why-it-differs)
9. [Design decisions and trade-offs](#9-design-decisions-and-trade-offs)
10. [Sample outputs](#10-sample-outputs)
11. [Tests](#11-tests)
12. [Limitations and known issues](#12-limitations-and-known-issues)
13. [What I would do with more time](#13-what-i-would-do-with-more-time)
14. [Project layout](#14-project-layout)

---

## 1. Quick start

You need Python 3.10+, a free [Gemini API key](https://aistudio.google.com/apikey) and an Indian network connection (BSE's API refuses most foreign IPs; NSE is less strict).

```bash
git clone https://github.com/hemanthkumar1012/concall-pulse.git
cd concall-pulse
python -m venv .venv
.venv\Scripts\activate          # Windows   (macOS/Linux: source .venv/bin/activate)
pip install -r requirements.txt
copy .env.example .env          # Windows   (macOS/Linux: cp .env.example .env), then add GEMINI_API_KEY
python -m concall up
```

Open **http://127.0.0.1:8000**. On first start it fetches the latest concall of every watch-list company, then keeps watching both exchanges.

| Command | What it does |
|---|---|
| `start.bat` | Windows one-click: creates the venv, installs, asks for the key once, starts everything |
| `make_samples.bat` | Windows: fetches the last two calls of every watch-list company, summarises and compares them, writes `samples/` |
| `docker compose up --build` | Same service in a container (Tesseract included) |
| `python -m concall demo` | Replays the committed sample summaries through the UI and WebSocket; no network or key needed |
| `python -m concall doctor` | Checks dependencies, the key, which Gemini models it can use, and NSE/BSE connectivity |

Tesseract is optional and only needed for scanned PDFs ([Windows installer](https://github.com/UB-Mannheim/tesseract/wiki); set `TESSERACT_CMD` in `.env` if it is not on PATH).

### Deploy on Render

Live: **https://concall-pulse-us.onrender.com** (free plan, so the first visit after a quiet spell takes about a minute to wake it).

[`render.yaml`](render.yaml) describes the service for [Render](https://render.com): the same Dockerfile on the free plan, Oregon region, health check on `/api/health`. Create it as a Blueprint (or a Docker web service pointing at this repo), then set two values on the service's **Environment** page:

| Variable | What it is |
|---|---|
| `GEMINI_API_KEY` | your Gemini key; without it the service still serves the samples, but new filings are not summarised |
| `ADMIN_TOKEN` | any long random string; Ask, Backfill, Retry, recompute-comparison and webhook registration need it in an `X-Admin-Token` header (the UI asks for it once and keeps it in that browser). Reading summaries and search stay open to everyone |

What the free plan changes, and how the settings in `render.yaml` deal with it:

* **No disk between restarts.** `SEED_SAMPLES=true` loads `samples/` into the empty database on every start, so the UI has real summaries straight away, the first-start bootstrap skips those companies, and the same transcript filed again is de-duplicated by its PDF hash instead of being summarised twice.
* **Sleeps after 15 idle minutes**, which would stop the watcher. `KEEP_AWAKE=true` pings the service's own public URL every 10 minutes. That uses about 744 of the 750 free instance hours a month, so it suits one free service per workspace.
* **512 MB of memory.** One pipeline worker and one LLM call at a time.
* **Region.** Gemini rejects Render's Singapore servers ("User location is not supported") although Singapore is a supported country, so the service runs in Oregon. From there BSE answers and NSE refuses (403), so `SOURCES=bse`: listed companies file each transcript on both exchanges, so watching BSE alone misses nothing. `/api/health` shows each source's state; if a source starts refusing, the deployment still serves the samples, search and the UI, and new filings can be processed from an Indian connection (`make_samples.bat`, then push `samples/`).

### CLI

```bash
python -m concall up                                        # the service
python -m concall backfill --companies INFY,LT --days 365   # past concalls on demand
python -m concall backfill --latest 2 --days 200            # last two calls for the whole watch-list
python -m concall process --pdf transcript.pdf --company INFY
python -m concall process --url https://nsearchives.nseindia.com/corporate/....pdf --company INFY
python -m concall search "deposit growth"                   # hybrid search across all calls
python -m concall ask "Which companies flagged weak rural demand?"
python -m concall watch --once                              # one polling cycle, then process
python -m concall export-samples                            # copy outputs into samples/
python -m concall models | reindex | requeue --status failed
```

The watch-list (eight companies: banking, IT, auto, pharma, capital goods, paints, FMCG, telecom) is in [`config/companies.yaml`](config/companies.yaml). `WATCH_SCOPE=all` watches every listed company instead. All settings are in [`.env.example`](.env.example).

---

## 2. How it fits together

```mermaid
flowchart LR
    subgraph S1[1. Watch and ingest]
        NSE[NSE announcements<br/>+ analyst XBRL feed] --> W[Watcher]
        BSE[BSE announcements] --> W
        W --> C[Classifier] --> D[De-dup<br/>id / SHA-256 / SimHash]
    end
    subgraph S2[2. Extract]
        X[PDF to lines<br/>columns, OCR] --> CL[Clean] --> SP[Speakers, roles,<br/>quarter] --> V[Content check]
    end
    subgraph S3[3. Summarise]
        CH[Chunks] --> MAP[MAP: facts + quotes] --> G[Grounding check] --> RED[REDUCE] --> FC[Final check]
    end
    subgraph S4[4. Serve]
        DB[(SQLite: jobs, events,<br/>summaries, search index)]
        API[REST] & WS[WebSocket] & WH[Webhooks] & UI[Live UI]
    end
    D --> X
    V --> CH
    V -. audio only .-> AU[Gemini audio<br/>transcription] --> CH
    FC --> DB
    DB --> CMP[Compare with<br/>previous quarter] --> DB
    DB --> IDX[Search index<br/>BM25 + embeddings] --> DB
    DB --> API & WS & WH
```

It is one process: an asyncio service (Starlette + Uvicorn) running the watcher tasks, pipeline workers, the webhook sender and the HTTP/WebSocket server. Blocking work (exchange HTTP, PDF parsing, Gemini) runs in threads. SQLite holds the job queue and the event log, so a restart loses nothing: half-done jobs resume and WebSocket clients replay what they missed.

Each stage is its own package (`ingest`, `extract`, `summarize`, `search`, `serve`) and can be used alone; `extract_transcript(pdf_bytes)` and `Summarizer.summarize(doc, meta)` do not care where the PDF came from.

---

## 3. Stage 1: watch and ingest

### Sources

| Source | Endpoint (the calls the exchange websites make themselves) | Used for |
|---|---|---|
| NSE | `/api/corporate-announcements?index=equities&from_date=&to_date=[&symbol=]` | live feed and per-company backfill |
| NSE | `/api/XBRL-announcements?index=equities&type=analyst&...` + the linked `.xml` | NSE symbol + BSE scrip code + ISIN in one record (cross-exchange identity), and the odd transcript filed with XBRL |
| BSE | `api.bseindia.com/BseIndiaAPI/api/AnnSubCategoryGetData/w?pageno=&strPrevDate=&strToDate=&strScrip=...` | live feed (paged) and per-scrip backfill |
| BSE | `xml-data/corpfiling/AttachLive/<file>`, `.../AttachHis/<file>` | the PDFs |
| BSE | `Msource/90D/CorpXbrlGen.aspx?Bsenewid=&Scripcode=` | announcement XBRL (kept as a link) |

### Spotting transcripts among ~4,000 announcements a day

Metadata is used to find **candidates**, not to decide. Some banks file transcripts as *Analyst / Investor Meet* with the subject "Intimation attached", some companies put the audio link under *Earnings Call Transcript*, and on NSE the useful words are often only in `attchmntText` or the PDF file name (`..._SEintimationTranscriptofearningscall17oct2026.pdf`). The [classifier](concall/ingest/classifier.py) reads all of it and returns `transcript`, `candidate`, `audio_recording`, `meet_intimation`, `presentation` or `other`. Transcripts and candidates are downloaded, and the content check in Stage 2 makes the final call.

### Dealing with the exchanges

| Problem | What the code does |
|---|---|
| NSE (Akamai) wants cookies from its HTML pages | loads the home and announcements pages first, refreshes every 15 minutes |
| NSE rejects `python-requests` by TLS fingerprint | uses `curl_cffi` with Chrome impersonation when installed |
| 401/403, or an HTML "access denied" page instead of JSON | new session, warm-up again, retry at once, then back off |
| Rate limits | token bucket per exchange (NSE 0.5 req/s, BSE 1 req/s) and exponential backoff with jitter on 429/5xx, honouring `Retry-After` |
| A source that keeps failing | circuit breaker (opens after 6 failures, probes again after 5 min) plus slower polling; the service itself never stops |
| NSE domain trouble | fails over between `www.nseindia.com` and `www.nseindia.in` |
| BSE answers a multi-day market-wide query with HTTP 200 and `{}` | only ever asks one day at a time, and a payload without `Table1` counts as a failure |
| BSE serves HTML error pages with HTTP 200 from `AttachLive`/`AttachHis` | tries both, accepts only bytes starting with `%PDF` whose size matches `Fld_Attachsize` |
| Paging a newest-first feed while filings arrive drops rows at page edges | re-reads from page 1 every cycle and stops only at a page where every row was seen before |
| Same transcript on both exchanges | three-layer de-dup: announcement id, SHA-256 of the PDF, SimHash + Jaccard of the text (same quarter only). One summary, both filings in `sources` |
| Different ids on each exchange | watch-list matched on symbol, scrip code, ISIN or normalised name (never ISIN alone: splits re-issue it); identities outside the watch-list learned from XBRL |
| Filings near midnight | yesterday is re-read on the first poll and then hourly |

### Real time, bootstrap and backfill

The watcher runs one asyncio task per source and polls every 45 s in filing hours (07:00–23:30 IST on weekdays), every 5 minutes otherwise. A new filing is queued the moment it is seen. On first start every watch-list company without a summary gets its latest call (`BOOTSTRAP_CALLS`). **Backfill** (`concall backfill`, the UI button, or `POST /api/backfill`) fetches past calls on demand, optionally only the latest N per company.

### Audio-only filings

Companies usually file the audio link on the day and the transcript within five working days (SEBI LODR). An audio-only filing, spotted from metadata or from a short PDF that only links an `.mp3`/webcast, becomes a **transcript awaited** entry with that due date. It shows in the UI and on the WebSocket (`transcript.pending`), turns `transcript.overdue` if nothing arrives, and resolves itself (`transcript.resolved`) when the transcript is summarised. A covering letter that links to a transcript on the company website is followed one hop. With `AUDIO_TRANSCRIBE=true` the audio itself is transcribed (see [Beyond the brief](#7-beyond-the-brief)).

---

## 4. Stage 2: extract

[`concall/extract/`](concall/extract)

1. **Text with layout** ([`pdf.py`](concall/extract/pdf.py)): words and coordinates from `pdfplumber`, rebuilt into lines. Two-column pages are detected from an empty vertical gutter with text on both sides on the same rows, and read column by column. Damaged files fall back to `pypdfium2`.
2. **OCR**: a page with (almost) no text layer is rendered at 300 dpi and read with Tesseract, page by page, so a mostly digital PDF with a few scanned pages still works.
3. **Cleaning** ([`clean.py`](concall/extract/clean.py)): headers and footers found statistically (lines near the top or bottom that repeat on many pages, digits normalised so "Page 3 of 21" matches), page numbers, the covering letter to the exchanges, wrapped lines and hyphenation ("infra-/structure" joins, "year-on-/year" keeps its hyphen), odd Unicode.
4. **Speakers** ([`speakers.py`](concall/extract/speakers.py)): the MANAGEMENT / ANALYSTS block is parsed; a `Name:` line starts a turn only for the moderator, a listed participant, someone the moderator introduced ("the next question is from the line of X from Y"), or a recurring label that looks like a name, so `Revenue: ...` is not a speaker. Each turn gets a role, the analyst's firm and a section (opening remarks or Q&A).
5. **Metadata** ([`metadata.py`](concall/extract/metadata.py)): quarter and fiscal year by voting over `Q2 FY27`, `Q2FY2027`, `second quarter of fiscal 2027`, `quarter ended September 30, 2026`, with the call date as tie-breaker; call date from "held on ..."; company name.
6. **Content check** ([`verify.py`](concall/extract/verify.py)): `transcript`, `audio_only`, `link_only`, `not_transcript` or `unreadable`. "Could not read it" is kept apart from "not a transcript".

---

## 5. Stage 3: AI summary

[`concall/summarize/`](concall/summarize), Gemini over REST with structured JSON output.

```
turns -> chunks (~7k tokens, whole turns, [CONTEXT] overlap)
      -> MAP     each chunk: typed facts, each with an exact quote from the chunk
      -> VERIFY  the quote must be in the chunk; every number must be in the quote or right next to it
      -> REDUCE  sections written only from verified facts, each item citing fact ids
      -> FINAL CHECK  cited facts must exist; no number they do not contain
      -> evidence attached to every item; tone blended with a lexicon score
```

**No hallucination.** Two checks in [`grounding.py`](concall/summarize/grounding.py) run on every fact and again on every final item. The quote must line up with one place in the chunk (word 3-grams in one aligned window, which tolerates punctuation or OCR noise but not invented or stitched quotes). Every number in a claim must appear in its quote or around it, after normalisation (`1,23,456` = `123456`, `18.50%` = `18.5`, "twelve" = 12, `2027` counts as `27` for FY27). The reduce step may not compute anything; an item with a number its facts do not contain is dropped. Every item in the output carries its verbatim source sentence, speaker and turn number, and `quality` reports how many facts were extracted, verified and rejected. The tests run the summariser with a fake LLM that lies on purpose (made-up quotes, a wrong number, an invented TL;DR figure, a citation to a fact that does not exist) and check that none of it gets through.

**Long transcripts.** Chunks are packed from whole speaker turns so questions and answers stay together; long turns are split by sentence; the end of the previous chunk is repeated as context. Map calls run in parallel. If even the verified facts are too long for one reduce call, they are first consolidated category by category. Gemini has a long context window, but chunking still gives better quotes, fits free-tier limits and makes retries cheap.

**Practical bits.** A fast model for the many map calls and a stronger one for the reduce, picked at start-up from what the key can actually use (ListModels), so a renamed or retired model does not break anything. Token-bucket limiter, `RetryInfo`-aware retries on 429, a switch to the next model when a daily quota runs out, larger output budget on truncation, plain-JSON fallback if a model rejects `responseSchema`. Every response is cached in SQLite, so reprocessing after a crash costs no API calls.

**Tone (bonus).** [`sentiment.py`](concall/summarize/sentiment.py): a lexicon score over management turns only, with negation handling, split into prepared remarks and Q&A answers, plus a hedging rate; and the LLM's label, score, rationale and whether management sounded different under questioning. Final score = 0.7 LLM + 0.3 lexicon.

---

## 6. Stage 4: real-time serving

### UI

Companies on the left (latest quarter, tone, "processing", "transcript awaited", "provisional" badges), the summary in the middle (TL;DR, commentary, guidance, segments, risks, numbers, Q&A, **what changed**, tone and grounding details, raw JSON; click any line for its source quote; switch between a company's calls), and a live feed on the right. The search box at the top searches and answers questions across all calls. New summaries arrive over the WebSocket as toasts; if a proxy blocks WebSockets the page falls back to polling the event log. The **Filings** view lists every concall filing seen and what happened to it, with a retry button.

### WebSocket

| Endpoint | Delivers |
|---|---|
| `ws://host:8000/ws` | every event |
| `ws://host:8000/ws/summaries` | `summary.ready` and `summary.compared` |

Query parameters: `companies=INFY,LT`, `types=summary.*,transcript.*`, `since=<seq>`.

```jsonc
// server -> client
{"type": "hello", "last_seq": 41, "heartbeat_seconds": 20, "filters": {...}}
{"seq": 42, "type": "summary.ready", "ts": "...", "company": "INFY",
 "data": {"summary_id": 7, "quarter": "Q2 FY27", "tone": "positive", "provisional": false,
          "summary": { /* schema 2.1 */ }, "summary_v1": { /* the brief's schema */ }, "links": {...}}}
{"type": "heartbeat", "ts": "...", "last_seq": 42}
// client -> server
{"action": "subscribe", "companies": ["INFY"], "types": ["summary.*"]}
{"action": "replay", "since": 30}
{"action": "ping"}
```

Events: `filing.detected`, `pipeline.status`, `summary.ready`, `summary.compared`, `filing.duplicate`, `transcript.pending`, `transcript.overdue`, `transcript.resolved`, `backfill.progress`, `backfill.done`, `service.started`.

Every event is stored before it is sent, with an increasing `seq`. Delivery is at-least-once: reconnect with `?since=<last seq>` to get what you missed (even across server restarts) and de-duplicate on `seq`. Each client has a bounded queue; one that cannot keep up is closed with code 1013 so it can reconnect and replay instead of slowing everyone else. [`scripts/ws_client.py`](scripts/ws_client.py) is a working subscriber that resumes from its last `seq`.

### REST

| Method | Path | |
|---|---|---|
| GET | `/api/health` | watcher per source, HTTP stats, circuit breakers, queue, LLM usage, search index, webhooks |
| GET | `/api/companies`, `/api/companies/{key}` | companies with their latest summary and status |
| GET | `/api/summaries?company=` | list |
| GET | `/api/summaries/{id or uid}?format=v2\|v1\|md` | one summary (v2 includes the company's other calls) |
| GET/POST | `/api/summaries/{id}/compare` | comparison with the previous quarter (POST recomputes) |
| GET | `/api/summaries/{id}/transcript`, `/pdf` | cleaned text, original PDF |
| GET | `/api/search?q=&companies=&limit=` | hybrid search |
| POST | `/api/ask` | `{"question": "...", "companies": [...]}` → answer with citations |
| GET | `/api/filings?status=&company=` | filings seen and their status |
| POST | `/api/filings/{id}/retry` | re-queue one filing |
| GET | `/api/pending` | transcripts awaited after audio-only filings |
| GET | `/api/events?since=` | the event log |
| POST | `/api/backfill` | `{"companies": ["INFY"], "days": 365, "calls": 2}` |
| GET/POST | `/api/webhooks` | list / register `{"url", "secret", "types", "companies"}` |
| DELETE | `/api/webhooks/{id}` · GET `/api/webhooks/{id}/deliveries` | remove / delivery log |
| GET | `/metrics` | Prometheus metrics |

### When things go wrong

The `announcements` table is the job queue. Transient failures (network, exchange 429/5xx/bot walls, LLM rate limits) retry with backoff (1, 2, 4 … minutes, capped at an hour, or the server's `Retry-After`) up to 6 times; permanent ones (404, not a PDF, not a transcript) do not; anything unexpected is retried twice and then marked failed with the error shown in the UI. Jobs left `running` by a crash go back to the queue on start. Search indexing and comparison run after a summary is saved and can never undo it.

---

## 7. Beyond the brief

### Search and ask across all calls

[`concall/search/`](concall/search). Every summarised transcript is split into passages (speaker turns, long ones cut into ~150-word windows, moderator turns skipped). Two rankers: **BM25** for exact words and numbers ("deposit growth", "250 bps") and **Gemini embeddings** (`gemini-embedding-001`) for meaning ("are customers cutting back?"), merged with **reciprocal rank fusion**, which needs no score calibration between the two. Without embeddings, BM25 alone still works; passages whose embedding failed are retried in the background.

`/api/ask` (and the **Ask Gemini** button) sends the top passages to Gemini and gets back answer points that must cite them. The same number check as the summaries runs on every point, and a point without a valid citation is dropped, so the answer stays inside what was actually said on the calls.

### What changed since last quarter

[`summarize/compare.py`](concall/summarize/compare.py). When a summary is saved and the company has an earlier quarter on file, the two are compared. Code handles the exact parts: tone movement and the same metrics side by side (matched by name, never subtracted). Gemini writes the narrative changes (guidance raised, lowered or maintained, new or dropped risks), each citing items from both summaries, and they go through the number check too. If an older quarter arrives after a newer one (backfill), the newer one is re-compared against it. The result is in the summary JSON (`comparison`), the Markdown, a "What changed" tab and a `summary.compared` event.

### Signed webhooks

[`webhooks.py`](concall/webhooks.py). Register a URL with optional event types, companies and a secret (`POST /api/webhooks` or `WEBHOOK_URLS` in `.env`). Matching events go into an outbox table first, so deliveries survive restarts; failed ones retry with backoff (15 s doubling, up to 10 attempts). Each POST has `X-Concall-Event`, `X-Concall-Seq`, `X-Concall-Timestamp` and `X-Concall-Signature: sha256=<HMAC of "timestamp.body">`; `verify_signature()` shows the receiving side.

### Provisional summaries from audio

With `AUDIO_TRANSCRIBE=true`, an audio-only filing whose link is a downloadable audio file (`.mp3`, `.m4a`, `.wav`, ...) is uploaded to the Gemini Files API, transcribed with speaker labels, and run through the normal pipeline. The result is marked `provisional` (UI badge, banner in the Markdown, `"provisional": true` on the WebSocket). When the official transcript is filed, its summary supersedes the provisional one and the UI switches to it. Video-site and web-page links are left alone and the filing stays "transcript awaited".

---

## 8. Output schema (and why it differs)

Each summary is written as `summary.json` (schema 2.1), `summary.v1.json` (exactly the example schema in the brief) and `summary.md`, next to the cleaned and raw transcript text, the speaker turns, the original PDF and `comparison.json` when there is one.

Schema 2.1 is a superset of the example:

```jsonc
{
  "schema_version": "2.1",
  "id": "INFY-Q2FY27-12", "company": "Infosys Limited", "company_key": "INFY",
  "scrip_code": "500209", "nse_symbol": "INFY", "isin": "INE009A01021", "sector": "IT Services",
  "quarter": "Q2 FY27", "fiscal_year": "FY27", "call_date": "2026-10-16",
  "source": "NSE", "source_url": "https://nsearchives.nseindia.com/corporate/...pdf",
  "source_kind": "transcript", "provisional": false,
  "sources": [{"exchange": "NSE", ...}, {"exchange": "BSE", ...}],
  "tldr": [{"text": "...", "evidence": [{"quote": "verbatim sentence", "speaker": "...", "turn": 12}]}],
  "management_commentary": [{"text": "...", "evidence": [...]}],
  "guidance": [{"text": "...", "metric": "...", "target": "...", "timeframe": "...", "evidence": [...]}],
  "segment_performance": [{"segment": "...", "notes": "...", "evidence": [...]}],
  "key_metrics": [{"metric": "...", "value": "...", "period": "...", "change": "...", "context": "...", "evidence": [...]}],
  "notable_qa": [{"question": "...", "answer": "...", "asked_by": "...", "firm": "...", "answered_by": "...", "evidence": [...]}],
  "risks": [{"text": "...", "evidence": [...]}],
  "tone": {"label": "positive", "score": 0.41, "llm_label": "positive", "llm_score": 0.5,
           "lexicon": {"prepared_remarks": 0.62, "qa_answers": 0.31, "overall": 0.48, "hedging_per_1k_words": 4.1},
           "rationale": "...", "shift_in_qa": "...", "evidence": [...]},
  "comparison": {"previous_quarter": "Q1 FY27", "tone": {"previous": {...}, "current": {...}, "delta": 0.12},
                 "metrics": [{"metric": "...", "previous": "...", "current": "..."}],
                 "changes": [{"kind": "raised", "topic": "...", "text": "...", "current_evidence": [...], "previous_evidence": [...]}]},
  "participants": {"management": [...], "analysts": [...]},
  "quality": {"pages": 24, "words": 11234, "chunks": 3, "facts_extracted": 96, "facts_verified": 88,
              "facts_rejected": 8, "final_items": 47, "final_items_dropped": 1, "grounding_rate": 0.917, ...},
  "generated_at": "..."
}
```

Why:

* `evidence` on every item turns "no hallucination" into something anyone can check.
* Guidance and metrics are structured (`metric`, `target`, `timeframe`, `period`, `change`) so they can be filtered and compared without parsing prose.
* `firm` and `answered_by` on Q&A, because who asked and who answered matters.
* `sources`, because the NSE and BSE filings of one transcript are merged into one summary.
* `tone`, `comparison`, `participants` and `quality` are new; `quality` is how a consumer decides how far to trust a summary.
* `provisional` / `source_kind` mark summaries built from audio.
* The original shape is still available: `?format=v1`, `summary_v1` on the WebSocket, `summary.v1.json` on disk.

---

## 9. Design decisions and trade-offs

* **Polling.** Neither exchange offers push, so real time means polling. 45 s in filing hours balances latency against being polite (one request per cycle per source when nothing is new). Configurable.
* **One process and SQLite.** A few writes a minute do not need Postgres or a broker, and one process keeps "one command" honest. The cost is horizontal scale: two instances would both poll. The job-queue table and the event log are exactly what you would move to Postgres and a broker later, without touching the stages.
* **Starlette, not FastAPI.** FastAPI sits on Starlette; for a small, mostly read-only API the extra layer buys little.
* **Precision over recall.** The grounding checks will drop a true fact if the quote is loose or the number is not near it. For an analyst, a missing bullet is much cheaper than an invented number (`GROUNDING_THRESHOLD` tunes it).
* **Map-reduce instead of one long prompt.** One giant prompt would be simpler, but per-chunk extraction is what makes the evidence trail and the checks possible, and it fits free-tier limits.
* **Metadata finds candidates, content decides.** Classifying from metadata alone either misses transcripts or lets audio letters and scans in.
* **Hybrid search.** BM25 alone misses paraphrases; embeddings alone miss exact numbers and names. Rank fusion gets both without tuning weights.
* **Comparison: code for numbers, model for narrative.** Side-by-side metrics are exact and free; only the "what changed" sentences use the model, and they are checked.
* **Outbox for webhooks.** Writing the delivery to the database before sending means a crash or a down receiver never loses an event.
* **No LLM SDK.** Gemini's REST surface is small; calling it directly avoids SDK churn and is easy to fake in tests.

---

## 10. Sample outputs

`samples/` holds real outputs, one folder per company and quarter:

| File | What it is |
|---|---|
| `source.pdf` | the transcript as filed (if under 3 MB) |
| `transcript_raw.txt` | raw text of every page |
| `transcript.txt` | cleaned text |
| `turns.json` | speaker turns with role, firm and section |
| `summary.json` / `summary.v1.json` / `summary.md` | schema 2.1 / the brief's schema / Markdown |
| `comparison.json` | what changed since the previous call (latest quarter only) |

They come from the pipeline itself: `make_samples.bat` (or `make samples`) runs `concall backfill --latest 2` and `concall export-samples`. See [`samples/README.md`](samples/README.md).

---

## 11. Tests

```bash
python -m pytest            # 121 tests, all offline
```

No test touches the network. Fixtures are synthetic: transcripts for a fictional company for two quarters (cover letter, running headers, page numbers, participants, Q&A), a two-column page, an audio-only letter, a scanned page and NSE/BSE/XBRL payloads ([`scripts/make_fixtures.py`](scripts/make_fixtures.py)).

* **HTTP and ingest**: token bucket, circuit breaker, 429 with `Retry-After`, re-warm on 403, HTML instead of JSON, 404 not retried, PDF validation, NSE failover, BSE `{}` payloads, AttachLive → AttachHis, pagination stop, the classifier on 11 real filing styles, cross-exchange identity, near-duplicates, XBRL (and XXE safety).
* **Extract**: cover letter and boilerplate removal, participants, speakers and roles, Q&A split, quarter and date inference, two columns, audio letters, OCR, unreadable and corrupt PDFs, hyphenation.
* **Summarise**: chunking, quote and number checks, a lying LLM whose inventions must not survive, verbatim evidence on every item, the v1 shape, Markdown, hierarchical reduce, tone, and the Gemini client (model discovery, `RetryInfo`, daily quota, schema fallback, truncation, bad key, 5xx, cache, embeddings, Files API transcription).
* **Beyond the brief**: BM25 and fusion, semantic hits with no shared words, ask with dropped unsupported points, comparisons including the older-quarter-arrives-later case, webhook signing, filtering, retries and give-up, provisional audio summaries superseded by the real transcript.
* **Service**: end to end (NSE then the BSE duplicate merged), re-stamped near-duplicates, retries, permanent failures, crash recovery, backfill, a watcher surviving a failing source, every REST endpoint, and the WebSocket (live, filters, replay, re-subscribe, ping, slow consumers).

---

## 12. Limitations and known issues

* **BSE needs an Indian IP.** `api.bseindia.com` refuses most foreign addresses. NSE alone still works, and `python -m concall demo` runs anywhere.
* **The exchanges' private APIs can change.** Parsing is tolerant and failures show in `/api/health`, but a redesign of either site needs a code change.
* **Latency** is one polling interval (45 s) plus processing (typically 30–90 s per transcript on the free Gemini tier).
* **Strict grounding drops some true facts**, e.g. a number said in words in one place and digits in another, or converted between units ("₹1.2 lakh crore" vs "₹1,20,000 crore"). The count is in `quality`.
* **Speaker detection is heuristic.** Odd layouts (names on their own line, no labels) give coarser turns and weaker Q&A attribution.
* **The lexicon tone score is simple**; it is a sanity check beside the LLM view, not a research-grade model.
* **Provisional audio summaries rest on a model transcription.** They are grounded against that transcription, not the official text, and are clearly marked until the transcript arrives. Video-site links are not transcribed.
* **One shared admin key, not user accounts.** Run locally, the API binds to 127.0.0.1 and has no auth. Exposed publicly, set `ADMIN_TOKEN`: every action that writes or spends Gemini quota then needs it, while reading stays open. Search still embeds each query with Gemini when embeddings are on (it falls back to keyword search if that quota runs out).
* **Single instance**, as above.

---

## 13. What I would do with more time

* **Validate key numbers against the results XBRL** (NSE integrated filing) and flag disagreements.
* **An evaluation set**: a few hand-labelled transcripts with expected facts, to measure extraction recall/precision and tune the grounding threshold properly.
* **Peer comparison**: the same metric across companies in a sector for one quarter, built on the search index.
* **Auth and multiple users**: API keys, per-user watch-lists and webhook ownership.
* **Scale-out**: Postgres for state, a broker for events, a leader-elected watcher, the WebSocket tier behind a load balancer.
* **Better speaker detection** with a small layout model for transcripts that do not use `Name:` labels.

---

## 14. Project layout

```
concall/
  config.py  models.py  errors.py  timeutil.py  logging_setup.py
  ingest/       http.py (resilient client)  nse.py  bse.py  classifier.py  identity.py
                dedup.py  xbrl.py  cache.py  watcher.py (polling, bootstrap, backfill, audio tracking)
  extract/      pdf.py  clean.py  speakers.py  metadata.py  verify.py
  summarize/    llm.py (Gemini: JSON, embeddings, audio)  chunking.py  prompts.py  grounding.py
                mapreduce.py  compare.py  sentiment.py  schema.py  render.py
  search/       index.py (BM25 + embeddings + RRF)  ask.py
  serve/        app.py (REST)  ws.py (WebSocket)  static/ (UI)
  pipeline.py   job runner: download, de-dup, extract, summarise, index, compare, publish
  webhooks.py   signed webhooks with an outbox
  events.py     persistent, replayable event bus
  runtime.py    wires everything together
  storage/db.py SQLite
  cli.py        command line
config/companies.yaml   watch-list
samples/                sample outputs (HDFC Bank and Infosys, Q1 FY27)
render.yaml             Render Blueprint (free plan, Docker)
scripts/                ws_client.py (example subscriber), make_fixtures.py
tests/                  121 offline tests
```
