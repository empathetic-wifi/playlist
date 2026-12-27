"""Graph builder Lambda: SQS-driven. Builds the candidate pool for
the requested artist and writes it to the pool cache bucket under
pools/<seed artist id>.json (keyed by Spotify ID, never the name),
then invokes the scorer Lambda with the pool key. The job message
carries artist_id (primary, from the picker) and/or artist (name
fallback); when both are present the ID wins in the builder.
Secrets are read from Secrets Manager by name (env vars hold secret
NAMES, never values). A failed job marks its run record "failed"
before the error propagates (see _mark_failed) — except a Spotify
QUOTA_EXCEEDED failure, which is marked failed and then consumed
without propagating, so SQS does not retry into a hot quota."""
import json
import os

import boto3

_s3 = boto3.client("s3")
_secrets = boto3.client("secretsmanager")
_lambda = boto3.client("lambda")


def _load_secret(name_env: str) -> str:
    """Fetch one plain-string secret. Env vars hold secret NAMES,
    never values; each secret's value is the credential itself (no
    JSON wrapper). The Spotify client ID is not a secret — it comes
    from config."""
    return _secrets.get_secret_value(SecretId=os.environ[name_env])["SecretString"]


def _store_refresh_token(value: str) -> None:
    """Write back a rotated Spotify refresh token (see
    SpotifyClient.from_credentials): the new value replaces the
    stored one in its own secret, nothing else is touched."""
    _secrets.put_secret_value(
        SecretId=os.environ["SPOTIFY_REFRESH_TOKEN_NAME"],
        SecretString=value)


def _mark_failed(msg: dict, error: Exception) -> None:
    """Best-effort: mark the job's run record "failed" (with the
    error summary) before the failure propagates, so the status
    endpoint stops reporting "queued" for a build that has already
    blown up. SQS still retries the message, and a successful retry
    overwrites this via building -> scoring -> done; until one
    succeeds the record reads failed, which is the honest state.
    The summary is quota-aware (failure_summary): a QUOTA_EXCEEDED
    record names the quota and its Retry-After window. Only jobs
    carrying a run_key have a record to mark (the request Lambda
    created it). Never masks the original error."""
    run_key = msg.get("run_key")
    if not run_key:
        return
    try:
        from playlist.runs import S3RunStore
        from playlist.sources.http import failure_summary
        store = S3RunStore(os.environ["POOL_BUCKET"], s3_client=_s3)
        store.update_run(run_key, status="failed",
                         error=failure_summary(error))
    except Exception:
        pass


def _build_one(msg: dict) -> dict:
    from playlist.config import load_config
    from playlist.graph.builder import GraphBuilder
    from playlist.sources.spotify import SpotifyClient
    from playlist.sources.deezer import DeezerClient
    from playlist.sources.musicbrainz import MusicBrainzClient
    from playlist.sources.discogs import DiscogsClient
    from playlist.sources.stubs import ProRepertorySource, WhoSampledSource, SecondHandSongsSource

    cfg = load_config()
    artist = (msg.get("artist") or "").strip()
    artist_id = (msg.get("artist_id") or "").strip()
    spotify = SpotifyClient.from_credentials(
        client_id=cfg["spotify"]["client_id"],
        client_secret=_load_secret("SPOTIFY_CLIENT_SECRET_NAME"),
        refresh_token=_load_secret("SPOTIFY_REFRESH_TOKEN_NAME"),
        page_size=int(cfg["sources"]["spotify"]["page_size"]),
        on_refresh_token=_store_refresh_token)
    builder = GraphBuilder(
        spotify=spotify,
        deezer=DeezerClient(rate_limit_per_sec=float(cfg["sources"]["deezer"]["rate_limit_per_sec"])),
        musicbrainz=MusicBrainzClient(user_agent=cfg["sources"]["musicbrainz"]["user_agent"],
                                      rate_limit_per_sec=float(cfg["sources"]["musicbrainz"]["rate_limit_per_sec"])),
        discogs=DiscogsClient(_load_secret("DISCOGS_TOKEN_NAME"),
                              rate_limit_per_min=int(cfg["sources"]["discogs"]["rate_limit_per_min"])),
        extra_sources=[ProRepertorySource(), WhoSampledSource(), SecondHandSongsSource()],
        cfg=cfg,
    )
    pool = builder.build(artist or None, artist_id=artist_id or None)
    key = f"pools/{pool.seed_artist_id}.json"
    _s3.put_object(Bucket=os.environ["POOL_BUCKET"], Key=key,
                   Body=json.dumps(pool.to_dict()).encode("utf-8"),
                   ContentType="application/json")
    # Run record: update the request Lambda's record when the job
    # carries its key; a name-only job has none, so start the
    # record here, keyed by the resolved seed ID.
    from playlist.runs import S3RunStore, new_run
    store = S3RunStore(os.environ["POOL_BUCKET"], s3_client=_s3)
    run_key = msg.get("run_key")
    if run_key:
        store.update_run(run_key, status="building",
                         artist_id=pool.seed_artist_id,
                         artist_name=pool.seed_artist_name,
                         warnings=list(getattr(pool, "warnings", [])))
    else:
        run_key, record = new_run(pool.seed_artist_id, job_id=msg.get("job_id"),
                                  artist_name=pool.seed_artist_name)
        record["status"] = "building"
        record["warnings"] = list(getattr(pool, "warnings", []))
        store.write_run(run_key, record)
    payload = {"job_id": msg.get("job_id"), "artist": pool.seed_artist_name,
               "artist_id": pool.seed_artist_id, "pool_key": key,
               "run_key": run_key}
    if os.environ.get("SCORER_FUNCTION_NAME"):
        _lambda.invoke(FunctionName=os.environ["SCORER_FUNCTION_NAME"],
                       InvocationType="Event",
                       Payload=json.dumps(payload).encode("utf-8"))
    return payload


def handler(event, context):
    from playlist.sources.http import is_quota_exceeded
    results = []
    for record in event.get("Records", []):
        msg = json.loads(record["body"])
        try:
            results.append(_build_one(msg))
        except Exception as e:
            _mark_failed(msg, e)
            if is_quota_exceeded(e):
                # Spotify quota exhaustion: the official handling
                # is to STOP calling, not retry — an SQS redelivery
                # would just re-arm the exhaustion. The run record
                # already reads "failed" with the quota summary and
                # Retry-After window, so consume the message; the
                # build is re-requested manually after the window.
                continue
            raise
    return {"built": results}
