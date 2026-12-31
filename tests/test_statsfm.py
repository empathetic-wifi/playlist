"""stats.fm client: response shapes, Spotify-ID matching, parallel
top-track fetching, call counting. HTTP is faked at the module's
get_json seam — no network."""
import playlist.sources.statsfm as sf


def _client(monkeypatch, handler):
    monkeypatch.setattr(sf, "get_json", handler)
    return sf.StatsFmClient(user_agent="test")


def test_search_artists_shape(monkeypatch):
    def fake(url, params=None, headers=None):
        assert url == sf.API + "/search"
        assert params["type"] == "artist"
        return {"items": {"artists": [
            {"id": 1, "name": "Steve Lacy",
             "externalIds": {"spotify": ["57vWImR43h4CaDao012Ofp"]}}]}}
    c = _client(monkeypatch, fake)
    out = c.search_artists("Steve Lacy")
    assert out[0]["name"] == "Steve Lacy"
    assert sf.StatsFmClient.spotify_ids_of(out[0]) == ["57vWImR43h4CaDao012Ofp"]
    assert c.calls == 1


def test_artist_and_top_tracks_shapes(monkeypatch):
    def fake(url, params=None, headers=None):
        if url.endswith("/artists/7"):
            return {"item": {"id": 7, "name": "A", "followers": 123,
                             "spotifyPopularity": 55}}
        if url.endswith("/artists/7/tracks"):
            assert params["limit"] == 10
            return {"items": [{"id": 9, "name": "T", "isrc": "X1",
                               "spotifyPopularity": 40,
                               "externalIds": {"spotify": ["tid"]}}]}
        raise AssertionError(url)
    c = _client(monkeypatch, fake)
    assert c.artist(7)["followers"] == 123
    tracks = c.top_tracks(7, 10)
    assert tracks[0]["externalIds"]["spotify"] == ["tid"]
    assert c.calls == 2


def test_top_tracks_parallel_and_failure_is_empty(monkeypatch):
    def fake(url, params=None, headers=None):
        if "/artists/2/" in url:
            raise RuntimeError("boom")
        return {"items": [{"id": 1, "name": "T"}]}
    c = _client(monkeypatch, fake)
    out = c.top_tracks_parallel([1, 2, 3], limit=5)
    assert len(out[1]) == 1 and out[2] == [] and len(out[3]) == 1
    assert c.calls == 3


def test_match_by_spotify_and_exact_name():
    cands = [{"id": 1, "name": "Steve Lacy",
              "externalIds": {"spotify": ["aaa"]}},
             {"id": 2, "name": "Steve Lacy",
              "externalIds": {"spotify": ["bbb"]}}]
    assert sf.StatsFmClient.match_by_spotify(cands, {"bbb"})["id"] == 2
    assert sf.StatsFmClient.match_by_spotify(cands, {"zzz"}) is None
    assert sf.StatsFmClient.match_exact_name(cands, "steve lacy")["id"] == 1
    assert sf.StatsFmClient.match_exact_name(cands, "Other") is None
