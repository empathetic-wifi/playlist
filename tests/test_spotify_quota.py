"""Spotify quota handling (Dec 27, 2026 live failure + research):

Spotify has two different 429s. A plain 429 (no `reason` in the
body) is the short rolling-window rate limit — wait Retry-After and
retry. A 429 whose body carries "reason": "QUOTA_EXCEEDED" is the
Personal-tier per-account request quota — unpublished bucket sizes,
counted per item on multi-ID endpoints — and the official handling
is to STOP calling and not auto-retry; the response's Retry-After
header is the only authoritative reset signal. The Olivia Dean
build died on the second kind (GET /tracks hydrating the seed
discography, ~50 quota units per call) and the stuck SQS message's
retry loop kept re-arming it.

These tests pin:
1. http.py raises a distinguishable RateLimitError carrying the
   parsed reason and Retry-After; failure_summary surfaces both.
2. The graph-builder and scorer handlers mark a quota-killed run
   "failed" with the quota summary and CONSUME the message (no
   raise), while a plain 429 / any other error still raises.
3. Discography hydration uses album-track listings only — the
   batch /tracks endpoint is never called — and the fields that
   exist only on full track objects (ISRC, popularity) degrade
   explicitly: ISRC "" (dedup falls back to artist+title+duration),
   popularity None.
"""
import email.message
import importlib.util
import io
import json
import sys
import urllib.error
import urllib.request
from pathlib import Path
from types import SimpleNamespace

import pytest

from playlist.graph.builder import GraphBuilder
from playlist.runs import S3RunStore, new_run
from playlist.sources.http import (RateLimitError, SourceError,
                                   failure_summary, get_json,
                                   is_quota_exceeded, post_json)
from playlist.sources.spotify import SpotifyClient

ROOT = Path(__file__).resolve().parent.parent

QUOTA_BODY = b'{"status": 429, "message": "Too many requests", "reason": "QUOTA_EXCEEDED"}'
PLAIN_429_BODY = b'{"error": {"status": 429, "message": "API rate limit exceeded"}}'


def load_lambda(name):
    path = ROOT / "lambda" / name / "handler.py"
    spec = importlib.util.spec_from_file_location(f"lambda_quota_{name}", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


# -- 1. 429 parsing ---------------------------------------------------

def _http_error(monkeypatch, body: bytes, code: int = 429,
                retry_after: str | None = None):
    hdrs = email.message.Message()
    if retry_after is not None:
        hdrs["Retry-After"] = retry_after

    def fake_urlopen(req, timeout=None):
        raise urllib.error.HTTPError(req.full_url, code, "Error",
                                     hdrs=hdrs, fp=io.BytesIO(body))
    monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)


def test_quota_429_carries_reason_and_retry_after(monkeypatch):
    _http_error(monkeypatch, QUOTA_BODY, retry_after="3600")
    with pytest.raises(RateLimitError) as ei:
        get_json("https://api.spotify.com/v1/tracks?ids=a,b")
    e = ei.value
    assert isinstance(e, SourceError)  # existing SourceError handling still catches it
    assert e.reason == "QUOTA_EXCEEDED"
    assert e.retry_after == 3600
    assert e.is_quota and is_quota_exceeded(e)
    assert "QUOTA_EXCEEDED" in str(e)  # body snippet behaviour kept


def test_quota_reason_nested_under_error(monkeypatch):
    body = b'{"error": {"status": 429, "message": "x", "reason": "QUOTA_EXCEEDED"}}'
    _http_error(monkeypatch, body)
    with pytest.raises(RateLimitError) as ei:
        get_json("https://api.spotify.com/v1/tracks")
    assert ei.value.is_quota
    assert ei.value.retry_after is None  # header absent -> None, not a guess


def test_plain_429_is_rate_limit_not_quota(monkeypatch):
    _http_error(monkeypatch, PLAIN_429_BODY, retry_after="7")
    with pytest.raises(RateLimitError) as ei:
        get_json("https://api.spotify.com/v1/search")
    e = ei.value
    assert e.reason is None
    assert e.retry_after == 7
    assert not e.is_quota and not is_quota_exceeded(e)


def test_non_429_stays_a_plain_source_error(monkeypatch):
    _http_error(monkeypatch, b'{"error": {"status": 400, "message": "bad"}}',
                code=400)
    with pytest.raises(SourceError) as ei:
        get_json("https://api.spotify.com/v1/artists/x/albums")
    assert not isinstance(ei.value, RateLimitError)
    assert not is_quota_exceeded(ei.value)


def test_post_json_quota_429_is_distinguishable(monkeypatch):
    _http_error(monkeypatch, QUOTA_BODY, retry_after="60")
    with pytest.raises(RateLimitError) as ei:
        post_json("https://api.spotify.com/v1/me/playlists", {"name": "x"})
    assert ei.value.is_quota and ei.value.retry_after == 60


def test_failure_summary_names_quota_and_window():
    e = RateLimitError("GET x -> HTTP 429: quota", reason="QUOTA_EXCEEDED",
                       retry_after=3600)
    summary = failure_summary(e)
    assert "quota" in summary.casefold()
    assert "3600" in summary
    plain = failure_summary(SourceError("some other failure"))
    assert plain == "some other failure"


def test_failure_summary_quota_without_retry_after_says_so():
    e = RateLimitError("GET x -> HTTP 429: quota", reason="QUOTA_EXCEEDED")
    assert "no Retry-After" in failure_summary(e)


# -- shared handler fixtures -------------------------------------------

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


def _stub_boto3(monkeypatch, fake_s3):
    secrets = SimpleNamespace(
        get_secret_value=lambda SecretId: {"SecretString": "value"},
        put_secret_value=lambda **kw: {})

    class Boto3:
        def client(self, name, **kw):
            if name == "s3":
                return fake_s3
            if name == "secretsmanager":
                return secrets
            if name == "lambda":
                return SimpleNamespace(invoke=lambda **kw: {})
            raise AssertionError(f"unexpected boto3 client {name}")

    monkeypatch.setitem(sys.modules, "boto3", Boto3())


def _seed_run(fake, artist_id="artist1"):
    store = S3RunStore("test-bucket", s3_client=fake)
    key, record = new_run(artist_id, job_id="job1")
    store.write_run(key, record)
    return store, key


def _raise_from_credentials(error):
    def boom(cls, **kw):
        raise error
    return classmethod(boom)


QUOTA_ERROR = RateLimitError(
    'GET https://api.spotify.com/v1/tracks -> HTTP 429: '
    '{"status": 429, "message": "Too many requests", "reason": "QUOTA_EXCEEDED"}',
    reason="QUOTA_EXCEEDED", retry_after=3600)


# -- 2a. graph builder consumes quota failures --------------------------

@pytest.fixture()
def builder_handler(monkeypatch):
    fake = FakeS3()
    _stub_boto3(monkeypatch, fake)
    mod = load_lambda("graph_builder")
    assert mod._s3 is fake
    monkeypatch.setenv("POOL_BUCKET", "test-bucket")
    monkeypatch.delenv("SCORER_FUNCTION_NAME", raising=False)
    monkeypatch.setattr(mod, "_load_secret", lambda name_env: "value")
    return mod, fake


def _sqs_event(payload):
    return {"Records": [{"body": json.dumps(payload)}]}


def test_builder_quota_failure_marks_failed_and_is_consumed(builder_handler, monkeypatch):
    mod, fake = builder_handler
    store, key = _seed_run(fake)
    monkeypatch.setattr(SpotifyClient, "from_credentials",
                        _raise_from_credentials(QUOTA_ERROR))
    event = _sqs_event({"artist_id": "artist1", "run_key": key, "job_id": "job1"})
    result = mod.handler(event, None)  # must NOT raise: message consumed
    assert result == {"built": []}
    record = store.read_run(key)
    assert record["status"] == "failed"
    assert "quota" in record["error"].casefold()
    assert "3600" in record["error"]


def test_builder_plain_429_still_raises(builder_handler, monkeypatch):
    mod, fake = builder_handler
    store, key = _seed_run(fake)
    plain = RateLimitError("GET x -> HTTP 429: slow down", retry_after=7)
    monkeypatch.setattr(SpotifyClient, "from_credentials",
                        _raise_from_credentials(plain))
    event = _sqs_event({"artist_id": "artist1", "run_key": key, "job_id": "job1"})
    with pytest.raises(RateLimitError):
        mod.handler(event, None)
    assert store.read_run(key)["status"] == "failed"


# -- 2b. scorer consumes quota failures ---------------------------------

@pytest.fixture()
def scorer_handler(monkeypatch):
    fake = FakeS3()
    _stub_boto3(monkeypatch, fake)
    mod = load_lambda("scorer")
    assert mod._s3 is fake
    monkeypatch.setenv("POOL_BUCKET", "test-bucket")
    monkeypatch.setattr(mod, "_load_secret", lambda name_env: "value")
    pool = {"seed_artist_id": "artist1", "seed_artist_name": "Artist"}
    fake.objects["pools/artist1.json"] = json.dumps(pool).encode()
    return mod, fake


def test_scorer_quota_failure_marks_failed_and_is_consumed(scorer_handler, monkeypatch):
    mod, fake = scorer_handler
    store, key = _seed_run(fake)
    monkeypatch.setattr(SpotifyClient, "from_credentials",
                        _raise_from_credentials(QUOTA_ERROR))
    event = _sqs_event({"artist": "Artist", "pool_key": "pools/artist1.json",
                        "run_key": key, "job_id": "job1"})
    result = mod.handler(event, None)  # must NOT raise: message consumed
    outcome = result["results"][0]
    assert outcome["status"] == "failed"
    assert outcome["quota_exceeded"] is True
    assert outcome["retry_after"] == 3600
    record = store.read_run(key)
    assert record["status"] == "failed"
    assert "quota" in record["error"].casefold()
    assert "3600" in record["error"]


def test_scorer_non_quota_failure_still_raises(scorer_handler, monkeypatch):
    mod, fake = scorer_handler
    store, key = _seed_run(fake)
    monkeypatch.setattr(SpotifyClient, "from_credentials",
                        _raise_from_credentials(SourceError("spotify said no")))
    event = _sqs_event({"artist": "Artist", "pool_key": "pools/artist1.json",
                        "run_key": key, "job_id": "job1"})
    with pytest.raises(SourceError):
        mod.handler(event, None)
    assert store.read_run(key)["status"] == "failed"


# -- 3. hydration without /tracks ----------------------------------------

def _simplified_track(id, title, artists, num=1):
    """A Spotify simplified track object, as returned by
    GET /albums/{id}/tracks: no external_ids (no ISRC), no
    popularity, no album."""
    return {"id": id, "name": title,
            "artists": [{"id": a, "name": n} for a, n in artists],
            "track_number": num, "duration_ms": 200_000,
            "explicit": False, "is_playable": True}


class SimplifiedSpotify:
    """Album listings only. tracks() records any call — hydration
    must never make one (per-ID quota counting)."""

    def __init__(self):
        self.tracks_calls = []
        self.artists = {
            "seed": {"id": "seed", "name": "Seed",
                     "popularity": 50, "followers": {"total": 1000}},
        }
        self.albums = {
            "seed": [
                {"id": "alb", "name": "Album", "release_date": "2020-01-01",
                 "album_type": "album", "images": []},
                {"id": "sng", "name": "Album - Single",
                 "release_date": "2020-02-01", "album_type": "single",
                 "images": []},
            ],
        }
        self.by_album = {
            # The same recording on the album and the single, with
            # different track IDs and no ISRC anywhere: dedup must
            # still merge them via artist + title + duration.
            "alb": [_simplified_track("t-alb", "Song", [("seed", "Seed")])],
            "sng": [_simplified_track("t-sng", "Song", [("seed", "Seed")])],
        }

    def search_artist(self, name):
        for a in self.artists.values():
            if a["name"] == name:
                return a
        return None

    def artist(self, aid):
        return self.artists[aid]

    def artist_albums(self, aid):
        return self.albums[aid]

    def album_tracks(self, album_id):
        return self.by_album[album_id]

    def tracks(self, ids):
        self.tracks_calls.append(list(ids))
        raise AssertionError("hydration must not call /tracks")


def test_hydration_uses_album_listings_only():
    sp = SimplifiedSpotify()
    pool = GraphBuilder(spotify=sp).build("Seed")
    assert sp.tracks_calls == []
    assert len(pool.seed_discography) == 1  # album/single copies merged
    track = pool.seed_discography[0]
    assert track.id == "t-alb"  # album version preferred by dedup
    assert track.title == "Song"
    assert track.artist_ids == ["seed"]
    assert track.duration_ms == 200_000
    # Full-object-only fields degrade explicitly:
    assert track.isrc == ""        # no external_ids on simplified objects
    assert track.popularity is None  # absent = "not supplied", as designed
