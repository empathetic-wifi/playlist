"""Personal-tier Spotify fixes (Dec 27, 2026 live failure):

1. GET /artists/{id}/albums caps limit at 10 on the Personal tier
   (Spotify's Personal-tier OpenAPI schema) — the client sent its
   configured page_size of 50 and got a hard HTTP 400, which wedged
   the Olivia Dean build in an SQS retry loop.
2. SourceError from get_json now carries a bounded snippet of the
   provider's error body, so the next failure is diagnosable from
   logs alone.
3. The graph builder marks its run record "failed" before
   re-raising, so the status endpoint stops reporting "queued"
   forever for a build that already blew up.
"""
import importlib.util
import io
import json
import sys
import urllib.error
import urllib.request
from pathlib import Path
from types import SimpleNamespace

import pytest

from playlist.runs import S3RunStore, new_run
from playlist.sources import spotify as spotify_mod
from playlist.sources.http import SourceError, get_json
from playlist.sources.spotify import ARTIST_ALBUMS_PAGE_SIZE_MAX, SpotifyClient

ROOT = Path(__file__).resolve().parent.parent


def load_lambda(name):
    path = ROOT / "lambda" / name / "handler.py"
    spec = importlib.util.spec_from_file_location(f"lambda_{name}", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


# -- 1. artist_albums page size -------------------------------------

def _paging_spotify(monkeypatch, pages):
    """A SpotifyClient whose get_json serves `pages` in order and
    records every (url, params) call."""
    calls = []
    queue = list(pages)

    def fake_get_json(url, params=None, headers=None, **kw):
        calls.append((url, dict(params or {})))
        return queue.pop(0)

    monkeypatch.setattr(spotify_mod, "get_json", fake_get_json)
    return SpotifyClient("token", page_size=50), calls


def test_artist_albums_pages_at_personal_tier_cap(monkeypatch):
    client, calls = _paging_spotify(monkeypatch, [
        {"items": [{"id": f"a{i}"} for i in range(10)], "next": "more"},
        {"items": [{"id": "a10"}], "next": None},
    ])
    albums = client.artist_albums("artist1")
    assert [a["id"] for a in albums] == [f"a{i}" for i in range(10)] + ["a10"]
    assert calls, "expected at least one page call"
    for url, params in calls:
        assert "/artists/artist1/albums" in url
        assert params["limit"] == ARTIST_ALBUMS_PAGE_SIZE_MAX == 10
        assert params["include_groups"] == "album,single,compilation,appears_on"
    assert calls[1][1]["offset"] == 10  # paging still walks the full list


def test_album_tracks_keeps_configured_page_size(monkeypatch):
    # /albums/{id}/tracks allows 50 on Personal — the cap is specific
    # to the artist-albums endpoint and must not leak into other calls.
    client, calls = _paging_spotify(monkeypatch, [
        {"items": [{"id": "t1"}], "next": None},
    ])
    client.album_tracks("album1")
    assert calls[0][1]["limit"] == 50


# -- 2. SourceError carries the provider body ------------------------

def _http_error(monkeypatch, body: bytes, code: int = 400):
    def fake_urlopen(req, timeout=None):
        raise urllib.error.HTTPError(req.full_url, code, "Bad Request",
                                     hdrs=None, fp=io.BytesIO(body))
    monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)


def test_get_json_error_includes_body_snippet(monkeypatch):
    _http_error(monkeypatch,
                b'{"error": {"status": 400, "message": "invalid limit"}}')
    with pytest.raises(SourceError) as ei:
        get_json("https://api.spotify.com/v1/artists/x/albums")
    msg = str(ei.value)
    assert "HTTP 400" in msg
    assert "invalid limit" in msg


def test_get_json_error_body_is_bounded(monkeypatch):
    _http_error(monkeypatch, b"x" * 5000)
    with pytest.raises(SourceError) as ei:
        get_json("https://example.com/thing")
    body_part = str(ei.value).split("HTTP 400: ", 1)[1]
    assert len(body_part) == 300


# -- 3. graph builder marks the run failed ---------------------------

class NoSuchKey(Exception):
    pass


class FakeS3:
    def __init__(self):
        self.objects = {}

    def get_object(self, Bucket, Key):
        if Key not in self.objects:
            raise NoSuchKey(Key)
        return {"Body": io.BytesIO(self.objects[Key])}

    def put_object(self, Bucket, Key, Body, ContentType=None):
        self.objects[Key] = Body if isinstance(Body, bytes) else Body.encode()


@pytest.fixture()
def builder_handler(monkeypatch):
    # Same boto3 stub the other handler tests use: the handler
    # module creates its clients at import, and a real boto3 would
    # go looking for credentials.
    fake = FakeS3()
    secrets = SimpleNamespace(
        get_secret_value=lambda SecretId: {"SecretString": "value"},
        put_secret_value=lambda **kw: {})

    class Boto3:
        def client(self, name, **kw):
            if name == "s3":
                return fake
            if name == "secretsmanager":
                return secrets
            if name == "lambda":
                return SimpleNamespace(invoke=lambda **kw: {})
            raise AssertionError(f"unexpected boto3 client {name}")

    monkeypatch.setitem(sys.modules, "boto3", Boto3())
    mod = load_lambda("graph_builder")
    assert mod._s3 is fake
    monkeypatch.setenv("POOL_BUCKET", "test-bucket")
    monkeypatch.delenv("SCORER_FUNCTION_NAME", raising=False)
    return mod, fake


def _seed_run(fake, artist_id="artist1"):
    store = S3RunStore("test-bucket", s3_client=fake)
    key, record = new_run(artist_id, job_id="job1")
    store.write_run(key, record)
    return store, key


def test_mark_failed_writes_status_and_error(builder_handler):
    mod, fake = builder_handler
    store, key = _seed_run(fake)
    mod._mark_failed({"run_key": key}, RuntimeError("spotify said no"))
    record = store.read_run(key)
    assert record["status"] == "failed"
    assert "spotify said no" in record["error"]


def test_mark_failed_without_run_key_is_a_noop(builder_handler):
    mod, fake = builder_handler
    mod._mark_failed({"artist_id": "artist1"}, RuntimeError("boom"))
    assert fake.objects == {}


def test_mark_failed_never_masks_the_original_error(builder_handler, monkeypatch):
    mod, fake = builder_handler
    store, key = _seed_run(fake)

    def broken_get_object(**kw):
        raise RuntimeError("s3 is down")

    monkeypatch.setattr(fake, "get_object", broken_get_object)
    # Must swallow its own failure entirely.
    mod._mark_failed({"run_key": key}, RuntimeError("original"))


def test_handler_marks_failed_then_reraises(builder_handler, monkeypatch):
    mod, fake = builder_handler
    store, key = _seed_run(fake)
    monkeypatch.setattr(mod, "_load_secret", lambda name_env: "value")

    def boom(cls, **kw):
        raise SourceError("GET https://api.spotify.com/v1/artists/x/albums -> HTTP 400: invalid limit")

    monkeypatch.setattr(SpotifyClient, "from_credentials", classmethod(boom))
    event = {"Records": [{"body": json.dumps(
        {"artist_id": "artist1", "run_key": key, "job_id": "job1"})}]}
    with pytest.raises(SourceError):
        mod.handler(event, None)
    record = store.read_run(key)
    assert record["status"] == "failed"
    assert "invalid limit" in record["error"]
