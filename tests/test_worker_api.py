"""Worker Lambda handler: the three routes and the async build
invocation, with the store / clients / self-invocation substituted
(no boto3, no network). Every response must carry the configured
CORS origin — the API is Lambda-proxy integrated, so the header
comes from the code (playlist.responses), not the gateway."""
import importlib.util
import json
from pathlib import Path

from playlist.config import load_config
from playlist.runs import _BaseStore, new_job

ROOT = Path(__file__).resolve().parent.parent
ORIGIN = load_config()["api"]["cors_allow_origin"]


def _load_handler():
    path = ROOT / "lambda" / "worker" / "handler.py"
    spec = importlib.util.spec_from_file_location("worker_handler", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class DictStore(_BaseStore):
    def __init__(self):
        self.data = {}

    def _read_json(self, key):
        raw = self.data.get(key)
        return json.loads(raw) if raw else None

    def _write_json(self, key, data):
        self.data[key] = json.dumps(data)


class FakeWikidata:
    def search_entities(self, name, limit=10):
        return [{"id": "Q56733980", "label": "Steve Lacy",
                 "description": "American singer, musician and record producer"},
                {"id": "Q99999999", "label": "Steve Lacy",
                 "description": "American college sports coach"}]

    def get_entities(self, qids):
        return {"Q56733980": {"claims": {
                    "P1902": [{"mainsnak": {"datavalue": {"value": "57vWImR43h4CaDao012Ofp"}}}],
                    "P434": [{"mainsnak": {"datavalue": {"value": "b29020d6-5dbf-4c99-b16f-c009f8a712ff"}}}]}},
                "Q99999999": {"claims": {}}}


class FakeMusicBrainz:
    def search_artists(self, name, limit=10):
        return [{"id": "b29020d6-5dbf-4c99-b16f-c009f8a712ff",
                 "name": "Steve Lacy", "score": 85, "type": "Person",
                 "life-span": {"begin": "1998-05-23"}}]

    def artist_full(self, mbid):
        return {"relations": [
            {"url": {"resource": "https://open.spotify.com/artist/57vWImR43h4CaDao012Ofp"}}]}


class FakeDeezer:
    def search_artists(self, name, limit=25):
        return [{"id": 777, "name": "Steve Lacy", "nb_fan": 900000,
                 "nb_album": 4},
                {"id": 778, "name": "Tyler, The Creator",
                 "nb_fan": 9000000, "nb_album": 9},
                {"id": 779, "name": "Steve Lacy", "nb_fan": 25,
                 "nb_album": 0}]


def _wired(monkeypatch):
    handler = _load_handler()
    store = DictStore()
    invoked = []
    monkeypatch.setattr(handler, "_store", lambda: store)
    monkeypatch.setattr(handler, "_source_clients",
                        lambda cfg: {"wikidata": FakeWikidata(),
                                     "musicbrainz": FakeMusicBrainz(),
                                     "deezer": FakeDeezer(),
                                     "statsfm": object()})
    monkeypatch.setattr(handler, "_invoke_self",
                        lambda job_id, bundle: invoked.append((job_id, bundle)))
    return handler, store, invoked


def _api_event(method, path, **kw):
    event = {"requestContext": {"http": {"method": method, "path": path}},
             "httpMethod": method, "path": path}
    event.update(kw)
    return event


def test_search_returns_candidates_with_cors(monkeypatch):
    handler, _store_, _inv = _wired(monkeypatch)
    res = handler.handler(_api_event("GET", "/search",
                                     queryStringParameters={"q": "Steve Lacy"}))
    assert res["statusCode"] == 200
    assert res["headers"]["Access-Control-Allow-Origin"] == ORIGIN
    body = json.loads(res["body"])
    # Exactly the ID-carrying subset: the coach namesake carries
    # no music-source ID and is not a candidate.
    assert [c["qid"] for c in body["candidates"]] == ["Q56733980"]
    assert body["candidates"][0]["spotify_id"] == "57vWImR43h4CaDao012Ofp"


def test_search_requires_q(monkeypatch):
    handler, _s, _i = _wired(monkeypatch)
    res = handler.handler(_api_event("GET", "/search", queryStringParameters={}))
    assert res["statusCode"] == 400
    assert res["headers"]["Access-Control-Allow-Origin"] == ORIGIN


def test_search_deezer_returns_netted_candidates(monkeypatch):
    handler, _store_, _inv = _wired(monkeypatch)
    res = handler.handler(_api_event("GET", "/search/deezer",
                                     queryStringParameters={"q": "Steve Lacy"}))
    assert res["statusCode"] == 200
    assert res["headers"]["Access-Control-Allow-Origin"] == ORIGIN
    body = json.loads(res["body"])
    # The filler (Tyler) is not a name match and the shell
    # duplicate loses the fan dedup: exactly the artist remains,
    # in the Deezer payload shape.
    assert body["candidates"] == [{"name": "Steve Lacy", "deezer_id": 777,
                                   "nb_fan": 900000, "nb_album": 4}]


def test_search_deezer_requires_q(monkeypatch):
    handler, _s, _i = _wired(monkeypatch)
    res = handler.handler(_api_event("GET", "/search/deezer",
                                     queryStringParameters={}))
    assert res["statusCode"] == 400


def test_create_list_accepts_deezer_bundle(monkeypatch):
    handler, store, invoked = _wired(monkeypatch)
    bundle = {"name": "Tenci", "deezer_id": 555, "nb_fan": 45000}
    res = handler.handler(_api_event("POST", "/lists",
                                     body=json.dumps(bundle)))
    assert res["statusCode"] == 202
    job_id = json.loads(res["body"])["job_id"]
    assert invoked and invoked[0][1]["deezer_id"] == 555
    assert invoked[0][1]["name"] == "Tenci"
    assert store.read_job(f"jobs/{job_id}.json")["status"] == "queued"


def test_create_list_202_creates_job_and_invokes(monkeypatch):
    handler, store, invoked = _wired(monkeypatch)
    bundle = {"qid": "Q56733980", "mbid": "b29020d6-5dbf-4c99-b16f-c009f8a712ff",
              "spotify_id": "57vWImR43h4CaDao012Ofp", "name": "Steve Lacy"}
    res = handler.handler(_api_event("POST", "/lists",
                                     body=json.dumps(bundle)))
    assert res["statusCode"] == 202
    assert res["headers"]["Access-Control-Allow-Origin"] == ORIGIN
    job_id = json.loads(res["body"])["job_id"]
    assert invoked and invoked[0][0] == job_id and invoked[0][1]["name"] == "Steve Lacy"
    record = store.read_job(f"jobs/{job_id}.json")
    assert record["status"] == "queued"
    assert record["seed"]["spotify_id"] == "57vWImR43h4CaDao012Ofp"


def test_create_list_rejects_empty_pick(monkeypatch):
    handler, _s, _i = _wired(monkeypatch)
    res = handler.handler(_api_event("POST", "/lists", body=json.dumps({})))
    assert res["statusCode"] == 400


def test_get_list_roundtrip_and_404(monkeypatch):
    handler, store, _i = _wired(monkeypatch)
    key, record = new_job("abc123", {"name": "Seed", "spotify_id": "s1"})
    record["status"] = "done"
    record["stage"] = "done"
    record["pool_size"] = 3
    record["tracks"] = []
    store.write_job(key, record)
    res = handler.handler(_api_event("GET", "/lists/abc123",
                                     pathParameters={"job_id": "abc123"}))
    assert res["statusCode"] == 200
    body = json.loads(res["body"])
    assert body["status"] == "done" and body["pool_size"] == 3
    res = handler.handler(_api_event("GET", "/lists/nope",
                                     pathParameters={"job_id": "nope"}))
    assert res["statusCode"] == 404
    assert res["headers"]["Access-Control-Allow-Origin"] == ORIGIN


def test_async_invocation_runs_the_build(monkeypatch):
    from tests.test_builder import (FakeMusicBrainz as BuilderMB,
                                    FakeStatsFm, FakeWikidata as BuilderWD)
    handler, store, _i = _wired(monkeypatch)
    # The client dict keeps production's shape — including the
    # "deezer" client the search leg added — so this test covers the
    # handler -> run_list_job wiring as deployed, not a trimmed copy
    # of it (the deezer key is what broke every build in prod).
    monkeypatch.setattr(handler, "_source_clients",
                        lambda cfg: {"wikidata": BuilderWD(),
                                     "musicbrainz": BuilderMB(),
                                     "deezer": FakeDeezer(),
                                     "statsfm": FakeStatsFm()})

    class FakeJev:
        def ask(self, state, questions):
            return {"answers": {"related": 0.5, "new": 0.5,
                                "is_significant": 0.0}}

    monkeypatch.setattr(handler, "_jev", lambda cfg: FakeJev())
    from tests.test_builder import BUNDLE
    key, record = new_job("job42", BUNDLE)
    store.write_job(key, record)
    out = handler.handler({"job_id": "job42", "bundle": BUNDLE})
    assert out == {"ok": True}
    assert store.read_job(key)["status"] == "done"
