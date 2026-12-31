"""Deezer public API client (no auth): the discovery search leg.

Deezer's job in the list-mode backend is candidate discovery for
search, and only that: its artist search is fast (~1s) and
music-native, so it surfaces artists Wikidata's entity search
misses (no entity at all, or an entity carrying no music-source
ID). A Deezer artist carries no ID any other source recognises —
{id, name, nb_album, nb_fan} — so a Deezer pick is a NAME:
identity is resolved from the name at choice time, inside the
build's first stage, through the merged Wikidata+MusicBrainz
candidate search (playlist.identity.resolve_bundle).

IO rules, deliberately minimal: one unauthenticated call with a
browser User-Agent (api.deezer.com sits behind Akamai, which
intermittently answers non-browser agents — and this host's
egress, in earlier work — with a 403). Any failure at all —
HTTP error, error payload, timeout — returns an empty list: the
leg is one of two racing search sources, and a failed leg
contributes nothing. No retries: a retry doubles the wait for a
leg whose whole value is speed, and the other leg has already
answered.
"""
from __future__ import annotations

from .http import get_json

API = "https://api.deezer.com"


class DeezerClient:
    def __init__(self, user_agent: str):
        self.headers = {"User-Agent": user_agent, "Accept": "application/json"}
        self.calls = 0

    def search_artists(self, name: str, limit: int = 25) -> list[dict]:
        """Raw Deezer artist search results ([{id, name, nb_album,
        nb_fan, ...}]), or [] on any failure (see module
        docstring)."""
        self.calls += 1
        try:
            res = get_json(API + "/search/artist",
                           params={"q": name, "limit": limit},
                           headers=self.headers)
        except Exception:
            return []
        if not isinstance(res, dict):
            return []
        data = res.get("data")
        return data if isinstance(data, list) else []
