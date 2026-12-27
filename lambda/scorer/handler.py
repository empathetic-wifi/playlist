"""Scorer Lambda: invoked after a graph build (direct invoke or
SQS). Reads the pool from the cache bucket and runs the scoring
job (playlist.runs.run_scoring_job): instant-path check, batched
Jev scoring, mix-constrained selection, canonical playlist create /
additive update, and the registry + run-record writes the status
endpoint reads. Returns {playlist_id, playlist_url, track_count,
added_count, ...}. A failed job marks its run record "failed"
before the error propagates — except a Spotify QUOTA_EXCEEDED
failure, which is marked failed and returned as a failed result
without propagating, so an SQS delivery is consumed rather than
retried into a hot quota."""
import json
import os

import boto3

_s3 = boto3.client("s3")
_secrets = boto3.client("secretsmanager")


def _load_secret(name_env: str) -> str:
    """Fetch one plain-string secret (env vars hold secret NAMES,
    never values; no JSON wrapper). The Spotify client ID is not a
    secret — it comes from config."""
    return _secrets.get_secret_value(SecretId=os.environ[name_env])["SecretString"]


def _store_refresh_token(value: str) -> None:
    """Write back a rotated Spotify refresh token (see
    SpotifyClient.from_credentials): the new value replaces the
    stored one in its own secret, nothing else is touched."""
    _secrets.put_secret_value(
        SecretId=os.environ["SPOTIFY_REFRESH_TOKEN_NAME"],
        SecretString=value)


def _run(artist: str, pool_key: str, artist_id: str | None = None,
         job_id: str | None = None, run_key: str | None = None) -> dict:
    from playlist.config import load_config
    from playlist.models import Pool
    from playlist.jev_client import JevClient
    from playlist.runs import S3RunStore, run_scoring_job
    from playlist.sources.spotify import SpotifyClient

    cfg = load_config()
    obj = _s3.get_object(Bucket=os.environ["POOL_BUCKET"], Key=pool_key)
    pool = Pool.from_dict(json.loads(obj["Body"].read().decode("utf-8")))

    store = S3RunStore(os.environ["POOL_BUCKET"], s3_client=_s3)
    try:
        # Client construction is inside the try on purpose: the
        # Spotify token mint is itself an API call that can fail
        # (including with a quota 429), and it previously sat
        # outside the guard, so a failure there propagated without
        # the run record ever being marked failed.
        spotify = SpotifyClient.from_credentials(
            client_id=cfg["spotify"]["client_id"],
            client_secret=_load_secret("SPOTIFY_CLIENT_SECRET_NAME"),
            refresh_token=_load_secret("SPOTIFY_REFRESH_TOKEN_NAME"),
            page_size=int(cfg["sources"]["spotify"]["page_size"]),
            on_refresh_token=_store_refresh_token)
        jev = JevClient(api_key=_load_secret("TYPESAFE_API_KEY_NAME"),
                        model=cfg["jev"]["model"], timeout_s=cfg["jev"]["timeout_s"])
        return run_scoring_job(store, spotify, jev, cfg, pool,
                               run_key_=run_key, job_id=job_id)
    except Exception as e:
        from playlist.sources.http import failure_summary, is_quota_exceeded
        if run_key:
            try:
                store.update_run(run_key, status="failed",
                                 error=failure_summary(e))
            except Exception:
                pass  # never mask the original failure with a bookkeeping one
        if is_quota_exceeded(e):
            # Spotify quota exhaustion: do not propagate — an SQS
            # redelivery would retry into the hot quota and re-arm
            # it. The run record reads "failed" with the quota
            # summary and Retry-After window; returning a failed
            # result consumes the message, and the build is
            # re-requested manually after the window.
            return {"status": "failed", "quota_exceeded": True,
                    "retry_after": e.retry_after,
                    "error": failure_summary(e)}
        raise


def handler(event, context):
    # Direct invoke: {artist, pool_key, artist_id?, job_id?, run_key?}.
    # SQS: Records[].body with the same shape.
    if "Records" in event:
        out = []
        for record in event["Records"]:
            msg = json.loads(record["body"])
            out.append(_run(msg.get("artist", ""), msg["pool_key"],
                            artist_id=msg.get("artist_id"),
                            job_id=msg.get("job_id"),
                            run_key=msg.get("run_key")))
        return {"results": out}
    return _run(event["artist"], event["pool_key"],
                artist_id=event.get("artist_id"),
                job_id=event.get("job_id"),
                run_key=event.get("run_key"))
