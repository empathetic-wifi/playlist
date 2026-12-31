"""Wikidata client (public API + SPARQL, no auth): artist identity
and the ID crosswalk.

Wikidata's job in the list-mode backend is identity, and only
identity:

  - candidate discovery for search (labels + descriptions are the
    disambiguation evidence the picker shows),
  - the claims that pin a person down: Spotify artist ID (P1902),
    MusicBrainz ID (P434), birth/death years (P569/P570),
  - the crosswalk that turns a batch of MusicBrainz IDs into
    Spotify artist IDs (SPARQL over P434/P1902, up to 50 MBIDs per
    query — the tied artists of a build resolve in one or two
    calls instead of one paced MusicBrainz lookup each).

Batch limits are used at their full size: wbgetentities takes 50
IDs per request and the SPARQL crosswalk takes 50 MBIDs per query.
Per-source IDs only — nothing here persists a mapping; every call
re-resolves from Wikidata.
"""
from __future__ import annotations

import re
import time
from typing import Any, Iterable

from .http import get_json, RateLimiter, RateLimitError

API = "https://www.wikidata.org/w/api.php"
SPARQL_API = "https://query.wikidata.org/sparql"
BATCH = 50  # wbgetentities IDs per request / SPARQL VALUES per query

# The longest Retry-After sleep this client will ever take. The
# SPARQL endpoint has been observed answering 429 with a
# Retry-After of 390s (Dec 31, 2026): honouring that inside a
# build is a black hole, not backoff. A provider asking for more
# than this is treated as a failure — the caller falls through to
# its fallback (the crosswalk's per-artist url-rels path) instead
# of sleeping.
RETRY_AFTER_CAP_S = 30

_SPOTIFY_ARTIST_URL = re.compile(r"open\.spotify\.com/artist/([A-Za-z0-9]+)")


def _claim_values(entity: dict, prop: str) -> list[Any]:
    out = []
    for claim in (entity.get("claims") or {}).get(prop, []):
        snak = claim.get("mainsnak") or {}
        value = (snak.get("datavalue") or {}).get("value")
        if value is not None:
            out.append(value)
    return out


def _year(value: Any) -> int | None:
    """A Wikidata time value ('+1998-05-23T00:00:00Z') -> year."""
    if isinstance(value, dict):
        value = value.get("time")
    if not isinstance(value, str):
        return None
    try:
        return int(value.lstrip("+").split("-")[0])
    except ValueError:
        return None


def parse_identity(entity: dict) -> dict:
    """The identity claims of one Wikidata entity, projected to
    plain values: Spotify artist IDs (P1902), MusicBrainz ID (P434),
    birth/death years, group memberships (P463), instance-of types
    (P31) and occupations (P106) — the last two are what the
    /search music-entity filter reads."""
    mbids = [v for v in _claim_values(entity, "P434") if isinstance(v, str)]
    born = _claim_values(entity, "P569")
    died = _claim_values(entity, "P570")

    def item_ids(prop: str) -> list[str]:
        return [v.get("id") for v in _claim_values(entity, prop)
                if isinstance(v, dict) and v.get("id")]

    return {
        "spotify_artist_ids": [v for v in _claim_values(entity, "P1902")
                               if isinstance(v, str)],
        "mbid": mbids[0] if mbids else None,
        "born": _year(born[0]) if born else None,
        "died": _year(died[0]) if died else None,
        "member_of": item_ids("P463"),
        "instance_of": item_ids("P31"),
        "occupations": item_ids("P106"),
    }


def spotify_ids_from_url_rels(artist_entity: dict) -> list[str]:
    """Spotify artist IDs from a MusicBrainz artist entity's URL
    relations (the MusicBrainz-side attestation of an artist's
    Spotify ID, used by the crosswalk fallback)."""
    out = []
    for rel in artist_entity.get("relations", []):
        resource = ((rel.get("url") or {}).get("resource")) or ""
        m = _SPOTIFY_ARTIST_URL.search(resource)
        if m:
            out.append(m.group(1))
    return out


class WikidataClient:
    def __init__(self, user_agent: str = "imsoniche/0.1 ( list-mode backend )",
                 rate_limit_per_sec: float = 2.0, max_attempts: int = 5,
                 sleep=time.sleep):
        self.headers = {"User-Agent": user_agent}
        self.limiter = RateLimiter(rate_limit_per_sec)
        self.max_attempts = max_attempts
        self._sleep = sleep
        self.calls = 0

    def _get(self, params: dict) -> Any:
        return self._get_url(API, params={"format": "json", **params},
                             headers=self.headers)

    def _get_url(self, url: str, params: dict, headers: dict) -> Any:
        """One logical call, retried on HTTP 429: Wikimedia sheds
        load with 429s (the SPARQL endpoint especially), and a
        crosswalk that gives up on the first one degrades every
        build to the slow per-artist fallback. Backoff honours the
        provider's Retry-After up to RETRY_AFTER_CAP_S; a longer
        Retry-After raises immediately, so the caller falls
        through to its fallback instead of sleeping it out."""
        last: Exception | None = None
        for attempt in range(self.max_attempts):
            self.calls += 1
            try:
                return get_json(url, params=params, headers=headers,
                                limiter=self.limiter)
            except RateLimitError as e:
                last = e
                if e.retry_after is not None \
                        and e.retry_after > RETRY_AFTER_CAP_S:
                    raise  # asked to wait longer than a build can
                if attempt + 1 < self.max_attempts:
                    wait = e.retry_after if e.retry_after is not None \
                        else min(20.0, 2.0 * (attempt + 1))
                    self._sleep(wait)
        raise last if last is not None else RuntimeError("unreachable")

    # -- search ------------------------------------------------------
    def search_entities(self, name: str, limit: int = 10) -> list[dict]:
        """Raw wbsearchentities hits: [{id, label, description}]."""
        res = self._get({"action": "wbsearchentities", "search": name,
                         "language": "en", "type": "item", "limit": limit})
        return res.get("search", [])

    # -- entities ------------------------------------------------------
    def get_entities(self, qids: Iterable[str]) -> dict[str, dict]:
        """wbgetentities for up to 50 QIDs per request (the API's
        batch limit), chunked. Returns {qid: entity} with claims,
        English labels and descriptions."""
        out: dict[str, dict] = {}
        ids = [q for q in dict.fromkeys(qids) if q]
        for i in range(0, len(ids), BATCH):
            chunk = ids[i:i + BATCH]
            res = self._get({"action": "wbgetentities",
                             "ids": "|".join(chunk),
                             "props": "claims|labels|descriptions",
                             "languages": "en"})
            out.update(res.get("entities") or {})
        return out

    def entity(self, qid: str) -> dict:
        return self.get_entities([qid]).get(qid, {})

    # -- crosswalk -----------------------------------------------------
    def spotify_ids_for_mbids(self, mbids: Iterable[str]) -> dict[str, dict]:
        """Batch MBID -> {qid, spotify_id} via SPARQL over P434 /
        P1902, up to 50 MBIDs per query. MBIDs with no Wikidata
        entity, or an entity with no P1902, are absent from the
        result (the caller falls back per artist)."""
        out: dict[str, dict] = {}
        ids = [m for m in dict.fromkeys(mbids) if m]
        for i in range(0, len(ids), BATCH):
            chunk = ids[i:i + BATCH]
            values = " ".join(f'"{m}"' for m in chunk)
            query = (
                "SELECT ?item ?mbid ?spotify WHERE {\n"
                f"  VALUES ?mbid {{ {values} }}\n"
                "  ?item wdt:P434 ?mbid.\n"
                "  OPTIONAL { ?item wdt:P1902 ?spotify. }\n"
                "}")
            res = self._get_url(
                SPARQL_API, params={"query": query, "format": "json"},
                headers={**self.headers,
                         "Accept": "application/sparql-results+json"})
            for row in (res.get("results") or {}).get("bindings", []):
                mbid = (row.get("mbid") or {}).get("value")
                if not mbid or mbid in out:
                    continue
                item = (row.get("item") or {}).get("value", "")
                out[mbid] = {
                    "qid": item.rsplit("/", 1)[-1] or None,
                    "spotify_id": (row.get("spotify") or {}).get("value"),
                }
        return out
