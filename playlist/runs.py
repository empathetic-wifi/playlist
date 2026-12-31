"""Job records for list builds, stored as JSON in the job bucket
(S3 in Lambda, a local directory for local runs/tests) — the
storage layer the status endpoint reads.

Layout: one record per job, keyed by the job's UUID:

  jobs/<job_id>.json
      {job_id, status, stage, stage_timings, stage_stats, model,
       seed, started_at, updated_at, warnings, pool_size, tracks,
       error, log}

A record is created by the request path with status "queued" and
rewritten in place as the build moves through its stages:

  gathering ties -> building pool -> scoring -> done

stage_timings maps each finished stage to its elapsed seconds;
stage_stats maps each stage to its call counts (MusicBrainz calls,
stats.fm calls, Wikidata calls for the gather stage; Jev calls /
batches and tracks scored/failed for the scoring stage) and the
scoring stage carries the Jev model name. The record is the raw
material for the build's progress display: the frontend polls it
and shows the current stage plus the completed stages' times.

log is the build's rolling event log: short lines the worker emits
from state it already computes as the build runs (recordings
inspected, ties added with their evidence, per-artist pool counts,
per-track scores), capped at the most recent lines (see
playlist.worker). The frontend renders the last few as a terminal-
style feed under the stage label.

Job records are build state only. The bucket lifecycle expires
them after a day; nothing in a record is kept for sharing — the
shareable artefact is the text blob the visitor's browser builds
from the finished list it is already showing.
"""
from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path

from .models import ScoredTrack

STAGES = ("gathering ties", "building pool", "scoring", "done")


def iso_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def job_key(job_id: str) -> str:
    return f"jobs/{job_id}.json"


def new_job(job_id: str, bundle: dict) -> tuple[str, dict]:
    """A fresh job record (status queued) and its storage key.
    `bundle` is the picked candidate {qid, mbid, spotify_id, name}."""
    started = iso_now()
    record = {
        "job_id": job_id,
        "status": "queued",
        "stage": None,
        "stage_timings": {},
        "stage_stats": {},
        "model": None,
        "seed": {"name": bundle.get("name", ""),
                 "qid": bundle.get("qid"),
                 "mbid": bundle.get("mbid"),
                 "spotify_id": bundle.get("spotify_id")},
        "started_at": started,
        "updated_at": started,
        "warnings": [],
        "pool_size": None,
        "tracks": None,
        "error": None,
        "log": [],
    }
    return job_key(job_id), record


class _BaseStore:
    """Shared record logic over two primitives: read/write of a
    JSON key."""

    def _read_json(self, key: str) -> dict | None:  # pragma: no cover - primitive
        raise NotImplementedError

    def _write_json(self, key: str, data: dict) -> None:  # pragma: no cover - primitive
        raise NotImplementedError

    def write_job(self, key: str, record: dict) -> None:
        record = dict(record)
        record["updated_at"] = iso_now()
        self._write_json(key, record)

    def read_job(self, key: str) -> dict | None:
        return self._read_json(key)


class LocalJobStore(_BaseStore):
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


class S3JobStore(_BaseStore):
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


def list_tracks(selected: list[ScoredTrack]) -> list[dict]:
    """The finished list's payload tracks: rank, title, artist,
    the Spotify link (direct track URL, or a search URL when no
    source carried the track's Spotify ID), per-source IDs, the
    tie evidence, and the full score breakdown."""
    out = []
    for i, s in enumerate(selected, 1):
        t = s.candidate.track
        out.append({
            "rank": i,
            "title": t.title,
            "artist": t.artist_names[0] if t.artist_names else "",
            "spotify_url": t.spotify_url,
            "link_kind": t.link_kind,
            "ids": {"spotify": t.id if t.link_kind == "track" else None,
                    "statsfm": t.statsfm_id,
                    "isrc": t.isrc or None},
            "ties": [{"person_name": f.person_name, "roles": f.roles,
                      "link_types": f.link_types, "via": f.via}
                     for f in s.candidate.ties],
            "scores": {"related": s.related, "new": s.new,
                       "significance": s.significance,
                       "base": s.base_score,
                       "popularity_penalty": s.popularity_penalty,
                       "override": s.significance_override,
                       "final": s.final_score},
        })
    return out


def job_payload(record: dict) -> dict:
    """The GET /lists/{job_id} response for a job record: status,
    current stage, and the finished stages' timings/stats while
    building; the full list payload once done."""
    payload = {
        "job_id": record.get("job_id"),
        "status": record.get("status"),
        "stage": record.get("stage"),
        "stage_timings": record.get("stage_timings", {}),
        "stage_stats": record.get("stage_stats", {}),
        "model": record.get("model"),
        "seed": record.get("seed"),
        "warnings": record.get("warnings", []),
        "log": record.get("log", []),
        "updated_at": record.get("updated_at"),
    }
    if record.get("status") == "done":
        payload["pool_size"] = record.get("pool_size")
        payload["tracks"] = record.get("tracks")
    if record.get("status") == "failed":
        payload["error"] = record.get("error")
    return payload
