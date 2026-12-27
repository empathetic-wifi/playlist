"""MusicBrainz public API client (no auth, 1 req/s etiquette):
recording/work relationships — writing, production, performance,
technical, arrangement credits, samples and covers at the work level,
plus artist relationships (membership)."""
from __future__ import annotations

from typing import Any

from .http import get_json, RateLimiter

API = "https://musicbrainz.org/ws/2"


class MusicBrainzClient:
    def __init__(self, user_agent: str, rate_limit_per_sec: float = 1.0):
        self.headers = {"User-Agent": user_agent, "Accept": "application/json"}
        self.limiter = RateLimiter(rate_limit_per_sec)

    def _get(self, path: str, params: dict | None = None) -> Any:
        return get_json(API + path, params={"fmt": "json", **(params or {})},
                        headers=self.headers, limiter=self.limiter)

    def search_artist(self, name: str) -> dict | None:
        res = self._get("/artist", {"query": f'artist:"{name}"', "limit": 5})
        artists = res.get("artists", [])
        for a in artists:
            if a.get("name", "").casefold() == name.casefold():
                return a
        return artists[0] if artists else None

    def artist_recordings(self, mbid: str, limit: int = 100) -> list[dict]:
        """Recordings credited to the artist, with artist credits and
        recording relationships (samples, covers, remixes)."""
        out, offset = [], 0
        while True:
            res = self._get("/recording", {"artist": mbid, "inc": "artist-credits+recording-rels+work-rels",
                                           "limit": limit, "offset": offset})
            batch = res.get("recordings", [])
            out.extend(batch)
            offset += len(batch)
            if offset >= res.get("recording-count", 0) or not batch:
                return out

    def artist_with_relations(self, mbid: str) -> dict:
        return self._get(f"/artist/{mbid}", {"inc": "artist-rels"})

    def release_with_credits(self, mbid: str) -> dict:
        """A release with per-track artist credits and release-level
        relationships (producer/engineer/arranger roles live here)."""
        return self._get(f"/release/{mbid}", {"inc": "recordings+artist-credits+release-rels+recording-rels"})
