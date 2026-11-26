"""HTTP client for the exchange sites: rate limiting, retries, cookie warm-up and a circuit breaker.

NSE sits behind Akamai: API calls need the cookies its HTML pages set, and plain
python-requests is often refused on its TLS fingerprint, so we use curl_cffi
(Chrome impersonation) when it is installed.
"""

from __future__ import annotations

import json
import logging
import random
import threading
import time
from dataclasses import dataclass, field
from typing import Any, Callable, Iterable

from ..errors import HttpError

log = logging.getLogger(__name__)

RETRYABLE_STATUS = {408, 425, 429, 500, 502, 503, 504}
BLOCK_STATUS = {401, 403}

try:  # optional, preferred
    from curl_cffi import requests as curl_requests  # type: ignore

    HAVE_CURL_CFFI = True
except Exception:  # pragma: no cover - depends on environment
    curl_requests = None
    HAVE_CURL_CFFI = False

import requests


class RateLimiter:
    """Thread-safe token bucket: `rate` tokens per second, up to `burst` saved."""

    def __init__(self, rate: float, burst: int = 1, clock: Callable[[], float] = time.monotonic,
                 sleep: Callable[[float], None] = time.sleep):
        if rate <= 0:
            raise ValueError("rate must be positive")
        self.rate = float(rate)
        self.burst = max(1, int(burst))
        self._tokens = float(self.burst)
        self._clock = clock
        self._sleep = sleep
        self._last = clock()
        self._lock = threading.Lock()

    def acquire(self) -> float:
        """Block until a token is available. Returns seconds waited."""
        with self._lock:
            now = self._clock()
            self._tokens = min(self.burst, self._tokens + (now - self._last) * self.rate)
            self._last = now
            if self._tokens >= 1:
                self._tokens -= 1
                return 0.0
            wait = (1 - self._tokens) / self.rate
            self._tokens = 0.0
            self._last = now + wait
        self._sleep(wait)
        return wait


class CircuitOpen(HttpError):
    def __init__(self, name: str, retry_in: float):
        super().__init__(f"circuit open for {name}; retry in {retry_in:.0f}s", retryable=True,
                         retry_after=retry_in)


class CircuitBreaker:
    def __init__(self, name: str, failure_threshold: int = 6, reset_after: float = 300.0,
                 clock: Callable[[], float] = time.monotonic):
        self.name = name
        self.failure_threshold = failure_threshold
        self.reset_after = reset_after
        self._clock = clock
        self._failures = 0
        self._opened_at: float | None = None
        self._lock = threading.Lock()

    @property
    def state(self) -> str:
        with self._lock:
            if self._opened_at is None:
                return "closed"
            if self._clock() - self._opened_at >= self.reset_after:
                return "half_open"
            return "open"

    def check(self) -> None:
        with self._lock:
            if self._opened_at is None:
                return
            elapsed = self._clock() - self._opened_at
            if elapsed < self.reset_after:
                raise CircuitOpen(self.name, self.reset_after - elapsed)
            # half-open: allow this probe through

    def record_success(self) -> None:
        with self._lock:
            self._failures = 0
            self._opened_at = None

    def record_failure(self) -> None:
        with self._lock:
            self._failures += 1
            if self._failures >= self.failure_threshold:
                if self._opened_at is None:
                    log.warning("circuit breaker for %s opened after %d failures", self.name, self._failures)
                self._opened_at = self._clock()


@dataclass
class ClientStats:
    requests: int = 0
    failures: int = 0
    retries: int = 0
    rewarms: int = 0
    last_status: int | None = None
    last_error: str | None = None
    last_success_at: float | None = None
    bytes_downloaded: int = 0
    by_status: dict[int, int] = field(default_factory=dict)

    def as_dict(self) -> dict[str, Any]:
        return {
            "requests": self.requests,
            "failures": self.failures,
            "retries": self.retries,
            "rewarms": self.rewarms,
            "last_status": self.last_status,
            "last_error": self.last_error,
            "last_success_at": self.last_success_at,
            "bytes_downloaded": self.bytes_downloaded,
            "by_status": dict(self.by_status),
        }


class HttpClient:
    """Session wrapper with warm-up, rate limiting, retries and a circuit breaker."""

    def __init__(
        self,
        name: str,
        headers: dict[str, str],
        rps: float = 1.0,
        timeout: float = 25.0,
        max_retries: int = 4,
        warmup_urls: Iterable[str] = (),
        warmup_ttl: float = 900.0,
        impersonate: bool = True,
        session_factory: Callable[[], Any] | None = None,
        sleep: Callable[[float], None] = time.sleep,
        backoff_base: float = 1.5,
        backoff_cap: float = 60.0,
        breaker: CircuitBreaker | None = None,
    ):
        self.name = name
        self.headers = dict(headers)
        self.timeout = timeout
        self.max_retries = max_retries
        self.warmup_urls = list(warmup_urls)
        self.warmup_ttl = warmup_ttl
        self.impersonate = impersonate and HAVE_CURL_CFFI
        self._session_factory = session_factory
        self._sleep = sleep
        self.backoff_base = backoff_base
        self.backoff_cap = backoff_cap
        self.limiter = RateLimiter(rps, burst=2, sleep=sleep)
        self.breaker = breaker or CircuitBreaker(name)
        self.stats = ClientStats()
        self._session = None
        self._warmed_at: float | None = None
        self._lock = threading.RLock()

    # --- sessions ---
    @property
    def transport(self) -> str:
        if self._session_factory:
            return "custom"
        return "curl_cffi(chrome)" if self.impersonate else "requests"

    def _new_session(self):
        if self._session_factory:
            return self._session_factory()
        if self.impersonate:
            session = curl_requests.Session(impersonate="chrome")
        else:
            session = requests.Session()
        session.headers.update(self.headers)
        return session

    def _get_session(self):
        with self._lock:
            if self._session is None:
                self._session = self._new_session()
            return self._session

    def reset_session(self) -> None:
        with self._lock:
            try:
                if self._session is not None and hasattr(self._session, "close"):
                    self._session.close()
            except Exception:  # pragma: no cover
                pass
            self._session = None
            self._warmed_at = None

    def warmup(self, force: bool = False) -> None:
        """Load the HTML page(s) that set the cookies the API wants."""
        if not self.warmup_urls:
            return
        with self._lock:
            fresh = self._warmed_at and (time.monotonic() - self._warmed_at) < self.warmup_ttl
            if fresh and not force:
                return
            session = self._get_session()
            for url in self.warmup_urls:
                self.limiter.acquire()
                try:
                    resp = session.get(
                        url,
                        headers={"Accept": "text/html,application/xhtml+xml,*/*;q=0.8"},
                        timeout=self.timeout,
                    )
                    self.stats.requests += 1
                    self._count(resp.status_code)
                    log.debug("%s warm-up %s -> %s", self.name, url, resp.status_code)
                except Exception as exc:  # warm-up is best effort
                    log.debug("%s warm-up %s failed: %s", self.name, url, exc)
            self._warmed_at = time.monotonic()

    # --- requests ---
    def _count(self, status: int) -> None:
        self.stats.last_status = status
        self.stats.by_status[status] = self.stats.by_status.get(status, 0) + 1

    def _backoff(self, attempt: int, retry_after: float | None) -> float:
        if retry_after is not None:
            return min(self.backoff_cap, max(0.5, retry_after))
        delay = min(self.backoff_cap, self.backoff_base * (2 ** attempt))
        return delay * (0.75 + random.random() * 0.5)

    @staticmethod
    def _retry_after(resp: Any) -> float | None:
        try:
            value = resp.headers.get("Retry-After")
            return float(value) if value else None
        except (TypeError, ValueError):
            return None

    def get(
        self,
        url: str,
        params: dict[str, Any] | None = None,
        headers: dict[str, str] | None = None,
        validate: Callable[[Any], None] | None = None,
    ):
        """GET with all protections. `validate(resp)` may raise HttpError to force a retry."""
        last_error: HttpError | None = None
        rewarmed = False
        for attempt in range(self.max_retries + 1):
            self.breaker.check()
            if self.warmup_urls:
                self.warmup()
            self.limiter.acquire()
            session = self._get_session()
            try:
                resp = session.get(url, params=params, headers=headers or {}, timeout=self.timeout)
            except Exception as exc:  # network level
                self.stats.requests += 1
                last_error = HttpError(f"{self.name} network error: {exc}", url=url, retryable=True)
            else:
                self.stats.requests += 1
                self._count(resp.status_code)
                status = resp.status_code
                if 200 <= status < 300:
                    try:
                        if validate:
                            validate(resp)
                    except HttpError as exc:
                        exc.url = exc.url or url
                        if not exc.retryable:
                            self.stats.failures += 1
                            self.stats.last_error = str(exc)
                            raise
                        last_error = exc
                    else:
                        self.breaker.record_success()
                        self.stats.last_success_at = time.time()
                        self.stats.bytes_downloaded += len(resp.content or b"")
                        return resp
                elif status in BLOCK_STATUS:
                    last_error = HttpError(f"{self.name} blocked ({status})", status, url, retryable=True)
                    if self.warmup_urls and not rewarmed:
                        # cookies expired or bot-flagged: brand-new session + warm-up, retry now
                        self.stats.rewarms += 1
                        rewarmed = True
                        self.reset_session()
                        continue
                elif status in RETRYABLE_STATUS:
                    last_error = HttpError(
                        f"{self.name} HTTP {status}", status, url, retryable=True,
                        retry_after=self._retry_after(resp),
                    )
                else:
                    self.stats.failures += 1
                    self.stats.last_error = f"HTTP {status}"
                    raise HttpError(f"{self.name} HTTP {status} for {url}", status, url, retryable=False)

            # retryable failure path
            self.stats.failures += 1
            self.stats.last_error = str(last_error)
            self.breaker.record_failure()
            if attempt >= self.max_retries:
                break
            self.stats.retries += 1
            delay = self._backoff(attempt, last_error.retry_after if last_error else None)
            log.info("%s retry %d/%d in %.1fs: %s", self.name, attempt + 1, self.max_retries, delay, last_error)
            if last_error and last_error.status in BLOCK_STATUS:
                self.reset_session()
            self._sleep(delay)
        assert last_error is not None
        raise last_error

    def get_json(self, url: str, params: dict[str, Any] | None = None,
                 headers: dict[str, str] | None = None,
                 require: Callable[[Any], bool] | None = None) -> Any:
        """GET and parse JSON. An HTML page instead of JSON (a bot wall) is retried."""
        holder: dict[str, Any] = {}

        def _validate(resp: Any) -> None:
            text = resp.text if hasattr(resp, "text") else resp.content.decode("utf-8", "replace")
            stripped = (text or "").lstrip()
            if not stripped:
                raise HttpError(f"{self.name}: empty body", url=url, retryable=True)
            if stripped[:1] not in "[{":
                self.reset_session()
                raise HttpError(f"{self.name}: expected JSON, got HTML/text", url=url, retryable=True)
            try:
                data = json.loads(stripped)
            except json.JSONDecodeError as exc:
                raise HttpError(f"{self.name}: bad JSON: {exc}", url=url, retryable=True) from exc
            if require is not None and not require(data):
                raise HttpError(f"{self.name}: incomplete JSON payload", url=url, retryable=True)
            holder["data"] = data

        self.get(url, params=params, headers=headers, validate=_validate)
        return holder["data"]

    def get_bytes(self, url: str, headers: dict[str, str] | None = None,
                  validate: Callable[[bytes], None] | None = None) -> bytes:
        def _validate(resp: Any) -> None:
            if validate:
                validate(resp.content or b"")

        resp = self.get(url, headers=headers, validate=_validate)
        return resp.content or b""

    def health(self) -> dict[str, Any]:
        return {"name": self.name, "transport": self.transport, "circuit": self.breaker.state,
                **self.stats.as_dict()}


def looks_like_pdf(data: bytes) -> bool:
    return data[:1024].lstrip().startswith(b"%PDF")


def pdf_validator(expected_size: int | None = None) -> Callable[[bytes], None]:
    """Reject HTML error pages served as .pdf (BSE does this) and truncated files."""

    def _validate(data: bytes) -> None:
        if not looks_like_pdf(data):
            head = data[:200].decode("latin-1", "replace").strip().replace("\n", " ")
            raise HttpError(f"not a PDF ({len(data)} bytes): {head[:80]!r}", retryable=False)
        if expected_size and expected_size > 1024 and abs(len(data) - expected_size) > max(2048, expected_size * 0.02):
            raise HttpError(
                f"size mismatch: got {len(data)} bytes, exchange says {expected_size}", retryable=True
            )

    return _validate
