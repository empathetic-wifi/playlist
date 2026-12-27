"""Canonical, additive-only playlists: one playlist per seed artist,
tracked in the registry; re-runs append net-new tracks only."""
import pytest

from playlist.config import load_config
from playlist.graph.cache import LocalPlaylistRegistry
from playlist.models import Pool, Track, Candidate, TieFact, ScoredTrack
from playlist.output.playlist import create_playlist, name_for, description_for
from playlist.sources.http import SourceError

CFG = load_config()


def scored(id, artist, score):
    tr = Track(id=id, title=f"T{id}", artist_ids=[artist], artist_names=[artist])
    cand = Candidate(track=tr, ties=[TieFact(person_id=f"artist:{artist}", person_name=artist,
                                             roles=["X"], link_types=["featured"])])
    return ScoredTrack(candidate=cand, final_score=score)


def pool():
    discog = [Track(id="d1", title="First", artist_ids=["s"], artist_names=["Olivia Dean"],
                    release_date="2020-01-01"),
              Track(id="d2", title="Second", artist_ids=["s"], artist_names=["Olivia Dean"],
                    release_date="2021-01-01")]
    return Pool(seed_artist_id="s", seed_artist_name="Olivia Dean", seed_discography=discog)


class StatefulSpotify:
    """In-memory Spotify: playlists are id -> ordered track id list."""

    def __init__(self):
        self.playlists = {}
        self.created = []
        self._n = 0

    def current_user_id(self):
        return "operator1"

    def create_playlist(self, user_id, name, description, public, collaborative):
        self._n += 1
        pid = f"pl{self._n}"
        self.playlists[pid] = []
        self.created.append({"id": pid, "name": name, "description": description,
                             "public": public, "collaborative": collaborative})
        return {"id": pid}

    def playlist_items(self, playlist_id):
        if playlist_id not in self.playlists:
            raise SourceError(f"GET /playlists/{playlist_id}/items -> HTTP 404")
        return list(self.playlists[playlist_id])

    def add_playlist_items(self, playlist_id, uris):
        self.playlists[playlist_id].extend(u.rsplit(":", 1)[1] for u in uris)


@pytest.fixture
def registry(tmp_path):
    return LocalPlaylistRegistry(tmp_path)


def test_first_run_creates_and_registers(registry):
    fake = StatefulSpotify()
    out = create_playlist(fake, pool(), [scored("9", "z", 0.9)], CFG, registry=registry)
    assert out == {"playlist_id": "pl1",
                   "playlist_url": "https://open.spotify.com/playlist/pl1",
                   "track_count": 3, "added_count": 3}
    assert fake.playlists["pl1"] == ["9", "d1", "d2"]
    assert registry.get("s") == "pl1"
    assert fake.created[0]["name"] == "olivia dean is so niche 🪐"


def test_second_run_adds_only_net_new_and_removes_nothing(registry):
    fake = StatefulSpotify()
    p = pool()
    create_playlist(fake, p, [scored("9", "z", 0.9)], CFG, registry=registry)
    # second run: a new qualifying track "10" outranks "9"; intended order
    # is [10, 9, d1, d2], but only the net-new track is appended.
    out = create_playlist(fake, p, [scored("10", "w", 0.95), scored("9", "z", 0.9)],
                          CFG, registry=registry)
    assert out["playlist_id"] == "pl1"
    assert out["added_count"] == 1
    assert out["track_count"] == 4
    assert fake.playlists["pl1"] == ["9", "d1", "d2", "10"]  # nothing removed or reordered
    assert len(fake.created) == 1  # no new playlist was created


def test_second_run_fully_up_to_date_adds_zero(registry):
    fake = StatefulSpotify()
    p = pool()
    sel = [scored("9", "z", 0.9)]
    create_playlist(fake, p, sel, CFG, registry=registry)
    out = create_playlist(fake, p, sel, CFG, registry=registry)
    assert out["added_count"] == 0
    assert out["track_count"] == 3
    assert fake.playlists["pl1"] == ["9", "d1", "d2"]


def test_registry_hit_with_deleted_playlist_recreates(registry):
    fake = StatefulSpotify()
    p = pool()
    create_playlist(fake, p, [scored("9", "z", 0.9)], CFG, registry=registry)
    del fake.playlists["pl1"]  # deleted on Spotify; registry still points at it
    out = create_playlist(fake, p, [scored("9", "z", 0.9)], CFG, registry=registry)
    assert out["playlist_id"] == "pl2"
    assert out["added_count"] == 3
    assert out["track_count"] == 3
    assert fake.playlists["pl2"] == ["9", "d1", "d2"]
    assert registry.get("s") == "pl2"  # registry updated to the fresh playlist


def test_name_lowercases_artist_and_appends_emoji():
    assert name_for(pool(), CFG) == "olivia dean is so niche 🪐"


def test_description_is_only_the_split_marker():
    text = description_for(pool(), CFG, selected_count=100)
    assert text == "the first 100 are the universe; the rest is the full discography."
    assert len(text) <= 300
