"""CORS on actual Lambda responses: the API uses Lambda proxy
integration, so API Gateway's CORS configuration (tests/test_cors.py)
only answers the OPTIONS preflight — the Access-Control-Allow-Origin
header on real responses must come from the Lambdas themselves.
Every API handler (search, request, status) builds its responses
through playlist.responses.respond; these tests assert the header
is present, with the config value, on success AND error paths."""
import importlib.util
import json
from pathlib import Path

from playlist.config import load_config
from playlist.responses import respond
from playlist.runs import LocalRunStore, new_run

ROOT = Path(__file__).resolve().parent.parent
ORIGIN = load_config()["api"]["cors_allow_origin"]


def load_lambda(name):
    path = ROOT / "lambda" / name / "handler.py"
    spec = importlib.util.spec_from_file_location(f"cors_{name}_handler", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def assert_cors(res, status):
    assert res["statusCode"] == status
    assert res["headers"]["Access-Control-Allow-Origin"] == ORIGIN
    assert res["headers"]["Content-Type"] == "application/json"


# -- the shared helper -------------------------------------------------

def test_respond_carries_cors_header():
    res = respond(200, {"ok": True})
    assert_cors(res, 200)
    assert json.loads(res["body"]) == {"ok": True}


# -- search --------------------------------------------------------------

class FakeSearchSpotify:
    def search_artists(self, query, limit=10):
        return [{"id": "big", "name": "Olivia Dean"}]


def test_search_success_and_errors_carry_cors(monkeypatch):
    mod = load_lambda("search")
    monkeypatch.setattr(mod, "_make_spotify", lambda: FakeSearchSpotify())
    assert_cors(mod.handler({"queryStringParameters": {"q": "olivia"}}, None), 200)
    assert_cors(mod.handler({"queryStringParameters": {}}, None), 400)
    assert_cors(mod.handler(
        {"queryStringParameters": {"q": "olivia", "limit": "lots"}}, None), 400)


# -- request -------------------------------------------------------------

class FakeSQS:
    def send_message(self, QueueUrl, MessageBody):
        return {"MessageId": "m1"}


def test_request_success_and_errors_carry_cors(monkeypatch):
    mod = load_lambda("request")
    monkeypatch.setattr(mod, "_get_sqs", lambda: FakeSQS())
    monkeypatch.setenv("QUEUE_URL", "https://sqs.example/queue")
    assert_cors(mod.handler({"body": json.dumps({"artist_id": "abc123"})}, None), 202)
    assert_cors(mod.handler({"body": "{not json"}, None), 400)
    assert_cors(mod.handler({"body": json.dumps({})}, None), 400)


# -- status --------------------------------------------------------------

def test_status_success_and_errors_carry_cors(tmp_path, monkeypatch):
    mod = load_lambda("status")
    store = LocalRunStore(tmp_path)
    key, record = new_run("a1", job_id="j1")
    record["status"] = "scoring"
    store.write_run(key, record)
    monkeypatch.setattr(mod, "_make_store", lambda: store)
    assert_cors(mod.handler({"pathParameters": {"artist_id": "a1"}}, None), 200)
    assert_cors(mod.handler({"pathParameters": {"artist_id": "ghost"}}, None), 404)
    assert_cors(mod.handler({"pathParameters": {}}, None), 400)
