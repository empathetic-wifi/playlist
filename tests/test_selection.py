"""Selection: list size, per-artist cap, per-type floors — over
already-scored tracks (the arithmetic itself is tested in
test_scoring / test_popularity)."""
import copy

from playlist.config import load_config
from playlist.models import Candidate, ScoredTrack, TieFact, Track
from playlist.selection.select import select_top

CFG = load_config()


def scored(tid, artist, final, link_types=()):
    cand = Candidate(
        track=Track(id=tid, title=tid, artist_ids=[artist], artist_names=[artist]),
        ties=[TieFact(person_id=artist, person_name=artist, link_types=list(link_types))]
        if link_types else [])
    return ScoredTrack(candidate=cand, related=final, new=0.0, significance=0.0,
                       base_score=final, popularity_penalty=0.0,
                       significance_override=False, final_score=final)


def test_size_limit_and_order():
    cfg = copy.deepcopy(CFG)
    cfg["list"]["size"] = 3
    cfg["selection"]["per_type_floors"] = {}
    pool = [scored(f"t{i}", f"a{i}", 1.0 - i * 0.1) for i in range(6)]
    out = select_top(pool, cfg)
    assert [s.candidate.track.id for s in out] == ["t0", "t1", "t2"]


def test_per_artist_cap():
    cfg = copy.deepcopy(CFG)
    cfg["list"]["size"] = 5
    cfg["selection"]["per_type_floors"] = {}
    pool = [scored(f"s{i}", "same", 1.0 - i * 0.01) for i in range(5)]
    pool += [scored(f"o{i}", f"other{i}", 0.5) for i in range(5)]
    out = select_top(pool, cfg)
    same = [s for s in out if s.candidate.track.artist_ids[0] == "same"]
    assert len(same) == 1  # cap = ceil(10% of list size 5) = 1
    assert len(out) == 5


def test_floors_reserve_before_open_fill():
    cfg = copy.deepcopy(CFG)
    cfg["list"]["size"] = 4
    cfg["selection"]["per_type_floors"] = {"writing": 1}
    cfg["selection"]["per_artist_cap_pct"] = 1.0
    pool = [scored(f"t{i}", f"a{i}", 0.9 - i * 0.1) for i in range(4)]
    pool.append(scored("w1", "aw", 0.1, link_types=("writing",)))
    out = select_top(pool, cfg)
    assert len(out) == 4
    assert "w1" in [s.candidate.track.id for s in out]
