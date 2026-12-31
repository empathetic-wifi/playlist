"""Popularity provider: stats.fm fields, with the source of every
field logged in the pool record.

stats.fm carries Spotify's own numbers, so each popularity field
has exactly one possible source:

  track popularity : the track's spotifyPopularity from stats.fm
  artist popularity: the artist's spotifyPopularity from stats.fm
  followers        : the artist's follower count from stats.fm

A field stats.fm did not supply stays missing (None); the penalty
math treats None exactly as it treats an explicit 0 — the term
contributes nothing (neutral, no penalty and no bonus).
"""
from __future__ import annotations

_FIELDS = ("track_popularity", "artist_popularity", "followers")


def new_counts() -> dict[str, dict[str, int]]:
    """Fresh per-field source counter, threaded through a build."""
    return {f: {"statsfm": 0, "missing": 0} for f in _FIELDS}


def resolve_artist_stats(statsfm_artist: dict | None, counts: dict) -> dict:
    """One artist's {popularity, followers} from their stats.fm
    record, with the per-field sources counted."""
    record = statsfm_artist or {}
    popularity = record.get("spotifyPopularity")
    followers = record.get("followers")
    counts["artist_popularity"]["statsfm" if popularity is not None else "missing"] += 1
    counts["followers"]["statsfm" if followers is not None else "missing"] += 1
    return {"popularity": popularity, "followers": followers}


def note_track_popularity(track, counts: dict) -> None:
    """Count the source of a candidate track's popularity (the
    track arrives with stats.fm's value already on it)."""
    counts["track_popularity"]["statsfm" if track.popularity is not None else "missing"] += 1


def finish_counts(counts: dict, total_candidates: int) -> dict:
    """Assemble the pool-level popularity log: per-field source
    counts plus coverage % (share of candidate tracks whose track
    popularity was resolved)."""
    resolved = counts["track_popularity"]["statsfm"]
    stats = dict(counts)
    stats["coverage_pct"] = round(100.0 * resolved / total_candidates, 1) if total_candidates else 0.0
    return stats
