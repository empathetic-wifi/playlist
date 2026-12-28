"""Spotify attribution link-backs: track_from_spotify carries the
track's and album's Spotify URLs (from the API's external_urls,
with a constructed fallback), the Track model round-trips them,
and ranked_tracks surfaces both for the frontend's bubbles."""
from playlist.models import Candidate, ScoredTrack, Track
from playlist.runs import ranked_tracks
from playlist.sources.spotify import track_from_spotify


def full_track():
    return {
        "id": "trk1", "name": "Song One",
        "artists": [{"id": "a1", "name": "Artist One"}],
        "track_number": 3, "duration_ms": 200_000, "explicit": False,
        "is_playable": True, "popularity": 42,
        "external_ids": {"isrc": "ISRC1"},
        "external_urls": {"spotify": "https://open.spotify.com/track/trk1?si=m"},
        "album": {
            "id": "alb1", "name": "Album One", "album_type": "album",
            "release_date": "2024-01-01",
            "images": [{"url": "https://img/alb1/300", "width": 300, "height": 300}],
            "external_urls": {"spotify": "https://open.spotify.com/album/alb1?si=m"},
        },
    }


def test_track_urls_come_from_external_urls():
    # ?si= markers differ from the constructed URLs, proving the
    # values are sourced from external_urls rather than built.
    d = track_from_spotify(full_track())
    assert d["spotify_url"] == "https://open.spotify.com/track/trk1?si=m"
    assert d["album_url"] == "https://open.spotify.com/album/alb1?si=m"


def test_track_urls_from_separate_album_object():
    t = full_track()
    alb = t.pop("album")
    d = track_from_spotify(t, alb)
    assert d["spotify_url"] == "https://open.spotify.com/track/trk1?si=m"
    assert d["album_url"] == "https://open.spotify.com/album/alb1?si=m"


def test_simplified_album_track_hydration_falls_back():
    # The builder hydrates from simplified album-track listings:
    # no external_urls, no external_ids, no popularity — and the
    # album object passed alongside may lack external_urls too.
    simplified = {
        "id": "trk2", "name": "Song Two",
        "artists": [{"id": "a1", "name": "Artist One"}],
        "track_number": 1, "duration_ms": 180_000, "explicit": True,
        "is_playable": True,
    }
    album = {
        "id": "alb2", "name": "Album Two", "album_type": "single",
        "release_date": "2023-05-05",
        "images": [{"url": "https://img/alb2/300", "width": 300, "height": 300}],
    }
    track = Track.from_dict(track_from_spotify(simplified, album))
    assert track.spotify_url == "https://open.spotify.com/track/trk2"
    assert track.album_url == "https://open.spotify.com/album/alb2"
    assert track.isrc == "" and track.popularity is None


def test_track_model_round_trips_urls_and_defaults_empty():
    track = Track.from_dict(track_from_spotify(full_track()))
    again = Track.from_dict(track.to_dict())
    assert again.spotify_url == track.spotify_url
    assert again.album_url == track.album_url
    legacy = Track.from_dict({"id": "old", "title": "Old"})
    assert legacy.spotify_url == "" and legacy.album_url == ""


def test_ranked_tracks_carries_both_urls():
    track = Track.from_dict(track_from_spotify(full_track()))
    out = ranked_tracks([ScoredTrack(candidate=Candidate(track=track))])
    assert out[0]["spotify_url"] == "https://open.spotify.com/track/trk1?si=m"
    assert out[0]["album_url"] == "https://open.spotify.com/album/alb1?si=m"
