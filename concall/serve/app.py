"""REST API, WebSocket routes and the static UI.

Plain Starlette (FastAPI is built on it). The API is small and mostly reads, so
the extra layer would not buy much here.
"""

from __future__ import annotations

import asyncio
import contextlib
import hmac
import json
import logging
from datetime import date, timedelta
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from starlette.applications import Starlette
from starlette.middleware import Middleware
from starlette.middleware.cors import CORSMiddleware
from starlette.requests import Request
from starlette.responses import FileResponse, JSONResponse, PlainTextResponse, Response
from starlette.routing import Mount, Route, WebSocketRoute
from starlette.staticfiles import StaticFiles
from starlette.websockets import WebSocket

from ..runtime import Runtime
from ..search import ask as ask_question
from ..summarize.schema import ConcallSummary
from ..timeutil import today_ist
from .ws import websocket_feed

log = logging.getLogger(__name__)
STATIC = Path(__file__).parent / "static"


def _json(data: Any, status: int = 200) -> JSONResponse:
    return JSONResponse(json.loads(json.dumps(data, default=str)), status_code=status)


def _error(message: str, status: int) -> JSONResponse:
    return JSONResponse({"error": message}, status_code=status)


async def _body(request: Request) -> dict:
    try:
        data = await request.json()
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _split(value: str | None) -> list[str] | None:
    items = [x.strip().upper() for x in (value or "").split(",") if x.strip()]
    return items or None


def admin_denied(request: Request, rt: Runtime) -> Response | None:
    """None when the caller may run an admin action (writes, or anything that spends LLM quota).

    Off unless ADMIN_TOKEN or REQUIRE_ADMIN is set, so a local single-user run behaves as before.
    The key goes in `X-Admin-Token` or `Authorization: Bearer <key>`.
    """
    settings = rt.settings
    if not settings.require_admin:
        return None
    if not settings.admin_token:
        return JSONResponse({"error": "admin actions are turned off on this deployment (no ADMIN_TOKEN set)",
                             "admin_required": True}, status_code=403)
    given = request.headers.get("x-admin-token") or ""
    auth = request.headers.get("authorization") or ""
    if not given and auth.lower().startswith("bearer "):
        given = auth[7:].strip()
    if given and hmac.compare_digest(given.encode("utf-8"), settings.admin_token.encode("utf-8")):
        return None
    return JSONResponse({"error": "this action needs the admin key", "admin_required": True}, status_code=401)


def create_app(rt: Runtime, start_background: bool = True) -> Starlette:

    @contextlib.asynccontextmanager
    async def lifespan(app: Starlette):
        if start_background:
            await rt.start()
        try:
            yield
        finally:
            if start_background:
                await rt.stop()

    async def index(request: Request) -> Response:
        return FileResponse(STATIC / "index.html")

    async def health(request: Request) -> Response:
        return _json(await asyncio.to_thread(rt.health))

    # --- companies ---

    def _companies() -> list[dict]:
        latest: dict[str, dict] = {}
        counts: dict[str, int] = {}
        for s in rt.store.latest_summaries(limit=5000):
            key = s["company_key"]
            counts[key] = counts.get(key, 0) + 1
            cur = latest.get(key)
            # a final summary always beats a provisional (audio) one; otherwise newest call wins
            rank = (not s["provisional"], s.get("call_date") or "", s["id"])
            if cur is None or rank > (not cur["provisional"], cur.get("call_date") or "", cur["id"]):
                latest[key] = s
        active = {r["company_key"] for r in rt.store.list_announcements(limit=500)
                  if r["status"] in ("queued", "running", "retry")}
        pending = {r["company_key"] for r in rt.store.pending_transcripts("awaiting")}
        out = [{**c.to_dict(), "watchlist": True} for c in rt.registry.watchlist()]
        known = {c["key"] for c in out}
        out += [{"key": k, "name": s.get("company_name") or k, "nse_symbol": None, "bse_code": None, "isin": None,
                 "sector": None, "watchlist": False} for k, s in latest.items() if k not in known]
        for item in out:
            item["summaries"] = counts.get(item["key"], 0)
            item["latest"] = latest.get(item["key"])
            item["processing"] = item["key"] in active
            item["awaiting_transcript"] = item["key"] in pending
        out.sort(key=lambda x: x["name"])
        out.sort(key=lambda x: (x["latest"] or {}).get("call_date") or "", reverse=True)
        return out

    async def companies(request: Request) -> Response:
        return _json(await asyncio.to_thread(_companies))

    async def company(request: Request) -> Response:
        key = request.path_params["key"].upper()
        c = rt.registry.get(key)
        summaries = await asyncio.to_thread(rt.store.summaries_for_company, key)
        filings = await asyncio.to_thread(rt.store.list_announcements, None, key, 50)
        if not c and not summaries and not filings:
            return _error("unknown company", 404)
        return _json({"company": c.to_dict() if c else {"key": key}, "summaries": summaries, "filings": filings})

    # --- summaries ---

    async def summaries(request: Request) -> Response:
        key = request.query_params.get("company")
        limit = min(500, int(request.query_params.get("limit", 50)))
        rows = await asyncio.to_thread(rt.store.summaries_for_company, key.upper()) if key else \
            await asyncio.to_thread(rt.store.latest_summaries, limit)
        return _json(rows[:limit])

    async def _summary_row(request: Request) -> dict | None:
        ident = request.path_params["ident"]
        if ident.isdigit():
            return await asyncio.to_thread(rt.store.get_summary, int(ident))
        return await asyncio.to_thread(rt.store.get_summary_by_uid, ident)

    async def summary(request: Request) -> Response:
        row = await _summary_row(request)
        if not row:
            return _error("summary not found", 404)
        fmt = request.query_params.get("format", "v2").lower()
        if fmt in ("md", "markdown"):
            return PlainTextResponse(row["markdown"], media_type="text/markdown; charset=utf-8")
        data = json.loads(row["summary_json"])
        if fmt == "v1":
            return _json(ConcallSummary.model_validate(data).to_v1())
        history = [r for r in await asyncio.to_thread(rt.store.summaries_for_company, row["company_key"])
                   if r["id"] != row["id"]]
        return _json({**data, "_meta": {"summary_id": row["id"], "created_at": row["created_at"],
                                        "supersedes": row.get("supersedes"), "other_calls": history}})

    async def summary_transcript(request: Request) -> Response:
        row = await _summary_row(request)
        doc = await asyncio.to_thread(rt.store.get_document, row["document_id"]) if row else None
        path = Path(doc["text_path"]) if doc and doc.get("text_path") else None
        if not path or not path.exists():
            return _error("transcript text not available", 404)
        return PlainTextResponse(path.read_text(encoding="utf-8"))

    async def summary_pdf(request: Request) -> Response:
        row = await _summary_row(request)
        doc = await asyncio.to_thread(rt.store.get_document, row["document_id"]) if row else None
        path = Path(doc["path"]) if doc and doc.get("path") else None
        if not path or not path.exists() or path.suffix != ".pdf":
            return _error("PDF not available", 404)
        return FileResponse(path, media_type="application/pdf")

    async def summary_compare(request: Request) -> Response:
        row = await _summary_row(request)
        if not row:
            return _error("summary not found", 404)
        if request.method == "POST" or not await asyncio.to_thread(rt.store.get_comparison, row["id"]):
            if (denied := admin_denied(request, rt)) is not None:
                return denied
            result = await asyncio.to_thread(rt.pipeline.compare_for, row["id"])
            if result is None:
                return _error("no earlier quarter of this company has been summarised yet", 404)
        stored = await asyncio.to_thread(rt.store.get_comparison, row["id"])
        return _json(stored["payload"])

    # --- search ---

    async def search(request: Request) -> Response:
        q = (request.query_params.get("q") or "").strip()
        if not q:
            return _error("missing ?q=", 400)
        limit = min(50, int(request.query_params.get("limit", 10)))
        hits = await asyncio.to_thread(rt.search.search, q, _split(request.query_params.get("companies")), limit)
        return _json({"query": q, "hits": hits})

    async def ask(request: Request) -> Response:
        if (denied := admin_denied(request, rt)) is not None:
            return denied
        body = await _body(request)
        question = str(body.get("question") or "").strip()
        if not question:
            return _error("question is required", 400)
        llm = rt.llm if rt.summarizer else None
        companies = [c.upper() for c in body.get("companies") or []] or None
        return _json(await asyncio.to_thread(ask_question, question, rt.search, llm, companies))

    # --- filings / pending / events ---

    async def filings(request: Request) -> Response:
        key = request.query_params.get("company")
        limit = min(1000, int(request.query_params.get("limit", 100)))
        rows = await asyncio.to_thread(rt.store.list_announcements, request.query_params.get("status"),
                                       key.upper() if key else None, limit)
        return _json(rows)

    async def retry_filing(request: Request) -> Response:
        if (denied := admin_denied(request, rt)) is not None:
            return denied
        ann_id = int(request.path_params["ann_id"])
        if not await asyncio.to_thread(rt.store.get_announcement, ann_id):
            return _error("filing not found", 404)
        await asyncio.to_thread(rt.store.set_status, ann_id, "queued")
        rt.pipeline.submit(ann_id)
        return _json({"queued": ann_id})

    async def pending(request: Request) -> Response:
        return _json(await asyncio.to_thread(rt.store.pending_transcripts, request.query_params.get("status", "awaiting")))

    async def events(request: Request) -> Response:
        since = int(request.query_params.get("since", 0))
        limit = min(1000, int(request.query_params.get("limit", 200)))
        return _json(await asyncio.to_thread(rt.store.events_since, since, limit))

    async def backfill(request: Request) -> Response:
        if (denied := admin_denied(request, rt)) is not None:
            return denied
        body = await _body(request)
        keys = [k.upper() for k in body.get("companies") or []] or [c.key for c in rt.registry.watchlist()]
        companies = [rt.registry.get(k) for k in keys]
        unknown = [k for k, c in zip(keys, companies) if c is None]
        if unknown:
            return _error(f"unknown companies (add them to config/companies.yaml): {', '.join(unknown)}", 400)
        if rt.watcher.backfill_running:
            return _error("a backfill is already running", 409)
        end = date.fromisoformat(body["to"]) if body.get("to") else today_ist()
        start = date.fromisoformat(body["from"]) if body.get("from") else end - timedelta(days=int(body.get("days", 120)))
        calls = body.get("calls")
        if calls is None and body.get("latest_only"):
            calls = 1
        calls = int(calls) if calls else None

        async def run() -> None:
            report = await asyncio.to_thread(rt.watcher.backfill, companies, start, end, calls)
            rt.bus.publish("backfill.done", report)

        asyncio.create_task(run())
        return _json({"started": True, "companies": keys, "from": start, "to": end, "calls": calls}, 202)

    # --- webhooks ---

    async def webhooks(request: Request) -> Response:
        if (denied := admin_denied(request, rt)) is not None:
            return denied
        if request.method == "GET":
            hooks = await asyncio.to_thread(rt.store.webhooks)
            for h in hooks:
                h["secret"] = bool(h.get("secret"))  # never echo secrets back
            return _json(hooks)
        body = await _body(request)
        url = str(body.get("url") or "")
        if urlparse(url).scheme not in ("http", "https") or not urlparse(url).netloc:
            return _error("url must be an http(s) URL", 400)
        hook_id = await asyncio.to_thread(rt.store.add_webhook, url, body.get("secret"), body.get("types"),
                                          body.get("companies"))
        return _json({"id": hook_id, "url": url}, 201)

    async def webhook_item(request: Request) -> Response:
        if (denied := admin_denied(request, rt)) is not None:
            return denied
        hook_id = int(request.path_params["hook_id"])
        if request.method == "DELETE":
            ok = await asyncio.to_thread(rt.store.delete_webhook, hook_id)
            return _json({"deleted": hook_id}) if ok else _error("webhook not found", 404)
        return _json(await asyncio.to_thread(rt.store.deliveries, hook_id, 100))

    # --- metrics ---

    async def metrics(request: Request) -> Response:
        h = await asyncio.to_thread(rt.health)
        lines = ["# TYPE concall_up gauge", "concall_up 1"]
        lines += [f'concall_filings{{status="{k}"}} {v}' for k, v in h["pipeline"]["by_status"].items()]
        lines.append(f'concall_ws_subscribers {h["events"]["subscribers"]}')
        lines.append(f'concall_events_published_total {h["events"]["published"]}')
        for name, s in h["sources"].items():
            lines.append(f'concall_http_requests_total{{source="{name}"}} {s.get("requests", 0)}')
            lines.append(f'concall_http_failures_total{{source="{name}"}} {s.get("failures", 0)}')
            lines.append(f'concall_http_circuit_open{{source="{name}"}} {int(s.get("circuit") == "open")}')
        for name, w in h["watcher"].items():
            lines.append(f'concall_watch_polls_total{{source="{name}"}} {w.get("polls", 0)}')
            lines.append(f'concall_watch_errors_total{{source="{name}"}} {w.get("errors", 0)}')
        llm = h["llm"]
        lines.append(f'concall_llm_calls_total {llm.get("calls", 0)}')
        lines.append(f'concall_llm_cache_hits_total {llm.get("cache_hits", 0)}')
        lines.append(f'concall_llm_tokens_total{{direction="in"}} {llm.get("tokens_in", 0)}')
        lines.append(f'concall_llm_tokens_total{{direction="out"}} {llm.get("tokens_out", 0)}')
        lines.append(f'concall_search_passages {h["search"].get("passages", 0)}')
        lines.append(f'concall_webhook_deliveries_total{{result="ok"}} {h["webhooks"]["delivered"]}')
        lines.append(f'concall_webhook_deliveries_total{{result="failed"}} {h["webhooks"]["failed"]}')
        return PlainTextResponse("\n".join(lines) + "\n", media_type="text/plain; version=0.0.4")

    async def ws_all(websocket: WebSocket) -> None:
        await websocket_feed(websocket, rt.bus)

    async def ws_summaries(websocket: WebSocket) -> None:
        await websocket_feed(websocket, rt.bus, default_types=["summary.*"])

    routes = [
        Route("/", index),
        Route("/api/health", health),
        Route("/api/companies", companies),
        Route("/api/companies/{key}", company),
        Route("/api/summaries", summaries),
        Route("/api/summaries/{ident}", summary),
        Route("/api/summaries/{ident}/transcript", summary_transcript),
        Route("/api/summaries/{ident}/pdf", summary_pdf),
        Route("/api/summaries/{ident}/compare", summary_compare, methods=["GET", "POST"]),
        Route("/api/search", search),
        Route("/api/ask", ask, methods=["POST"]),
        Route("/api/filings", filings),
        Route("/api/filings/{ann_id:int}/retry", retry_filing, methods=["POST"]),
        Route("/api/pending", pending),
        Route("/api/events", events),
        Route("/api/backfill", backfill, methods=["POST"]),
        Route("/api/webhooks", webhooks, methods=["GET", "POST"]),
        Route("/api/webhooks/{hook_id:int}", webhook_item, methods=["DELETE"]),
        Route("/api/webhooks/{hook_id:int}/deliveries", webhook_item),
        Route("/metrics", metrics),
        WebSocketRoute("/ws", ws_all),
        WebSocketRoute("/ws/summaries", ws_summaries),
        Mount("/static", StaticFiles(directory=STATIC), name="static"),
    ]
    middleware = [Middleware(CORSMiddleware, allow_origins=["*"], allow_methods=["GET", "POST", "DELETE"],
                             allow_headers=["*"])]
    app = Starlette(routes=routes, middleware=middleware, lifespan=lifespan)
    app.state.runtime = rt
    return app

