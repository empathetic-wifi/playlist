"""Request Lambda: POST /universes {artist} -> enqueue a build job
on SQS and return 202 with the job id. Thin handler; all logic is in
the playlist package and the downstream Lambdas."""
import json
import os
import uuid

import boto3

_sqs = boto3.client("sqs")


def handler(event, context):
    try:
        body = json.loads(event.get("body") or "{}")
    except json.JSONDecodeError:
        return {"statusCode": 400, "body": json.dumps({"error": "invalid JSON body"})}
    artist = (body.get("artist") or "").strip()
    if not artist:
        return {"statusCode": 400, "body": json.dumps({"error": "missing 'artist'"})}
    job_id = uuid.uuid4().hex
    _sqs.send_message(QueueUrl=os.environ["QUEUE_URL"],
                      MessageBody=json.dumps({"job_id": job_id, "artist": artist}))
    return {"statusCode": 202, "body": json.dumps({"job_id": job_id, "artist": artist})}
