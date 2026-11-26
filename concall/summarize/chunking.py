"""Split a transcript into chunks of whole speaker turns.

Keeping turns whole means a question and its answer usually land in the same chunk.
The end of the previous chunk is repeated as [CONTEXT] (and the model is told not to
extract from it). Tokens are estimated at 4 characters each.
"""

from __future__ import annotations

import math
import re
from dataclasses import dataclass

from ..models import Turn

_SENTENCE = re.compile(r"(?<=[.!?])\s+(?=[A-Z0-9\"'])")


def estimate_tokens(text: str) -> int:
    return math.ceil(len(text) / 4)


@dataclass
class Chunk:
    index: int
    text: str
    first_turn: int
    last_turn: int
    tokens: int

    @property
    def turn_range(self) -> str:
        return f"T{self.first_turn}-T{self.last_turn}"


def render_turn(turn: Turn, text: str | None = None, suffix: str = "") -> str:
    who = turn.role if turn.role != "unknown" else "speaker"
    firm = f", {turn.firm}" if turn.firm else ""
    return f"[T{turn.index}{suffix}] {turn.speaker} ({who}{firm}): {text if text is not None else turn.text}"


def _split_long(turn: Turn, max_chars: int) -> list[str]:
    sentences = _SENTENCE.split(turn.text)
    parts: list[str] = []
    current = ""
    for s in sentences:
        if current and len(current) + len(s) + 1 > max_chars:
            parts.append(current)
            current = s
        else:
            current = f"{current} {s}".strip()
        while len(current) > max_chars:  # one enormous sentence
            parts.append(current[:max_chars])
            current = current[max_chars:]
    if current:
        parts.append(current)
    return [render_turn(turn, p, suffix="" if i == 0 else f".{i}") for i, p in enumerate(parts)]


def chunk_turns(turns: list[Turn], max_tokens: int = 7000, overlap_tokens: int = 300) -> list[Chunk]:
    if not turns:
        return []
    max_chars = max_tokens * 4
    overlap_chars = max(0, overlap_tokens * 4)
    pieces: list[tuple[int, str]] = []
    for t in turns:
        rendered = render_turn(t)
        if len(rendered) > max_chars:
            pieces.extend((t.index, p) for p in _split_long(t, max_chars - 200))
        else:
            pieces.append((t.index, rendered))

    chunks: list[Chunk] = []
    buf: list[tuple[int, str]] = []
    size = 0

    def flush() -> None:
        nonlocal buf, size
        if not buf:
            return
        body = "\n".join(p for _, p in buf)
        if chunks and overlap_chars:
            tail = chunks[-1].text[-overlap_chars:]
            tail = tail[tail.find(" ") + 1 :] if " " in tail else tail
            body = f"[CONTEXT] {tail} [/CONTEXT]\n{body}"
        chunks.append(Chunk(len(chunks), body, buf[0][0], buf[-1][0], estimate_tokens(body)))
        buf, size = [], 0

    for idx, piece in pieces:
        if buf and size + len(piece) + 1 > max_chars:
            flush()
        buf.append((idx, piece))
        size += len(piece) + 1
    flush()
    return chunks
