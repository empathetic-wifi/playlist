"""Mix-constrained selection: top `size` by final score, with a
per-artist cap and per-credit-type floors from config.

Pass order:
  1. Floors: for each configured credit type, reserve the
     highest-scored tracks whose tie includes that type (up to the
     floor), still respecting the per-artist cap.
  2. Fill: highest scores first, respecting the cap.
  3. If the cap leaves slots unfilled, fill ignoring the cap
     (a smaller artist set should not shrink the playlist).
If the pool has fewer than `size` tracks, everything is selected.
"""
from __future__ import annotations

import math

from ..models import ScoredTrack


def select_top(scored: list[ScoredTrack], cfg: dict) -> list[ScoredTrack]:
    size = int(cfg["playlist"]["size"])
    if len(scored) <= size:
        return sorted(scored, key=lambda s: s.final_score, reverse=True)
    sel_cfg = cfg.get("selection", {})
    cap = max(1, math.ceil(size * float(sel_cfg.get("per_artist_cap_pct", 1.0))))
    floors: dict[str, int] = sel_cfg.get("per_type_floors", {}) or {}

    ranked = sorted(scored, key=lambda s: s.final_score, reverse=True)
    chosen: list[ScoredTrack] = []
    chosen_ids: set[int] = set()
    per_artist: dict[str, int] = {}

    def primary_artist(s: ScoredTrack) -> str:
        ids = s.candidate.track.artist_ids
        return ids[0] if ids else (s.candidate.track.artist_names[0] if s.candidate.track.artist_names else "")

    def try_add(s: ScoredTrack, respect_cap: bool = True) -> bool:
        if id(s) in chosen_ids or len(chosen) >= size:
            return False
        a = primary_artist(s)
        if respect_cap and per_artist.get(a, 0) >= cap:
            return False
        chosen.append(s)
        chosen_ids.add(id(s))
        per_artist[a] = per_artist.get(a, 0) + 1
        return True

    for link_type, floor_n in floors.items():
        added = 0
        for s in ranked:
            if added >= int(floor_n):
                break
            if link_type in s.candidate.link_types and try_add(s):
                added += 1
    for s in ranked:
        try_add(s)
    if len(chosen) < size:
        for s in ranked:
            try_add(s, respect_cap=False)
    return sorted(chosen, key=lambda s: s.final_score, reverse=True)
