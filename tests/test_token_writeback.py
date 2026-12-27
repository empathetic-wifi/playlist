"""Refresh-token write-back: Spotify may return a rotated refresh
token in the refresh response; if the client discards it and the
old token is invalidated, the stored token silently dies.
SpotifyClient.from_credentials must hand a *different* returned
token to its on_refresh_token callback, and each Lambda handler
that mints tokens must wire that callback to a PutSecretValue on
the refresh-token secret only."""
import importlib.util
import io
import json
import sys
import urllib.request
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent


def load_lambda(name):
    path = ROOT / "lambda" / name / "handler.py"
    spec = importlib.util.spec_from_file_location(f"{name}_handler_wb", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


# -- client level -----------------------------------------------------------

class _FakeResponse:
    def __init__(self, body):
        self._body = json.dumps(body).encode()

    def read(self):
        return self._body

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


def _mint(monkeypatch, response_body, presented="old-token", callback=None):
    from playlist.sources.spotify import SpotifyClient
    monkeypatch.setattr(urllib.request, "urlopen",
                        lambda req, timeout=None: _FakeResponse(response_body))
    return SpotifyClient.from_credentials(
        "cid", "secret", presented, on_refresh_token=callback)


def test_rotated_token_triggers_callback(monkeypatch):
    seen = []
    client = _mint(monkeypatch,
                   {"access_token": "at", "refresh_token": "new-token"},
                   callback=seen.append)
    assert seen == ["new-token"]
    assert client._token == "at"


def test_absent_token_does_not_trigger_callback(monkeypatch):
    seen = []
    _mint(monkeypatch, {"access_token": "at"}, callback=seen.append)
    assert seen == []


def test_same_token_does_not_trigger_callback(monkeypatch):
    seen = []
    _mint(monkeypatch,
          {"access_token": "at", "refresh_token": "old-token"},
          callback=seen.append)
    assert seen == []


def test_rotation_without_callback_is_harmless(monkeypatch):
    # The local-CLI path passes no callback; a rotated token in the
    # response must not break the mint.
    client = _mint(monkeypatch,
                   {"access_token": "at", "refresh_token": "new-token"})
    assert client._token == "at"


# -- handler wiring -----------------------------------------------------------

class FakeSecrets:
    def __init__(self):
        self.requests = []
        self.puts = []

    def get_secret_value(self, SecretId):
        self.requests.append(SecretId)
        return {"SecretString": f"value-for-{SecretId}"}

    def put_secret_value(self, SecretId, SecretString):
        self.puts.append((SecretId, SecretString))
        return {}


def fake_boto3(secrets, s3=None, lam=None):
    class Boto3:
        def client(self, name, **kw):
            if name == "secretsmanager":
                return secrets
            if name == "s3":
                return s3
            if name == "lambda":
                return lam
            raise AssertionError(f"unexpected boto3 client {name}")
    return Boto3()


class RotatingSpotify:
    """Fake client whose mint behaves like a rotation: it invokes
    the handler-supplied callback with a fresh token."""

    @classmethod
    def from_credentials(cls, **kwargs):
        callback = kwargs.get("on_refresh_token")
        assert callback is not None, "handler did not pass on_refresh_token"
        callback("rotated-token-value")
        return cls()


def _set_spotify_env(monkeypatch):
    monkeypatch.setenv("SPOTIFY_CLIENT_SECRET_NAME", "spotify-client-secret-name")
    monkeypatch.setenv("SPOTIFY_REFRESH_TOKEN_NAME", "spotify-refresh-token-name")


def test_search_handler_writes_back_rotated_token(monkeypatch):
    secrets = FakeSecrets()
    monkeypatch.setitem(sys.modules, "boto3", fake_boto3(secrets))
    mod = load_lambda("search")
    import playlist.sources.spotify as spotify_mod
    monkeypatch.setattr(spotify_mod, "SpotifyClient", RotatingSpotify)
    _set_spotify_env(monkeypatch)
    mod._make_spotify()
    assert secrets.puts == [("spotify-refresh-token-name", "rotated-token-value")]


def test_scorer_handler_writes_back_rotated_token(monkeypatch):
    secrets = FakeSecrets()

    class S3:
        def get_object(self, **kw):
            return {"Body": io.BytesIO(b"{}")}

    monkeypatch.setitem(sys.modules, "boto3", fake_boto3(secrets, s3=S3()))
    mod = load_lambda("scorer")

    class FakePool:
        @classmethod
        def from_dict(cls, d):
            return cls()

    class FakeJev:
        def __init__(self, *a, **kw):
            pass

    class FakeStore:
        def __init__(self, *a, **kw):
            pass

    import playlist.models as models_mod
    import playlist.runs as runs_mod
    import playlist.jev_client as jev_mod
    import playlist.sources.spotify as spotify_mod
    monkeypatch.setattr(models_mod, "Pool", FakePool)
    monkeypatch.setattr(runs_mod, "S3RunStore", FakeStore)
    monkeypatch.setattr(runs_mod, "run_scoring_job", lambda *a, **kw: {"ok": True})
    monkeypatch.setattr(jev_mod, "JevClient", FakeJev)
    monkeypatch.setattr(spotify_mod, "SpotifyClient", RotatingSpotify)
    monkeypatch.setenv("POOL_BUCKET", "bucket")
    monkeypatch.setenv("TYPESAFE_API_KEY_NAME", "typesafe-api-key-name")
    _set_spotify_env(monkeypatch)
    mod.handler({"artist": "X", "pool_key": "pools/x.json"}, None)
    assert secrets.puts == [("spotify-refresh-token-name", "rotated-token-value")]


def test_graph_builder_handler_writes_back_rotated_token(monkeypatch):
    secrets = FakeSecrets()

    class S3:
        def __init__(self):
            self.objects = {}

        def put_object(self, **kw):
            self.objects[kw["Key"]] = kw["Body"]
            return {}

    monkeypatch.setitem(sys.modules, "boto3", fake_boto3(secrets, s3=S3()))
    mod = load_lambda("graph_builder")

    class FakePool:
        seed_artist_id = "seed-id"
        seed_artist_name = "Seed"
        warnings = []

        def to_dict(self):
            return {"seed_artist_id": "seed-id"}

    class FakeBuilder:
        def __init__(self, *a, **kw):
            pass

        def build(self, artist, artist_id=None):
            return FakePool()

    import playlist.graph.builder as builder_mod
    import playlist.sources.spotify as spotify_mod
    monkeypatch.setattr(builder_mod, "GraphBuilder", FakeBuilder)
    monkeypatch.setattr(spotify_mod, "SpotifyClient", RotatingSpotify)
    monkeypatch.setenv("POOL_BUCKET", "bucket")
    monkeypatch.setenv("DISCOGS_TOKEN_NAME", "discogs-token-name")
    monkeypatch.delenv("SCORER_FUNCTION_NAME", raising=False)
    _set_spotify_env(monkeypatch)
    event = {"Records": [{"body": json.dumps({"artist_id": "seed-id", "job_id": "j1"})}]}
    mod.handler(event, None)
    assert secrets.puts == [("spotify-refresh-token-name", "rotated-token-value")]
