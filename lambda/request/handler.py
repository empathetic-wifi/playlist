"""Request Lambda: POST /universes -> enqueue a build job on SQS
and return 202 with the job id. Thin handler; all logic is in the
playlist package and the downstream Lambdas.

Primary input is the picker-picked Spotify artist ID:
    {"artist_id": "<spotify artist id>"}
A bare {"artist": "<name>"} still works via the downstream
exact-name resolution, but when both are present artist_id wins —
the graph builder fetches by ID and ignores the name. Neither
present -> 400.
"""
import json
import os
import uuid

_sqs = None


def _get_sqs():
    """SQS client, created lazily so boto3 is only imported inside
    Lambda (and tests can substitute a fake via this function)."""
    global _sqs
    if _sqs is None:
        import boto3

        _sqs = boto3.client("sqs")
    return _sqs


def _write_queued_record(artist_id: str, job_id: str, artist: str = "") -> str | None:
    """Write the run record (status "queued") that the status
    endpoint polls. Only possible when the seed is already known by
    ID (the picker path) and the pool bucket is configured; a
    name-only request gets its first record from the graph builder
    once the ID is resolved. Returns the run key, threaded through
    the job message so downstream Lambdas update the same record."""
    bucket = os.environ.get("POOL_BUCKET")
    if not bucket or not artist_id:
        return None
    import boto3

    from playlist.runs import S3RunStore, new_run

    key, record = new_run(artist_id, job_id=job_id, artist_name=artist)
    S3RunStore(bucket, s3_client=boto3.client("s3")).write_run(key, record)
    return key


def handler(event, context=None):
    try:
        body = json.loads(event.get("body") or "{}")
    except json.JSONDecodeError:
        return {"statusCode": 400, "body": json.dumps({"error": "invalid JSON body"})}
    artist_id = (body.get("artist_id") or "").strip()
    artist = (body.get("artist") or "").strip()
    if not artist_id and not artist:
        return {"statusCode": 400,
                "body": json.dumps({"error": "missing 'artist_id' (preferred) or 'artist'"})}
    job_id = uuid.uuid4().hex
    msg = {"job_id": job_id}
    if artist_id:
        msg["artist_id"] = artist_id
    if artist:
        msg["artist"] = artist
    run_key = _write_queued_record(artist_id, job_id, artist)
    if run_key:
        msg["run_key"] = run_key
    _get_sqs().send_message(QueueUrl=os.environ["QUEUE_URL"],
                            MessageBody=json.dumps(msg))
    return {"statusCode": 202, "body": json.dumps({"job_id": job_id, **msg})}
