"""Search Lambda: GET /search?q=<name>&limit=<n> -> the artist
picker's candidate list.

The picker lives on the imsoniche.com frontend (not in this repo);
it shows these candidates, the user picks one, and every downstream
build request carries the picked artist's Spotify ID — never a name
string, because same-name artists are exactly what the picker
exists to disambiguate.

Returns 200 {"artists": [{id, name, image_url, followers,
popularity, genres}, ...]} ordered by popularity descending.
Missing/empty q -> 400. Spotify access uses the operator account's
credentials from Secrets Manager, the same pattern as the scorer.
"""
import json
import os


def _make_spotify():
    """Operator-auth Spotify client: client secret + refresh token
    are plain-string Secrets Manager values (env vars hold the
    secret NAMES); the client ID is a public value from config.
    Kept behind one function so tests can substitute a fake client
    (and so boto3 is only imported inside Lambda)."""
    import boto3

    secrets = boto3.client("secretsmanager")

    def _load_secret(name_env: str) -> str:
        return secrets.get_secret_value(SecretId=os.environ[name_env])["SecretString"]

    def _store_refresh_token(value: str) -> None:
        # Write-back for a rotated refresh token (see
        # SpotifyClient.from_credentials): the new value replaces
        # the stored one in its own secret, nothing else is touched.
        secrets.put_secret_value(
            SecretId=os.environ["SPOTIFY_REFRESH_TOKEN_NAME"],
            SecretString=value)

    from playlist.config import load_config
    from playlist.sources.spotify import SpotifyClient

    cfg = load_config()
    return SpotifyClient.from_credentials(
        client_id=cfg["spotify"]["client_id"],
        client_secret=_load_secret("SPOTIFY_CLIENT_SECRET_NAME"),
        refresh_token=_load_secret("SPOTIFY_REFRESH_TOKEN_NAME"),
        page_size=int(cfg["sources"]["spotify"]["page_size"]),
        on_refresh_token=_store_refresh_token)


def _search_limits() -> tuple[int, int]:
    try:
        from playlist.config import load_config
        scfg = load_config().get("search", {})
    except Exception:
        scfg = {}
    return int(scfg.get("default_limit", 10)), int(scfg.get("max_limit", 50))


def _respond(status: int, payload: dict) -> dict:
    return {"statusCode": status,
            "headers": {"Content-Type": "application/json"},
            "body": json.dumps(payload)}


def handler(event, context=None):
    params = (event or {}).get("queryStringParameters") or {}
    q = (params.get("q") or "").strip()
    if not q:
        return _respond(400, {"error": "missing or empty 'q' query parameter"})
    default_limit, max_limit = _search_limits()
    raw_limit = params.get("limit")
    if raw_limit is None:
        limit = default_limit
    else:
        try:
            limit = int(raw_limit)
        except (TypeError, ValueError):
            return _respond(400, {"error": "'limit' must be an integer"})
    limit = max(1, min(limit, max_limit))
    artists = _make_spotify().search_artists(q, limit=limit)
    return _respond(200, {"artists": artists})
