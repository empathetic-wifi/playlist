"""Candidate-pool cache: one JSON file per seed artist, in a local
directory for local runs and under the pools/ key prefix in the S3
bucket in Lambda (same layout)."""
from __future__ import annotations

import json
import re
import time
from pathlib import Path

from ..models import Pool


def _key(artist_name: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", artist_name.casefold()).strip("-") + ".json"


class LocalPoolCache:
    def __init__(self, directory: str | Path, ttl_hours: float = 168):
        self.dir = Path(directory)
        self.ttl_s = ttl_hours * 3600

    def get(self, artist_name: str) -> Pool | None:
        p = self.dir / _key(artist_name)
        if not p.exists() or (time.time() - p.stat().st_mtime) > self.ttl_s:
            return None
        return Pool.from_dict(json.loads(p.read_text(encoding="utf-8")))

    def put(self, pool: Pool) -> Path:
        self.dir.mkdir(parents=True, exist_ok=True)
        p = self.dir / _key(pool.seed_artist_name)
        p.write_text(json.dumps(pool.to_dict(), indent=1), encoding="utf-8")
        return p
