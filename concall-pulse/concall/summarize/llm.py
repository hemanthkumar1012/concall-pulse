"""Gemini over plain REST: structured JSON generation, embeddings and audio transcription.

No SDK on purpose - the REST surface we need is small and this way the client is
easy to fake in tests.
"""

from __future__ import annotations

import hashlib
import json
import logging
import random
import re
import struct
import threading
import time
from collections import Counter
from typing import Any, Callable, Protocol

import requests

from ..config import Settings
from ..errors import PermanentError, TransientError
from ..ingest.http import RateLimiter

log = logging.getLogger(__name__)

BLOCK_REASONS = ("SAFETY", "RECITATION", "PROHIBITED_CONTENT", "BLOCKLIST", "SPII")


class LLM(Protocol):
    calls: int
    models_used: Counter

    def generate_json(self, prompt: str, schema: dict, *, system: str, stage: str,
                      max_output_tokens: int | None = None) -> dict: ...


def parse_json_loose(text: str) -> Any:
    """Models sometimes wrap JSON in ``` fences or leave a trailing comma. Cope with both."""
    s = (text or "").strip()
    if s.startswith("```"):
        s = re.sub(r"^```(?:json)?\s*", "", s)
        s = re.sub(r"\s*```$", "", s)
    try:
        return json.loads(s)
    except json.JSONDecodeError:
        pass
    start, end = s.find("{"), s.rfind("}")
    if start == -1 or end <= start:
        raise json.JSONDecodeError("no JSON object found", s, 0)
    body = s[start : end + 1]
    try:
        return json.loads(body)
    except json.JSONDecodeError:
        return json.loads(re.sub(r",\s*([}\]])", r"\1", body))


def _retry_delay(payload: Any) -> float | None:
    # 429 responses carry google.rpc.RetryInfo, e.g. {"retryDelay": "37s"}
    try:
        for detail in payload.get("error", {}).get("details", []):
            if detail.get("retryDelay"):
                return float(str(detail["retryDelay"]).rstrip("s"))
    except (AttributeError, ValueError, TypeError):
        pass
    return None


def pack_vector(values: list[float]) -> bytes:
    return struct.pack(f"{len(values)}f", *values)


def unpack_vector(blob: bytes) -> list[float]:
    return list(struct.unpack(f"{len(blob) // 4}f", blob))


class GeminiClient:
    def __init__(self, settings: Settings, store: Any | None = None, session: Any | None = None,
                 sleep: Callable[[float], None] = time.sleep):
        if not settings.gemini_api_key:
            raise PermanentError("GEMINI_API_KEY is not set (copy .env.example to .env and add your key)")
        self.settings = settings
        self.key = settings.gemini_api_key
        self.base = settings.gemini_base_url.rstrip("/")
        self.store = store
        self.session = session or requests.Session()
        self._sleep = sleep
        rpm = max(1.0, settings.llm_rpm)
        self.limiter = RateLimiter(rpm / 60.0, burst=max(1, int(rpm // 10)), sleep=sleep)
        self._models: dict[str, list[str]] | None = None
        self._exhausted: set[str] = set()
        self._lock = threading.Lock()
        self.calls = 0
        self.cache_hits = 0
        self.tokens_in = 0
        self.tokens_out = 0
        self.models_used: Counter = Counter()
        self.errors: Counter = Counter()

    # --- which models can this key use? ---

    def list_models(self) -> dict[str, list[str]]:
        """name -> supported methods. Failure here is not fatal, we just try our preferences blind."""
        with self._lock:
            if self._models is not None:
                return self._models
            models: dict[str, list[str]] = {}
            token = None
            try:
                for _ in range(10):
                    params: dict[str, Any] = {"pageSize": 1000}
                    if token:
                        params["pageToken"] = token
                    resp = self.session.get(f"{self.base}/models", params=params,
                                            headers={"x-goog-api-key": self.key}, timeout=30)
                    if resp.status_code in (401, 403):
                        raise PermanentError(f"Gemini rejected the API key (HTTP {resp.status_code})")
                    resp.raise_for_status()
                    data = resp.json()
                    for m in data.get("models", []):
                        name = m.get("name", "").replace("models/", "")
                        models[name] = m.get("supportedGenerationMethods") or ["generateContent"]
                    token = data.get("nextPageToken")
                    if not token:
                        break
            except PermanentError:
                raise
            except Exception as exc:
                log.warning("could not list Gemini models (%s), using preferences as-is", exc)
            self._models = models
            return models

    def candidates(self, stage: str) -> list[str]:
        if stage == "embed":
            prefs, others = self.settings.gemini_embed_models, []
            method = "embedContent"
        else:
            prefs = self.settings.gemini_map_models if stage == "map" else self.settings.gemini_reduce_models
            others = self.settings.gemini_reduce_models if stage == "map" else self.settings.gemini_map_models
            method = "generateContent"
        ordered = list(dict.fromkeys(prefs + others))
        models = self.list_models()
        if models:
            usable = [m for m in ordered if method in models.get(m, [])]
            if not usable and method == "generateContent":
                flash = sorted((m for m, methods in models.items() if "flash" in m and method in methods
                                and not any(x in m for x in ("image", "tts", "live", "audio"))), reverse=True)
                usable = flash[:3]
                if usable:
                    log.warning("none of the preferred Gemini models are available, falling back to %s", usable)
            ordered = usable or ordered
        return [m for m in ordered if m not in self._exhausted] or ordered

    # --- low level ---

    def _post(self, url: str, body: dict, timeout: float | None = None) -> tuple[int | None, Any]:
        try:
            resp = self.session.post(url, headers={"x-goog-api-key": self.key, "Content-Type": "application/json"},
                                     json=body, timeout=timeout or self.settings.llm_timeout)
        except Exception as exc:
            self.errors["network"] += 1
            return None, str(exc)
        self.calls += 1
        try:
            return resp.status_code, resp.json()
        except ValueError:
            return resp.status_code, {}

    def _backoff(self, attempt: int, base: float = 2.0) -> float:
        return min(90.0, base * (2 ** attempt)) * (0.8 + random.random() * 0.4)

    def _error_action(self, model: str, status: int | None, payload: Any, attempt: int) -> str:
        """Shared handling for non-200 answers. Returns 'retry' or 'next' (try the next model)."""
        message = ""
        if isinstance(payload, dict):
            message = str(payload.get("error", {}).get("message", ""))[:300]
        if status is None:
            self._sleep(self._backoff(attempt))
            return "retry"
        if status in (401, 403):
            raise PermanentError(f"Gemini refused the request (HTTP {status}): {message}")
        if status == 404:
            return "next"
        if status == 429:
            self.errors["rate_limited"] += 1
            if re.search(r"per\s*day|perday|daily", message, re.I):
                self._exhausted.add(model)
                return "next"
            delay = _retry_delay(payload) or self._backoff(attempt, base=10.0)
            log.info("Gemini 429 on %s, waiting %.0fs", model, delay)
            self._sleep(min(delay, 120.0))
            return "retry"
        if status >= 500:
            self.errors["server"] += 1
            self._sleep(self._backoff(attempt))
            return "retry"
        raise PermanentError(f"Gemini HTTP {status}: {message}")

    def _cache_key(self, *parts: Any) -> str:
        blob = json.dumps([*parts, self.settings.prompt_version], sort_keys=True, default=str)
        return hashlib.sha256(blob.encode("utf-8")).hexdigest()

    # --- JSON generation (map / reduce / compare / ask) ---

    def generate_json(self, prompt: str, schema: dict, *, system: str, stage: str = "map",
                      max_output_tokens: int | None = None) -> dict:
        key = self._cache_key(stage, system, prompt, schema)
        if self.store is not None:
            cached = self.store.llm_cache_get(key)
            if cached:
                self.cache_hits += 1
                return json.loads(cached)

        last_error = "no model tried"
        for model in self.candidates(stage):
            use_schema = True
            tokens = max_output_tokens or self.settings.llm_max_output_tokens
            bad_json = 0
            for attempt in range(self.settings.llm_max_retries):
                self.limiter.acquire()
                text = prompt if use_schema else f"{prompt}\n\nReturn ONLY JSON matching this schema:\n{json.dumps(schema)}"
                config: dict[str, Any] = {"temperature": 0.0, "maxOutputTokens": tokens,
                                          "responseMimeType": "application/json"}
                if use_schema:
                    config["responseSchema"] = schema
                body = {"systemInstruction": {"parts": [{"text": system}]},
                        "contents": [{"role": "user", "parts": [{"text": text}]}],
                        "generationConfig": config}
                status, payload = self._post(f"{self.base}/models/{model}:generateContent", body)

                if status == 200:
                    result = self._parse_json(payload)
                    if result.get("_truncated") and tokens < 32768:
                        tokens = min(32768, tokens * 2)
                        last_error = f"{model}: output truncated"
                        continue
                    if result.get("_blocked"):
                        last_error = f"{model}: blocked ({result['_blocked']})"
                        break
                    if "_bad_json" in result:
                        self.errors["bad_json"] += 1
                        bad_json += 1
                        last_error = f"{model}: unparseable JSON"
                        if bad_json >= 2:
                            break  # same prompt will give the same answer, move on
                        use_schema = not use_schema
                        continue
                    self.models_used[model] += 1
                    if self.store is not None:
                        self.store.llm_cache_put(key, model, json.dumps(result))
                    return result

                msg = str(payload.get("error", {}).get("message", "")) if isinstance(payload, dict) else ""
                if status == 400 and use_schema and "schema" in msg.lower():
                    log.info("%s rejected responseSchema, retrying in plain JSON mode", model)
                    use_schema = False
                    continue
                last_error = f"{model}: HTTP {status}" if status else f"{model}: network error"
                if self._error_action(model, status, payload, attempt) == "next":
                    break
        raise TransientError(f"LLM call failed: {last_error}", retry_after=120)

    def _parse_json(self, payload: dict) -> dict:
        text, finish, blocked = self._candidate_text(payload)
        if blocked:
            return {"_blocked": blocked}
        try:
            data = parse_json_loose(text)
        except (json.JSONDecodeError, ValueError):
            return {"_truncated": True} if finish == "MAX_TOKENS" else {"_bad_json": text[:200]}
        return data if isinstance(data, dict) else {"_bad_json": "not an object"}

    def _candidate_text(self, payload: dict) -> tuple[str, str | None, str | None]:
        usage = payload.get("usageMetadata") or {}
        self.tokens_in += int(usage.get("promptTokenCount") or 0)
        self.tokens_out += int(usage.get("candidatesTokenCount") or 0)
        if (payload.get("promptFeedback") or {}).get("blockReason"):
            return "", None, payload["promptFeedback"]["blockReason"]
        cands = payload.get("candidates") or []
        if not cands:
            return "", None, None
        finish = cands[0].get("finishReason")
        if finish in BLOCK_REASONS:
            return "", finish, finish
        parts = (cands[0].get("content") or {}).get("parts") or []
        return "".join(p.get("text", "") for p in parts if not p.get("thought")), finish, None

    # --- embeddings (search index) ---

    def embed(self, texts: list[str], task: str = "RETRIEVAL_DOCUMENT", dims: int = 768) -> tuple[str, list[list[float]]]:
        """Batch-embed texts. Returns (model, vectors). Raises TransientError if no model works."""
        last_error = "no embedding model"
        for model in self.candidates("embed"):
            vectors: list[list[float]] = []
            ok = True
            for i in range(0, len(texts), 64):
                batch = texts[i : i + 64]
                body = {"requests": [{"model": f"models/{model}", "content": {"parts": [{"text": t[:8000]}]},
                                      "taskType": task, "outputDimensionality": dims} for t in batch]}
                for attempt in range(self.settings.llm_max_retries):
                    self.limiter.acquire()
                    status, payload = self._post(f"{self.base}/models/{model}:batchEmbedContents", body, timeout=60)
                    if status == 200:
                        vectors.extend(e.get("values", []) for e in payload.get("embeddings", []))
                        break
                    if status == 400 and "outputDimensionality" in json.dumps(payload):
                        body = {"requests": [{k: v for k, v in r.items() if k != "outputDimensionality"}
                                             for r in body["requests"]]}
                        continue
                    last_error = f"{model}: HTTP {status}"
                    if self._error_action(model, status, payload, attempt) == "next":
                        ok = False
                        break
                else:
                    ok = False
                if not ok:
                    break
            if ok and len(vectors) == len(texts):
                self.models_used[model] += 1
                return model, vectors
        raise TransientError(f"embedding failed: {last_error}", retry_after=300)

    # --- audio transcription (audio-only filings) ---

    def transcribe_audio(self, data: bytes, mime_type: str, name: str = "concall-audio") -> str:
        """Upload through the Files API, ask for a verbatim transcript, delete the upload."""
        upload_base = self.base.replace("/v1beta", "/upload/v1beta")
        start = self.session.post(
            f"{upload_base}/files",
            headers={"x-goog-api-key": self.key, "X-Goog-Upload-Protocol": "resumable",
                     "X-Goog-Upload-Command": "start", "X-Goog-Upload-Header-Content-Length": str(len(data)),
                     "X-Goog-Upload-Header-Content-Type": mime_type, "Content-Type": "application/json"},
            json={"file": {"display_name": name}}, timeout=60,
        )
        upload_url = start.headers.get("X-Goog-Upload-URL") or start.headers.get("x-goog-upload-url")
        if start.status_code != 200 or not upload_url:
            raise TransientError(f"Gemini file upload could not start (HTTP {start.status_code})")
        done = self.session.post(upload_url, headers={"Content-Length": str(len(data)), "X-Goog-Upload-Offset": "0",
                                                      "X-Goog-Upload-Command": "upload, finalize"},
                                 data=data, timeout=600)
        if done.status_code != 200:
            raise TransientError(f"Gemini file upload failed (HTTP {done.status_code})")
        info = done.json().get("file", {})
        file_name, uri = info.get("name"), info.get("uri")
        try:
            state = info.get("state", "ACTIVE")
            for _ in range(120):  # audio processing usually takes seconds, give it up to 10 min
                if state != "PROCESSING":
                    break
                self._sleep(5)
                state = self.session.get(f"{self.base}/{file_name}", headers={"x-goog-api-key": self.key},
                                         timeout=30).json().get("state", "ACTIVE")
            if state != "ACTIVE":
                raise PermanentError(f"Gemini could not process the audio file (state {state})")
            return self._transcribe(uri, mime_type)
        finally:
            if file_name:
                try:
                    self.session.delete(f"{self.base}/{file_name}", headers={"x-goog-api-key": self.key}, timeout=30)
                except Exception:
                    pass

    def _transcribe(self, uri: str, mime_type: str) -> str:
        prompt = (
            "Transcribe this earnings conference call verbatim in English. Start every speaker turn on a new line "
            "as 'Name: text'. Use 'Moderator' for the operator. Use names exactly as they are introduced on the "
            "call; if a speaker's name is never said, use their role (for example 'CFO' or 'Analyst'). Do not "
            "summarise, translate loosely or add anything that was not said."
        )
        last_error = "no model tried"
        for model in self.candidates("reduce"):
            for attempt in range(self.settings.llm_max_retries):
                self.limiter.acquire()
                body = {"contents": [{"role": "user", "parts": [{"fileData": {"mimeType": mime_type, "fileUri": uri}},
                                                                {"text": prompt}]}],
                        "generationConfig": {"temperature": 0.0, "maxOutputTokens": 60000}}
                status, payload = self._post(f"{self.base}/models/{model}:generateContent", body, timeout=900)
                if status == 200:
                    text, finish, blocked = self._candidate_text(payload)
                    if blocked or not text.strip():
                        last_error = f"{model}: empty or blocked transcription"
                        break
                    self.models_used[model] += 1
                    return text
                last_error = f"{model}: HTTP {status}"
                if self._error_action(model, status, payload, attempt) == "next":
                    break
        raise TransientError(f"transcription failed: {last_error}", retry_after=600)

    def stats(self) -> dict[str, Any]:
        return {"calls": self.calls, "cache_hits": self.cache_hits, "tokens_in": self.tokens_in,
                "tokens_out": self.tokens_out, "models_used": dict(self.models_used), "errors": dict(self.errors),
                "exhausted": sorted(self._exhausted)}
