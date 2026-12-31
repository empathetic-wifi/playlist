"""Worker core: a full job against fake sources — stage fields,
per-stage timings and call counts land on the job record, the
finished payload has the spec shape, and a hard source failure
marks the job failed instead of raising."""
import uuid

from playlist.config import load_config
from playlist.runs import LocalJobStore, job_payload, new_job
from playlist.worker import run_list_job
from tests.test_builder import (BUNDLE, FakeMusicBrainz, FakeStatsFm,
                                FakeWikidata)

CFG = load_config()


class FakeJev:
    def ask(self, state, questions):
        return {"answers": {"related": 0.8, "new": 0.6, "is_significant": 0.1},
                "input_tokens": 1, "output_tokens": 1}


def _run(tmp_path, **overrides):
    store = LocalJobStore(tmp_path)
    key, record = new_job(uuid.uuid4().hex, BUNDLE)
    store.write_job(key, record)
    clients = {"statsfm": FakeStatsFm(), "musicbrainz": FakeMusicBrainz(),
               "wikidata": FakeWikidata(), "jev": FakeJev()}
    clients.update(overrides)
    payload = run_list_job(store, key, BUNDLE, CFG, **clients)
    return store, key, payload


def test_job_completes_with_stages_timings_and_stats(tmp_path):
    store, key, payload = _run(tmp_path)
    assert payload["status"] == "done" and payload["stage"] == "done"
    assert set(payload["stage_timings"]) == {"gathering ties", "building pool",
                                             "scoring"}
    assert all(isinstance(v, float) and v >= 0
               for v in payload["stage_timings"].values())
    gather_stats = payload["stage_stats"]["gathering ties"]
    assert gather_stats["musicbrainz_calls"] > 0
    assert gather_stats["tied_artists"] == 3
    scoring_stats = payload["stage_stats"]["scoring"]
    assert scoring_stats["model"] == "jev-1.16.0"
    assert scoring_stats["jev_calls"] >= 1 and scoring_stats["jev_batches"] >= 1
    assert scoring_stats["tracks_scored"] == payload["pool_size"] == 2
    assert payload["model"] == "jev-1.16.0"
    record = store.read_job(key)
    assert record["status"] == "done" and record["tracks"] is not None


def test_finished_payload_track_shape(tmp_path):
    _store, _key, payload = _run(tmp_path)
    assert payload["seed"]["spotify_id"] == "seedsp"
    track = payload["tracks"][0]
    assert set(track) == {"rank", "title", "artist", "spotify_url", "link_kind",
                          "ids", "ties", "scores"}
    assert track["rank"] == 1
    assert track["spotify_url"].startswith("https://open.spotify.com/track/")
    assert track["link_kind"] == "track"
    assert track["ids"]["isrc"] in ("P1", "R1")
    assert set(track["scores"]) == {"related", "new", "significance", "base",
                                    "popularity_penalty", "override", "final"}
    assert track["ties"] and track["ties"][0]["person_name"] in ("Pal", "Prod")


def test_job_payload_while_building_has_no_tracks(tmp_path):
    store = LocalJobStore(tmp_path)
    key, record = new_job("job1", BUNDLE)
    store.write_job(key, record)
    payload = job_payload(store.read_job(key))
    assert payload["status"] == "queued" and "tracks" not in payload


def test_hard_failure_marks_job_failed(tmp_path):
    class ExplodingStatsFm(FakeStatsFm):
        def search_artists(self, name, limit=10):
            raise RuntimeError("stats.fm exploded")

    store, key, payload = _run(tmp_path, statsfm=ExplodingStatsFm())
    assert payload["status"] == "failed"
    assert "exploded" in payload["error"]
    assert store.read_job(key)["status"] == "failed"
