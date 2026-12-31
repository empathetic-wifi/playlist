from playlist.config import load_config
from playlist.models import Pool, Track, Candidate, TieFact
from playlist.graph.popularity import popularity_penalty
from playlist.scoring.scorer import Scorer

CFG = load_config()


class FakeJev:
    def __init__(self, answers):
        self.answers = answers

    def ask(self, state, questions):
        return {"answers": self.answers, "input_tokens": 10}


def pool_with(pop, artist_pop, followers, answers):
    track = Track(id="c1", title="T", artist_ids=["a1"], artist_names=["A1"], popularity=pop)
    cand = Candidate(track=track, ties=[TieFact(person_id="artist:a1", person_name="A1",
                                                roles=["Producer"], link_types=["production"])])
    pool = Pool(seed_artist_id="s", seed_artist_name="Seed", candidates=[cand],
                artist_stats={"a1": {"popularity": artist_pop, "followers": followers}})
    return Scorer(FakeJev(answers), CFG).score_one(pool, cand)


def test_popularity_penalty_bounds():
    assert popularity_penalty(0, 0, 0, CFG) == 0.0
    assert abs(popularity_penalty(100, 100, 10_000_000, CFG) - CFG["popularity"]["max_penalty"]) < 1e-9


def test_popular_track_is_penalised():
    s = pool_with(95, 98, 50_000_000, {"related": 0.8, "new": 0.3, "is_significant": 0.1})
    assert s.popularity_penalty > 0.5
    assert s.final_score < s.base_score
    assert not s.significance_override


def test_significance_override_waives_penalty():
    s = pool_with(97, 98, 50_000_000, {"related": 0.85, "new": 0.4, "is_significant": 0.95})
    assert s.significance_override
    assert s.final_score == s.base_score  # penalty waived entirely


def test_base_score_uses_config_weights():
    s = pool_with(0, 0, 0, {"related": 1.0, "new": 0.0, "is_significant": 0.0})
    assert abs(s.base_score - CFG["scoring"]["weight_related"]) < 1e-9


def test_partial_failure_tolerated():
    class FlakyJev:
        def ask(self, state, questions):
            if "Bad" in state:
                from playlist.jev_client import JevError
                raise JevError("boom")
            return {"answers": {"related": 0.5, "new": 0.5, "is_significant": 0.0}, "input_tokens": 1}

    tracks = []
    for name in ("Good", "Bad"):
        tr = Track(id=name, title=name, artist_ids=["a1"], artist_names=["A1"])
        tracks.append(Candidate(track=tr, ties=[]))
    pool = Pool(seed_artist_id="s", seed_artist_name="Seed", candidates=tracks)
    scored, failed, stats = Scorer(FlakyJev(), CFG).score_pool(pool)
    assert len(scored) == 1 and failed == 1
    assert stats["tracks_scored"] == 1 and stats["tracks_failed"] == 1
    assert stats["model"] == CFG["jev"]["model"]
