"""Output: playlist ordering and Spotify playlist creation.

The finished product is a PUBLIC, NON-COLLABORATIVE playlist under
the operator's own Spotify account (the account whose auth the
scorer uses), branded imsoniche: "<artist> is so niche <emoji>",
artist name lowercased. No custom cover image in v1 (Spotify's
default album mosaic). Explicit tracks are included unfiltered;
unplayable / greyed-out tracks are skipped at creation (both set in
config).

Playlists are CANONICAL and ADDITIVE-ONLY: one playlist per seed
artist, recorded in the playlist registry (see
playlist.graph.cache). The first run for an artist creates the
playlist. A later run fetches the playlist's current tracks and
appends only the intended tracks that are not already present, in
intended order — it never removes, reorders, clears, or replaces
anything, so a repeat run grows the playlist beyond the initial
100 + discography as new qualifying tracks appear. If the
registered playlist has been deleted on Spotify, a fresh one is
created and the registry is updated. Name and description are set
at creation only; re-runs do not rewrite them.

Order within a run's intended list: the scored selection first
(score order), then the seed's full discography (release order,
album track order preserved — the discography arrives in that order
from the graph builder). The description is just the split marker
and is held to Spotify's 300-character description limit.

Returns: {"playlist_id", "playlist_url", "track_count",
"added_count"} — track_count is the playlist's total after the run,
added_count how many tracks this run appended. The URL is
constructed as https://open.spotify.com/playlist/<id>.
"""
from __future__ import annotations

from ..models import Pool, ScoredTrack, Track

DESCRIPTION_LIMIT = 300


def ordered_tracks(selected: list[ScoredTrack], pool: Pool) -> list[Track]:
    return [s.candidate.track for s in selected] + list(pool.seed_discography)


def name_for(pool: Pool, cfg: dict) -> str:
    pcfg = cfg["playlist"]
    text = pcfg["name_template"].format(
        artist=pool.seed_artist_name.lower(), emoji=pcfg.get("emoji", ""))
    return " ".join(text.split())  # no dangling space when the emoji is cleared


def description_for(pool: Pool, cfg: dict, selected_count: int | None = None) -> str:
    n = selected_count if selected_count is not None else int(cfg["playlist"]["size"])
    text = cfg["playlist"]["description_template"].format(size=n, artist=pool.seed_artist_name)
    return text[:DESCRIPTION_LIMIT]


def playable(tracks: list[Track], cfg: dict) -> list[Track]:
    if cfg.get("output", {}).get("skip_unplayable", True):
        return [t for t in tracks if t.is_playable]
    return list(tracks)


def _existing_ids(spotify, playlist_id: str) -> list[str] | None:
    """Current track ids of a playlist, or None if it is gone (404)."""
    from ..sources.http import SourceError
    try:
        return spotify.playlist_items(playlist_id)
    except SourceError as e:
        if "404" in str(e):
            return None
        raise


def _result(playlist_id: str, track_count: int, added_count: int) -> dict:
    return {
        "playlist_id": playlist_id,
        "playlist_url": f"https://open.spotify.com/playlist/{playlist_id}",
        "track_count": track_count,
        "added_count": added_count,
    }


def create_playlist(spotify, pool: Pool, selected: list[ScoredTrack], cfg: dict,
                    registry=None) -> dict:
    """Create the artist's canonical playlist, or additively update it
    when `registry` already maps this seed artist to a playlist."""
    out_cfg = cfg.get("output", {})
    tracks = playable(ordered_tracks(selected, pool), cfg)
    intended: list[Track] = []
    seen: set[str] = set()
    for t in tracks:  # one copy of each track per run's intended list
        if t.id and t.id not in seen:
            seen.add(t.id)
            intended.append(t)

    playlist_id = registry.get(pool.seed_artist_id) if registry is not None else None
    existing = _existing_ids(spotify, playlist_id) if playlist_id else None
    if playlist_id and existing is not None:
        present = set(existing)
        to_add = [t for t in intended if t.id not in present]
        if to_add:
            spotify.add_playlist_items(playlist_id, [f"spotify:track:{t.id}" for t in to_add])
        return _result(playlist_id, len(existing) + len(to_add), len(to_add))

    user_id = spotify.current_user_id()
    created = spotify.create_playlist(
        user_id,
        name=name_for(pool, cfg),
        description=description_for(pool, cfg, selected_count=len(selected)),
        public=bool(out_cfg.get("public", True)),
        collaborative=bool(out_cfg.get("collaborative", False)),
    )
    spotify.add_playlist_items(created["id"], [f"spotify:track:{t.id}" for t in intended])
    if registry is not None:
        registry.put(pool.seed_artist_id, created["id"], artist_name=pool.seed_artist_name)
    return _result(created["id"], len(intended), len(intended))
