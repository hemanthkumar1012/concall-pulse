"""SQLite storage: job queue, documents, summaries, event log, search index, webhooks."""

from __future__ import annotations

import json
import sqlite3
import threading
from datetime import datetime
from pathlib import Path
from typing import Any, Iterable

from ..models import Announcement, Classification
from ..timeutil import now_utc

SCHEMA = """
CREATE TABLE IF NOT EXISTS announcements (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    uid TEXT UNIQUE NOT NULL,
    source TEXT NOT NULL,
    source_id TEXT NOT NULL,
    company_key TEXT,
    company_name TEXT,
    nse_symbol TEXT,
    bse_code TEXT,
    isin TEXT,
    subject TEXT,
    description TEXT,
    category TEXT,
    subcategory TEXT,
    filed_at TEXT,
    attachment_url TEXT,
    attachment_size INTEGER,
    audio_url TEXT,
    xbrl_url TEXT,
    kind TEXT,
    kind_confidence REAL,
    kind_reasons TEXT,
    status TEXT NOT NULL DEFAULT 'seen',
    attempts INTEGER NOT NULL DEFAULT 0,
    next_attempt_at TEXT,
    last_error TEXT,
    document_id INTEGER,
    summary_id INTEGER,
    xbrl_meta TEXT,
    raw_json TEXT,
    discovered_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS ix_ann_status ON announcements(status);
CREATE INDEX IF NOT EXISTS ix_ann_company ON announcements(company_key);
CREATE INDEX IF NOT EXISTS ix_ann_filed ON announcements(filed_at);

CREATE TABLE IF NOT EXISTS documents (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    sha256 TEXT UNIQUE NOT NULL,
    company_key TEXT,
    path TEXT,
    size INTEGER,
    kind TEXT,
    page_count INTEGER,
    ocr_pages TEXT,
    period_label TEXT,
    call_date TEXT,
    simhash TEXT,
    word_count INTEGER,
    text_path TEXT,
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS ix_doc_company ON documents(company_key);

CREATE TABLE IF NOT EXISTS summaries (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    uid TEXT UNIQUE NOT NULL,
    document_id INTEGER NOT NULL,
    company_key TEXT NOT NULL,
    company_name TEXT,
    period_label TEXT,
    call_date TEXT,
    summary_json TEXT NOT NULL,
    markdown TEXT NOT NULL,
    tone_label TEXT,
    tone_score REAL,
    grounding_rate REAL,
    model TEXT,
    prompt_version TEXT,
    supersedes INTEGER,
    provisional INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS ix_sum_company ON summaries(company_key);

CREATE TABLE IF NOT EXISTS events (
    seq INTEGER PRIMARY KEY AUTOINCREMENT,
    type TEXT NOT NULL,
    company_key TEXT,
    payload TEXT NOT NULL,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS llm_cache (
    key TEXT PRIMARY KEY,
    model TEXT,
    response TEXT NOT NULL,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS pending_transcripts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    company_key TEXT NOT NULL,
    announcement_uid TEXT UNIQUE NOT NULL,
    audio_url TEXT,
    filed_at TEXT,
    due_by TEXT,
    status TEXT NOT NULL DEFAULT 'awaiting',
    resolved_summary_id INTEGER,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS passages (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    summary_id INTEGER NOT NULL,
    company_key TEXT NOT NULL,
    period_label TEXT,
    call_date TEXT,
    speaker TEXT,
    role TEXT,
    turn INTEGER,
    text TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS ix_passage_summary ON passages(summary_id);

CREATE TABLE IF NOT EXISTS embeddings (
    passage_id INTEGER PRIMARY KEY,
    model TEXT NOT NULL,
    dim INTEGER NOT NULL,
    vector BLOB NOT NULL
);

CREATE TABLE IF NOT EXISTS comparisons (
    summary_id INTEGER PRIMARY KEY,
    previous_summary_id INTEGER,
    payload TEXT NOT NULL,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS webhooks (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    url TEXT NOT NULL,
    secret TEXT,
    types TEXT,
    companies TEXT,
    active INTEGER NOT NULL DEFAULT 1,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS webhook_deliveries (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    webhook_id INTEGER NOT NULL,
    event_seq INTEGER NOT NULL,
    status TEXT NOT NULL DEFAULT 'pending',
    attempts INTEGER NOT NULL DEFAULT 0,
    next_attempt_at TEXT,
    last_error TEXT,
    response_code INTEGER,
    updated_at TEXT NOT NULL,
    UNIQUE(webhook_id, event_seq)
);
CREATE INDEX IF NOT EXISTS ix_delivery_status ON webhook_deliveries(status);

CREATE TABLE IF NOT EXISTS kv (
    k TEXT PRIMARY KEY,
    v TEXT
);
"""

# columns added after the first release; ALTER them in on old databases
MIGRATIONS = [
    ("summaries", "provisional", "INTEGER NOT NULL DEFAULT 0"),
]


def _now() -> str:
    return now_utc().isoformat()


def _dt(value: datetime | None) -> str | None:
    return value.isoformat() if value else None


class Store:
    """One connection, one lock. Fine for a single process doing a few writes a minute."""

    def __init__(self, path: Path | str):
        self.path = str(path)
        if self.path != ":memory:":
            Path(self.path).parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._conn = sqlite3.connect(self.path, check_same_thread=False, timeout=30)
        self._conn.row_factory = sqlite3.Row
        with self._lock:
            if self.path != ":memory:":
                self._conn.execute("PRAGMA journal_mode=WAL")
            self._conn.executescript(SCHEMA)
            self._migrate()
            self._conn.commit()

    def _migrate(self) -> None:
        for table, column, ddl in MIGRATIONS:
            cols = {r[1] for r in self._conn.execute(f"PRAGMA table_info({table})")}
            if column not in cols:
                self._conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {ddl}")

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    def _exec(self, sql: str, params: Iterable[Any] = ()) -> sqlite3.Cursor:
        with self._lock:
            cur = self._conn.execute(sql, tuple(params))
            self._conn.commit()
            return cur

    def _one(self, sql: str, params: Iterable[Any] = ()) -> dict | None:
        with self._lock:
            row = self._conn.execute(sql, tuple(params)).fetchone()
            return dict(row) if row else None

    def _all(self, sql: str, params: Iterable[Any] = ()) -> list[dict]:
        with self._lock:
            return [dict(r) for r in self._conn.execute(sql, tuple(params)).fetchall()]

    def _insert(self, table: str, fields: dict[str, Any], replace: bool = False) -> int:
        cols = ", ".join(fields)
        marks = ",".join("?" * len(fields))
        verb = "INSERT OR REPLACE" if replace else "INSERT"
        return int(self._exec(f"{verb} INTO {table} ({cols}) VALUES ({marks})", fields.values()).lastrowid)

    # --- announcements (also the job queue) ---

    def seen_uids(self, uids: Iterable[str]) -> set[str]:
        uids = list(uids)
        found: set[str] = set()
        for i in range(0, len(uids), 500):
            batch = uids[i : i + 500]
            marks = ",".join("?" * len(batch))
            found.update(r["uid"] for r in self._all(f"SELECT uid FROM announcements WHERE uid IN ({marks})", batch))
        return found

    def upsert_announcement(self, ann: Announcement, company_key: str | None,
                            cls: Classification, status: str = "seen") -> tuple[int, bool]:
        existing = self._one("SELECT id FROM announcements WHERE uid = ?", (ann.uid,))
        if existing:
            return existing["id"], False
        now = _now()
        new_id = self._insert("announcements", {
            "uid": ann.uid, "source": ann.source, "source_id": ann.source_id, "company_key": company_key,
            "company_name": ann.company_name, "nse_symbol": ann.nse_symbol, "bse_code": ann.bse_code,
            "isin": ann.isin, "subject": ann.subject, "description": ann.description, "category": ann.category,
            "subcategory": ann.subcategory, "filed_at": _dt(ann.filed_at), "attachment_url": ann.attachment_url,
            "attachment_size": ann.attachment_size, "audio_url": ann.audio_url, "xbrl_url": ann.xbrl_url,
            "kind": cls.kind.value, "kind_confidence": cls.confidence, "kind_reasons": json.dumps(cls.reasons),
            "status": status, "raw_json": json.dumps(ann.raw, default=str), "discovered_at": now, "updated_at": now,
        })
        return new_id, True

    def get_announcement(self, ann_id: int) -> dict | None:
        return self._one("SELECT * FROM announcements WHERE id = ?", (ann_id,))

    def get_announcement_by_uid(self, uid: str) -> dict | None:
        return self._one("SELECT * FROM announcements WHERE uid = ?", (uid,))

    def update_announcement(self, ann_id: int, **fields: Any) -> None:
        if not fields:
            return
        fields["updated_at"] = _now()
        cols = ", ".join(f"{k} = ?" for k in fields)
        self._exec(f"UPDATE announcements SET {cols} WHERE id = ?", (*fields.values(), ann_id))

    def set_status(self, ann_id: int, status: str, *, error: str | None = None,
                   next_attempt_at: datetime | None = None, increment_attempts: bool = False, **extra: Any) -> None:
        if increment_attempts:
            self._exec("UPDATE announcements SET attempts = attempts + 1 WHERE id = ?", (ann_id,))
        self.update_announcement(ann_id, status=status, last_error=error,
                                 next_attempt_at=_dt(next_attempt_at), **extra)

    def due_jobs(self, now: datetime, limit: int = 50) -> list[dict]:
        return self._all(
            """SELECT * FROM announcements
               WHERE status IN ('queued', 'retry') AND (next_attempt_at IS NULL OR next_attempt_at <= ?)
               ORDER BY filed_at DESC LIMIT ?""",
            (now.isoformat(), limit),
        )

    def requeue_interrupted(self) -> int:
        return self._exec("UPDATE announcements SET status = 'queued', updated_at = ? WHERE status = 'running'",
                          (_now(),)).rowcount

    def list_announcements(self, status: str | None = None, company_key: str | None = None,
                           limit: int = 100) -> list[dict]:
        sql = "SELECT * FROM announcements WHERE kind != 'other'"
        params: list[Any] = []
        if status:
            sql += " AND status = ?"
            params.append(status)
        else:
            sql += " AND status != 'ignored'"  # companies outside the watch-list
        if company_key:
            sql += " AND company_key = ?"
            params.append(company_key)
        sql += " ORDER BY COALESCE(filed_at, discovered_at) DESC LIMIT ?"
        params.append(limit)
        rows = self._all(sql, params)
        for r in rows:
            r.pop("raw_json", None)
        return rows

    def status_counts(self) -> dict[str, int]:
        return {r["status"]: r["n"] for r in self._all("SELECT status, COUNT(*) AS n FROM announcements GROUP BY status")}

    # --- documents ---

    def find_document_by_sha(self, sha256: str) -> dict | None:
        return self._one("SELECT * FROM documents WHERE sha256 = ?", (sha256,))

    def get_document(self, doc_id: int) -> dict | None:
        return self._one("SELECT * FROM documents WHERE id = ?", (doc_id,))

    def insert_document(self, **fields: Any) -> int:
        fields.setdefault("created_at", _now())
        try:
            return self._insert("documents", fields)
        except sqlite3.IntegrityError:
            # the same file landed from both exchanges at once and another worker saved it first
            existing = self.find_document_by_sha(fields["sha256"])
            if existing is None:
                raise
            return existing["id"]

    def update_document(self, doc_id: int, **fields: Any) -> None:
        cols = ", ".join(f"{k} = ?" for k in fields)
        self._exec(f"UPDATE documents SET {cols} WHERE id = ?", (*fields.values(), doc_id))

    def transcript_documents_for_company(self, company_key: str) -> list[dict]:
        return self._all("SELECT * FROM documents WHERE company_key = ? AND kind = 'transcript' ORDER BY id DESC",
                         (company_key,))

    # --- summaries ---

    _SUMMARY_COLS = ("id, uid, company_key, company_name, period_label, call_date, tone_label, tone_score, "
                     "grounding_rate, model, provisional, created_at")

    def insert_summary(self, **fields: Any) -> int:
        fields.setdefault("created_at", _now())
        return self._insert("summaries", fields, replace=True)

    def update_summary_content(self, summary_id: int, summary_json: str, markdown: str) -> None:
        self._exec("UPDATE summaries SET summary_json = ?, markdown = ? WHERE id = ?", (summary_json, markdown, summary_id))

    def get_summary(self, summary_id: int) -> dict | None:
        return self._one("SELECT * FROM summaries WHERE id = ?", (summary_id,))

    def get_summary_by_uid(self, uid: str) -> dict | None:
        return self._one("SELECT * FROM summaries WHERE uid = ?", (uid,))

    def summary_for_document(self, document_id: int) -> dict | None:
        return self._one("SELECT * FROM summaries WHERE document_id = ? ORDER BY id DESC", (document_id,))

    def latest_summaries(self, limit: int = 50) -> list[dict]:
        return self._all(f"SELECT {self._SUMMARY_COLS} FROM summaries ORDER BY id DESC LIMIT ?", (limit,))

    def summaries_for_company(self, company_key: str) -> list[dict]:
        return self._all(
            f"SELECT {self._SUMMARY_COLS} FROM summaries WHERE company_key = ? "
            "ORDER BY COALESCE(call_date, created_at) DESC, id DESC",
            (company_key,),
        )

    def full_summaries_for_company(self, company_key: str) -> list[dict]:
        return self._all("SELECT * FROM summaries WHERE company_key = ? ORDER BY id", (company_key,))

    def summary_for_period(self, company_key: str, period_label: str | None) -> dict | None:
        if not period_label:
            return None
        return self._one("SELECT * FROM summaries WHERE company_key = ? AND period_label = ? ORDER BY id DESC",
                         (company_key, period_label))

    def companies_with_summary(self) -> set[str]:
        return {r["company_key"] for r in self._all("SELECT DISTINCT company_key FROM summaries WHERE provisional = 0")}

    # --- events ---

    def add_event(self, event_type: str, payload: dict, company_key: str | None = None) -> tuple[int, str]:
        created = _now()
        cur = self._exec("INSERT INTO events (type, company_key, payload, created_at) VALUES (?,?,?,?)",
                         (event_type, company_key, json.dumps(payload, default=str), created))
        return int(cur.lastrowid), created

    def events_since(self, seq: int, limit: int = 500) -> list[dict]:
        rows = self._all("SELECT * FROM events WHERE seq > ? ORDER BY seq LIMIT ?", (seq, limit))
        for r in rows:
            r["payload"] = json.loads(r["payload"])
        return rows

    def get_event(self, seq: int) -> dict | None:
        row = self._one("SELECT * FROM events WHERE seq = ?", (seq,))
        if row:
            row["payload"] = json.loads(row["payload"])
        return row

    def last_event_seq(self) -> int:
        row = self._one("SELECT MAX(seq) AS s FROM events")
        return int(row["s"] or 0) if row else 0

    # --- LLM cache ---

    def llm_cache_get(self, key: str) -> str | None:
        row = self._one("SELECT response FROM llm_cache WHERE key = ?", (key,))
        return row["response"] if row else None

    def llm_cache_put(self, key: str, model: str, response: str) -> None:
        self._insert("llm_cache", {"key": key, "model": model, "response": response, "created_at": _now()},
                     replace=True)

    # --- transcripts we are waiting for (audio filed first) ---

    def add_pending(self, company_key: str, announcement_uid: str, audio_url: str | None,
                    filed_at: datetime | None, due_by: datetime | None) -> bool:
        if self._one("SELECT id FROM pending_transcripts WHERE announcement_uid = ?", (announcement_uid,)):
            return False
        now = _now()
        self._insert("pending_transcripts", {
            "company_key": company_key, "announcement_uid": announcement_uid, "audio_url": audio_url,
            "filed_at": _dt(filed_at), "due_by": _dt(due_by), "status": "awaiting", "created_at": now, "updated_at": now,
        })
        return True

    def pending_transcripts(self, status: str = "awaiting") -> list[dict]:
        return self._all("SELECT * FROM pending_transcripts WHERE status = ? ORDER BY filed_at DESC", (status,))

    def resolve_pending(self, company_key: str, summary_id: int) -> int:
        return self._exec(
            """UPDATE pending_transcripts SET status = 'resolved', resolved_summary_id = ?, updated_at = ?
               WHERE company_key = ? AND status IN ('awaiting', 'overdue')""",
            (summary_id, _now(), company_key),
        ).rowcount

    def mark_overdue_pending(self, now: datetime) -> list[dict]:
        rows = self._all("SELECT * FROM pending_transcripts WHERE status = 'awaiting' AND due_by IS NOT NULL AND due_by < ?",
                         (now.isoformat(),))
        for r in rows:
            self._exec("UPDATE pending_transcripts SET status = 'overdue', updated_at = ? WHERE id = ?", (_now(), r["id"]))
        return rows

    # --- search index ---

    def add_passages(self, rows: list[dict]) -> list[int]:
        ids = []
        with self._lock:
            for r in rows:
                cur = self._conn.execute(
                    "INSERT INTO passages (summary_id, company_key, period_label, call_date, speaker, role, turn, text) "
                    "VALUES (?,?,?,?,?,?,?,?)",
                    (r["summary_id"], r["company_key"], r.get("period_label"), r.get("call_date"), r.get("speaker"),
                     r.get("role"), r.get("turn"), r["text"]),
                )
                ids.append(int(cur.lastrowid))
            self._conn.commit()
        return ids

    def delete_passages_for_summary(self, summary_id: int) -> None:
        self._exec("DELETE FROM embeddings WHERE passage_id IN (SELECT id FROM passages WHERE summary_id = ?)",
                   (summary_id,))
        self._exec("DELETE FROM passages WHERE summary_id = ?", (summary_id,))

    def all_passages(self) -> list[dict]:
        return self._all("SELECT * FROM passages ORDER BY id")

    def passages_by_ids(self, ids: list[int]) -> list[dict]:
        if not ids:
            return []
        marks = ",".join("?" * len(ids))
        return self._all(f"SELECT * FROM passages WHERE id IN ({marks})", ids)

    def passages_without_embedding(self, limit: int = 500) -> list[dict]:
        return self._all("SELECT p.* FROM passages p LEFT JOIN embeddings e ON e.passage_id = p.id "
                         "WHERE e.passage_id IS NULL ORDER BY p.id LIMIT ?", (limit,))

    def put_embeddings(self, items: list[tuple[int, str, int, bytes]]) -> None:
        with self._lock:
            self._conn.executemany("INSERT OR REPLACE INTO embeddings (passage_id, model, dim, vector) VALUES (?,?,?,?)",
                                   items)
            self._conn.commit()

    def all_embeddings(self) -> list[dict]:
        return self._all("SELECT passage_id, model, dim, vector FROM embeddings")

    def search_index_stats(self) -> dict[str, int]:
        row = self._one("SELECT (SELECT COUNT(*) FROM passages) AS passages, (SELECT COUNT(*) FROM embeddings) AS embedded")
        return dict(row or {})

    # --- quarter-on-quarter comparisons ---

    def put_comparison(self, summary_id: int, previous_id: int | None, payload: dict) -> None:
        self._insert("comparisons", {"summary_id": summary_id, "previous_summary_id": previous_id,
                                     "payload": json.dumps(payload, default=str), "created_at": _now()}, replace=True)

    def get_comparison(self, summary_id: int) -> dict | None:
        row = self._one("SELECT * FROM comparisons WHERE summary_id = ?", (summary_id,))
        if row:
            row["payload"] = json.loads(row["payload"])
        return row

    # --- webhooks ---

    def add_webhook(self, url: str, secret: str | None, types: list[str] | None, companies: list[str] | None) -> int:
        return self._insert("webhooks", {"url": url, "secret": secret, "types": json.dumps(types or []),
                                         "companies": json.dumps(companies or []), "active": 1, "created_at": _now()})

    def webhooks(self, active_only: bool = True) -> list[dict]:
        rows = self._all("SELECT * FROM webhooks" + (" WHERE active = 1" if active_only else "") + " ORDER BY id")
        for r in rows:
            r["types"] = json.loads(r["types"] or "[]")
            r["companies"] = json.loads(r["companies"] or "[]")
        return rows

    def delete_webhook(self, webhook_id: int) -> bool:
        return self._exec("UPDATE webhooks SET active = 0 WHERE id = ?", (webhook_id,)).rowcount > 0

    def queue_delivery(self, webhook_id: int, seq: int) -> None:
        self._exec("INSERT OR IGNORE INTO webhook_deliveries (webhook_id, event_seq, status, updated_at) "
                   "VALUES (?, ?, 'pending', ?)", (webhook_id, seq, _now()))

    def due_deliveries(self, now: datetime, limit: int = 50) -> list[dict]:
        return self._all(
            """SELECT d.*, w.url, w.secret FROM webhook_deliveries d JOIN webhooks w ON w.id = d.webhook_id
               WHERE d.status = 'pending' AND w.active = 1 AND (d.next_attempt_at IS NULL OR d.next_attempt_at <= ?)
               ORDER BY d.id LIMIT ?""",
            (now.isoformat(), limit),
        )

    def update_delivery(self, delivery_id: int, **fields: Any) -> None:
        fields["updated_at"] = _now()
        cols = ", ".join(f"{k} = ?" for k in fields)
        self._exec(f"UPDATE webhook_deliveries SET {cols} WHERE id = ?", (*fields.values(), delivery_id))

    def deliveries(self, webhook_id: int | None = None, limit: int = 100) -> list[dict]:
        if webhook_id is None:
            return self._all("SELECT * FROM webhook_deliveries ORDER BY id DESC LIMIT ?", (limit,))
        return self._all("SELECT * FROM webhook_deliveries WHERE webhook_id = ? ORDER BY id DESC LIMIT ?",
                         (webhook_id, limit))

    # --- misc state ---

    def kv_get(self, key: str, default: Any = None) -> Any:
        row = self._one("SELECT v FROM kv WHERE k = ?", (key,))
        return json.loads(row["v"]) if row else default

    def kv_set(self, key: str, value: Any) -> None:
        self._exec("INSERT OR REPLACE INTO kv (k, v) VALUES (?, ?)", (key, json.dumps(value, default=str)))
