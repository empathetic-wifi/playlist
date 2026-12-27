"""Graph builder Lambda: SQS-driven. Builds the candidate pool for
the requested artist and writes it to the pool cache bucket under
pools/<seed artist id>.json (keyed by Spotify ID, never the name),
then invokes the scorer Lambda with the pool key. The job message
carries artist_id (primary, from the picker) and/or artist (name
fallback); when both are present the ID wins in the builder.
Secrets are read from Secrets Manager by name (env vars hold secret
NAMES, never values)."""
import json
import os

import boto3

_s3 = boto3.client("s3")
_secrets = boto3.client("secretsmanager")
_lambda = boto3.client("lambda")


def _load_secret(name_env: str) -> dict:
    arn_or_name = os.environ[name_env]
    raw = _secrets.get_secret_value(SecretId=arn_or_name)["SecretString"]
    return json.loads(raw)


def handler(event, context):
    from playlist.config import load_config
    from playlist.graph.builder import GraphBuilder
    from playlist.sources.spotify import SpotifyClient
    from playlist.sources.deezer import DeezerClient
    from playlist.sources.musicbrainz import MusicBrainzClient
    from playlist.sources.discogs import DiscogsClient
    from playlist.sources.stubs import ProRepertorySource, WhoSampledSource, SecondHandSongsSource

    cfg = load_config()
    results = []
    for record in event.get("Records", []):
        msg = json.loads(record["body"])
        artist = (msg.get("artist") or "").strip()
        artist_id = (msg.get("artist_id") or "").strip()
        spotify_secret = _load_secret("SPOTIFY_SECRET_NAME")
        discogs_secret = _load_secret("DISCOGS_SECRET_NAME")
        os.environ.setdefault("SPOTIFY_CLIENT_ID", spotify_secret.get("client_id", ""))
        os.environ.setdefault("SPOTIFY_CLIENT_SECRET", spotify_secret.get("client_secret", ""))
        os.environ.setdefault("SPOTIFY_REFRESH_TOKEN", spotify_secret.get("refresh_token", ""))
        os.environ.setdefault("DISCOGS_TOKEN", discogs_secret.get("token", ""))

        spotify = SpotifyClient.from_env(page_size=int(cfg["sources"]["spotify"]["page_size"]))
        builder = GraphBuilder(
            spotify=spotify,
            deezer=DeezerClient(rate_limit_per_sec=float(cfg["sources"]["deezer"]["rate_limit_per_sec"])),
            musicbrainz=MusicBrainzClient(user_agent=cfg["sources"]["musicbrainz"]["user_agent"],
                                          rate_limit_per_sec=float(cfg["sources"]["musicbrainz"]["rate_limit_per_sec"])),
            discogs=DiscogsClient.from_env(rate_limit_per_min=int(cfg["sources"]["discogs"]["rate_limit_per_min"])),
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
        results.append(payload)
    return {"built": results}
