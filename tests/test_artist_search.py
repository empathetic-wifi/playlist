"""Artist picker: SpotifyClient.search_artists candidate shape and
ordering, and the GET /search Lambda handler contract (200 shape,
empty-q 400, limit handling). All against fakes — no live calls."""
import importlib.util
import json
from pathlib import Path

from playlist.sources.spotify import SpotifyClient, artist_candidate


def raw_artist(id, name, popularity, followers=0, genres=None, images=None):
    return {"id": id, "name": name, "popularity": popularity,
            "followers": {"total": followers}, "genres": genres or [],
            "external_urls": {"spotify": f"https://open.spotify.com/artist/{id}"},
            "images": images if images is not None else [
                {"url": f"https://img/{id}/640", "width": 640, "height": 640},
                {"url": f"https://img/{id}/300", "width": 300, "height": 300},
                {"url": f"https://img/{id}/64", "width": 64, "height": 64}]}


def make_client(items, captured=None):
    client = SpotifyClient(access_token="test-token")

    def fake_get(path, params=None):
        if captured is not None:
            captured.update(params or {})
        return {"artists": {"items": items}}

    client._get = fake_get
    return client


ITEMS = [
    raw_artist("low", "Olivia", 12, followers=300),
    raw_artist("big", "Olivia Dean", 81, followers=2_500_000,
               genres=["uk soul", "pop"]),
    raw_artist("mid", "Olivia Rodrigo", 81, followers=40_000_000,
               genres=["pop"]),
    raw_artist("noimg", "Olivia Noimage", 5, images=[]),
]


# -- candidate shape -------------------------------------------------

def test_candidate_field_shape():
    c = artist_candidate(ITEMS[1])
    assert c == {"id": "big", "name": "Olivia Dean",
                 "image_url": "https://img/big/300",
                 "followers": 2_500_000, "popularity": 81,
                 "genres": ["uk soul", "pop"],
                 "spotify_url": "https://open.spotify.com/artist/big"}


def test_candidate_image_none_when_no_images():
    assert artist_candidate(ITEMS[3])["image_url"] is None


def test_candidate_tolerates_missing_fields():
    c = artist_candidate({"id": "x", "name": "X"})
    assert c == {"id": "x", "name": "X", "image_url": None,
                 "followers": 0, "popularity": 0, "genres": [],
                 "spotify_url": "https://open.spotify.com/artist/x"}


def test_candidate_spotify_url_comes_from_external_urls():
    # A value that differs from the constructed URL proves the
    # payload is sourced from the API's external_urls, not built.
    raw = raw_artist("big", "Olivia Dean", 81)
    raw["external_urls"] = {"spotify": "https://open.spotify.com/artist/big?si=marker"}
    assert artist_candidate(raw)["spotify_url"] == \
        "https://open.spotify.com/artist/big?si=marker"


def test_candidate_spotify_url_falls_back_when_external_urls_absent():
    raw = raw_artist("big", "Olivia Dean", 81)
    del raw["external_urls"]
    assert artist_candidate(raw)["spotify_url"] == \
        "https://open.spotify.com/artist/big"
    raw["external_urls"] = {}
    assert artist_candidate(raw)["spotify_url"] == \
        "https://open.spotify.com/artist/big"


# -- search_artists ----------------------------------------------------

def test_search_artists_orders_by_popularity_desc():
    out = make_client(ITEMS).search_artists("olivia")
    assert [a["id"] for a in out] == ["big", "mid", "low", "noimg"]
    # popularity tie (81) keeps Spotify's relevance order: big before mid
    assert [a["name"] for a in out[:2]] == ["Olivia Dean", "Olivia Rodrigo"]


def test_search_artists_keeps_same_name_artists():
    items = [raw_artist("a1", "Niche", 40), raw_artist("a2", "Niche", 90)]
    out = make_client(items).search_artists("niche")
    assert [a["id"] for a in out] == ["a2", "a1"]  # both, keyed by id


def test_search_artists_respects_limit():
    out = make_client(ITEMS).search_artists("olivia", limit=2)
    assert [a["id"] for a in out] == ["big", "mid"]


def test_search_artists_clamps_limit_to_spotify_ceiling():
    captured = {}
    make_client(ITEMS, captured).search_artists("olivia", limit=500)
    assert captured["limit"] == 10  # Personal-tier search cap (Dec 2026 tier rules)
    assert captured["type"] == "artist"
    assert captured["q"] == "olivia"


def test_search_artists_empty_result():
    assert make_client([]).search_artists("zzzz") == []


# -- handler -----------------------------------------------------------

def load_handler():
    path = Path(__file__).resolve().parent.parent / "lambda" / "search" / "handler.py"
    spec = importlib.util.spec_from_file_location("search_handler", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class FakeSearchSpotify:
    def __init__(self, artists):
        self.artists = artists
        self.calls = []

    def search_artists(self, query, limit=10):
        self.calls.append((query, limit))
        return self.artists[:limit]


CANDIDATES = [
    {"id": "big", "name": "Olivia Dean", "image_url": "https://img/big/300",
     "followers": 2_500_000, "popularity": 81, "genres": ["uk soul", "pop"],
     "spotify_url": "https://open.spotify.com/artist/big"},
    {"id": "a2", "name": "Olivia Dean", "image_url": None,
     "followers": 10, "popularity": 3, "genres": [],
     "spotify_url": "https://open.spotify.com/artist/a2"},
]


def patched_handler(monkeypatch, fake):
    mod = load_handler()
    monkeypatch.setattr(mod, "_make_spotify", lambda: fake)
    return mod


def test_handler_returns_200_with_artists(monkeypatch):
    fake = FakeSearchSpotify(CANDIDATES)
    mod = patched_handler(monkeypatch, fake)
    res = mod.handler({"queryStringParameters": {"q": "olivia dean"}}, None)
    assert res["statusCode"] == 200
    body = json.loads(res["body"])
    assert body == {"artists": CANDIDATES}
    assert fake.calls == [("olivia dean", 10)]  # config default_limit


def test_handler_missing_or_empty_q_is_400(monkeypatch):
    fake = FakeSearchSpotify(CANDIDATES)
    mod = patched_handler(monkeypatch, fake)
    for event in ({}, {"queryStringParameters": None},
                  {"queryStringParameters": {}},
                  {"queryStringParameters": {"q": ""}},
                  {"queryStringParameters": {"q": "   "}}):
        res = mod.handler(event, None)
        assert res["statusCode"] == 400
        assert "error" in json.loads(res["body"])
    assert fake.calls == []  # Spotify never touched


def test_handler_limit_param_and_clamp(monkeypatch):
    fake = FakeSearchSpotify(CANDIDATES)
    mod = patched_handler(monkeypatch, fake)
    res = mod.handler({"queryStringParameters": {"q": "olivia", "limit": "1"}}, None)
    assert res["statusCode"] == 200
    assert json.loads(res["body"]) == {"artists": CANDIDATES[:1]}
    mod.handler({"queryStringParameters": {"q": "olivia", "limit": "999"}}, None)
    assert fake.calls[-1] == ("olivia", 10)  # clamped to config max_limit


def test_handler_non_integer_limit_is_400(monkeypatch):
    fake = FakeSearchSpotify(CANDIDATES)
    mod = patched_handler(monkeypatch, fake)
    res = mod.handler({"queryStringParameters": {"q": "olivia", "limit": "lots"}}, None)
    assert res["statusCode"] == 400
    assert fake.calls == []
