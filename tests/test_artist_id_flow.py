"""Artist-ID flow, end to end: the picker returns candidates keyed
by Spotify ID, POST /universes carries {"artist_id": ...}, the SQS
message threads it to the graph builder, and the builder fetches the
seed by ID (get_artist) — never by name search. The bare-name input
remains as a fallback, and the ID wins when both are present. Pool
cache and playlist registry key off the seed's Spotify ID."""
import importlib.util
import json
import sys
from pathlib import Path

import pytest

from playlist.graph.builder import GraphBuilder
from playlist.graph.cache import LocalPlaylistRegistry, LocalPoolCache
from playlist.models import Pool

ROOT = Path(__file__).resolve().parent.parent


def load_lambda(name):
    path = ROOT / "lambda" / name / "handler.py"
    spec = importlib.util.spec_from_file_location(f"{name}_handler", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def alb(id, name, rdate):
    return {"id": id, "name": name, "release_date": rdate, "album_type": "album"}


def trk(id, title, artists, isrc=""):
    return {"id": id, "name": title,
            "artists": [{"id": a, "name": n} for a, n in artists],
            "track_number": 1, "duration_ms": 200_000, "popularity": 10,
            "external_ids": {"isrc": isrc}}


# -- builder: ID resolution -------------------------------------------

class IdFakeSpotify:
    """Two artists share the name 'Niche'. Name search returns the
    wrong one (lower popularity, listed first); the ID must win."""

    def __init__(self):
        self.artists = {
            "right": {"id": "right", "name": "Niche", "popularity": 90,
                      "followers": {"total": 9000}, "genres": ["uk soul"]},
            "wrong": {"id": "wrong", "name": "Niche", "popularity": 10,
                      "followers": {"total": 5}, "genres": []},
            "pal": {"id": "pal", "name": "Pal", "popularity": 20,
                    "followers": {"total": 100}},
        }
        self.albums = {"right": [alb("ra", "Right Album", "2021-01-01")],
                       "wrong": [alb("wa", "Wrong Album", "2018-01-01")],
                       "pal": [alb("pa", "Pal Album", "2019-01-01")]}
        self.by_album = {
            "ra": [trk("rt1", "Right Song", [("right", "Niche"), ("pal", "Pal")], "R1")],
            "wa": [trk("wt1", "Wrong Song", [("wrong", "Niche")], "W1")],
            "pa": [trk("pt1", "Pal Song", [("pal", "Pal")], "P1")],
        }
        self.get_artist_calls = []
        self.search_artist_calls = []

    def get_artist(self, aid):
        self.get_artist_calls.append(aid)
        return self.artists[aid]

    def artist(self, aid):  # linked-artist stats path
        return self.artists[aid]

    def search_artist(self, name):
        # Name resolution picks the least popular same-name match —
        # the failure mode the picker exists to prevent.
        self.search_artist_calls.append(name)
        matches = [a for a in self.artists.values() if a["name"] == name]
        return min(matches, key=lambda a: a["popularity"]) if matches else None

    def artist_albums(self, aid):
        return self.albums[aid]

    def album_tracks(self, album_id):
        return self.by_album[album_id]

    def tracks(self, ids):
        out = []
        for tracks in self.by_album.values():
            out.extend(t for t in tracks if t["id"] in ids)
        return out


def test_builder_by_id_fetches_by_id_and_never_searches():
    fake = IdFakeSpotify()
    pool = GraphBuilder(spotify=fake).build(artist_id="right")
    assert fake.get_artist_calls == ["right"]
    assert fake.search_artist_calls == []  # no name search anywhere
    assert pool.seed_artist_id == "right"
    assert pool.seed_artist_name == "Niche"  # canonical name from the ID record
    assert [t.id for t in pool.seed_discography] == ["rt1"]
    assert pool.artist_stats["right"] == {"popularity": 90, "followers": 9000}
    assert [c.track.id for c in pool.candidates] == ["pt1"]


def test_builder_id_wins_over_name():
    fake = IdFakeSpotify()
    pool = GraphBuilder(spotify=fake).build("Some Other Name", artist_id="right")
    assert pool.seed_artist_id == "right"
    assert fake.get_artist_calls == ["right"]
    assert fake.search_artist_calls == []


def test_builder_name_fallback_still_resolves():
    fake = IdFakeSpotify()
    pool = GraphBuilder(spotify=fake).build("Pal")
    assert pool.seed_artist_id == "pal"
    assert fake.search_artist_calls == ["Pal"]
    assert fake.get_artist_calls == []


def test_builder_requires_id_or_name():
    fake = IdFakeSpotify()
    with pytest.raises(ValueError):
        GraphBuilder(spotify=fake).build()
    with pytest.raises(ValueError):
        GraphBuilder(spotify=fake).build("")


def test_builder_unknown_id_raises():
    fake = IdFakeSpotify()
    fake.artists.clear()
    with pytest.raises(KeyError):
        GraphBuilder(spotify=fake).build(artist_id="nope")


class ArtistOnlyFakeSpotify(IdFakeSpotify):
    """Duck-typed client without get_artist: builder must fall back
    to .artist() (the pre-existing client method)."""
    get_artist = None

    def artist(self, aid):
        self.get_artist_calls.append(aid)
        return self.artists[aid]


def test_builder_id_via_artist_method_fallback():
    fake = ArtistOnlyFakeSpotify()
    # getattr(spotify, 'get_artist', None) is None here -> uses .artist
    pool = GraphBuilder(spotify=fake).build(artist_id="right")
    assert pool.seed_artist_id == "right"
    assert "right" in fake.get_artist_calls


# -- request handler ----------------------------------------------------

class FakeSQS:
    def __init__(self):
        self.messages = []

    def send_message(self, QueueUrl, MessageBody):
        self.messages.append((QueueUrl, json.loads(MessageBody)))
        return {"MessageId": "m1"}


@pytest.fixture()
def request_handler(monkeypatch):
    mod = load_lambda("request")
    fake = FakeSQS()
    monkeypatch.setattr(mod, "_get_sqs", lambda: fake)
    monkeypatch.setenv("QUEUE_URL", "https://sqs.example/queue")
    mod.fake_sqs = fake
    return mod


def test_request_accepts_artist_id_and_enqueues_it(request_handler):
    res = request_handler.handler(
        {"body": json.dumps({"artist_id": "abc123"})}, None)
    assert res["statusCode"] == 202
    body = json.loads(res["body"])
    assert body["artist_id"] == "abc123"
    (url, msg), = request_handler.fake_sqs.messages
    assert url == "https://sqs.example/queue"
    assert msg["artist_id"] == "abc123"
    assert msg["job_id"] == body["job_id"]
    assert "artist" not in msg


def test_request_carries_both_but_id_present(request_handler):
    res = request_handler.handler(
        {"body": json.dumps({"artist_id": "abc123", "artist": "Niche"})}, None)
    assert res["statusCode"] == 202
    (_, msg), = request_handler.fake_sqs.messages
    assert msg["artist_id"] == "abc123"  # builder gives the ID precedence
    assert msg["artist"] == "Niche"


def test_request_name_only_still_works(request_handler):
    res = request_handler.handler({"body": json.dumps({"artist": "Niche"})}, None)
    assert res["statusCode"] == 202
    (_, msg), = request_handler.fake_sqs.messages
    assert msg["artist"] == "Niche"
    assert "artist_id" not in msg


def test_request_neither_is_400_and_nothing_enqueued(request_handler):
    for payload in ({}, {"artist": ""}, {"artist_id": "  "},
                    {"artist": "", "artist_id": ""}):
        res = request_handler.handler({"body": json.dumps(payload)}, None)
        assert res["statusCode"] == 400
        assert "error" in json.loads(res["body"])
    assert request_handler.fake_sqs.messages == []


def test_request_invalid_json_is_400(request_handler):
    res = request_handler.handler({"body": "{not json"}, None)
    assert res["statusCode"] == 400
    assert request_handler.fake_sqs.messages == []


# -- graph builder handler: SQS threading --------------------------------

class FakeBoto3:
    def __init__(self):
        self.s3_puts = []
        self.lambda_invokes = []
        self.secret_requests = []
        outer = self

        class S3:
            def put_object(self, **kw):
                outer.s3_puts.append(kw)
                return {}

        class Secrets:
            def get_secret_value(self, SecretId):
                outer.secret_requests.append(SecretId)
                # plain-string secrets: the value IS the credential,
                # keyed by the secret name so tests can trace it back
                return {"SecretString": f"value-for-{SecretId}"}

        class Lambda:
            def invoke(self, **kw):
                outer.lambda_invokes.append(kw)
                return {}

        self._clients = {"s3": S3(), "secretsmanager": Secrets(), "lambda": Lambda()}

    def client(self, name, **kw):
        return self._clients[name]


@pytest.fixture()
def gb_handler(monkeypatch):
    boto = FakeBoto3()
    monkeypatch.setitem(sys.modules, "boto3", boto)
    mod = load_lambda("graph_builder")
    calls = {}

    class FakePool:
        seed_artist_id = "abc123"
        seed_artist_name = "Canonical Name"

        def to_dict(self):
            return {"seed_artist_id": self.seed_artist_id}

    class FakeBuilder:
        def __init__(self, **kwargs):
            calls["builder_kwargs"] = kwargs

        def build(self, name, artist_id=None):
            calls["build"] = (name, artist_id)
            return FakePool()

    class FakeClient:
        @classmethod
        def from_env(cls, **kwargs):
            return cls()

        @classmethod
        def from_credentials(cls, **kwargs):
            calls["spotify_credentials"] = kwargs
            return cls()

        def __init__(self, *args, **kwargs):
            self.init_args = args
            self.init_kwargs = kwargs

    import playlist.graph.builder as builder_mod
    import playlist.sources.spotify as spotify_mod
    import playlist.sources.deezer as deezer_mod
    import playlist.sources.musicbrainz as mb_mod
    import playlist.sources.discogs as discogs_mod
    monkeypatch.setattr(builder_mod, "GraphBuilder", FakeBuilder)
    monkeypatch.setattr(spotify_mod, "SpotifyClient", FakeClient)
    monkeypatch.setattr(deezer_mod, "DeezerClient", FakeClient)
    monkeypatch.setattr(mb_mod, "MusicBrainzClient", FakeClient)
    monkeypatch.setattr(discogs_mod, "DiscogsClient", FakeClient)
    monkeypatch.setenv("POOL_BUCKET", "x")
    monkeypatch.setenv("SPOTIFY_CLIENT_SECRET_NAME", "spotify-client-secret-name")
    monkeypatch.setenv("SPOTIFY_REFRESH_TOKEN_NAME", "spotify-refresh-token-name")
    monkeypatch.setenv("DISCOGS_TOKEN_NAME", "discogs-token-name")
    monkeypatch.setenv("SCORER_FUNCTION_NAME", "scorer-fn")
    mod.test_calls = calls
    mod.test_boto = boto
    return mod


def sqs_event(msg):
    return {"Records": [{"body": json.dumps(msg)}]}


def test_graph_builder_handler_threads_artist_id(gb_handler):
    out = gb_handler.handler(sqs_event({"job_id": "j1", "artist_id": "abc123"}), None)
    assert gb_handler.test_calls["build"] == (None, "abc123")
    puts = {p["Key"]: p for p in gb_handler.test_boto.s3_puts}
    put = puts["pools/abc123.json"]  # cache keyed by ID, not name
    # a name-only job carries no run_key, so the builder also starts
    # the run record (status building) keyed by the resolved ID
    run_puts = [k for k in puts if k.startswith("runs/abc123/")]
    assert len(run_puts) == 1
    assert json.loads(puts[run_puts[0]]["Body"])["status"] == "building"
    inv, = gb_handler.test_boto.lambda_invokes
    payload = json.loads(inv["Payload"])
    assert payload["artist_id"] == "abc123"
    assert payload["pool_key"] == "pools/abc123.json"
    assert payload["artist"] == "Canonical Name"
    assert payload["run_key"] == run_puts[0]  # scorer updates the same run record
    assert out["built"][0]["pool_key"] == "pools/abc123.json"


def test_graph_builder_handler_reads_split_secrets(gb_handler):
    """Each credential comes from its own plain-string secret; the
    client ID is not fetched at all — it comes from config."""
    gb_handler.handler(sqs_event({"job_id": "j1", "artist_id": "abc123"}), None)
    assert sorted(gb_handler.test_boto.secret_requests) == [
        "discogs-token-name", "spotify-client-secret-name",
        "spotify-refresh-token-name"]
    creds = gb_handler.test_calls["spotify_credentials"]
    assert creds["client_id"] == "8c86a2598d894f1b8387413d6f22dfb4"  # config.yaml
    assert creds["client_secret"] == "value-for-spotify-client-secret-name"
    assert creds["refresh_token"] == "value-for-spotify-refresh-token-name"
    builder_kwargs = gb_handler.test_calls["builder_kwargs"]
    assert builder_kwargs["discogs"].init_args == ("value-for-discogs-token-name",)


def test_graph_builder_handler_name_fallback(gb_handler):
    gb_handler.handler(sqs_event({"job_id": "j2", "artist": "Some Name"}), None)
    assert gb_handler.test_calls["build"] == ("Some Name", None)


def test_graph_builder_handler_both_prefers_id(gb_handler):
    gb_handler.handler(
        sqs_event({"job_id": "j3", "artist_id": "abc123", "artist": "Niche"}), None)
    assert gb_handler.test_calls["build"] == ("Niche", "abc123")
    # precedence itself is the builder's: see test_builder_id_wins_over_name


# -- cache / registry keying ----------------------------------------------

def test_pool_cache_keyed_by_artist_id(tmp_path):
    pool = Pool(seed_artist_id="abc123", seed_artist_name="Some Name")
    cache = LocalPoolCache(tmp_path, ttl_hours=1)
    path = cache.put(pool)
    assert path.name == "abc123.json"
    assert not (tmp_path / "some-name.json").exists()
    got = cache.get("abc123")
    assert got is not None and got.seed_artist_id == "abc123"
    assert cache.get("Some Name") is None  # never keyed by name


def test_registry_keyed_by_seed_id_from_id_build(tmp_path):
    fake = IdFakeSpotify()
    pool = GraphBuilder(spotify=fake).build(artist_id="right")
    reg = LocalPlaylistRegistry(tmp_path)
    reg.put(pool.seed_artist_id, "pl-right", pool.seed_artist_name)
    assert reg.get("right") == "pl-right"
    assert reg.get("Niche") is None  # keyed by ID, not by name
    assert reg.get("wrong") is None  # same-name artist gets no hit


# -- CLI --------------------------------------------------------------------

def test_cli_build_threads_artist_id(monkeypatch, capsys):
    from playlist import cli
    import playlist.graph.cache as cache_mod

    calls = {}

    class FakeBuilder:
        def build(self, name, artist_id=None):
            calls["build"] = (name, artist_id)
            return Pool(seed_artist_id=artist_id or "name-id",
                        seed_artist_name="Canonical Name")

    class FakeCache:
        def __init__(self, *a, **k):
            pass

        def put(self, pool):
            return Path("pool.json")

    monkeypatch.setattr(cli, "_live_builder", lambda cfg: (FakeBuilder(), None))
    monkeypatch.setattr(cache_mod, "LocalPoolCache", FakeCache)

    assert cli.main(["build", "--artist-id", "abc123"]) == 0
    assert calls["build"] == (None, "abc123")
    assert cli.main(["build", "Some Name"]) == 0
    assert calls["build"] == ("Some Name", None)
    assert cli.main(["build", "Some Name", "--artist-id", "abc123"]) == 0
    assert calls["build"] == ("Some Name", "abc123")


def test_cli_build_requires_name_or_id():
    from playlist import cli
    with pytest.raises(SystemExit):
        cli.main(["build"])
    with pytest.raises(SystemExit):
        cli.main(["run"])
