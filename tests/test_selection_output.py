from playlist.config import load_config
from playlist.models import Pool, Track, Candidate, TieFact, ScoredTrack
from playlist.selection.select import select_top
from playlist.output.playlist import ordered_tracks, create_playlist, description_for, name_for

CFG = load_config()


def scored(id, artist, score, types=("featured",)):
    tr = Track(id=id, title=f"T{id}", artist_ids=[artist], artist_names=[artist])
    cand = Candidate(track=tr, ties=[TieFact(person_id=f"artist:{artist}", person_name=artist,
                                             roles=["X"], link_types=list(types))])
    return ScoredTrack(candidate=cand, final_score=score)


def small_cfg(size=4, cap_pct=0.5, floors=None):
    import copy
    cfg = copy.deepcopy(CFG)
    cfg["playlist"]["size"] = size
    cfg["selection"]["per_artist_cap_pct"] = cap_pct
    cfg["selection"]["per_type_floors"] = floors or {}
    return cfg


def test_per_artist_cap():
    pool = [scored(str(i), "big", 1.0 - i * 0.01) for i in range(4)] + \
           [scored("x", "small", 0.5), scored("y", "tiny", 0.4)]
    out = select_top(pool, small_cfg(size=4, cap_pct=0.5))  # cap = 2 per artist
    artists = [s.candidate.track.artist_ids[0] for s in out]
    assert artists.count("big") == 2
    assert len(out) == 4


def test_per_type_floor_reserves_rare_type():
    pool = [scored(str(i), f"a{i}", 0.9 - i * 0.05) for i in range(3)] + \
           [scored("w", "writer", 0.1, types=("writing",))]
    out = select_top(pool, small_cfg(size=3, cap_pct=1.0, floors={"writing": 1}))
    assert any(s.candidate.track.id == "w" for s in out)


def test_pool_smaller_than_size_ships_all():
    pool = [scored("1", "a", 0.5), scored("2", "b", 0.9)]
    out = select_top(pool, small_cfg(size=100))
    assert [s.candidate.track.id for s in out] == ["2", "1"]


def _pool():
    discog = [Track(id="d2", title="Second", artist_ids=["s"], artist_names=["Seed"],
                    release_date="2021-01-01"),
              Track(id="d1", title="First", artist_ids=["s"], artist_names=["Seed"],
                    release_date="2020-01-01")]
    # discography arrives in release order from the builder; keep that order here
    discog = [discog[1], discog[0]]
    return Pool(seed_artist_id="s", seed_artist_name="Seed", seed_discography=discog)


def test_output_order_scored_first_then_discography_in_release_order():
    pool = _pool()
    sel = [scored("9", "z", 0.9), scored("8", "y", 0.8)]
    tracks = ordered_tracks(sel, pool)
    assert [t.id for t in tracks] == ["9", "8", "d1", "d2"]


class FakeSpotify:
    def __init__(self):
        self.created = None
        self.added = None

    def current_user_id(self):
        return "operator1"

    def create_playlist(self, user_id, name, description, public, collaborative):
        self.created = {"user_id": user_id, "name": name, "description": description,
                        "public": public, "collaborative": collaborative}
        return {"id": "pl123"}

    def add_playlist_items(self, playlist_id, uris):
        self.added = uris


def test_create_playlist_public_noncollaborative_and_return_shape():
    pool = _pool()
    fake = FakeSpotify()
    out = create_playlist(fake, pool, [scored("9", "z", 0.9)], CFG)
    assert out == {"playlist_id": "pl123",
                   "playlist_url": "https://open.spotify.com/playlist/pl123",
                   "track_count": 3,
                   "added_count": 3}
    assert fake.created["public"] is True
    assert fake.created["collaborative"] is False
    assert fake.created["name"] == "seed is so niche 🪐"
    assert fake.created["description"] == \
        "the first 1 are the universe; the rest is the full discography."
    assert len(fake.created["description"]) <= 300


def test_unplayable_tracks_skipped_explicit_kept():
    pool = _pool()
    dead = scored("dead", "z", 0.9)
    dead.candidate.track.is_playable = False
    exp = scored("exp", "y", 0.8)
    exp.candidate.track.explicit = True
    fake = FakeSpotify()
    out = create_playlist(fake, pool, [dead, exp], CFG)
    assert "spotify:track:dead" not in fake.added
    assert "spotify:track:exp" in fake.added
    assert out["track_count"] == 3  # exp + 2 discography
    assert out["added_count"] == 3
