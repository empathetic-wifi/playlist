"""Status Lambda: GET /universes/{artist_id} -> the latest run
record for that artist, for the frontend's polling loop.

Returns 200 {"status": queued|building|scoring|done|failed,
"playlist_id", "playlist_url", "track_count", "added_count",
"updated_at"} — plus "tracks" (the ranked top-100 with cover art)
once the run is done. 404 when the artist has neither a run record
nor a registry entry. Read-only; the store factory is kept behind
one function so tests can substitute a local store.
"""
import os

from playlist.responses import respond


def _make_store():
    from playlist.runs import S3RunStore
    return S3RunStore(os.environ["POOL_BUCKET"])


def handler(event, context=None):
    params = (event or {}).get("pathParameters") or {}
    artist_id = (params.get("artist_id") or "").strip()
    if not artist_id:
        return respond(400, {"error": "missing 'artist_id' path parameter"})
    from playlist.runs import status_payload
    payload = status_payload(_make_store(), artist_id)
    if payload is None:
        return respond(404, {"error": f"no universe found for artist {artist_id}"})
    return respond(200, payload)
