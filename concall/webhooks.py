"""Signed webhooks for services that would rather receive a POST than hold a WebSocket open.

Every matching event becomes a row in an outbox table first, so a delivery
survives restarts and is retried with backoff until the receiver says 2xx.

Each POST carries:
    X-Concall-Event, X-Concall-Seq, X-Concall-Delivery
    X-Concall-Timestamp: unix seconds
    X-Concall-Signature: sha256=<hex HMAC of "<timestamp>.<body>" with the webhook secret>
Receivers should check the signature (see verify_signature) and ignore stale timestamps.
"""

from __future__ import annotations

import asyncio
import fnmatch
import hashlib
import hmac
import json
import logging
import time
from datetime import timedelta
from typing import Any, Callable

import requests

from . import __version__
from .events import Event, EventBus
from .storage import Store
from .timeutil import now_utc

log = logging.getLogger(__name__)

MAX_ATTEMPTS = 10
DEFAULT_TYPES = ["summary.*", "transcript.*"]


def sign(secret: str, timestamp: str, body: bytes) -> str:
    mac = hmac.new(secret.encode("utf-8"), timestamp.encode("ascii") + b"." + body, hashlib.sha256)
    return "sha256=" + mac.hexdigest()


def verify_signature(secret: str, timestamp: str, body: bytes, signature: str, max_age: float = 300) -> bool:
    try:
        if abs(time.time() - float(timestamp)) > max_age:
            return False
    except ValueError:
        return False
    return hmac.compare_digest(sign(secret, timestamp, body), signature)


def _matches(hook: dict, event: Event) -> bool:
    types = hook.get("types") or DEFAULT_TYPES
    if not any(fnmatch.fnmatchcase(event.type, t) for t in types):
        return False
    companies = [c.upper() for c in hook.get("companies") or []]
    return not companies or (event.company or "").upper() in companies


class WebhookDispatcher:
    def __init__(self, store: Store, bus: EventBus, session: Any | None = None,
                 sleep: Callable[[float], None] = time.sleep, timeout: float = 10.0):
        self.store = store
        self.bus = bus
        self.session = session or requests.Session()
        self.timeout = timeout
        self.delivered = 0
        self.failed = 0
        bus.add_listener(self.on_event)

    def register_from_settings(self, urls: list[str], secret: str | None) -> None:
        known = {h["url"] for h in self.store.webhooks()}
        for url in urls:
            if url not in known:
                self.store.add_webhook(url, secret, DEFAULT_TYPES, None)

    def on_event(self, event: Event) -> None:
        # runs inside bus.publish, so keep it to a couple of inserts
        for hook in self.store.webhooks():
            if _matches(hook, event):
                self.store.queue_delivery(hook["id"], event.seq)

    def deliver_due(self) -> int:
        sent = 0
        for row in self.store.due_deliveries(now_utc()):
            event = self.store.get_event(row["event_seq"])
            if event is None:
                self.store.update_delivery(row["id"], status="failed", last_error="event missing")
                continue
            body = json.dumps({"seq": event["seq"], "type": event["type"], "ts": event["created_at"],
                               "company": event["company_key"], "data": event["payload"]}, default=str).encode("utf-8")
            ts = str(int(time.time()))
            headers = {
                "Content-Type": "application/json",
                "User-Agent": f"concall-pulse/{__version__}",
                "X-Concall-Event": event["type"],
                "X-Concall-Seq": str(event["seq"]),
                "X-Concall-Delivery": str(row["id"]),
                "X-Concall-Timestamp": ts,
            }
            if row.get("secret"):
                headers["X-Concall-Signature"] = sign(row["secret"], ts, body)
            attempts = row["attempts"] + 1
            try:
                resp = self.session.post(row["url"], data=body, headers=headers, timeout=self.timeout)
                code, error = resp.status_code, None if 200 <= resp.status_code < 300 else f"HTTP {resp.status_code}"
            except Exception as exc:
                code, error = None, str(exc)[:300]
            if error is None:
                self.store.update_delivery(row["id"], status="delivered", attempts=attempts, response_code=code,
                                           last_error=None)
                self.delivered += 1
                sent += 1
            elif attempts >= MAX_ATTEMPTS:
                self.store.update_delivery(row["id"], status="failed", attempts=attempts, response_code=code,
                                           last_error=error)
                self.failed += 1
                log.warning("webhook %s gave up on event %s: %s", row["url"], row["event_seq"], error)
            else:
                retry_in = min(3600, 15 * 2 ** attempts)
                self.store.update_delivery(row["id"], attempts=attempts, response_code=code, last_error=error,
                                           next_attempt_at=(now_utc() + timedelta(seconds=retry_in)).isoformat())
        return sent

    async def run(self, stop: asyncio.Event, interval: float = 2.0) -> None:
        while not stop.is_set():
            try:
                await asyncio.to_thread(self.deliver_due)
            except Exception as exc:  # pragma: no cover
                log.warning("webhook loop error: %s", exc)
            try:
                await asyncio.wait_for(stop.wait(), timeout=interval)
            except asyncio.TimeoutError:
                pass

    def stats(self) -> dict[str, Any]:
        return {"webhooks": len(self.store.webhooks()), "delivered": self.delivered, "failed": self.failed}
