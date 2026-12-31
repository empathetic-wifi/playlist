"""MusicBrainz public API client (no auth, 1 req/s etiquette):
the tie graph — recording/work relationships (writing, production,
performance, technical credits, samples and covers at the work
level) plus artist relationships (membership, collaboration).

MusicBrainz's job in the list-mode backend is evidence, and only
evidence: who is connected to whom, on what proof. It is never
asked for popularity.

IO rules (the full limits, deliberately):
  - requests are paced at exactly the 1 req/s average the service
    allows — the limiter is the pace, never a burst;
  - every artist lookup carries the full inc bundle
    (artist-rels+recording-rels+work-rels+url-rels) so one paced
    call returns every relation family the build reads;
  - collections are browsed at limit=100 (the browse cap), never
    the default 25, and never via lookup inc — a lookup's linked
    collections truncate at 25, oldest first.

503/429 responses (the service sheds load under its global cap)
are retried with backoff inside the pacing limiter; every attempt
counts in self.calls, which the job record reports per stage.
"""
from __future__ import annotations

import time
from typing import Any

from .http import get_json, RateLimiter, RateLimitError, SourceError

API = "https://musicbrainz.org/ws/2"

# The full relation bundle for artist lookups: every relation
# family the tie collection reads, in one paced call.
FULL_INC = "artist-rels+recording-rels+work-rels+url-rels"
RECORDINGS_INC = "artist-credits+artist-rels+recording-rels+work-rels"


class MusicBrainzClient:
    def __init__(self, user_agent: str, rate_limit_per_sec: float = 1.0,
                 max_attempts: int = 8, sleep=time.sleep):
        self.headers = {"User-Agent": user_agent, "Accept": "application/json"}
        self.limiter = RateLimiter(rate_limit_per_sec)
        self.max_attempts = max_attempts
        self._sleep = sleep
        self.calls = 0

    def _get(self, path: str, params: dict | None = None) -> Any:
        last: Exception | None = None
        for attempt in range(self.max_attempts):
            self.calls += 1
            try:
                return get_json(API + path,
                                params={"fmt": "json", **(params or {})},
                                headers=self.headers, limiter=self.limiter)
            except RateLimitError as e:  # HTTP 429
                last = e
            except SourceError as e:
                if "HTTP 503" not in str(e):
                    raise
                last = e  # 503: the service is shedding load; back off
            if attempt + 1 < self.max_attempts:
                self._sleep(min(30.0, 2.0 * (attempt + 1)))
        raise SourceError(f"MusicBrainz gave up on {path}: {last}")

    def search_artists(self, name: str, limit: int = 10) -> list[dict]:
        """All artist search candidates for a name (never pre-picked:
        identity resolution reads the whole list)."""
        res = self._get("/artist", {"query": f'artist:"{name}"', "limit": limit})
        return res.get("artists", [])

    def search_artist(self, name: str) -> dict | None:
        artists = self.search_artists(name, limit=5)
        for a in artists:
            if a.get("name", "").casefold() == name.casefold():
                return a
        return artists[0] if artists else None

    def artist_full(self, mbid: str) -> dict:
        """One artist with the full relation bundle: artist,
        recording and work relations plus URL relations (the
        Spotify-ID attestation lives in the URL relations)."""
        return self._get(f"/artist/{mbid}", {"inc": FULL_INC})

    def artist_with_relations(self, mbid: str) -> dict:
        return self.artist_full(mbid)

    def artist_recordings(self, mbid: str, limit: int = 100,
                          max_items: int | None = None) -> list[dict]:
        """Recordings credited to the artist, browsed at the full
        limit=100 page size, with artist credits and recording /
        work / artist relationships (samples, covers, remixes,
        credits). max_items stops paging early (the tie collection
        scans a bounded slice of a prolific artist's recordings)."""
        out, offset = [], 0
        while True:
            res = self._get("/recording", {"artist": mbid, "inc": RECORDINGS_INC,
                                           "limit": limit, "offset": offset})
            batch = res.get("recordings", [])
            out.extend(batch)
            offset += len(batch)
            if offset >= res.get("recording-count", 0) or not batch:
                return out
            if max_items is not None and len(out) >= max_items:
                return out[:max_items]

    def release_with_credits(self, mbid: str) -> dict:
        """A release with per-track artist credits and release-level
        relationships (producer/engineer/arranger roles live here)."""
        return self._get(f"/release/{mbid}", {"inc": "recordings+artist-credits+release-rels+recording-rels"})
