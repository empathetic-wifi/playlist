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

This module is the worker Lambda's core, factored out of the
handler so it is testable without boto3: clients are injected.
"""
from __future__ import annotations

import time
from typing import Any

from .graph.builder import GraphBuilder
from .runs import job_payload, list_tracks
from .scoring.scorer import Scorer
from .selection.select import select_top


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
    builder = GraphBuilder(statsfm=statsfm, musicbrainz=musicbrainz,
                           wikidata=wikidata, cfg=cfg)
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
            scored, failed, stats = Scorer(jev, cfg).score_pool(pool)
            selected = select_top(scored, cfg)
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
