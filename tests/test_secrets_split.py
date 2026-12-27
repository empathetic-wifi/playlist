"""Secrets split: credentials are plain-string Secrets Manager
values, one per entry, and the Spotify client ID comes from config
(it is a public value — it appears in OAuth authorize URLs), never
from Secrets Manager. Each handler must fetch exactly the individual
secrets it uses and pass the values straight to its clients."""
import importlib.util
import io
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
CLIENT_ID = "8c86a2598d894f1b8387413d6f22dfb4"  # config.yaml spotify.client_id


def load_lambda(name):
    path = ROOT / "lambda" / name / "handler.py"
    spec = importlib.util.spec_from_file_location(f"{name}_handler", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class FakeSecrets:
    """Plain-string secrets: the value IS the credential, keyed by
    secret name so tests can trace each value back to its entry."""

    def __init__(self):
        self.requests = []

    def get_secret_value(self, SecretId):
        self.requests.append(SecretId)
        return {"SecretString": f"value-for-{SecretId}"}


def fake_boto3(secrets, s3=None):
    class Boto3:
        def client(self, name, **kw):
            if name == "secretsmanager":
                return secrets
            if name == "s3":
                return s3
            raise AssertionError(f"unexpected boto3 client {name}")
    return Boto3()


def test_client_id_lives_in_config():
    from playlist.config import load_config
    assert load_config()["spotify"]["client_id"] == CLIENT_ID


# -- scorer handler -------------------------------------------------------

@pytest.fixture()
def scorer(monkeypatch):
    secrets = FakeSecrets()

    class S3:
        def get_object(self, **kw):
            return {"Body": io.BytesIO(b"{}")}

    monkeypatch.setitem(sys.modules, "boto3", fake_boto3(secrets, s3=S3()))
    mod = load_lambda("scorer")
    calls = {}

    class FakePool:
        @classmethod
        def from_dict(cls, d):
            return cls()

    class FakeSpotify:
        @classmethod
        def from_credentials(cls, **kwargs):
            calls["spotify_credentials"] = kwargs
            return cls()

    class FakeJev:
        def __init__(self, api_key=None, **kw):
            calls["jev_api_key"] = api_key

    class FakeStore:
        def __init__(self, *a, **kw):
            pass

    import playlist.models as models_mod
    import playlist.runs as runs_mod
    import playlist.jev_client as jev_mod
    import playlist.sources.spotify as spotify_mod
    monkeypatch.setattr(models_mod, "Pool", FakePool)
    monkeypatch.setattr(runs_mod, "S3RunStore", FakeStore)
    monkeypatch.setattr(runs_mod, "run_scoring_job",
                        lambda *a, **kw: {"playlist_id": "pl"})
    monkeypatch.setattr(jev_mod, "JevClient", FakeJev)
    monkeypatch.setattr(spotify_mod, "SpotifyClient", FakeSpotify)
    monkeypatch.setenv("POOL_BUCKET", "bucket")
    monkeypatch.setenv("SPOTIFY_CLIENT_SECRET_NAME", "spotify-client-secret-name")
    monkeypatch.setenv("SPOTIFY_REFRESH_TOKEN_NAME", "spotify-refresh-token-name")
    monkeypatch.setenv("TYPESAFE_API_KEY_NAME", "typesafe-api-key-name")
    mod.test_secrets = secrets
    mod.test_calls = calls
    return mod


def test_scorer_handler_reads_split_secrets(scorer):
    out = scorer.handler({"artist": "X", "pool_key": "pools/x.json"}, None)
    assert out == {"playlist_id": "pl"}
    # exactly the three secrets the scorer uses — no more, no fewer
    assert sorted(scorer.test_secrets.requests) == [
        "spotify-client-secret-name", "spotify-refresh-token-name",
        "typesafe-api-key-name"]
    creds = scorer.test_calls["spotify_credentials"]
    assert creds["client_id"] == CLIENT_ID  # from config, not a secret
    assert creds["client_secret"] == "value-for-spotify-client-secret-name"
    assert creds["refresh_token"] == "value-for-spotify-refresh-token-name"
    assert scorer.test_calls["jev_api_key"] == "value-for-typesafe-api-key-name"


# -- search handler ---------------------------------------------------------

@pytest.fixture()
def search(monkeypatch):
    secrets = FakeSecrets()
    monkeypatch.setitem(sys.modules, "boto3", fake_boto3(secrets))
    mod = load_lambda("search")
    calls = {}

    class FakeSpotify:
        @classmethod
        def from_credentials(cls, **kwargs):
            calls["spotify_credentials"] = kwargs
            return cls()

    import playlist.sources.spotify as spotify_mod
    monkeypatch.setattr(spotify_mod, "SpotifyClient", FakeSpotify)
    monkeypatch.setenv("SPOTIFY_CLIENT_SECRET_NAME", "spotify-client-secret-name")
    monkeypatch.setenv("SPOTIFY_REFRESH_TOKEN_NAME", "spotify-refresh-token-name")
    mod.test_secrets = secrets
    mod.test_calls = calls
    return mod


def test_search_handler_reads_split_secrets(search):
    search._make_spotify()
    # search needs the Spotify pair only — no Discogs, no TypeSafe
    assert sorted(search.test_secrets.requests) == [
        "spotify-client-secret-name", "spotify-refresh-token-name"]
    creds = search.test_calls["spotify_credentials"]
    assert creds["client_id"] == CLIENT_ID  # from config, not a secret
    assert creds["client_secret"] == "value-for-spotify-client-secret-name"
    assert creds["refresh_token"] == "value-for-spotify-refresh-token-name"
