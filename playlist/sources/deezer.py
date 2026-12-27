"""Deezer public API client (no auth): discography enumeration and
per-track composer credits. Rate-limited per config."""
from __future__ import annotations

from typing import Any

from .http import get_json, RateLimiter

API = "https://api.deezer.com"


class DeezerClient:
    def __init__(self, rate_limit_per_sec: float = 5.0):
        self.limiter = RateLimiter(rate_limit_per_sec)

    def search_artist(self, name: str) -> dict | None:
        res = get_json(f"{API}/search/artist", params={"q": name}, limiter=self.limiter)
        data = res.get("data", [])
        for it in data:
            if it.get("name", "").casefold() == name.casefold():
                return it
        return data[0] if data else None

    def artist_albums(self, deezer_artist_id: int | str) -> list[dict]:
        res = get_json(f"{API}/artist/{deezer_artist_id}/albums",
                       params={"limit": 100}, limiter=self.limiter)
        return res.get("data", [])

    def album_tracks(self, deezer_album_id: int | str) -> list[dict]:
        res = get_json(f"{API}/album/{deezer_album_id}/tracks",
                       params={"limit": 100}, limiter=self.limiter)
        return res.get("data", [])

    def track(self, deezer_track_id: int | str) -> dict:
        return get_json(f"{API}/track/{deezer_track_id}", limiter=self.limiter)
