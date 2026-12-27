"""Discogs client (token auth, DISCOGS_TOKEN): per-release liner-note
credits — the production/performance/technical/arranger pipeline.
Role strings arrive raw and are parsed in playlist.graph.ties."""
from __future__ import annotations

import os
from typing import Any

from .http import get_json, RateLimiter

API = "https://api.discogs.com"


class DiscogsClient:
    def __init__(self, token: str, rate_limit_per_min: int = 60):
        self.headers = {"Authorization": f"Discogs token={token}",
                        "User-Agent": "playlist/0.1.0"}
        self.limiter = RateLimiter(rate_limit_per_min / 60.0)

    @classmethod
    def from_env(cls, rate_limit_per_min: int = 60) -> "DiscogsClient":
        token = os.environ.get("DISCOGS_TOKEN")
        if not token:
            raise SystemExit("Missing required environment variable: DISCOGS_TOKEN. "
                             "Local runs read credentials from the environment only; see README.")
        return cls(token, rate_limit_per_min=rate_limit_per_min)

    def search_artist(self, name: str) -> dict | None:
        res = get_json(f"{API}/database/search", params={"q": name, "type": "artist"},
                       headers=self.headers, limiter=self.limiter)
        results = res.get("results", [])
        return results[0] if results else None

    def artist_releases(self, discogs_artist_id: int | str) -> list[dict]:
        res = get_json(f"{API}/artists/{discogs_artist_id}/releases",
                       params={"per_page": 100, "sort": "year"},
                       headers=self.headers, limiter=self.limiter)
        return res.get("releases", [])

    def release(self, discogs_release_id: int | str) -> dict:
        """Full release object incl. extraartists (role credits) and tracklist."""
        return get_json(f"{API}/releases/{discogs_release_id}",
                        headers=self.headers, limiter=self.limiter)
