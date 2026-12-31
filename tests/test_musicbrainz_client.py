"""MusicBrainz client: full inc bundle on lookups, browse paging
at limit=100, 503 retry with backoff, call counting. HTTP is faked
at the module's get_json seam."""
import playlist.sources.musicbrainz as mb
from playlist.sources.http import SourceError


def _client(monkeypatch, handler):
    monkeypatch.setattr(mb, "get_json", handler)
    return mb.MusicBrainzClient(user_agent="test", rate_limit_per_sec=1000,
                                sleep=lambda s: None)


def test_artist_full_uses_full_inc_bundle(monkeypatch):
    seen = {}
    def fake(url, params=None, headers=None, limiter=None):
        seen.update(params)
        return {"id": "m1", "relations": []}
    c = _client(monkeypatch, fake)
    c.artist_full("m1")
    assert seen["inc"] == "artist-rels+recording-rels+work-rels+url-rels"
    assert c.calls == 1


def test_artist_recordings_browses_at_100_and_pages(monkeypatch):
    offsets = []
    def fake(url, params=None, headers=None, limiter=None):
        offsets.append(params["offset"])
        assert params["limit"] == 100
        assert params["inc"] == "artist-credits+artist-rels+recording-rels+work-rels"
        start = params["offset"]
        batch = [{"id": f"r{i}"} for i in range(start, min(start + 100, 150))]
        return {"recordings": batch, "recording-count": 150}
    c = _client(monkeypatch, fake)
    out = c.artist_recordings("m1")
    assert len(out) == 150 and offsets == [0, 100]
    assert c.calls == 2


def test_503_is_retried_and_counted(monkeypatch):
    attempts = {"n": 0}
    def fake(url, params=None, headers=None, limiter=None):
        attempts["n"] += 1
        if attempts["n"] == 1:
            raise SourceError("GET x -> HTTP 503: busy")
        return {"artists": []}
    c = _client(monkeypatch, fake)
    assert c.search_artists("X") == []
    assert attempts["n"] == 2 and c.calls == 2


def test_non_503_error_is_not_retried(monkeypatch):
    def fake(url, params=None, headers=None, limiter=None):
        raise SourceError("GET x -> HTTP 404: no")
    c = _client(monkeypatch, fake)
    try:
        c.search_artists("X")
        raise AssertionError("should have raised")
    except SourceError:
        pass
    assert c.calls == 1
