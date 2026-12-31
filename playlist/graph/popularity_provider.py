"""Popularity provider seam: per-field preference Spotify -> Deezer,
with the source of every field logged in the pool record.

Why this exists: the operator's Spotify app sits on the Personal
tier, whose responses carry no artist followers and no popularity
fields (Dec 2026 tier rules). The popularity math still needs its
three inputs, so each field is resolved independently:

  track popularity : Spotify track.popularity when present/non-null,
                     else Deezer track rank via ISRC lookup,
                     else missing. (Since the quota fix, Spotify
                     tracks hydrate from album listings and carry
                     neither popularity nor ISRC, so in practice
                     this resolves to missing for Spotify-sourced
                     candidates; the ISRC join remains for any track
                     that arrives with one.)
  artist popularity: Spotify artist.popularity when present,
                     else a Deezer artist popularity/rank field when
                     the Deezer artist record carries one,
                     else missing.
  followers        : Spotify artist.followers.total when present,
                     else Deezer nb_fan, else missing.

Missing after both sources stays missing (None); the penalty math
treats None exactly as it has always treated an explicit 0 — the
term contributes nothing (neutral, no penalty and no bonus).

Deezer rank is a 0..~1,000,000 score (not a percentile); the
normalisation to the 0-100 scale is rank / 10,000, clamped — a
starting approximation, stated here so it can be recalibrated from
real pool data later. Deezer nb_fan runs on a smaller scale than
Spotify followers, so a Deezer-sourced follower count carries its
own log10 saturation reference (config
popularity.deezer_followers_log10_ref) into the artist stats, and
the penalty uses that reference for that artist.
"""
from __future__ import annotations

from ..sources.http import SourceError

DEEZER_RANK_MAX = 1_000_000
DEFAULT_DEEZER_FOLLOWERS_LOG10_REF = 6.5

_FIELDS = ("track_popularity", "artist_popularity", "followers")


def normalize_deezer_rank(rank: float | int | None) -> int | None:
    """Deezer rank (0..~1,000,000) -> 0-100, clamped. None in, None out."""
    if rank is None:
        return None
    return max(0, min(100, round(float(rank) * 100.0 / DEEZER_RANK_MAX)))


def new_counts() -> dict[str, dict[str, int]]:
    """Fresh per-field source counter, threaded through a build."""
    return {f: {"spotify": 0, "deezer": 0, "missing": 0} for f in _FIELDS}


def _deezer_artist(name: str, deezer, warnings: list[str], cache: dict) -> dict | None:
    if deezer is None or not name:
        return None
    if name not in cache:
        try:
            cache[name] = deezer.search_artist(name)
        except SourceError as e:
            warnings.append(f"deezer popularity lookup for '{name}': {e}")
            cache[name] = None
    return cache[name]


def resolve_artist_stats(name: str, sp_artist: dict, deezer, cfg: dict,
                         counts: dict, warnings: list[str],
                         dz_cache: dict) -> dict:
    """Resolve one artist's {popularity, followers} with per-field
    Spotify -> Deezer preference. Returns the artist_stats entry;
    a Deezer-sourced follower count adds "followers_log10_ref" so
    the penalty saturates on the Deezer scale for this artist."""
    popularity = sp_artist.get("popularity")
    followers = (sp_artist.get("followers") or {}).get("total")
    pop_source = "spotify" if popularity is not None else None
    fol_source = "spotify" if followers is not None else None

    if (popularity is None or followers is None) and deezer is not None:
        dz = _deezer_artist(name, deezer, warnings, dz_cache)
        if dz:
            if popularity is None:
                dz_pop = dz.get("popularity")
                if dz_pop is None:
                    dz_pop = normalize_deezer_rank(dz.get("rank"))
                if dz_pop is not None:
                    popularity, pop_source = int(dz_pop), "deezer"
            if followers is None and dz.get("nb_fan") is not None:
                followers, fol_source = int(dz["nb_fan"]), "deezer"

    counts["artist_popularity"][pop_source or "missing"] += 1
    counts["followers"][fol_source or "missing"] += 1
    stats: dict = {"popularity": popularity, "followers": followers}
    if fol_source == "deezer":
        ref = DEFAULT_DEEZER_FOLLOWERS_LOG10_REF
        if cfg:
            ref = float(cfg.get("popularity", {}).get(
                "deezer_followers_log10_ref", ref))
        stats["followers_log10_ref"] = ref
    return stats


def resolve_track_popularity(track, deezer, counts: dict,
                             isrc_cache: dict) -> None:
    """Fill track.popularity from Deezer rank (via ISRC) when Spotify
    supplied none. Mutates the track; records the source in counts."""
    if track.popularity is not None:
        counts["track_popularity"]["spotify"] += 1
        return
    rank = None
    if deezer is not None and track.isrc:
        if track.isrc not in isrc_cache:
            try:
                dz = deezer.track_by_isrc(track.isrc)
            except SourceError:
                dz = None
            isrc_cache[track.isrc] = (dz or {}).get("rank")
        rank = isrc_cache[track.isrc]
    resolved = normalize_deezer_rank(rank)
    if resolved is not None:
        track.popularity = resolved
        counts["track_popularity"]["deezer"] += 1
    else:
        counts["track_popularity"]["missing"] += 1


def finish_counts(counts: dict, total_candidates: int) -> dict:
    """Assemble the pool-level popularity log from the build's shared
    counts: per-field source counts plus coverage % (share of
    candidate tracks whose track popularity was resolved from either
    source)."""
    resolved = counts["track_popularity"]["spotify"] + counts["track_popularity"]["deezer"]
    stats = dict(counts)
    stats["coverage_pct"] = round(100.0 * resolved / total_candidates, 1) if total_candidates else 0.0
    return stats
