"""Builds every component and runs them in one process (watcher, pipeline, webhooks, API)."""

from __future__ import annotations

import asyncio
import logging
import time
from typing import Any

from . import __version__
from .config import Settings, load_companies
from .errors import PermanentError
from .events import EventBus
from .extract.pdf import ocr_available
from .ingest.bse import BSEClient
from .ingest.cache import DownloadCache
from .ingest.http import HAVE_CURL_CFFI
from .ingest.identity import CompanyRegistry
from .ingest.nse import NSEClient
from .ingest.watcher import Watcher
from .pipeline import Pipeline
from .search import SearchIndex
from .storage import Store
from .summarize import Summarizer
from .summarize.llm import GeminiClient
from .timeutil import now_ist
from .webhooks import WebhookDispatcher

log = logging.getLogger(__name__)


class Runtime:
    def __init__(self, settings: Settings, llm: Any | None = None, clients: dict[str, Any] | None = None,
                 webhook_session: Any | None = None):
        settings.ensure_dirs()
        self.settings = settings
        self.store = Store(settings.db_path)
        self.registry = CompanyRegistry(load_companies(settings.companies_file))
        self.bus = EventBus(self.store)
        self.clients = clients if clients is not None else self._build_clients()
        self.llm_error: str | None = None
        self.llm = llm if llm is not None else self._build_llm()
        self.summarizer = Summarizer(settings, self.llm) if self.llm is not None else None
        self.search = SearchIndex(self.store, self.llm, use_embeddings=settings.search_embeddings)
        self.cache = DownloadCache(settings.cache_dir / "downloads")
        self.pipeline = Pipeline(settings, self.store, self.bus, self.registry, self.clients, self.summarizer,
                                 llm=self.llm, search=self.search, cache=self.cache)
        self.watcher = Watcher(settings, self.store, self.registry, self.bus, self.clients, self.pipeline.submit)
        self.webhooks = WebhookDispatcher(self.store, self.bus, session=webhook_session)
        self.webhooks.register_from_settings(settings.webhook_urls, settings.webhook_secret)
        self.started_at = time.time()
        self._stop = asyncio.Event()
        self._tasks: list[asyncio.Task] = []

    def _build_clients(self) -> dict[str, Any]:
        clients: dict[str, Any] = {}
        if "nse" in self.settings.sources:
            clients["nse"] = NSEClient(self.settings)
        if "bse" in self.settings.sources:
            clients["bse"] = BSEClient(self.settings)
        return clients

    def _build_llm(self) -> Any | None:
        try:
            return GeminiClient(self.settings, store=self.store)
        except PermanentError as exc:
            self.llm_error = str(exc)
            log.warning("LLM disabled: %s", exc)
            return None

    async def start(self, watch: bool = True) -> None:
        self.bus.bind_loop(asyncio.get_running_loop())
        self._stop = asyncio.Event()
        await self.pipeline.start()
        self._tasks.append(asyncio.create_task(self.webhooks.run(self._stop), name="webhooks"))
        if self.settings.demo_mode:
            from .demo import run_demo

            self._tasks.append(asyncio.create_task(run_demo(self), name="demo"))
        elif watch and self.clients:
            self._tasks.append(asyncio.create_task(self.watcher.run(self._stop), name="watcher"))
        if self.search.llm is not None:
            self._tasks.append(asyncio.create_task(self._embed_backlog(), name="embed-backlog"))
        self.bus.publish("service.started", {"version": __version__, "sources": list(self.clients),
                                             "scope": self.settings.watch_scope, "demo": self.settings.demo_mode})
        log.info("concall pulse %s up: sources=%s scope=%s llm=%s", __version__, ",".join(self.clients) or "-",
                 self.settings.watch_scope, "on" if self.summarizer else "off")

    async def _embed_backlog(self) -> None:
        # passages whose embedding failed earlier (rate limit, outage) get another go every 10 minutes
        while not self._stop.is_set():
            try:
                n = await asyncio.to_thread(self.search.embed_missing, 300)
                if n:
                    log.info("embedded %d passages from the backlog", n)
            except Exception as exc:  # pragma: no cover
                log.debug("embedding backlog failed: %s", exc)
            try:
                await asyncio.wait_for(self._stop.wait(), timeout=600)
            except asyncio.TimeoutError:
                pass

    async def stop(self) -> None:
        self._stop.set()
        for t in self._tasks:
            t.cancel()
        await asyncio.gather(*self._tasks, return_exceptions=True)
        self._tasks.clear()
        await self.pipeline.stop()

    def close(self) -> None:
        self.store.close()

    def health(self) -> dict[str, Any]:
        llm: dict[str, Any] = {"enabled": self.summarizer is not None}
        if self.llm is not None and hasattr(self.llm, "stats"):
            llm.update(self.llm.stats())
        if self.llm_error:
            llm["error"] = self.llm_error
        return {
            "status": "ok",
            "version": __version__,
            "now": now_ist().isoformat(timespec="seconds"),
            "uptime_seconds": round(time.time() - self.started_at, 1),
            "demo_mode": self.settings.demo_mode,
            "watch_scope": self.settings.watch_scope,
            "watchlist": [c.key for c in self.registry.watchlist()],
            "sources": {name: client.health() for name, client in self.clients.items()},
            "watcher": self.watcher.health(),
            "backfill_running": self.watcher.backfill_running,
            "pipeline": {**self.pipeline.queue_depth(), "processed": self.pipeline.processed,
                         "failed": self.pipeline.failed, "by_status": self.store.status_counts()},
            "llm": llm,
            "search": self.search.stats(),
            "webhooks": self.webhooks.stats(),
            "events": self.bus.stats(),
            "download_cache": self.cache.stats(),
            "features": {"audio_transcription": self.settings.audio_transcribe,
                         "compare_with_previous": self.settings.compare_with_previous},
            "capabilities": {"curl_cffi": HAVE_CURL_CFFI, "ocr": ocr_available(self.settings.tesseract_cmd)},
        }
