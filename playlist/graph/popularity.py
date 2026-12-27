"""Popularity is math. Track popularity (0-100), primary artist
popularity (0-100) and the artist's follower count combine into a
novelty penalty in [0, max_penalty] using config weights. The Jev
significance override waives this penalty — that decision lives in
scoring, which owns both inputs.

Inputs arrive already resolved by graph.popularity_provider
(Spotify first, Deezer fallback). A field that neither source
supplied is None here and contributes 0 to the weighted sum —
missing is neutral, exactly as an explicit 0 has always behaved in
this function. When the follower count came from Deezer's nb_fan,
the caller passes the Deezer log10 reference so the follower term
saturates on the Deezer scale instead of the Spotify one.
"""
from __future__ import annotations

import math


def popularity_penalty(track_popularity: int | None, artist_popularity: int | None,
                       artist_followers: int | None, cfg: dict,
                       followers_log10_ref: float | None = None) -> float:
    p = cfg["popularity"]
    track_popularity = track_popularity or 0
    artist_popularity = artist_popularity or 0
    artist_followers = artist_followers or 0
    ref = float(followers_log10_ref) if followers_log10_ref else float(p["followers_log10_ref"])
    followers_term = 0.0
    if artist_followers > 0:
        followers_term = min(1.0, math.log10(artist_followers) / ref)
    raw = (
        float(p["track_popularity_weight"]) * (track_popularity / 100.0)
        + float(p["artist_popularity_weight"]) * (artist_popularity / 100.0)
        + float(p["followers_weight"]) * followers_term
    )
    return max(0.0, min(float(p["max_penalty"]), raw * float(p["max_penalty"]) / max(
        1e-9, float(p["track_popularity_weight"]) + float(p["artist_popularity_weight"]) + float(p["followers_weight"]))))
