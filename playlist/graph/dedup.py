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

First pass is the stats.fm track ID (the same catalogue entry is
the same track) and ISRC. Fallback is normalised primary artist +
base title + duration (remasters carry new ISRCs, so ISRC alone is
not enough). Live and remix variants carry their variant in the
key, so they never merge with the studio recording or each other;
covers differ by primary artist, so they never merge either.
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


_PREFERENCE = {"album": 0, "ep": 1, "single": 2, "compilation": 3}


def _artist_key(track: Track) -> str:
    return track.artist_ids[0] if track.artist_ids else (track.artist_names[0].casefold() if track.artist_names else "")


def is_duplicate(a: Track, b: Track) -> bool:
    """Same recording? True when the ISRC matches, or when primary
    artist + base title + variant match and durations are within
    tolerance (remasters and sped-up/slowed edits carry new ISRCs
    and slightly different durations). Live and remix variants never
    merge with a different variant; covers never merge because the
    primary artist differs."""
    if variant_of(a) != variant_of(b):
        return False
    if a.statsfm_id is not None and a.statsfm_id == b.statsfm_id:
        return True
    if a.isrc and b.isrc and a.isrc == b.isrc:
        return True
    if _artist_key(a) != _artist_key(b) or base_title(a.title) != base_title(b.title):
        return False
    if not a.duration_ms or not b.duration_ms:
        return True
    return abs(a.duration_ms - b.duration_ms) <= _DURATION_TOLERANCE_MS


def dedup_tracks(tracks: list[Track]) -> list[Track]:
    """Keep one track per recording, preferring the album version.
    Input order is otherwise preserved."""
    kept: list[Track] = []
    for t in tracks:
        for i, cur in enumerate(kept):
            if is_duplicate(t, cur):
                if _PREFERENCE.get(t.album_type, 9) < _PREFERENCE.get(cur.album_type, 9):
                    kept[i] = t
                break
        else:
            kept.append(t)
    return kept
