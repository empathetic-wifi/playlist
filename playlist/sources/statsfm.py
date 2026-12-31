"""stats.fm public API client (no key): the catalogue.

stats.fm's job in the list-mode backend is tracks, and only
tracks: given Spotify artist IDs it returns the artist's top
tracks — each carrying its Spotify track ID (the link in the
finished list), ISRC, and Spotify popularity — plus the artist's
Spotify popularity and follower counts, which are the popularity
arithmetic's inputs.

stats.fm makes no identity decisions: its name search is used only
as a fallback resolver when the Wikidata crosswalk cannot place an
artist, and a name-search hit is only ever accepted on an exact
name match or a Spotify-ID match.

stats.fm publishes no pacing rule, so top-track fetches for the
tied artists of a build run fully parallel (ThreadPoolExecutor);
self.calls counts every HTTP call for the job record.
"""
from __future__ import annotations

import threading
from concurrent.futures import ThreadPoolExecutor
from typing import Any

from .http import get_json

API = "https://api.stats.fm/api/v1"


class StatsFmClient:
    def __init__(self, user_agent: str = "imsoniche/0.1 ( list-mode backend )",
                 max_workers: int = 8):
        self.headers = {"User-Agent": user_agent}
        self.max_workers = max_workers
        self.calls = 0
        self._lock = threading.Lock()

    def _get(self, path: str, params: dict | None = None) -> Any:
        with self._lock:
            self.calls += 1
        return get_json(API + path, params=params, headers=self.headers)

    def search_artists(self, name: str, limit: int = 10) -> list[dict]:
        """Name search: [{id (stats.fm), name, externalIds:
        {spotify: [...]}}]. Fallback resolution only."""
        res = self._get("/search", {"query": name, "type": "artist", "limit": limit})
        return (res.get("items") or {}).get("artists", [])

    def artist(self, statsfm_id: int) -> dict:
        """One artist record: {id, name, followers,
        spotifyPopularity, externalIds: {spotify: [...]}}."""
        res = self._get(f"/artists/{statsfm_id}")
        return res.get("item") or {}

    def top_tracks(self, statsfm_id: int, limit: int = 10) -> list[dict]:
        """The artist's top tracks: [{id (stats.fm), name, artists,
        albums, externalIds: {spotify: [...]}, isrc,
        spotifyPopularity}]."""
        res = self._get(f"/artists/{statsfm_id}/tracks", {"limit": limit})
        return res.get("items") or []

    def top_tracks_parallel(self, statsfm_ids: list[int],
                            limit: int = 10) -> dict[int, list[dict]]:
        """Top tracks for many artists, fetched concurrently.
        Returns {statsfm_id: [tracks]}; an artist whose fetch fails
        maps to an empty list (the caller records the warning)."""
        if not statsfm_ids:
            return {}
        with ThreadPoolExecutor(max_workers=self.max_workers) as ex:
            results = list(ex.map(lambda i: self._top_or_empty(i, limit),
                                  statsfm_ids))
        return dict(zip(statsfm_ids, results))

    def _top_or_empty(self, statsfm_id: int, limit: int) -> list[dict]:
        try:
            return self.top_tracks(statsfm_id, limit)
        except Exception:
            return []

    @staticmethod
    def spotify_ids_of(record: dict) -> list[str]:
        return list((record.get("externalIds") or {}).get("spotify") or [])

    @classmethod
    def match_by_spotify(cls, candidates: list[dict],
                         spotify_ids: set[str]) -> dict | None:
        """The candidate whose externalIds carry one of the given
        Spotify artist IDs — the only name-search acceptance that
        counts as verified identity."""
        for a in candidates:
            if set(cls.spotify_ids_of(a)) & spotify_ids:
                return a
        return None

    @classmethod
    def match_exact_name(cls, candidates: list[dict], name: str) -> dict | None:
        """Fallback acceptance: an exact (case-insensitive) name
        match. Unverified — the caller marks it as such."""
        for a in candidates:
            if a.get("name", "").casefold() == name.casefold():
                return a
        return None
