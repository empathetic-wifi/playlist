"""Output: playlist ordering and Spotify playlist creation.

The finished product is a PUBLIC, NON-COLLABORATIVE playlist under
the operator's own Spotify account (the account whose auth the
scorer uses). No custom cover image in v1 (Spotify's default album
mosaic). Explicit tracks are included unfiltered; unplayable /
greyed-out tracks are skipped at creation (both set in config).

Order: the scored selection first (score order), then the seed's
full discography (release order, album track order preserved — the
discography arrives in that order from the graph builder). The
description marks the split and is held to Spotify's 300-character
description limit.

Returns exactly: {"playlist_id", "playlist_url", "track_count"},
with the URL constructed as https://open.spotify.com/playlist/<id>.
"""
from __future__ import annotations

from ..models import Pool, ScoredTrack, Track

DESCRIPTION_LIMIT = 300


def ordered_tracks(selected: list[ScoredTrack], pool: Pool) -> list[Track]:
    return [s.candidate.track for s in selected] + list(pool.seed_discography)


def name_for(pool: Pool, cfg: dict) -> str:
    return cfg["playlist"]["name_template"].format(artist=pool.seed_artist_name)


def description_for(pool: Pool, cfg: dict, selected_count: int | None = None) -> str:
    n = selected_count if selected_count is not None else int(cfg["playlist"]["size"])
    text = cfg["playlist"]["description_template"].format(size=n, artist=pool.seed_artist_name)
    return text[:DESCRIPTION_LIMIT]


def playable(tracks: list[Track], cfg: dict) -> list[Track]:
    if cfg.get("output", {}).get("skip_unplayable", True):
        return [t for t in tracks if t.is_playable]
    return list(tracks)


def create_playlist(spotify, pool: Pool, selected: list[ScoredTrack], cfg: dict) -> dict:
    out_cfg = cfg.get("output", {})
    user_id = spotify.current_user_id()
    tracks = playable(ordered_tracks(selected, pool), cfg)
    created = spotify.create_playlist(
        user_id,
        name=name_for(pool, cfg),
        description=description_for(pool, cfg, selected_count=len(selected)),
        public=bool(out_cfg.get("public", True)),
        collaborative=bool(out_cfg.get("collaborative", False)),
    )
    spotify.add_playlist_items(created["id"], [f"spotify:track:{t.id}" for t in tracks if t.id])
    return {
        "playlist_id": created["id"],
        "playlist_url": f"https://open.spotify.com/playlist/{created['id']}",
        "track_count": len(tracks),
    }
