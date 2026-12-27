"""Scorer Lambda: invoked after a graph build (direct invoke or
SQS). Reads the pool from the cache bucket, scores every candidate
with Jev, selects the mix-constrained top 100, creates the public
non-collaborative playlist under the operator account — or, when
the registry in the same bucket already maps this artist to a
playlist, additively appends only the net-new tracks — and returns
{playlist_id, playlist_url, track_count, added_count}."""
import json
import os

import boto3

_s3 = boto3.client("s3")
_secrets = boto3.client("secretsmanager")


def _secret(name_env: str) -> dict:
    return json.loads(_secrets.get_secret_value(SecretId=os.environ[name_env])["SecretString"])


def _run(artist: str, pool_key: str) -> dict:
    from playlist.config import load_config
    from playlist.models import Pool
    from playlist.jev_client import JevClient
    from playlist.scoring.scorer import Scorer
    from playlist.selection.select import select_top
    from playlist.output.playlist import create_playlist
    from playlist.sources.spotify import SpotifyClient

    cfg = load_config()
    obj = _s3.get_object(Bucket=os.environ["POOL_BUCKET"], Key=pool_key)
    pool = Pool.from_dict(json.loads(obj["Body"].read().decode("utf-8")))

    spotify_secret = _secret("SPOTIFY_SECRET_NAME")
    os.environ.setdefault("SPOTIFY_CLIENT_ID", spotify_secret.get("client_id", ""))
    os.environ.setdefault("SPOTIFY_CLIENT_SECRET", spotify_secret.get("client_secret", ""))
    os.environ.setdefault("SPOTIFY_REFRESH_TOKEN", spotify_secret.get("refresh_token", ""))
    typesafe_secret = _secret("TYPESAFE_SECRET_NAME")

    spotify = SpotifyClient.from_env(page_size=int(cfg["sources"]["spotify"]["page_size"]))
    jev = JevClient(api_key=typesafe_secret.get("api_key", ""))
    scored, failed = Scorer(jev, cfg).score_pool(pool)
    selected = select_top(scored, cfg)
    from playlist.graph.cache import S3PlaylistRegistry
    registry = S3PlaylistRegistry(os.environ["POOL_BUCKET"],
                                  key=cfg["cache"].get("registry_file", "registry.json"),
                                  s3_client=_s3)
    result = create_playlist(spotify, pool, selected, cfg, registry=registry)
    result["scored"] = len(scored)
    result["scoring_failed"] = failed
    return result


def handler(event, context):
    # Direct invoke: {artist, pool_key}. SQS: Records[].body with the same shape.
    if "Records" in event:
        out = []
        for record in event["Records"]:
            msg = json.loads(record["body"])
            out.append(_run(msg.get("artist", ""), msg["pool_key"]))
        return {"results": out}
    return _run(event["artist"], event["pool_key"])
