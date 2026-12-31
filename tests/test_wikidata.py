"""Wikidata client: batch limits (50 per request), identity claim
parsing, and the SPARQL MBID -> Spotify ID crosswalk. HTTP is
faked at the module's get_json seam."""
import playlist.sources.wikidata as wd


def _client(monkeypatch, handler):
    monkeypatch.setattr(wd, "get_json", handler)
    return wd.WikidataClient(user_agent="test", rate_limit_per_sec=1000)


def test_get_entities_chunks_at_50(monkeypatch):
    seen = []
    def fake(url, params=None, headers=None, limiter=None):
        ids = params["ids"].split("|")
        seen.append(len(ids))
        return {"entities": {q: {} for q in ids}}
    c = _client(monkeypatch, fake)
    out = c.get_entities([f"Q{i}" for i in range(120)])
    assert seen == [50, 50, 20]
    assert len(out) == 120
    assert c.calls == 3


def test_parse_identity():
    entity = {"claims": {
        "P1902": [{"mainsnak": {"datavalue": {"value": "57vWImR43h4CaDao012Ofp"}}}],
        "P434": [{"mainsnak": {"datavalue": {"value": "b29020d6-5dbf-4c99-b16f-c009f8a712ff"}}}],
        "P569": [{"mainsnak": {"datavalue": {"value": {"time": "+1998-05-23T00:00:00Z"}}}}],
        "P463": [{"mainsnak": {"datavalue": {"value": {"id": "Q1358805"}}}}],
    }}
    ident = wd.parse_identity(entity)
    assert ident["spotify_artist_ids"] == ["57vWImR43h4CaDao012Ofp"]
    assert ident["mbid"] == "b29020d6-5dbf-4c99-b16f-c009f8a712ff"
    assert ident["born"] == 1998 and ident["died"] is None
    assert ident["member_of"] == ["Q1358805"]


def test_crosswalk_sparql_batches_and_parses(monkeypatch):
    queries = []
    def fake(url, params=None, headers=None, limiter=None):
        assert url == wd.SPARQL_API
        queries.append(params["query"])
        return {"results": {"bindings": [
            {"mbid": {"value": "m1"}, "item": {"value": "http://www.wikidata.org/entity/Q1"},
             "spotify": {"value": "s1"}},
            {"mbid": {"value": "m2"}, "item": {"value": "http://www.wikidata.org/entity/Q2"}},
        ]}}
    c = _client(monkeypatch, fake)
    out = c.spotify_ids_for_mbids([f"m{i}" for i in range(60)])
    assert len(queries) == 2  # 50 + 10
    assert out["m1"] == {"qid": "Q1", "spotify_id": "s1"}
    assert out["m2"] == {"qid": "Q2", "spotify_id": None}


def test_429_is_retried_with_backoff(monkeypatch):
    from playlist.sources.http import RateLimitError
    attempts = {"n": 0}
    waits = []
    def fake(url, params=None, headers=None, limiter=None):
        attempts["n"] += 1
        if attempts["n"] == 1:
            raise RateLimitError("429", retry_after=3)
        return {"search": []}
    monkeypatch.setattr(wd, "get_json", fake)
    c = wd.WikidataClient(user_agent="test", rate_limit_per_sec=1000,
                          sleep=waits.append)
    assert c.search_entities("X") == []
    assert attempts["n"] == 2 and waits == [3]  # Retry-After honoured
    assert c.calls == 2


def test_spotify_ids_from_url_rels():
    ent = {"relations": [
        {"type": "official homepage", "url": {"resource": "https://example.com"}},
        {"url": {"resource": "https://open.spotify.com/artist/57vWImR43h4CaDao012Ofp"}},
    ]}
    assert wd.spotify_ids_from_url_rels(ent) == ["57vWImR43h4CaDao012Ofp"]
