"""WebSocket feed.

Endpoints
    /ws            every event (filing.detected, pipeline.status, summary.ready, ...)
    /ws/summaries  summary.ready and summary.compared only (simplest for a downstream service)

Query parameters (all optional)
    companies=INFY,HDFCBANK   only these company keys
    types=summary.*,filing.*  glob patterns of event types
    since=<seq>               first replay everything after this sequence number

Protocol (JSON text frames)
    server -> {"type": "hello", "last_seq": 42, ...}
    server -> {"seq": 43, "type": "summary.ready", "ts": "...", "company": "INFY", "data": {...}}
    server -> {"type": "heartbeat", "ts": "...", "last_seq": 43}          every 20 s
    client -> {"action": "subscribe", "companies": [...], "types": [...]}  change filters
    client -> {"action": "replay", "since": 40}                            re-send history
    client -> {"action": "ping"}                                           -> {"type": "pong"}

Delivery is at-least-once: reconnect with ?since=<last seq you processed> and
de-duplicate on `seq`. A client that cannot keep up (queue of 1000 events full) is
closed with code 1013 so it can reconnect and replay instead of slowing others.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
from typing import Any

from starlette.websockets import WebSocket, WebSocketDisconnect, WebSocketState

from ..events import EventBus, Subscription
from ..timeutil import now_ist

log = logging.getLogger(__name__)

HEARTBEAT_SECONDS = 20.0


def _split(value: str | None) -> list[str] | None:
    if not value:
        return None
    items = [x.strip() for x in value.split(",") if x.strip()]
    return items or None


async def websocket_feed(websocket: WebSocket, bus: EventBus, default_types: list[str] | None = None) -> None:
    await websocket.accept()
    params = websocket.query_params
    types = _split(params.get("types")) or default_types
    companies = _split(params.get("companies") or params.get("symbols"))
    peer = f"{websocket.client.host}:{websocket.client.port}" if websocket.client else "?"
    sub = bus.subscribe(types, companies, peer=peer)
    state: dict[str, Any] = {"last_sent": 0}

    async def send(message: dict[str, Any]) -> None:
        await websocket.send_text(json.dumps(message, default=str))

    async def replay(since: int) -> None:
        for event in bus.replay(since, sub):
            await send({**event.to_message(), "replay": True})
            state["last_sent"] = max(state["last_sent"], event.seq)

    try:
        await send({
            "type": "hello",
            "server_time": now_ist().isoformat(timespec="seconds"),
            "last_seq": bus.last_seq,
            "filters": {"types": sorted(sub.types) if sub.types else None,
                        "companies": sorted(sub.companies) if sub.companies else None},
            "heartbeat_seconds": HEARTBEAT_SECONDS,
        })
        since = params.get("since")
        if since is not None and since.lstrip("-").isdigit():
            await replay(int(since))

        async def sender() -> None:
            while True:
                if sub.overflowed:
                    await websocket.close(code=1013, reason="client too slow; reconnect with ?since=")
                    return
                try:
                    event = await asyncio.wait_for(sub.queue.get(), timeout=HEARTBEAT_SECONDS)
                except asyncio.TimeoutError:
                    await send({"type": "heartbeat", "ts": now_ist().isoformat(timespec="seconds"),
                                "last_seq": bus.last_seq})
                    continue
                if event.seq <= state["last_sent"]:
                    continue  # already delivered by a replay
                await send(event.to_message())
                state["last_sent"] = event.seq

        async def receiver() -> None:
            while True:
                raw = await websocket.receive_text()
                try:
                    msg = json.loads(raw)
                except json.JSONDecodeError:
                    await send({"type": "error", "error": "invalid JSON"})
                    continue
                action = (msg or {}).get("action")
                if action == "ping":
                    await send({"type": "pong", "ts": now_ist().isoformat(timespec="seconds")})
                elif action == "subscribe":
                    new_types = msg.get("types")
                    new_companies = msg.get("companies") or msg.get("symbols")
                    sub.types = set(new_types) if new_types else None
                    sub.companies = {c.upper() for c in new_companies} if new_companies else None
                    await send({"type": "subscribed",
                                "filters": {"types": sorted(sub.types) if sub.types else None,
                                            "companies": sorted(sub.companies) if sub.companies else None}})
                elif action == "replay":
                    await replay(int(msg.get("since", 0)))
                else:
                    await send({"type": "error", "error": f"unknown action {action!r}"})

        tasks = [asyncio.create_task(sender()), asyncio.create_task(receiver())]
        done, pending = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
        for t in pending:
            t.cancel()
        for t in done:
            exc = t.exception()
            if exc and not isinstance(exc, (WebSocketDisconnect, RuntimeError)):
                log.debug("websocket %s ended: %s", peer, exc)
    except WebSocketDisconnect:
        pass
    finally:
        bus.unsubscribe(sub)
        if websocket.application_state != WebSocketState.DISCONNECTED:
            with contextlib.suppress(Exception):
                await websocket.close()


__all__ = ["websocket_feed", "Subscription"]
