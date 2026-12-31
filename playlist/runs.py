"""Run records and the per-artist canonical registry, stored as
JSON in the pool bucket (S3 in Lambda, a local directory for local
runs/tests) — the storage layer the status endpoint reads.

Layout (replaces the v1 single registry.json blob):

  registry/<artist_id>.json
      {"playlist_id", "artist_name", "created_at", "updated_at",
       "scored_track_ids": [...]}
      One record per seed artist. scored_track_ids is the deduped
      candidate ID set of the pool that produced the current
      playlist — the instant path compares a fresh pool against it.

  runs/<artist_id>/<iso-timestamp>.json
      One record per run, created by the request Lambda with status
      "queued" and rewritten in place as the run moves through
      building -> scoring -> done | failed. The final record carries
      {status, playlist_id, playlist_url, track_count, added_count,
      warnings} and, when done, "tracks": the ranked top-100 with
      cover art that the frontend's result screen renders.

The canonical-playlist dedup source of truth is unchanged: the live
Spotify playlist's current items, fetched on every non-instant run
(see output.playlist). The registry only maps artist -> playlist
and remembers what was scored.
"""
from __future__ import annotations

import json
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .models import Pool, ScoredTrack


def iso_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _safe(artist_id: str) -> str:
    return re.sub(r"[^A-Za-z0-9_-]+", "-", artist_id).strip("-")


def registry_key(artist_id: str) -> str:
    return f"registry/{_safe(artist_id)}.json"


def run_key(artist_id: str, started_at: str) -> str:
    return f"runs/{_safe(artist_id)}/{started_at}.json"


def new_run(artist_id: str, job_id: str | None = None,
            artist_name: str = "") -> tuple[str, dict]:
    """A fresh run record (status queued) and its storage key."""
    started = iso_now()
    record = {
        "job_id": job_id,
        "artist_id": artist_id,
        "artist_name": artist_name,
        "status": "queued",
        "started_at": started,
        "updated_at": started,
        "playlist_id": None,
        "playlist_url": None,
        "track_count": None,
        "added_count": None,
        "warnings": [],
    }
    return run_key(artist_id, started), record


class _BaseStore:
    """Shared record logic over two primitives: read/write of a
    JSON key, and listing keys under a prefix."""

    def _read_json(self, key: str) -> dict | None:  # pragma: no cover - primitive
        raise NotImplementedError

    def _write_json(self, key: str, data: dict) -> None:  # pragma: no cover - primitive
        raise NotImplementedError

    def _list_keys(self, prefix: str) -> list[str]:  # pragma: no cover - primitive
        raise NotImplementedError

    # -- registry ---------------------------------------------------
    def get_registry(self, artist_id: str) -> dict | None:
        return self._read_json(registry_key(artist_id))

    def write_registry(self, artist_id: str, playlist_id: str, artist_name: str = "",
                       scored_track_ids: list[str] | None = None) -> dict:
        existing = self.get_registry(artist_id) or {}
        record = {
            "playlist_id": playlist_id,
            "artist_name": artist_name or existing.get("artist_name", ""),
            "created_at": existing.get("created_at") or iso_now(),
            "updated_at": iso_now(),
            "scored_track_ids": (list(scored_track_ids) if scored_track_ids is not None
                                 else existing.get("scored_track_ids", [])),
        }
        self._write_json(registry_key(artist_id), record)
        return record

    # -- runs ---------------------------------------------------------
    def write_run(self, key: str, record: dict) -> None:
        record = dict(record)
        record["updated_at"] = iso_now()
        self._write_json(key, record)

    def read_run(self, key: str) -> dict | None:
        return self._read_json(key)

    def update_run(self, key: str, **fields: Any) -> dict:
        record = self._read_json(key) or {}
        record.update(fields)
        self.write_run(key, record)
        return record

    def latest_run(self, artist_id: str) -> dict | None:
        keys = sorted(self._list_keys(f"runs/{_safe(artist_id)}/"))
        if not keys:
            return None
        return self._read_json(keys[-1])


class LocalRunStore(_BaseStore):
    def __init__(self, directory: str | Path):
        self.dir = Path(directory)

    def _path(self, key: str) -> Path:
        return self.dir / key

    def _read_json(self, key: str) -> dict | None:
        p = self._path(key)
        if not p.exists():
            return None
        return json.loads(p.read_text(encoding="utf-8"))

    def _write_json(self, key: str, data: dict) -> None:
        p = self._path(key)
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(json.dumps(data, indent=1), encoding="utf-8")

    def _list_keys(self, prefix: str) -> list[str]:
        base = self.dir / prefix
        if not base.exists():
            return []
        return [str(p.relative_to(self.dir)) for p in sorted(base.glob("*.json"))]


class S3RunStore(_BaseStore):
    def __init__(self, bucket: str, s3_client=None):
        if s3_client is None:
            import boto3
            s3_client = boto3.client("s3")
        self.bucket = bucket
        self._s3 = s3_client

    def _read_json(self, key: str) -> dict | None:
        try:
            obj = self._s3.get_object(Bucket=self.bucket, Key=key)
        except Exception as e:
            if e.__class__.__name__ in ("NoSuchKey", "NoSuchBucket"):
                return None
            raise
        return json.loads(obj["Body"].read().decode("utf-8"))

    def _write_json(self, key: str, data: dict) -> None:
        self._s3.put_object(Bucket=self.bucket, Key=key,
                            Body=json.dumps(data, indent=1).encode("utf-8"),
                            ContentType="application/json")

    def _list_keys(self, prefix: str) -> list[str]:
        keys: list[str] = []
        token: str | None = None
        while True:
            kw: dict[str, Any] = {"Bucket": self.bucket, "Prefix": prefix}
            if token:
                kw["ContinuationToken"] = token
            page = self._s3.list_objects_v2(**kw)
            keys.extend(o["Key"] for o in page.get("Contents", []))
            if not page.get("IsTruncated"):
                return keys
            token = page.get("NextContinuationToken")


class RegistryAdapter:
    """The get/put interface output.playlist.create_playlist expects,
    backed by a per-artist registry record. scored_track_ids is set
    by the caller before the run so the record written at playlist
    creation already carries the scored set."""

    def __init__(self, store: _BaseStore):
        self.store = store
        self.scored_track_ids: list[str] | None = None

    def get(self, artist_id: str) -> str | None:
        record = self.store.get_registry(artist_id)
        return (record or {}).get("playlist_id") or None

    def put(self, artist_id: str, playlist_id: str, artist_name: str = "") -> None:
        self.store.write_registry(artist_id, playlist_id, artist_name,
                                  scored_track_ids=self.scored_track_ids)


def ranked_tracks(selected: list[ScoredTrack]) -> list[dict]:
    """The build result's ranked track list for the frontend's
    bubbles: rank (1-based, score order), title, primary artist,
    cover art, and the Spotify link-backs (track + album) the
    attribution policy requires next to the displayed metadata."""
    out = []
    for i, s in enumerate(selected, 1):
        t = s.candidate.track
        out.append({
            "rank": i,
            "id": t.id,
            "title": t.title,
            "artist": t.artist_names[0] if t.artist_names else "",
            "image_url": t.image_url,
            "spotify_url": t.spotify_url,
            "album_url": t.album_url,
        })
    return out


def status_payload(store: _BaseStore, artist_id: str) -> dict | None:
    """The GET /universes/{artist_id} response for an artist: the
    latest run record, projected to the endpoint's shape. Falls back
    to the registry (a playlist exists but no run record — e.g. a
    pre-run-records artist) as a done result without tracks.
    None when the artist is entirely unknown."""
    run = store.latest_run(artist_id)
    if run is not None:
        payload = {
            "status": run.get("status", "queued"),
            "playlist_id": run.get("playlist_id"),
            "playlist_url": run.get("playlist_url"),
            "track_count": run.get("track_count"),
            "added_count": run.get("added_count"),
            "updated_at": run.get("updated_at"),
        }
        if run.get("status") == "done" and run.get("tracks") is not None:
            payload["tracks"] = run["tracks"]
        return payload
    record = store.get_registry(artist_id)
    if record and record.get("playlist_id"):
        pid = record["playlist_id"]
        return {
            "status": "done",
            "playlist_id": pid,
            "playlist_url": f"https://open.spotify.com/playlist/{pid}",
            "track_count": None,
            "added_count": None,
            "updated_at": record.get("updated_at"),
        }
    return None


def run_scoring_job(store: _BaseStore, spotify, jev, cfg: dict, pool: Pool,
                    run_key_: str | None = None, job_id: str | None = None) -> dict:
    """The scorer Lambda's core, factored out of the handler so it is
    testable without boto3: instant-path check, Jev scoring,
    selection, canonical playlist write, registry + run-record
    updates. Returns the create_playlist result plus run metadata."""
    from .output.playlist import create_playlist, _existing_ids
    from .scoring.scorer import Scorer
    from .selection.select import select_top

    artist_id = pool.seed_artist_id
    if run_key_ is None:
        run_key_, record = new_run(artist_id, job_id=job_id,
                                   artist_name=pool.seed_artist_name)
        store.write_run(run_key_, record)
    store.update_run(run_key_, status="scoring", artist_id=artist_id,
                     artist_name=pool.seed_artist_name,
                     warnings=list(pool.warnings))

    candidate_ids = sorted({c.track.id for c in pool.candidates if c.track.id})
    registry = store.get_registry(artist_id)

    # Instant path: a canonical playlist exists and the fresh pool's
    # deduped candidate set is exactly the set that was scored for
    # it — nothing new to score or append. Any pool change falls
    # through to the normal path, which rescores the whole pool
    # (per-track scores are not persisted, so a partial rescore
    # cannot reconstruct the ranking; full rescore is the honest
    # option and is what happens).
    if registry and registry.get("playlist_id") \
            and set(registry.get("scored_track_ids") or []) == set(candidate_ids):
        existing = _existing_ids(spotify, registry["playlist_id"])
        if existing is not None:
            result = {
                "playlist_id": registry["playlist_id"],
                "playlist_url": f"https://open.spotify.com/playlist/{registry['playlist_id']}",
                "track_count": len(existing),
                "added_count": 0,
                "instant": True,
                "scored": 0,
                "scoring_failed": 0,
            }
            store.update_run(run_key_, status="done", **{
                k: result[k] for k in ("playlist_id", "playlist_url",
                                        "track_count", "added_count")})
            return result
        # Playlist was deleted on Spotify: fall through; the normal
        # path recreates it and the registry is rewritten.

    scored, failed = Scorer(jev, cfg).score_pool(pool)
    selected = select_top(scored, cfg)
    adapter = RegistryAdapter(store)
    adapter.scored_track_ids = candidate_ids
    result = create_playlist(spotify, pool, selected, cfg, registry=adapter)
    # On the additive path create_playlist never calls registry.put;
    # write the registry unconditionally so the scored set is stored.
    store.write_registry(artist_id, result["playlist_id"],
                         pool.seed_artist_name, scored_track_ids=candidate_ids)
    warnings = list(pool.warnings)
    if failed:
        warnings.append(f"scoring: {failed} track(s) failed Jev scoring and were skipped")
    store.update_run(run_key_, status="done",
                     playlist_id=result["playlist_id"],
                     playlist_url=result["playlist_url"],
                     track_count=result["track_count"],
                     added_count=result["added_count"],
                     tracks=ranked_tracks(selected),
                     warnings=warnings)
    result["scored"] = len(scored)
    result["scoring_failed"] = failed
    return result
