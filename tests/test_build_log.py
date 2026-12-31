"""Build event log: the rolling log on the job record — one line
per thing that happens, emitted by the builder and the scorer from
state they already compute, capped at the most recent lines, and
carried by the status payload the frontend polls."""
import uuid

from playlist.config import load_config
from playlist.models import Candidate, Pool, Track
from playlist.runs import LocalJobStore, new_job
from playlist.scoring.scorer import Scorer
from playlist.worker import LOG_CAP, _JobLog, _score_log_line, run_list_job
from tests.test_builder import (BUNDLE, FakeMusicBrainz, FakeStatsFm,
                                FakeWikidata)
from tests.test_worker import FakeJev

CFG = load_config()


def _run(tmp_path):
    store = LocalJobStore(tmp_path)
    key, record = new_job(uuid.uuid4().hex, BUNDLE)
    store.write_job(key, record)
    payload = run_list_job(store, key, BUNDLE, CFG,
                           statsfm=FakeStatsFm(), musicbrainz=FakeMusicBrainz(),
                           wikidata=FakeWikidata(), jev=FakeJev())
    return store, key, payload


def test_full_build_emits_lines_from_every_stage(tmp_path):
    store, key, payload = _run(tmp_path)
    assert payload["status"] == "done"
    log = payload["log"]
    assert log == store.read_job(key)["log"]

    # Gather: recordings inspected, ties added with their evidence,
    # the cap, the crosswalk.
    assert "inspecting 'Seed Song' — Seed" in log
    tie_lines = [l for l in log if l.startswith("tie added: ")]
    assert any(l.startswith("tie added: Prod — ")
               and "producer" in l and "Seed Song" in l for l in tie_lines)
    assert any(l.startswith("tie added: Pal — ")
               and "member of The Band" in l for l in tie_lines)
    assert "keeping top 3 ties" in log
    assert "crosswalked 3 artists" in log

    # Pool: per-artist track counts, then the pool total.
    assert "2 tracks · Pal" in log
    assert "1 tracks · Prod" in log
    assert "pool: 2 tracks" in log

    # Scoring: one line per track with its three scores, then the
    # final list size.
    assert "'Pal Song' — Pal: related 0.80 · new 0.60 · significant 0.10" in log
    assert "'Prod Song' — Prod: related 0.80 · new 0.60 · significant 0.10" in log
    assert log[-1] == "final list: 2 tracks"

    # Stage order is the build's order.
    assert log.index("keeping top 3 ties") < log.index("pool: 2 tracks")
    assert log.index("pool: 2 tracks") < log.index("final list: 2 tracks")


class _CountingStore:
    def __init__(self):
        self.writes = 0

    def write_job(self, key, record):
        self.writes += 1


def test_log_is_capped_and_flushes_are_throttled():
    record = {"log": []}
    store = _CountingStore()
    log = _JobLog(record, store, "jobs/x.json")
    for i in range(LOG_CAP + 5):
        log.emit(f"line {i}")
    # Only the most recent LOG_CAP lines are stored.
    assert len(record["log"]) == LOG_CAP
    assert record["log"][0] == "line 5"
    assert record["log"][-1] == f"line {LOG_CAP + 4}"
    # A burst of emits inside the flush interval writes once (the
    # first emit); the rest ride on the next scheduled write.
    assert store.writes == 1
    log.flush()
    assert store.writes == 2


def test_scorer_on_track_reports_scores_and_failures():
    class FlakyJev:
        def ask(self, state, questions):
            if "Bad" in state:
                from playlist.jev_client import JevError
                raise JevError("boom")
            return {"answers": {"related": 0.5, "new": 0.5,
                                "is_significant": 0.0}, "input_tokens": 1}

    seen = []
    tracks = []
    for name in ("Good", "Bad"):
        tr = Track(id=name, title=name, artist_ids=["a1"], artist_names=["A1"])
        tracks.append(Candidate(track=tr, ties=[]))
    pool = Pool(seed_artist_id="s", seed_artist_name="Seed", candidates=tracks)
    scored, failed, _stats = Scorer(
        FlakyJev(), CFG,
        on_track=lambda cand, s: seen.append((cand, s))).score_pool(pool)
    assert len(scored) == 1 and failed == 1
    by_title = {cand.track.title: s for cand, s in seen}
    assert set(by_title) == {"Good", "Bad"}
    assert by_title["Bad"] is None
    assert _score_log_line(tracks[0], by_title["Good"]) == \
        "'Good' — A1: related 0.50 · new 0.50 · significant 0.00"
    assert _score_log_line(tracks[1], None) == \
        "'Bad' — A1: scoring failed — skipped"
