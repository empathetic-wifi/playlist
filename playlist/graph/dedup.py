"""Dedup by recording, applied to the candidate pool before scoring.

Duplicate (same recording, keep one):
  - album / single / EP / deluxe releases of the same recording
  - remasters
  - explicit / clean edits
  - sped-up / slowed edits
Different (separate recordings, keep all):
  - live performances
  - covers (same title, different primary artist)
  - remixes

First pass is ISRC. Fallback is normalised primary artist + base
title + duration (remasters carry new ISRCs, so ISRC alone is not
enough). Live and remix variants carry their variant in the key, so
they never merge with the studio recording or each other; covers
differ by primary artist, so they never merge either.
"""
from __future__ import annotations

import re

from ..models import Track

_VARIANT_SUFFIXES = [
    "remaster", "remastered", "explicit", "clean", "sped up", "slowed",
    "single version", "album version", "radio edit", "deluxe",
    "mono", "stereo", "anniversary edition",
]
_PAREN = re.compile(r"\s*[\(\[][^\)\]]*[\)\]]\s*$")
_DASH_SUFFIX = re.compile(r"\s*-\s*(.+)$")
_DURATION_TOLERANCE_MS = 3000


def base_title(title: str) -> str:
    t = title.casefold().strip()
    changed = True
    while changed:
        changed = False
        m = _PAREN.search(t)
        if m:
            inner = m.group(0)
            if any(v in inner for v in _VARIANT_SUFFIXES) or "remaster" in inner:
                t = t[: m.start()].strip()
                changed = True
        m = _DASH_SUFFIX.search(t)
        if m and any(v in m.group(1) for v in _VARIANT_SUFFIXES):
            t = t[: m.start()].strip()
            changed = True
    return re.sub(r"\s+", " ", t)


def variant_of(track: Track) -> str:
    """'live' and 'remix' make a recording distinct; every other
    variant marker is a duplicate surface of the same recording."""
    markers = {m.casefold() for m in track.version_markers}
    text = (track.title + " " + track.album_name).casefold()
    if "live" in markers or " live" in text or "(live" in text:
        return "live"
    if "remix" in markers or "remix" in text:
        return "remix"
    return ""


def dedup_key(track: Track) -> tuple:
    variant = variant_of(track)
    artist = track.artist_ids[0] if track.artist_ids else (track.artist_names[0].casefold() if track.artist_names else "")
    if track.isrc and not variant:
        return ("isrc", track.isrc)
    return ("meta", artist, base_title(track.title), variant,
            round(track.duration_ms / _DURATION_TOLERANCE_MS) if track.duration_ms else 0)


_PREFERENCE = {"album": 0, "ep": 1, "single": 2, "compilation": 3}


def dedup_tracks(tracks: list[Track]) -> list[Track]:
    """Keep one track per dedup key, preferring the album version.
    Input order is otherwise preserved."""
    best: dict[tuple, Track] = {}
    order: list[tuple] = []
    for t in tracks:
        key = dedup_key(t)
        if key not in best:
            best[key] = t
            order.append(key)
        else:
            cur = best[key]
            if _PREFERENCE.get(t.album_type, 9) < _PREFERENCE.get(cur.album_type, 9):
                best[key] = t
    return [best[k] for k in order]
