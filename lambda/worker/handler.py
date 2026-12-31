"""The list-mode worker Lambda: one function behind the whole API.

  GET  /search?q=<name>     -> {"candidates": [...]} — Wikidata
                               candidates carrying a music-source
                               ID (MusicBrainz or Spotify artist);
                               names with none return an empty
                               list, by design. The visitor picks
                               one. The pick is the identity
                               decision: nothing downstream re-picks.
  GET  /search/deezer?q=    -> {"candidates": [...]} — the Deezer
                               discovery leg: name-matched,
                               fan-deduped Deezer artists. A Deezer
                               candidate is a name only; its
                               identity is resolved at build time.
                               A failed Deezer call returns an
                               empty list (the client swallows it):
                               the leg contributes what it has.
  POST /lists               -> 202 {"job_id": ...} — body is the
                               picked candidate bundle {qid, mbid,
                               spotify_id, name} or a Deezer pick
                               {name, deezer_id, nb_fan, nb_album}. Creates
                               the job record (status queued) and
                               starts the build by invoking this
                               same function asynchronously.
  GET  /lists/{job_id}      -> the job payload: status, stage and
                               per-stage timings/stats while
                               building; the finished list when
                               done.
  (async self-invocation)   -> {"job_id", "bundle"}: runs the build
                               (playlist.worker.run_list_job).

One function because the two halves have opposite shapes and
nothing between them: search is a fast synchronous read, the
build is a minutes-long job the request path only starts. The
TypeSafe key is read from SSM at build time — the template
parameter TYPESAFE_API_KEY_PARAM names its parameter (the global
Empathetic Wifi one); the key value never appears in the
template, the environment, or a log.
"""
import json
import os
import traceback
import uuid

from playlist.responses import respond


# -- wiring (behind functions so tests can substitute fakes) ----------

def _config():
    from playlist.config import load_config
    return load_config()


def _store():
    from playlist.runs import S3JobStore
    return S3JobStore(os.environ["JOB_BUCKET"])


def _source_clients(cfg):
    from playlist.sources.deezer import DeezerClient
    from playlist.sources.musicbrainz import MusicBrainzClient
    from playlist.sources.statsfm import StatsFmClient
    from playlist.sources.wikidata import WikidataClient
    return {
        "deezer": DeezerClient(
            user_agent=cfg["sources"]["deezer"]["user_agent"]),
        "musicbrainz": MusicBrainzClient(
            user_agent=cfg["sources"]["musicbrainz"]["user_agent"],
            rate_limit_per_sec=float(cfg["sources"]["musicbrainz"]["rate_limit_per_sec"])),
        "wikidata": WikidataClient(
            rate_limit_per_sec=float(cfg["sources"]["wikidata"]["rate_limit_per_sec"])),
        "statsfm": StatsFmClient(
            max_workers=int(cfg["sources"]["statsfm"]["max_workers"])),
    }


def _jev(cfg):
    import boto3

    from playlist.jev_client import JevClient
    ssm = boto3.client("ssm")
    value = ssm.get_parameter(Name=os.environ["TYPESAFE_API_KEY_PARAM"],
                              WithDecryption=True)["Parameter"]["Value"]
    return JevClient(api_key=value, model=cfg["jev"]["model"],
                     timeout_s=cfg["jev"]["timeout_s"])


def _invoke_self(job_id: str, bundle: dict) -> None:
    import boto3

    lam = boto3.client("lambda")
    lam.invoke(FunctionName=os.environ["AWS_LAMBDA_FUNCTION_NAME"],
               InvocationType="Event",
               Payload=json.dumps({"job_id": job_id, "bundle": bundle}).encode())


# -- routes ------------------------------------------------------------

def _search(event):
    params = (event or {}).get("queryStringParameters") or {}
    q = (params.get("q") or "").strip()
    if not q:
        return respond(400, {"error": "missing or empty 'q' query parameter"})
    cfg = _config()
    default_limit = int(cfg.get("search", {}).get("default_limit", 10))
    raw_limit = params.get("limit")
    if raw_limit is None:
        limit = default_limit
    else:
        try:
            limit = int(raw_limit)
        except (TypeError, ValueError):
            return respond(400, {"error": "'limit' must be an integer"})
    limit = max(1, min(limit, 25))
    from playlist.identity import search_candidates_wikidata
    clients = _source_clients(cfg)
    candidates = search_candidates_wikidata(q, clients["wikidata"],
                                            limit=limit)
    return respond(200, {"candidates": [c.to_payload() for c in candidates]})


def _search_deezer(event):
    params = (event or {}).get("queryStringParameters") or {}
    q = (params.get("q") or "").strip()
    if not q:
        return respond(400, {"error": "missing or empty 'q' query parameter"})
    cfg = _config()
    from playlist.identity import search_candidates_deezer
    clients = _source_clients(cfg)
    return respond(200, {"candidates": search_candidates_deezer(
        q, clients["deezer"])})


def _create_list(event):
    try:
        body = json.loads((event or {}).get("body") or "{}")
    except json.JSONDecodeError:
        return respond(400, {"error": "request body must be JSON"})
    if not isinstance(body, dict):
        return respond(400, {"error": "request body must be a JSON object"})
    bundle = {"qid": body.get("qid"), "mbid": body.get("mbid"),
              "spotify_id": body.get("spotify_id"),
              "deezer_id": body.get("deezer_id"),
              "nb_fan": body.get("nb_fan"),
              "nb_album": body.get("nb_album"),
              "name": (body.get("name") or "").strip()}
    if not bundle["name"] or not (bundle["qid"] or bundle["mbid"]
                                  or bundle["spotify_id"]
                                  or bundle["deezer_id"]):
        return respond(400, {"error": "a picked candidate is required: "
                                     "'name' plus at least one of "
                                     "'qid', 'mbid', 'spotify_id', "
                                     "'deezer_id'"})
    from playlist.runs import job_key, new_job
    job_id = uuid.uuid4().hex
    key, record = new_job(job_id, bundle)
    _store().write_job(key, record)
    _invoke_self(job_id, bundle)
    return respond(202, {"job_id": job_id})


def _get_list(event):
    params = (event or {}).get("pathParameters") or {}
    job_id = params.get("job_id") or ""
    if not job_id:
        return respond(400, {"error": "missing job id"})
    from playlist.runs import job_key, job_payload
    record = _store().read_job(job_key(job_id))
    if record is None:
        return respond(404, {"error": "job not found"})
    return respond(200, job_payload(record))


def _run_build(event):
    from playlist.runs import job_key
    from playlist.worker import run_list_job
    cfg = _config()
    clients = _source_clients(cfg)
    clients["jev"] = _jev(cfg)
    run_list_job(_store(), job_key(event["job_id"]), event.get("bundle") or {},
                 cfg, statsfm=clients["statsfm"],
                 musicbrainz=clients["musicbrainz"],
                 wikidata=clients["wikidata"], jev=clients["jev"])
    return {"ok": True}


def handler(event, context=None):
    event = event or {}
    # Async build invocation: our own payload shape, no requestContext.
    if event.get("job_id") and "requestContext" not in event:
        try:
            return _run_build(event)
        except Exception:
            traceback.print_exc()
            return {"ok": False}
    http = (event.get("requestContext") or {}).get("http") or {}
    method = (event.get("httpMethod") or http.get("method") or "").upper()
    path = event.get("path") or http.get("path") or event.get("resource") or ""
    try:
        if method == "GET" and path.endswith("/search/deezer"):
            return _search_deezer(event)
        if method == "GET" and path.endswith("/search"):
            return _search(event)
        if method == "POST" and path.endswith("/lists"):
            return _create_list(event)
        if method == "GET" and "/lists/" in path:
            return _get_list(event)
        return respond(404, {"error": "not found"})
    except Exception:
        traceback.print_exc()
        return respond(500, {"error": "internal error"})
