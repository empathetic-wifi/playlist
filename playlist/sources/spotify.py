"""Spotify client (operator's auth). The refresh-token flow takes the
client ID from config (a public value), and the client secret +
refresh token as plain values — the Lambda handlers fetch those from
their individual Secrets Manager entries; local runs read
SPOTIFY_CLIENT_ID / SPOTIFY_CLIENT_SECRET / SPOTIFY_REFRESH_TOKEN
from the environment. Used for artist search, discography
enumeration, popularity, and playlist creation."""
from __future__ import annotations

import base64
import os
import urllib.parse
from typing import Any, Callable, Iterator

from .http import get_json, post_json, SourceError

API = "https://api.spotify.com/v1"
ACCOUNTS = "https://accounts.spotify.com/api/token"

# Personal-tier cap on GET /artists/{id}/albums: Spotify's
# Personal-tier OpenAPI schema gives this endpoint its own limit
# (default 5, maximum 10) instead of the shared QueryLimit maximum
# of 50 that most other endpoints use, and an over-cap limit is a
# hard HTTP 400, not a silent clamp (verified live, Dec 27 2026:
# limit=50 -> HTTP 400 on Olivia Dean's discography). A value fixed
# by the vendor, so it lives here as a code constant per the repo's
# config-placement rule — not in config.yaml, whose page_size stays
# 50 for the endpoints that allow it.
ARTIST_ALBUMS_PAGE_SIZE_MAX = 10


class SpotifyClient:
    def __init__(self, access_token: str, page_size: int = 50):
        self._token = access_token
        self.page_size = page_size

    @classmethod
    def from_credentials(cls, client_id: str, client_secret: str,
                         refresh_token: str, page_size: int = 50,
                         on_refresh_token: Callable[[str], None] | None = None
                         ) -> "SpotifyClient":
        """Exchange a refresh token for an access token. The Lambda
        handlers call this with the client ID from config and the
        secret/token fetched from Secrets Manager.

        Rotation: Spotify may return a NEW refresh_token in the
        refresh response, and the presented one may then be
        invalidated. When the response carries a refresh_token
        different from the one presented, on_refresh_token(new_value)
        is invoked so the caller can persist it (the Lambda handlers
        write it back to Secrets Manager); discarding it would let
        the stored token silently die. A callback failure propagates:
        a loud failed mint beats a silently stale stored token. The
        local-CLI path (from_env) passes no callback and never writes
        anywhere."""
        basic = base64.b64encode(f"{client_id}:{client_secret}".encode()).decode()
        import urllib.request
        data = urllib.parse.urlencode(
            {"grant_type": "refresh_token", "refresh_token": refresh_token}).encode()
        req = urllib.request.Request(ACCOUNTS, data=data, method="POST", headers={
            "Authorization": f"Basic {basic}",
            "Content-Type": "application/x-www-form-urlencoded"})
        import json as _json
        with urllib.request.urlopen(req, timeout=30) as res:
            body = _json.loads(res.read().decode())
        rotated = body.get("refresh_token")
        if on_refresh_token is not None and rotated and rotated != refresh_token:
            on_refresh_token(rotated)
        return cls(body["access_token"], page_size=page_size)

    @classmethod
    def from_env(cls, page_size: int = 50) -> "SpotifyClient":
        cid = os.environ.get("SPOTIFY_CLIENT_ID")
        secret = os.environ.get("SPOTIFY_CLIENT_SECRET")
        refresh = os.environ.get("SPOTIFY_REFRESH_TOKEN")
        missing = [n for n, v in [("SPOTIFY_CLIENT_ID", cid), ("SPOTIFY_CLIENT_SECRET", secret),
                                  ("SPOTIFY_REFRESH_TOKEN", refresh)] if not v]
        if missing:
            raise SystemExit("Missing required environment variable(s): " + ", ".join(missing)
                             + ". Local runs read credentials from the environment only; see README.")
        return cls.from_credentials(cid, secret, refresh, page_size=page_size)

    def _get(self, path: str, params: dict | None = None) -> Any:
        return get_json(API + path, params=params,
                        headers={"Authorization": f"Bearer {self._token}"})

    def _paged(self, path: str, params: dict | None = None,
               page_size: int | None = None) -> Iterator[dict]:
        url_params = {"limit": page_size or self.page_size, "offset": 0, **(params or {})}
        while True:
            page = self._get(path, url_params)
            items = page.get("items", [])
            yield from items
            if not page.get("next") or not items:
                return
            url_params["offset"] += len(items)

    # -- catalogue -------------------------------------------------
    def search_artist(self, name: str) -> dict | None:
        res = self._get("/search", {"q": name, "type": "artist", "limit": 10})
        items = (res.get("artists") or {}).get("items", [])
        for it in items:  # exact-name match first; search returns wrong artists for common names
            if it.get("name", "").casefold() == name.casefold():
                return it
        return items[0] if items else None

    def search_artists(self, query: str, limit: int = 10) -> list[dict]:
        """All matching artists for the picker, as candidate dicts
        (see artist_candidate), ordered by popularity descending —
        Spotify's relevance order breaks popularity ties (stable
        sort). Unlike search_artist (internal, exact-name), this
        keeps every match: the picker exists so the user can choose
        between same-name artists, and the build keys off the picked
        artist's id, never the name string."""
        limit = max(1, min(int(limit), 10))  # Personal-tier search limit cap is 10 (Dec 2026 tier rules)
        res = self._get("/search", {"q": query, "type": "artist", "limit": limit})
        items = (res.get("artists") or {}).get("items", [])
        out = [artist_candidate(it) for it in items]
        out.sort(key=lambda a: a["popularity"], reverse=True)
        return out[:limit]

    def get_artist(self, artist_id: str) -> dict:
        """Fetch one artist directly by Spotify ID — the seed
        resolution path for picker-picked artists, where the ID is
        known and no name search is involved."""
        return self._get(f"/artists/{artist_id}")

    def artist(self, artist_id: str) -> dict:
        return self.get_artist(artist_id)

    def artist_albums(self, artist_id: str) -> list[dict]:
        # Capped at ARTIST_ALBUMS_PAGE_SIZE_MAX (Personal tier);
        # _paged still walks `next` until the discography is done.
        return list(self._paged(f"/artists/{artist_id}/albums",
                                {"include_groups": "album,single,compilation,appears_on"},
                                page_size=min(self.page_size, ARTIST_ALBUMS_PAGE_SIZE_MAX)))

    def album_tracks(self, album_id: str) -> list[dict]:
        return list(self._paged(f"/albums/{album_id}/tracks"))

    def tracks(self, track_ids: list[str]) -> list[dict]:
        """Batch-fetch full track objects. NOT used by discography
        hydration any more: on the Personal tier this endpoint
        counts quota per ID, and hydrating whole discographies
        through it exhausted the account quota (Dec 27 2026) — the
        graph builder hydrates from album-track listings instead.
        Kept for callers that genuinely need full objects (ISRC,
        popularity) for a bounded set of IDs."""
        out = []
        for i in range(0, len(track_ids), 50):
            res = self._get("/tracks", {"ids": ",".join(track_ids[i:i + 50])})
            out.extend(t for t in res.get("tracks", []) if t)
        return out

    # -- playlists ---------------------------------------------------
    def create_playlist(self, name: str, description: str,
                        public: bool = True, collaborative: bool = False) -> dict:
        # POST /users/{id}/playlists was removed from the Personal-tier
        # surface (Dec 2026); playlist creation goes through /me.
        return post_json(f"{API}/me/playlists",
                         {"name": name, "description": description,
                          "public": public, "collaborative": collaborative},
                         headers={"Authorization": f"Bearer {self._token}"})

    def playlist_items(self, playlist_id: str) -> list[str]:
        """Track ids currently in the playlist, in playlist order.
        Raises SourceError with 'HTTP 404' in the message when the
        playlist no longer exists."""
        ids = []
        for item in self._paged(f"/playlists/{playlist_id}/items"):
            track = item.get("track") or item.get("item") or {}
            if track.get("id"):
                ids.append(track["id"])
        return ids

    def add_playlist_items(self, playlist_id: str, uris: list[str]) -> None:
        for i in range(0, len(uris), 100):
            post_json(f"{API}/playlists/{playlist_id}/items",
                      {"uris": uris[i:i + 100]},
                      headers={"Authorization": f"Bearer {self._token}"})


def _external_url(obj: dict, kind: str, obj_id: str) -> str:
    """The Spotify web URL for an object: the API's own
    external_urls.spotify when the object carries it, else the
    canonical open.spotify.com URL built from the id. Simplified
    objects (e.g. album-track listings) may carry no external_urls
    at all — the fallback keeps the link-back working for them.
    Empty string only when there is no id to build from."""
    url = (obj.get("external_urls") or {}).get("spotify")
    if url:
        return url
    return f"https://open.spotify.com/{kind}/{obj_id}" if obj_id else ""


def artist_candidate(a: dict) -> dict:
    """Normalise a Spotify artist object into the picker candidate
    shape: {id, name, image_url, followers, popularity, genres,
    spotify_url}. image_url is the image closest to 300px wide
    (dropdown-sized), or None when the artist has no image.
    spotify_url is the artist's page on Spotify (Developer Policy
    attribution link-back for the displayed name/image)."""
    images = [im for im in (a.get("images") or []) if im.get("url")]
    image_url = None
    if images:
        image_url = min(images, key=lambda im: abs((im.get("width") or 0) - 300))["url"]
    return {
        "id": a.get("id", ""),
        "name": a.get("name", ""),
        "image_url": image_url,
        "followers": int((a.get("followers") or {}).get("total", 0) or 0),
        "popularity": int(a.get("popularity", 0) or 0),
        "genres": list(a.get("genres") or []),
        "spotify_url": _external_url(a, "artist", a.get("id", "")),
    }


def track_from_spotify(t: dict, album: dict | None = None) -> dict:
    """Normalise a Spotify track object (optionally with its album
    object) into the playlist Track dict shape. popularity stays
    None when Spotify does not supply the field (Personal-tier apps
    receive no popularity) so the popularity provider can tell
    "absent" apart from a real 0 and fall back to Deezer.
    spotify_url / album_url are the Developer Policy attribution
    link-backs for the track and its album."""
    alb = album or t.get("album") or {}
    images = [im for im in (alb.get("images") or []) if im.get("url")]
    image_url = ""
    if images:
        image_url = min(images, key=lambda im: abs((im.get("width") or 0) - 300))["url"]
    return {
        "id": t.get("id", ""),
        "title": t.get("name", ""),
        "artist_ids": [a.get("id", "") for a in t.get("artists", [])],
        "artist_names": [a.get("name", "") for a in t.get("artists", [])],
        "album_id": alb.get("id", ""),
        "album_name": alb.get("name", ""),
        "album_type": alb.get("album_type", ""),
        "release_date": alb.get("release_date", ""),
        "track_number": t.get("track_number", 0),
        "duration_ms": t.get("duration_ms", 0),
        "isrc": (t.get("external_ids") or {}).get("isrc", ""),
        "popularity": t.get("popularity"),
        "image_url": image_url,
        "spotify_url": _external_url(t, "track", t.get("id", "")),
        "album_url": _external_url(alb, "album", alb.get("id", "")),
        "explicit": bool(t.get("explicit", False)),
        "is_playable": bool(t.get("is_playable", True)),
    }
