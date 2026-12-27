"""Popularity is math. Spotify track popularity (0-100), primary
artist popularity (0-100) and the artist's follower count combine
into a novelty penalty in [0, max_penalty] using config weights.
The Jev significance override waives this penalty — that decision
lives in scoring, which owns both inputs."""
from __future__ import annotations

import math


def popularity_penalty(track_popularity: int, artist_popularity: int,
                       artist_followers: int, cfg: dict) -> float:
    p = cfg["popularity"]
    followers_term = 0.0
    if artist_followers > 0:
        followers_term = min(1.0, math.log10(artist_followers) / float(p["followers_log10_ref"]))
    raw = (
        float(p["track_popularity_weight"]) * (track_popularity / 100.0)
        + float(p["artist_popularity_weight"]) * (artist_popularity / 100.0)
        + float(p["followers_weight"]) * followers_term
    )
    return max(0.0, min(float(p["max_penalty"]), raw * float(p["max_penalty"]) / max(
        1e-9, float(p["track_popularity_weight"]) + float(p["artist_popularity_weight"]) + float(p["followers_weight"]))))
