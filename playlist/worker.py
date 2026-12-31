"""The list-build worker: one job, end to end, in the stages the
job record times.

  gathering ties  identity resolution + MusicBrainz tie graph +
                  Wikidata crosswalk (graph.builder stage 1)
  building pool   stats.fm resolution + parallel top tracks +
                  dedup (graph.builder stage 2)
  scoring         Jev scoring of the whole pool, then the
                  selection arithmetic (scoring + selection)
  done            the finished list is on the job record

Each stage writes its elapsed seconds and its call counts to the
job record as it finishes (stage_timings / stage_stats), so the
frontend's polling shows real progress — stage by stage, with the
numbers — instead of a spinner. The scoring stage's stats carry
the Jev model name and its call/batch counts: Jev's speed is a
displayed number, not a claim.

The job record also carries a rolling event log (record["log"]):
the builder and the scorer emit one short line per thing that
happens — recordings inspected, ties added with their evidence,
per-artist pool counts, per-track scores — from state they already
compute, so the frontend's loading view can run a terminal-style
feed under the stage label at no extra source-call cost. Lines are
appended in memory and the record is rewritten at most once per
LOG_FLUSH_INTERVAL_S (plus the writes the stage bookkeeping
already does at stage changes and at completion/failure, which
persist whatever lines are current). The stored log is capped at
the most recent LOG_CAP lines.

This module is the worker Lambda's core, factored out of the
handler so it is testable without boto3: clients are injected.
"""
from __future__ import annotations

import threading
import time
from typing import Any

from .graph.builder import GraphBuilder
from .runs import job_payload, list_tracks
from .scoring.scorer import Scorer
from .selection.select import select_top

LOG_CAP = 40
LOG_FLUSH_INTERVAL_S = 1.0


class _JobLog:
    """The build's rolling event log on the job record: a capped
    list of lines, flushed to the store at most once per
    LOG_FLUSH_INTERVAL_S. Emission is a list append plus that
    throttled version of the status write the worker already does,
    so it never materially slows the pipeline. Thread-safe: the
    pool and scoring stages emit from worker threads."""

    def __init__(self, record: dict, store, key: str):
        self.record = record
        self.store = store
        self.key = key
        self.lines: list[str] = record.setdefault("log", [])
        self._last_flush = 0.0
        self._lock = threading.Lock()

    def emit(self, line: str) -> None:
        with self._lock:
            self.lines.append(line)
            del self.lines[:-LOG_CAP]
            self.record["log"] = self.lines
            now = time.monotonic()
            if now - self._last_flush >= LOG_FLUSH_INTERVAL_S:
                self._last_flush = now
                self.store.write_job(self.key, self.record)

    def flush(self) -> None:
        with self._lock:
            self._last_flush = time.monotonic()
            self.store.write_job(self.key, self.record)


def _score_log_line(cand, scored) -> str:
    """One scoring-stage log line for a track: its three Jev scores
    (two decimals, matching the result view's formatting), or the
    failure wording the worker already uses for skipped tracks."""
    t = cand.track
    artist = t.artist_names[0] if t.artist_names else ""
    if scored is None:
        return f"'{t.title}' — {artist}: scoring failed — skipped"
    return (f"'{t.title}' — {artist}: related {scored.related:.2f} · "
            f"new {scored.new:.2f} · significant {scored.significance:.2f}")


class _Stage:
    """One stage's bookkeeping: elapsed time plus the client call
    counters it is responsible for."""

    def __init__(self, record: dict, store, key: str, name: str):
        self.record = record
        self.store = store
        self.key = key
        self.name = name
        self.t0 = 0.0

    def __enter__(self):
        self.record["stage"] = self.name
        self.store.write_job(self.key, self.record)
        self.t0 = time.monotonic()
        return self

    def __exit__(self, *exc):
        return False  # timings are recorded by finish(), inside the block

    def finish(self, stats: dict[str, Any]) -> None:
        self.record.setdefault("stage_timings", {})[self.name] = round(
            time.monotonic() - self.t0, 3)
        self.record.setdefault("stage_stats", {})[self.name] = stats
        self.store.write_job(self.key, self.record)


def _calls(client, before: int) -> int:
    return int(getattr(client, "calls", 0)) - before


def run_list_job(store, key: str, bundle: dict, cfg: dict, *,
                 statsfm, musicbrainz, wikidata, jev) -> dict:
    """Run one list build for a picked candidate bundle, updating
    the job record at `key` stage by stage. Returns the final job
    payload. A failure marks the record failed (with the error)
    and is returned, not raised — the record is the user-visible
    state, and the async invocation has nothing to retry into."""
    record = store.read_job(key)
    if record is None:
        raise ValueError(f"no job record at {key}")
    record["status"] = "building"
    record["model"] = cfg.get("jev", {}).get("model")
    store.write_job(key, record)
    log = _JobLog(record, store, key)
    builder = GraphBuilder(statsfm=statsfm, musicbrainz=musicbrainz,
                           wikidata=wikidata, cfg=cfg, log=log.emit,
                           jev=jev)
    try:
        mb0 = getattr(musicbrainz, "calls", 0)
        wd0 = getattr(wikidata, "calls", 0)
        sf0 = getattr(statsfm, "calls", 0)
        with _Stage(record, store, key, "gathering ties") as stage:
            gathered = builder.gather(bundle)
            stage.finish({
                "musicbrainz_calls": _calls(musicbrainz, mb0),
                "wikidata_calls": _calls(wikidata, wd0),
                "statsfm_calls": _calls(statsfm, sf0),
                "tied_artists": len(gathered.tied),
            })
        record["seed"] = {"name": gathered.bundle.get("name", ""),
                          "qid": gathered.bundle.get("qid"),
                          "mbid": gathered.bundle.get("mbid"),
                          "spotify_id": gathered.bundle.get("spotify_id")}
        record["warnings"] = list(gathered.warnings)

        sf0 = getattr(statsfm, "calls", 0)
        with _Stage(record, store, key, "building pool") as stage:
            pool = builder.pool_from(gathered)
            stage.finish({
                "statsfm_calls": _calls(statsfm, sf0),
                "pool_size": len(pool.candidates),
            })
        record["pool_size"] = len(pool.candidates)
        record["warnings"] = list(pool.warnings)

        with _Stage(record, store, key, "scoring") as stage:
            scored, failed, stats = Scorer(
                jev, cfg,
                on_track=lambda cand, s: log.emit(_score_log_line(cand, s)),
            ).score_pool(pool)
            selected = select_top(scored, cfg)
            log.emit(f"final list: {len(selected)} tracks")
            stage.finish(stats)
        if failed:
            record["warnings"] = list(pool.warnings) + [
                f"scoring: {failed} track(s) failed Jev scoring and were skipped"]
        record["tracks"] = list_tracks(selected)
        record["status"] = "done"
        record["stage"] = "done"
        store.write_job(key, record)
    except Exception as e:
        record["status"] = "failed"
        record["error"] = str(e)[:500]
        try:
            store.write_job(key, record)
        except Exception:
            pass  # never mask the original failure with a bookkeeping one
    return job_payload(record)
