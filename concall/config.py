"""Settings (from env / .env) and the company watch-list."""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path

import yaml

try:
    from dotenv import load_dotenv
except ImportError:  # pragma: no cover
    load_dotenv = None  # type: ignore[assignment]

PROJECT_ROOT = Path(__file__).resolve().parent.parent

DEFAULT_UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
              "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36")


def _env(name: str, default: str | None = None) -> str | None:
    value = os.environ.get(name)
    return default if value is None or not value.strip() else value.strip()


def _bool(name: str, default: bool) -> bool:
    value = _env(name)
    return default if value is None else value.lower() in {"1", "true", "yes", "on", "y"}


def _int(name: str, default: int) -> int:
    value = _env(name)
    return int(value) if value is not None else default


def _float(name: str, default: float) -> float:
    value = _env(name)
    return float(value) if value is not None else default


def _list(name: str, default: list[str]) -> list[str]:
    value = _env(name)
    return list(default) if value is None else [p.strip() for p in value.split(",") if p.strip()]


def _path(value: str) -> Path:
    p = Path(value)
    return p if p.is_absolute() else (PROJECT_ROOT / p).resolve()


@dataclass(frozen=True)
class Company:
    key: str
    name: str
    nse_symbol: str | None = None
    bse_code: str | None = None
    isin: str | None = None
    sector: str | None = None
    aliases: tuple[str, ...] = ()

    def to_dict(self) -> dict:
        return {"key": self.key, "name": self.name, "nse_symbol": self.nse_symbol, "bse_code": self.bse_code,
                "isin": self.isin, "sector": self.sector}


def load_companies(path: Path) -> list[Company]:
    if not path.exists():
        return []
    raw = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    out = []
    for item in raw.get("companies", []):
        out.append(Company(
            key=str(item["key"]).upper(),
            name=str(item["name"]),
            nse_symbol=str(item["nse_symbol"]).upper() if item.get("nse_symbol") else None,
            bse_code=str(item["bse_code"]) if item.get("bse_code") else None,
            isin=str(item["isin"]).upper() if item.get("isin") else None,
            sector=item.get("sector"),
            aliases=tuple(item.get("aliases") or ()),
        ))
    return out


@dataclass
class Settings:
    # service
    host: str = "127.0.0.1"
    port: int = 8000
    data_dir: Path = PROJECT_ROOT / "data"
    companies_file: Path = PROJECT_ROOT / "config" / "companies.yaml"
    log_level: str = "INFO"
    log_format: str = "text"
    workers: int = 2
    demo_mode: bool = False

    # public deployment
    admin_token: str | None = None          # required for actions that write or spend LLM quota
    require_admin: bool = False             # lock those actions even when no token is set
    seed_samples: bool = False              # load samples/ into an empty database on start
    keep_awake_url: str | None = None       # ping this URL so a free host does not put the service to sleep
    keep_awake_interval: float = 600.0

    # watcher
    sources: list[str] = field(default_factory=lambda: ["nse", "bse"])
    watch_scope: str = "watchlist"          # watchlist | all
    poll_interval: float = 45.0
    off_hours_poll_interval: float = 300.0
    bootstrap_on_start: bool = True
    bootstrap_days: int = 100
    bootstrap_calls: int = 1                # how many recent calls per company to fetch on first start
    nse_xbrl_feed: bool = True

    # exchange HTTP
    http_timeout: float = 25.0
    http_max_retries: int = 4
    nse_rps: float = 0.5
    bse_rps: float = 1.0
    user_agent: str = DEFAULT_UA
    nse_base_urls: list[str] = field(default_factory=lambda: ["https://www.nseindia.com", "https://www.nseindia.in"])
    bse_api_base: str = "https://api.bseindia.com/BseIndiaAPI/api"
    bse_site: str = "https://www.bseindia.com"
    follow_transcript_links: bool = True

    # extraction
    ocr_enabled: bool = True
    ocr_lang: str = "eng"
    ocr_dpi: int = 300
    tesseract_cmd: str | None = None
    min_chars_per_page: int = 120

    # Gemini
    gemini_api_key: str | None = None
    gemini_base_url: str = "https://generativelanguage.googleapis.com/v1beta"
    gemini_map_models: list[str] = field(default_factory=lambda: [
        "gemini-3.5-flash-lite", "gemini-3.1-flash-lite", "gemini-2.5-flash-lite", "gemini-2.5-flash"])
    gemini_reduce_models: list[str] = field(default_factory=lambda: [
        "gemini-3.8-flash", "gemini-3.6-flash", "gemini-3-flash-preview", "gemini-2.5-flash"])
    gemini_embed_models: list[str] = field(default_factory=lambda: ["gemini-embedding-001", "text-embedding-004"])
    llm_rpm: float = 10.0
    llm_concurrency: int = 2
    llm_timeout: float = 180.0
    llm_max_output_tokens: int = 8192
    llm_max_retries: int = 6

    # summaries
    chunk_tokens: int = 7000
    chunk_overlap_tokens: int = 300
    reduce_max_tokens: int = 60000
    grounding_threshold: float = 0.72
    prompt_version: str = "v3"
    compare_with_previous: bool = True

    # search
    search_embeddings: bool = True

    # audio-only filings
    audio_transcribe: bool = False
    audio_max_mb: float = 150.0

    # webhooks (more can be added at runtime through the API)
    webhook_urls: list[str] = field(default_factory=list)
    webhook_secret: str | None = None

    @property
    def db_path(self) -> Path:
        return self.data_dir / "concall.db"

    @property
    def raw_dir(self) -> Path:
        return self.data_dir / "raw"

    @property
    def output_dir(self) -> Path:
        return self.data_dir / "summaries"

    @property
    def cache_dir(self) -> Path:
        return self.data_dir / "cache"

    def ensure_dirs(self) -> None:
        for path in (self.data_dir, self.raw_dir, self.output_dir, self.cache_dir):
            path.mkdir(parents=True, exist_ok=True)

    @classmethod
    def from_env(cls, env_file: str | Path | None = None) -> "Settings":
        if load_dotenv is not None:
            load_dotenv(env_file or PROJECT_ROOT / ".env", override=False)
        s = cls()
        s.host = _env("HOST", s.host) or s.host
        s.port = _int("PORT", s.port)
        if _env("DATA_DIR"):
            s.data_dir = _path(_env("DATA_DIR"))  # type: ignore[arg-type]
        if _env("COMPANIES_FILE"):
            s.companies_file = _path(_env("COMPANIES_FILE"))  # type: ignore[arg-type]
        s.log_level = (_env("LOG_LEVEL", s.log_level) or s.log_level).upper()
        s.log_format = _env("LOG_FORMAT", s.log_format) or s.log_format
        s.workers = _int("PIPELINE_WORKERS", s.workers)
        s.demo_mode = _bool("DEMO_MODE", s.demo_mode)
        s.admin_token = _env("ADMIN_TOKEN")
        s.require_admin = _bool("REQUIRE_ADMIN", s.require_admin) or bool(s.admin_token)
        s.seed_samples = _bool("SEED_SAMPLES", s.seed_samples)
        # Render sets RENDER_EXTERNAL_URL; KEEP_AWAKE=true pings it, KEEP_AWAKE_URL picks any other address
        s.keep_awake_url = _env("KEEP_AWAKE_URL") or (_env("RENDER_EXTERNAL_URL") if _bool("KEEP_AWAKE", False) else None)
        s.keep_awake_interval = _float("KEEP_AWAKE_INTERVAL_SECONDS", s.keep_awake_interval)

        s.sources = [x.lower() for x in _list("SOURCES", s.sources)]
        s.watch_scope = (_env("WATCH_SCOPE", s.watch_scope) or s.watch_scope).lower()
        s.poll_interval = _float("POLL_INTERVAL_SECONDS", s.poll_interval)
        s.off_hours_poll_interval = _float("OFF_HOURS_POLL_INTERVAL_SECONDS", s.off_hours_poll_interval)
        s.bootstrap_on_start = _bool("BOOTSTRAP_ON_START", s.bootstrap_on_start)
        s.bootstrap_days = _int("BOOTSTRAP_DAYS", s.bootstrap_days)
        s.bootstrap_calls = _int("BOOTSTRAP_CALLS", s.bootstrap_calls)
        s.nse_xbrl_feed = _bool("NSE_XBRL_FEED", s.nse_xbrl_feed)

        s.http_timeout = _float("HTTP_TIMEOUT_SECONDS", s.http_timeout)
        s.http_max_retries = _int("HTTP_MAX_RETRIES", s.http_max_retries)
        s.nse_rps = _float("NSE_REQUESTS_PER_SECOND", s.nse_rps)
        s.bse_rps = _float("BSE_REQUESTS_PER_SECOND", s.bse_rps)
        s.user_agent = _env("HTTP_USER_AGENT", s.user_agent) or s.user_agent
        s.nse_base_urls = _list("NSE_BASE_URLS", s.nse_base_urls)
        s.bse_api_base = _env("BSE_API_BASE", s.bse_api_base) or s.bse_api_base
        s.bse_site = _env("BSE_SITE", s.bse_site) or s.bse_site
        s.follow_transcript_links = _bool("FOLLOW_TRANSCRIPT_LINKS", s.follow_transcript_links)

        s.ocr_enabled = _bool("OCR_ENABLED", s.ocr_enabled)
        s.ocr_lang = _env("OCR_LANG", s.ocr_lang) or s.ocr_lang
        s.ocr_dpi = _int("OCR_DPI", s.ocr_dpi)
        s.tesseract_cmd = _env("TESSERACT_CMD")
        s.min_chars_per_page = _int("MIN_CHARS_PER_PAGE", s.min_chars_per_page)

        s.gemini_api_key = _env("GEMINI_API_KEY") or _env("GOOGLE_API_KEY")
        s.gemini_base_url = _env("GEMINI_BASE_URL", s.gemini_base_url) or s.gemini_base_url
        s.gemini_map_models = _list("GEMINI_MAP_MODELS", s.gemini_map_models)
        s.gemini_reduce_models = _list("GEMINI_REDUCE_MODELS", s.gemini_reduce_models)
        s.gemini_embed_models = _list("GEMINI_EMBED_MODELS", s.gemini_embed_models)
        single = _env("GEMINI_MODEL")
        if single:  # one model for everything
            s.gemini_map_models = [single] + [m for m in s.gemini_map_models if m != single]
            s.gemini_reduce_models = [single] + [m for m in s.gemini_reduce_models if m != single]
        s.llm_rpm = _float("LLM_RPM", s.llm_rpm)
        s.llm_concurrency = _int("LLM_CONCURRENCY", s.llm_concurrency)
        s.llm_timeout = _float("LLM_TIMEOUT_SECONDS", s.llm_timeout)
        s.llm_max_output_tokens = _int("LLM_MAX_OUTPUT_TOKENS", s.llm_max_output_tokens)

        s.chunk_tokens = _int("CHUNK_TOKENS", s.chunk_tokens)
        s.chunk_overlap_tokens = _int("CHUNK_OVERLAP_TOKENS", s.chunk_overlap_tokens)
        s.reduce_max_tokens = _int("REDUCE_MAX_TOKENS", s.reduce_max_tokens)
        s.grounding_threshold = _float("GROUNDING_THRESHOLD", s.grounding_threshold)
        s.compare_with_previous = _bool("COMPARE_WITH_PREVIOUS", s.compare_with_previous)
        s.search_embeddings = _bool("SEARCH_EMBEDDINGS", s.search_embeddings)
        s.audio_transcribe = _bool("AUDIO_TRANSCRIBE", s.audio_transcribe)
        s.audio_max_mb = _float("AUDIO_MAX_MB", s.audio_max_mb)
        s.webhook_urls = _list("WEBHOOK_URLS", s.webhook_urls)
        s.webhook_secret = _env("WEBHOOK_SECRET")
        return s
