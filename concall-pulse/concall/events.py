"""Event bus. Events are written to SQLite first (that gives them a `seq`), then fanned out.

Because the log is persistent, a WebSocket client can reconnect with ?since=<seq>
and get whatever it missed, even across restarts. publish() is called from worker
threads too, so fan-out is pushed onto the event loop with call_soon_threadsafe.
"""

from __future__ import annotations

import asyncio
import fnmatch
import logging
import threading
from dataclasses import dataclass, field
from typing import Any, Callable, Iterable

from .storage import Store
from .timeutil import now_utc

log = logging.getLogger(__name__)


@dataclass
class Event:
    seq: int
    type: str
    ts: str
    company: str | None
    data: dict[str, Any]

    def to_message(self) -> dict[str, Any]:
        return {"seq": self.seq, "type": self.type, "ts": self.ts, "company": self.company, "data": self.data}


@dataclass(eq=False)
class Subscription:
    queue: asyncio.Queue
    types: set[str] | None = None      # glob patterns like "summary.*"
    companies: set[str] | None = None
    overflowed: bool = False
    delivered: int = 0
    meta: dict[str, Any] = field(default_factory=dict)

    def matches(self, event: Event) -> bool:
        if self.types and not any(fnmatch.fnmatchcase(event.type, t) for t in self.types):
            return False
        if self.companies:
            if event.company:
                return event.company.upper() in self.companies
            return not event.type.startswith("summary")
        return True


class EventBus:
    def __init__(self, store: Store | None = None, queue_size: int = 1000):
        self.store = store
        self.queue_size = queue_size
        self._subs: set[Subscription] = set()
        self._listeners: list[Callable[[Event], None]] = []
        self._loop: asyncio.AbstractEventLoop | None = None
        self._lock = threading.Lock()
        self._seq = store.last_event_seq() if store else 0
        self.published = 0

    def bind_loop(self, loop: asyncio.AbstractEventLoop) -> None:
        self._loop = loop

    @property
    def last_seq(self) -> int:
        return self._seq

    def add_listener(self, fn: Callable[[Event], None]) -> None:
        """Synchronous hook called for every event (used by the webhook outbox)."""
        self._listeners.append(fn)

    def publish(self, event_type: str, data: dict[str, Any], company: str | None = None) -> Event:
        with self._lock:
            if self.store is not None:
                seq, ts = self.store.add_event(event_type, data, company)
            else:
                seq, ts = self._seq + 1, now_utc().isoformat()
            self._seq = max(self._seq, seq)
            self.published += 1
        event = Event(seq, event_type, ts, company, data)
        for fn in self._listeners:
            try:
                fn(event)
            except Exception as exc:  # a broken listener must not break publishing
                log.warning("event listener failed: %s", exc)

        loop = self._loop
        if loop is None or not loop.is_running():
            self._fanout(event)
            return event
        try:
            on_loop = asyncio.get_running_loop() is loop
        except RuntimeError:
            on_loop = False
        if on_loop:
            self._fanout(event)
        else:
            loop.call_soon_threadsafe(self._fanout, event)
        return event

    def _fanout(self, event: Event) -> None:
        for sub in list(self._subs):
            if sub.overflowed or not sub.matches(event):
                continue
            try:
                sub.queue.put_nowait(event)
                sub.delivered += 1
            except asyncio.QueueFull:
                # slow consumer: flag it, the WS handler closes it and the client replays later
                sub.overflowed = True
                log.warning("subscriber %s overflowed", sub.meta.get("peer"))

    def subscribe(self, types: Iterable[str] | None = None, companies: Iterable[str] | None = None,
                  **meta: Any) -> Subscription:
        sub = Subscription(queue=asyncio.Queue(maxsize=self.queue_size),
                           types=set(types) if types else None,
                           companies={c.upper() for c in companies} if companies else None,
                           meta=meta)
        self._subs.add(sub)
        return sub

    def unsubscribe(self, sub: Subscription) -> None:
        self._subs.discard(sub)

    def replay(self, since: int, sub: Subscription | None = None, limit: int = 1000) -> list[Event]:
        if self.store is None:
            return []
        events = [Event(r["seq"], r["type"], r["created_at"], r["company_key"], r["payload"])
                  for r in self.store.events_since(since, limit=limit)]
        return [e for e in events if sub is None or sub.matches(e)]

    def stats(self) -> dict[str, Any]:
        return {"subscribers": len(self._subs), "published": self.published, "last_seq": self._seq}
