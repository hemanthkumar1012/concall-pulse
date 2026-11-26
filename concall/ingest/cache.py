"""Download cache keyed by URL, so restarts and re-runs never fetch the same PDF twice."""

from __future__ import annotations

import hashlib
import json
import os
import tempfile
from pathlib import Path

from ..timeutil import now_utc


class DownloadCache:
    def __init__(self, root: Path):
        self.root = Path(root)
        self.root.mkdir(parents=True, exist_ok=True)
        self.hits = 0
        self.misses = 0

    @staticmethod
    def key(url: str) -> str:
        return hashlib.sha1(url.strip().encode("utf-8")).hexdigest()

    def path_for(self, url: str) -> Path:
        k = self.key(url)
        return self.root / k[:2] / f"{k}.bin"

    def get(self, url: str) -> bytes | None:
        path = self.path_for(url)
        if path.exists() and path.stat().st_size > 0:
            self.hits += 1
            return path.read_bytes()
        self.misses += 1
        return None

    def put(self, url: str, data: bytes, **meta: object) -> Path:
        path = self.path_for(url)
        path.parent.mkdir(parents=True, exist_ok=True)
        # atomic write: never leave a half-written file that looks valid later
        fd, tmp = tempfile.mkstemp(dir=path.parent, suffix=".part")
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
        os.replace(tmp, path)
        sidecar = {
            "url": url,
            "bytes": len(data),
            "sha256": hashlib.sha256(data).hexdigest(),
            "fetched_at": now_utc().isoformat(),
            **meta,
        }
        path.with_suffix(".json").write_text(json.dumps(sidecar, indent=2, default=str), encoding="utf-8")
        return path

    def stats(self) -> dict[str, int]:
        return {"hits": self.hits, "misses": self.misses}
