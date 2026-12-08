"""Hybrid search over every transcript we have summarised.

Passages are speaker turns (long turns cut into ~150-word windows). Two rankers:
BM25 for exact words and numbers ("deposit growth", "250 bps") and Gemini
embeddings for meaning ("are customers cutting back?"). Their rankings are merged
with reciprocal rank fusion, which needs no score calibration between the two.
If embeddings are off or fail, BM25 alone still works.
"""

from __future__ import annotations

import logging
import math
import re
import threading
from collections import Counter, defaultdict
from typing import Any

from ..models import Turn
from ..summarize.llm import pack_vector, unpack_vector

log = logging.getLogger(__name__)

try:
    import numpy as np
except ImportError:  # pragma: no cover
    np = None

STOPWORDS = set("""
a about above after again all also am an and any are as at be because been before being below between both but by
can could did do does doing down during each few for from further had has have having he her here hers him his how
i if in into is it its itself just me more most my no nor not now of off on once only or other our ours out over own
same she should so some such than that the their them then there these they this those through to too under until
up very was we were what when where which while who whom why will with would you your yours sir madam thank thanks
yes okay ok right so well like basically actually really just going see think
""".split())

WINDOW_WORDS = 150
WINDOW_OVERLAP = 30
RRF_K = 60


def tokenize(text: str) -> list[str]:
    words = re.findall(r"[a-z0-9]+(?:\.[0-9]+)?", text.lower())
    out = []
    for w in words:
        if w in STOPWORDS or len(w) == 1 and not w.isdigit():
            continue
        if len(w) > 4 and w.endswith("s") and not w.endswith("ss"):
            w = w[:-1]  # crude plural folding: margins -> margin
        out.append(w)
    return out


def make_passages(turns: list[Turn]) -> list[dict]:
    rows = []
    for t in turns:
        if t.role == "moderator":
            continue  # "the next question is from..." is noise for search
        words = t.text.split()
        if len(words) < 8:
            continue
        step = WINDOW_WORDS - WINDOW_OVERLAP
        for start in range(0, len(words), step):
            piece = words[start : start + WINDOW_WORDS]
            if len(piece) < 8 and start:
                break
            rows.append({"speaker": t.speaker, "role": t.role, "turn": t.index, "text": " ".join(piece)})
            if start + WINDOW_WORDS >= len(words):
                break
    return rows


class BM25:
    def __init__(self, k1: float = 1.5, b: float = 0.75):
        self.k1, self.b = k1, b
        self.postings: dict[str, dict[int, int]] = defaultdict(dict)
        self.lengths: dict[int, int] = {}

    def add(self, doc_id: int, tokens: list[str]) -> None:
        self.lengths[doc_id] = len(tokens)
        for term, tf in Counter(tokens).items():
            self.postings[term][doc_id] = tf

    def search(self, query: list[str], allowed: set[int] | None = None, limit: int = 50) -> list[tuple[int, float]]:
        n = len(self.lengths)
        if not n or not query:
            return []
        avg = sum(self.lengths.values()) / n
        scores: dict[int, float] = defaultdict(float)
        for term in set(query):
            docs = self.postings.get(term)
            if not docs:
                continue
            idf = math.log(1 + (n - len(docs) + 0.5) / (len(docs) + 0.5))
            for doc_id, tf in docs.items():
                if allowed is not None and doc_id not in allowed:
                    continue
                norm = tf * (self.k1 + 1) / (tf + self.k1 * (1 - self.b + self.b * self.lengths[doc_id] / avg))
                scores[doc_id] += idf * norm
        return sorted(scores.items(), key=lambda kv: kv[1], reverse=True)[:limit]


def rrf(*rankings: list[int], k: int = RRF_K) -> list[tuple[int, float]]:
    fused: dict[int, float] = defaultdict(float)
    for ranking in rankings:
        for rank, doc_id in enumerate(ranking, start=1):
            fused[doc_id] += 1.0 / (k + rank)
    return sorted(fused.items(), key=lambda kv: kv[1], reverse=True)


class SearchIndex:
    def __init__(self, store: Any, llm: Any | None = None, use_embeddings: bool = True):
        self.store = store
        self.llm = llm if use_embeddings and llm is not None and hasattr(llm, "embed") else None
        self._lock = threading.RLock()
        self._bm25: BM25 | None = None
        self._meta: dict[int, dict] = {}
        self._vectors: tuple[list[int], Any] | None = None
        self.embed_errors = 0

    # --- building ---

    def _ensure_bm25(self) -> BM25:
        with self._lock:
            if self._bm25 is None:
                bm25 = BM25()
                for row in self.store.all_passages():
                    bm25.add(row["id"], tokenize(f"{row['speaker'] or ''} {row['text']}"))
                    self._meta[row["id"]] = {"company_key": row["company_key"]}
                self._bm25 = bm25
            return self._bm25

    def index_summary(self, summary_id: int, company_key: str, period_label: str | None,
                      call_date: str | None, turns: list[Turn], embed: bool = True) -> int:
        rows = make_passages(turns)
        for r in rows:
            r.update(summary_id=summary_id, company_key=company_key, period_label=period_label, call_date=call_date)
        with self._lock:
            self.store.delete_passages_for_summary(summary_id)
            self._bm25 = None  # cheap to rebuild; keeps deletes simple
            self._vectors = None
            ids = self.store.add_passages(rows)
        if embed and self.llm is not None and ids:
            self._embed(list(zip(ids, (r["text"] for r in rows))))
        return len(ids)

    def _embed(self, items: list[tuple[int, str]]) -> int:
        try:
            model, vectors = self.llm.embed([text for _, text in items], task="RETRIEVAL_DOCUMENT")
        except Exception as exc:
            self.embed_errors += 1
            log.warning("embedding %d passages failed (%s); BM25 still covers them", len(items), exc)
            return 0
        self.store.put_embeddings([(pid, model, len(v), pack_vector(v)) for (pid, _), v in zip(items, vectors)])
        with self._lock:
            self._vectors = None
        return len(items)

    def embed_missing(self, limit: int = 500) -> int:
        if self.llm is None:
            return 0
        rows = self.store.passages_without_embedding(limit)
        return self._embed([(r["id"], r["text"]) for r in rows]) if rows else 0

    def _ensure_vectors(self):
        with self._lock:
            if self._vectors is None:
                rows = self.store.all_embeddings()
                ids = [r["passage_id"] for r in rows]
                vecs = [unpack_vector(r["vector"]) for r in rows]
                if np is not None and vecs:
                    mat = np.asarray(vecs, dtype=np.float32)
                    mat /= np.linalg.norm(mat, axis=1, keepdims=True) + 1e-9
                    self._vectors = (ids, mat)
                else:
                    self._vectors = (ids, vecs)
            return self._vectors

    # --- querying ---

    def _vector_ranking(self, query: str, allowed: set[int] | None, limit: int) -> list[int]:
        if self.llm is None:
            return []
        ids, mat = self._ensure_vectors()
        if not ids:
            return []
        try:
            _, (qv,) = self.llm.embed([query], task="RETRIEVAL_QUERY")
        except Exception as exc:
            log.info("query embedding failed (%s), BM25 only", exc)
            return []
        if np is not None and not isinstance(mat, list):
            q = np.asarray(qv, dtype=np.float32)
            q /= np.linalg.norm(q) + 1e-9
            sims = mat @ q
            order = np.argsort(-sims)
            ranked = [ids[i] for i in order]
        else:
            qn = math.sqrt(sum(x * x for x in qv)) or 1.0
            sims = [sum(a * b for a, b in zip(v, qv)) / ((math.sqrt(sum(a * a for a in v)) or 1.0) * qn) for v in mat]
            ranked = [ids[i] for i in sorted(range(len(ids)), key=lambda i: -sims[i])]
        if allowed is not None:
            ranked = [i for i in ranked if i in allowed]
        return ranked[:limit]

    def search(self, query: str, companies: list[str] | None = None, limit: int = 10) -> list[dict]:
        bm25 = self._ensure_bm25()
        allowed = None
        if companies:
            wanted = {c.upper() for c in companies}
            allowed = {pid for pid, meta in self._meta.items() if meta["company_key"] in wanted}
        lexical = [pid for pid, _ in bm25.search(tokenize(query), allowed, limit=50)]
        semantic = self._vector_ranking(query, allowed, limit=50)
        fused = rrf(lexical, semantic)[:limit]
        rows = {r["id"]: r for r in self.store.passages_by_ids([pid for pid, _ in fused])}
        terms = set(tokenize(query))
        hits = []
        for pid, score in fused:
            row = rows.get(pid)
            if not row:
                continue
            hits.append({
                **row,
                "passage_id": pid,
                "score": round(score, 5),
                "matched_by": [name for name, ranking in (("keyword", lexical), ("semantic", semantic)) if pid in ranking],
                "terms": sorted(t for t in terms if t in tokenize(row["text"])),
            })
        return hits

    def stats(self) -> dict[str, Any]:
        stats = self.store.search_index_stats()
        stats["embeddings_enabled"] = self.llm is not None
        stats["embed_errors"] = self.embed_errors
        return stats
