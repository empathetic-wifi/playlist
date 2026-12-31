"""Live-mode follow-up: popularity provider seam (Spotify -> Deezer
per field), Jev scoring batching with per-track fallback, run
records + the status endpoint, the instant path, and the
Personal-tier Spotify surface fixes (/me/playlists, search cap)."""
import importlib.util
import json
from pathlib import Path

import pytest

from playlist.config import load_config
from playlist.graph import popularity_provider as pop
from playlist.graph.builder import GraphBuilder
from playlist.graph.popularity import popularity_penalty
from playlist.jev_client import JevError
from playlist.models import Pool, Track, Candidate, TieFact
from playlist.runs import (LocalRunStore, RegistryAdapter, new_run,
                           ranked_tracks, run_scoring_job, status_payload)
from playlist.scoring.scorer import Scorer
from playlist.sources.http import SourceError
from playlist.sources.spotify import SpotifyClient

CFG = load_config()
ROOT = Path(__file__).resolve().parent.parent


def load_lambda(name):
    path = ROOT / "lambda" / name / "handler.py"
    spec = importlib.util.spec_from_file_location(f"lambda_{name}", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


# -- popularity provider -------------------------------------------------

def test_normalize_deezer_rank():
    assert pop.normalize_deezer_rank(None) is None
    assert pop.normalize_deezer_rank(0) == 0
    assert pop.normalize_deezer_rank(250_000) == 25
    assert pop.normalize_deezer_rank(1_000_000) == 100
    assert pop.normalize_deezer_rank(9_999_999) == 100  # clamped


def test_penalty_missing_fields_are_neutral():
    # None (neither source supplied the field) behaves exactly like
    # the explicit 0s the math has always seen for missing values.
    assert popularity_penalty(None, None, None, CFG) == 0.0
    assert popularity_penalty(None, None, None, CFG) == popularity_penalty(0, 0, 0, CFG)


def test_penalty_deezer_followers_use_deezer_ref():
    # 3.2M Deezer fans saturate the follower term at the Deezer ref
    # (6.5) but not at the Spotify ref (7.0).
    deezer = popularity_penalty(0, 0, 3_200_000, CFG, followers_log10_ref=6.5)
    spotify = popularity_penalty(0, 0, 3_200_000, CFG)
    assert deezer > spotify > 0


class FakeDeezer:
    def __init__(self, artists=None, ranks=None):
        self.artists = artists or {}      # name -> deezer artist dict
        self.ranks = ranks or {}          # isrc -> deezer rank
        self.isrc_calls = []

    def search_artist(self, name):
        return self.artists.get(name)

    def track_by_isrc(self, isrc):
        self.isrc_calls.append(isrc)
        if isrc in self.ranks:
            return {"id": 1, "rank": self.ranks[isrc]}
        return None

    def artist_albums(self, aid):
        return []

    def album_tracks(self, aid):
        return []

    def track(self, tid):
        return {}


def test_artist_stats_spotify_wins_when_present():
    counts = pop.new_counts()
    stats = pop.resolve_artist_stats(
        "A", {"popularity": 42, "followers": {"total": 1234}},
        FakeDeezer(artists={"A": {"nb_fan": 9}}), CFG, counts, [], {})
    assert stats == {"popularity": 42, "followers": 1234}  # no Deezer keys added
    assert counts["artist_popularity"]["spotify"] == 1
    assert counts["followers"]["spotify"] == 1


def test_artist_stats_deezer_fallback_per_field():
    counts = pop.new_counts()
    dz = FakeDeezer(artists={"A": {"nb_fan": 500_000, "popularity": 33}})
    stats = pop.resolve_artist_stats("A", {}, dz, CFG, counts, [], {})
    assert stats["popularity"] == 33            # Deezer popularity field
    assert stats["followers"] == 500_000        # Deezer nb_fan
    assert stats["followers_log10_ref"] == CFG["popularity"]["deezer_followers_log10_ref"]
    assert counts["artist_popularity"]["deezer"] == 1
    assert counts["followers"]["deezer"] == 1


def test_artist_stats_missing_after_both_sources():
    counts = pop.new_counts()
    stats = pop.resolve_artist_stats("A", {}, FakeDeezer(), CFG, counts, [], {})
    assert stats == {"popularity": None, "followers": None}
    assert counts["artist_popularity"]["missing"] == 1
    assert counts["followers"]["missing"] == 1


def test_track_popularity_fallback_and_present_zero():
    counts = pop.new_counts()
    dz = FakeDeezer(ranks={"ISRC1": 250_000})
    t = Track(id="t1", title="T", isrc="ISRC1", popularity=None)
    pop.resolve_track_popularity(t, dz, counts, {})
    assert t.popularity == 25  # rank 250k normalised to 0-100
    assert counts["track_popularity"]["deezer"] == 1
    # an explicit Spotify 0 is a real value: no Deezer call, spotify source
    t2 = Track(id="t2", title="T2", isrc="ISRC1", popularity=0)
    pop.resolve_track_popularity(t2, dz, counts, {})
    assert t2.popularity == 0
    assert counts["track_popularity"]["spotify"] == 1
    assert dz.isrc_calls == ["ISRC1"]  # the 0 never triggered a lookup
    # no ISRC match -> missing, popularity stays None
    t3 = Track(id="t3", title="T3", isrc="NOPE", popularity=None)
    pop.resolve_track_popularity(t3, dz, counts, {})
    assert t3.popularity is None
    assert counts["track_popularity"]["missing"] == 1


# -- builder integration: Personal-tier-shaped Spotify payloads -----------

def _alb(id, name, rdate):
    return {"id": id, "name": name, "release_date": rdate, "album_type": "album"}


def _trk(id, title, artists, isrc=""):
    # Personal-tier shape: NO popularity key anywhere.
    return {"id": id, "name": title,
            "artists": [{"id": a, "name": n} for a, n in artists],
            "track_number": 1, "duration_ms": 200_000,
            "external_ids": {"isrc": isrc}}


class PersonalTierSpotify:
    """Spotify payloads with popularity/followers stripped, as a
    Personal-tier app receives them."""

    def __init__(self):
        self.artists = {"seed": {"id": "seed", "name": "Seed"},
                        "pal": {"id": "pal", "name": "Pal"}}
        self.albums = {"seed": [_alb("sa", "Seed Album", "2020-01-01")],
                       "pal": [_alb("pa", "Pal Album", "2019-01-01")]}
        self.by_album = {
            "sa": [_trk("st1", "Seed Song", [("seed", "Seed"), ("pal", "Pal")], "S1")],
            "pa": [_trk("pt1", "Pal Song", [("pal", "Pal")], "P1")],
        }

    def search_artist(self, name):
        return next((a for a in self.artists.values() if a["name"] == name), None)

    def artist(self, aid):
        return self.artists[aid]

    def artist_albums(self, aid):
        return self.albums[aid]

    def album_tracks(self, album_id):
        return self.by_album[album_id]

    def tracks(self, ids):
        return [t for tracks in self.by_album.values() for t in tracks if t["id"] in ids]


def test_builder_popularity_fallback_end_to_end():
    dz = FakeDeezer(artists={"Seed": {"id": 1, "nb_fan": 10_000},
                             "Pal": {"id": 2, "nb_fan": 2_000}},
                    ranks={"P1": 400_000})
    pool = GraphBuilder(spotify=PersonalTierSpotify(), deezer=dz, cfg=CFG).build("Seed")
    cand = pool.candidates[0]
    assert cand.track.id == "pt1"
    assert cand.track.popularity == 40  # Deezer rank via ISRC
    assert pool.artist_stats["pal"]["followers"] == 2_000  # Deezer nb_fan
    assert pool.artist_stats["pal"]["popularity"] is None  # neither source had it
    stats = pool.popularity_stats
    assert stats["track_popularity"] == {"spotify": 0, "deezer": 1, "missing": 0}
    assert stats["followers"]["deezer"] == 2  # seed + pal
    assert stats["coverage_pct"] == 100.0


# -- Jev batching ------------------------------------------------------------

ANSWERS = {"related": 0.6, "new": 0.4, "is_significant": 0.0}


class BlockJev:
    """Answers block calls (t<i>_* question keys) and per-track calls;
    can be told to fail blocks, or to fail blocks and one named track."""

    def __init__(self, fail_blocks=False, fail_track=None):
        self.calls = []
        self.fail_blocks = fail_blocks
        self.fail_track = fail_track

    def ask(self, state, questions):
        is_block = any(k.startswith("t0_") for k in questions)
        self.calls.append("block" if is_block else "single")
        if is_block:
            if self.fail_blocks:
                raise JevError("block boom")
            return {"answers": {k: ANSWERS[k.rsplit("_", 1)[-1] if not k.endswith("is_significant")
                                       else "is_significant"]
                                for k in questions}, "input_tokens": 5}
        if self.fail_track and self.fail_track in state:
            raise JevError("track boom")
        return {"answers": dict(ANSWERS), "input_tokens": 1}


def _pool_with_candidates(n):
    cands = []
    for i in range(n):
        tr = Track(id=f"c{i}", title=f"T{i}", artist_ids=["a1"], artist_names=["A1"],
                   popularity=10, image_url=f"https://img/{i}")
        cands.append(Candidate(track=tr, ties=[TieFact(
            person_id="artist:a1", person_name="A1", roles=["Producer"],
            link_types=["production"])]))
    return Pool(seed_artist_id="s", seed_artist_name="Seed", candidates=cands,
                artist_stats={"a1": {"popularity": 10, "followers": 100}})


def _cfg_with_batch(n):
    cfg = json.loads(json.dumps({k: v for k, v in CFG.items() if k != "playlist"}))
    cfg["playlist"] = CFG["playlist"]
    cfg["scoring"] = dict(CFG["scoring"], batch_size=n)
    return cfg


def test_batching_one_call_per_block_and_same_results():
    pool = _pool_with_candidates(30)
    jev = BlockJev()
    scored, failed = Scorer(jev, _cfg_with_batch(25)).score_pool(pool)
    assert failed == 0 and len(scored) == 30
    assert jev.calls == ["block", "block"]  # 25 + 5, no per-track calls
    # identical answers produce identical math to the per-track path
    single, single_failed = Scorer(BlockJev(), _cfg_with_batch(1)).score_pool(pool)
    assert single_failed == 0
    assert [s.final_score for s in scored] == [s.final_score for s in single]


def test_batching_block_failure_falls_back_to_per_track():
    pool = _pool_with_candidates(3)
    jev = BlockJev(fail_blocks=True)
    scored, failed = Scorer(jev, _cfg_with_batch(25)).score_pool(pool)
    assert failed == 0 and len(scored) == 3
    assert jev.calls[0] == "block"
    assert jev.calls.count("single") == 3


def test_batching_block_and_track_failure_counts_failed():
    pool = _pool_with_candidates(3)
    jev = BlockJev(fail_blocks=True, fail_track="T1")
    scored, failed = Scorer(jev, _cfg_with_batch(25)).score_pool(pool)
    assert failed == 1
    assert {s.candidate.track.id for s in scored} == {"c0", "c2"}


# -- run records + status endpoint -------------------------------------------

def test_run_store_registry_and_latest_run(tmp_path):
    store = LocalRunStore(tmp_path)
    rec = store.write_registry("a1", "pl1", "Artist One", scored_track_ids=["t1"])
    assert rec["playlist_id"] == "pl1" and rec["created_at"]
    rec2 = store.write_registry("a1", "pl1", "Artist One", scored_track_ids=["t1", "t2"])
    assert rec2["created_at"] == rec["created_at"]  # preserved across rewrites
    assert rec2["scored_track_ids"] == ["t1", "t2"]
    assert store.get_registry("a1")["playlist_id"] == "pl1"
    assert store.get_registry("nope") is None

    key1, r1 = new_run("a1", job_id="j1")
    store.write_run(key1, r1)
    store.update_run(key1, status="done", playlist_id="pl1",
                     playlist_url="https://open.spotify.com/playlist/pl1",
                     track_count=3, added_count=3,
                     tracks=[{"rank": 1, "id": "t1", "title": "T", "artist": "A",
                              "image_url": "https://img/1"}])
    latest = store.latest_run("a1")
    assert latest["status"] == "done"
    payload = status_payload(store, "a1")
    assert payload["status"] == "done"
    assert payload["tracks"][0]["rank"] == 1
    assert status_payload(store, "unknown") is None


def test_status_payload_registry_fallback(tmp_path):
    store = LocalRunStore(tmp_path)
    store.write_registry("a9", "pl9", "Old Artist")
    payload = status_payload(store, "a9")
    assert payload["status"] == "done"
    assert payload["playlist_url"] == "https://open.spotify.com/playlist/pl9"
    assert "tracks" not in payload


def test_status_handler_contract(tmp_path, monkeypatch):
    mod = load_lambda("status")
    store = LocalRunStore(tmp_path)
    key, record = new_run("a1", job_id="j1")
    record["status"] = "scoring"
    store.write_run(key, record)
    monkeypatch.setattr(mod, "_make_store", lambda: store)

    res = mod.handler({"pathParameters": {"artist_id": "a1"}}, None)
    assert res["statusCode"] == 200
    body = json.loads(res["body"])
    assert body["status"] == "scoring"
    assert body["playlist_id"] is None and "tracks" not in body

    res = mod.handler({"pathParameters": {"artist_id": "ghost"}}, None)
    assert res["statusCode"] == 404
    res = mod.handler({"pathParameters": {}}, None)
    assert res["statusCode"] == 400


def test_ranked_tracks_shape():
    pool = _pool_with_candidates(2)
    scored_like = []
    from playlist.models import ScoredTrack
    for i, cand in enumerate(pool.candidates):
        scored_like.append(ScoredTrack(candidate=cand, final_score=1.0 - i * 0.1))
    out = ranked_tracks(scored_like)
    assert out[0] == {"rank": 1, "id": "c0", "title": "T0", "artist": "A1",
                      "image_url": "https://img/0",
                      "spotify_url": "", "album_url": ""}
    assert out[1]["rank"] == 2


# -- scoring job: registry, run record, instant path --------------------------

class JobSpotify:
    """In-memory Spotify with the post-fix client surface."""

    def __init__(self):
        self.playlists = {}
        self.created = []
        self._n = 0

    def create_playlist(self, name, description, public, collaborative):
        self._n += 1
        pid = f"pl{self._n}"
        self.playlists[pid] = []
        self.created.append({"id": pid, "name": name})
        return {"id": pid}

    def playlist_items(self, playlist_id):
        if playlist_id not in self.playlists:
            raise SourceError(f"GET /playlists/{playlist_id}/items -> HTTP 404")
        return list(self.playlists[playlist_id])

    def add_playlist_items(self, playlist_id, uris):
        self.playlists[playlist_id].extend(u.rsplit(":", 1)[1] for u in uris)


def _job_pool(n_cands=3):
    pool = _pool_with_candidates(n_cands)
    pool.seed_discography = [Track(id="d1", title="D1", artist_ids=["s"],
                                   artist_names=["Seed"], release_date="2020-01-01")]
    return pool


def test_scoring_job_writes_registry_and_done_run(tmp_path):
    store = LocalRunStore(tmp_path)
    spotify = JobSpotify()
    result = run_scoring_job(store, spotify, BlockJev(), CFG, _job_pool())
    assert result["playlist_id"] == "pl1"
    assert result["added_count"] == 4  # 3 scored + 1 discography
    registry = store.get_registry("s")
    assert registry["playlist_id"] == "pl1"
    assert registry["scored_track_ids"] == ["c0", "c1", "c2"]
    run = store.latest_run("s")
    assert run["status"] == "done"
    assert run["track_count"] == 4
    assert [t["rank"] for t in run["tracks"]] == [1, 2, 3]
    assert run["tracks"][0]["image_url"].startswith("https://img/")


def test_instant_path_skips_jev_when_pool_unchanged(tmp_path):
    store = LocalRunStore(tmp_path)
    spotify = JobSpotify()
    run_scoring_job(store, spotify, BlockJev(), CFG, _job_pool())

    class ExplodingJev:
        def ask(self, state, questions):
            raise AssertionError("Jev must not be called on the instant path")

    result = run_scoring_job(store, spotify, ExplodingJev(), CFG, _job_pool())
    assert result["instant"] is True
    assert result["added_count"] == 0
    assert result["track_count"] == 4
    assert len(spotify.created) == 1  # no new playlist
    assert store.latest_run("s")["status"] == "done"


def test_pool_change_rescores_and_appends(tmp_path):
    store = LocalRunStore(tmp_path)
    spotify = JobSpotify()
    run_scoring_job(store, spotify, BlockJev(), CFG, _job_pool(3))
    jev = BlockJev()
    result = run_scoring_job(store, spotify, jev, CFG, _job_pool(4))
    assert "instant" not in result
    assert jev.calls  # Jev was called: full rescore on any pool change
    assert result["added_count"] == 1  # only the new candidate is appended
    assert store.get_registry("s")["scored_track_ids"] == ["c0", "c1", "c2", "c3"]


def test_instant_path_deleted_playlist_recreates(tmp_path):
    store = LocalRunStore(tmp_path)
    spotify = JobSpotify()
    run_scoring_job(store, spotify, BlockJev(), CFG, _job_pool())
    del spotify.playlists["pl1"]  # deleted on Spotify after the first run
    result = run_scoring_job(store, spotify, BlockJev(), CFG, _job_pool())
    assert "instant" not in result
    assert result["playlist_id"] == "pl2"
    assert store.get_registry("s")["playlist_id"] == "pl2"


def test_registry_adapter_matches_create_playlist_interface(tmp_path):
    store = LocalRunStore(tmp_path)
    adapter = RegistryAdapter(store)
    assert adapter.get("a1") is None
    adapter.scored_track_ids = ["t1"]
    adapter.put("a1", "pl1", "Artist")
    assert adapter.get("a1") == "pl1"
    assert store.get_registry("a1")["scored_track_ids"] == ["t1"]


# -- Spotify Personal-tier surface --------------------------------------------

def test_create_playlist_posts_to_me(monkeypatch):
    import playlist.sources.spotify as sp_mod
    captured = {}

    def fake_post(url, payload, headers=None):
        captured["url"] = url
        captured["payload"] = payload
        return {"id": "plX"}

    monkeypatch.setattr(sp_mod, "post_json", fake_post)
    client = SpotifyClient(access_token="tok")
    out = client.create_playlist("some name", "desc", public=True, collaborative=False)
    assert captured["url"] == "https://api.spotify.com/v1/me/playlists"
    assert out["id"] == "plX"
    assert not hasattr(client, "current_user_id")
