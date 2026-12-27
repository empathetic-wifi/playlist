"""Candidate-pool cache: one JSON file per seed artist, keyed by
the seed's Spotify artist ID (never the name — same-name artists
must not collide), in a local directory for local runs and under
the pools/ key prefix in the S3 bucket in Lambda (same layout).

Also home to the canonical-playlist registry: a single registry JSON
mapping seed artist Spotify id -> the artist's canonical playlist id,
stored in the same place as the pool cache (a file in the local cache
dir locally, a key in the bucket in Lambda). It is a JSON file in the
existing storage layer, not a database."""
from __future__ import annotations

import json
import re
import time
from pathlib import Path

from ..models import Pool


def _key(artist_id: str) -> str:
    # Spotify artist IDs are URL-safe base62; sanitise defensively
    # and use the ID itself as the file name.
    return re.sub(r"[^A-Za-z0-9_-]+", "-", artist_id).strip("-") + ".json"


class LocalPoolCache:
    def __init__(self, directory: str | Path, ttl_hours: float = 168):
        self.dir = Path(directory)
        self.ttl_s = ttl_hours * 3600

    def get(self, artist_id: str) -> Pool | None:
        p = self.dir / _key(artist_id)
        if not p.exists() or (time.time() - p.stat().st_mtime) > self.ttl_s:
            return None
        return Pool.from_dict(json.loads(p.read_text(encoding="utf-8")))

    def put(self, pool: Pool) -> Path:
        self.dir.mkdir(parents=True, exist_ok=True)
        p = self.dir / _key(pool.seed_artist_id)
        p.write_text(json.dumps(pool.to_dict(), indent=1), encoding="utf-8")
        return p


class LocalPlaylistRegistry:
    """Registry JSON in the local cache dir: {artist_id: {playlist_id, artist_name}}."""

    def __init__(self, directory: str | Path, filename: str = "registry.json"):
        self.path = Path(directory) / filename

    def _read(self) -> dict:
        if not self.path.exists():
            return {}
        return json.loads(self.path.read_text(encoding="utf-8"))

    def get(self, artist_id: str) -> str | None:
        entry = self._read().get(artist_id) or {}
        return entry.get("playlist_id") or None

    def put(self, artist_id: str, playlist_id: str, artist_name: str = "") -> None:
        data = self._read()
        data[artist_id] = {"playlist_id": playlist_id, "artist_name": artist_name}
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.path.write_text(json.dumps(data, indent=1), encoding="utf-8")


class S3PlaylistRegistry:
    """Same registry JSON as a single key in the pool bucket (Lambda)."""

    def __init__(self, bucket: str, key: str = "registry.json", s3_client=None):
        if s3_client is None:
            import boto3
            s3_client = boto3.client("s3")
        self.bucket = bucket
        self.key = key
        self._s3 = s3_client

    def _read(self) -> dict:
        try:
            obj = self._s3.get_object(Bucket=self.bucket, Key=self.key)
        except Exception as e:
            if e.__class__.__name__ in ("NoSuchKey", "NoSuchBucket"):
                return {}
            raise
        return json.loads(obj["Body"].read().decode("utf-8"))

    def get(self, artist_id: str) -> str | None:
        entry = self._read().get(artist_id) or {}
        return entry.get("playlist_id") or None

    def put(self, artist_id: str, playlist_id: str, artist_name: str = "") -> None:
        data = self._read()
        data[artist_id] = {"playlist_id": playlist_id, "artist_name": artist_name}
        self._s3.put_object(Bucket=self.bucket, Key=self.key,
                            Body=json.dumps(data, indent=1).encode("utf-8"),
                            ContentType="application/json")
