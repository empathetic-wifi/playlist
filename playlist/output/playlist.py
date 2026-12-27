"""Output: playlist ordering and Spotify playlist creation.

Order: the scored selection first (score order), then the seed's
full discography (release order, album track order preserved — the
discography arrives in that order from the graph builder). The
description marks the split, per the spec."""
from __future__ import annotations

from ..models import Pool, ScoredTrack, Track


def ordered_tracks(selected: list[ScoredTrack], pool: Pool) -> list[Track]:
    return [s.candidate.track for s in selected] + list(pool.seed_discography)


def description_for(pool: Pool, cfg: dict, selected_count: int | None = None) -> str:
    n = selected_count if selected_count is not None else int(cfg["playlist"]["size"])
    return cfg["playlist"]["description_template"].format(size=n, artist=pool.seed_artist_name)


def create_playlist(spotify, pool: Pool, selected: list[ScoredTrack], cfg: dict) -> dict:
    user_id = spotify.current_user_id()
    tracks = ordered_tracks(selected, pool)
    created = spotify.create_playlist(
        user_id,
        name=f"{pool.seed_artist_name} universe",
        description=description_for(pool, cfg, selected_count=len(selected)),
    )
    spotify.add_playlist_items(created["id"], [f"spotify:track:{t.id}" for t in tracks if t.id])
    return {"playlist_id": created["id"], "url": (created.get("external_urls") or {}).get("spotify", ""),
            "track_count": len(tracks), "scored_count": len(selected)}
