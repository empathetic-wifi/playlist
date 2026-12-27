"""Wikidata client (public SPARQL/API, no auth): group membership
and alias identity for the seed and linked artists."""
from __future__ import annotations

from typing import Any

from .http import get_json, RateLimiter

API = "https://www.wikidata.org/w/api.php"


class WikidataClient:
    def __init__(self, rate_limit_per_sec: float = 2.0):
        self.headers = {"User-Agent": "playlist/0.1.0 ( universe builder )"}
        self.limiter = RateLimiter(rate_limit_per_sec)

    def search_entity(self, name: str) -> dict | None:
        res = get_json(API, params={"action": "wbsearchentities", "search": name,
                                    "language": "en", "format": "json", "type": "item"},
                       headers=self.headers, limiter=self.limiter)
        hits = res.get("search", [])
        return hits[0] if hits else None

    def entity(self, qid: str) -> dict:
        res = get_json(API, params={"action": "wbgetentities", "ids": qid,
                                    "format": "json", "props": "claims|aliases|labels"},
                       headers=self.headers, limiter=self.limiter)
        return (res.get("entities") or {}).get(qid, {})

    def memberships(self, qid: str) -> list[str]:
        """QIDs of groups this entity is a member of (P463)."""
        ent = self.entity(qid)
        claims = (ent.get("claims") or {}).get("P463", [])
        out = []
        for c in claims:
            v = (((c.get("mainsnak") or {}).get("datavalue") or {}).get("value") or {})
            if v.get("id"):
                out.append(v["id"])
        return out

    def aliases(self, qid: str) -> list[str]:
        ent = self.entity(qid)
        en = (ent.get("aliases") or {}).get("en", [])
        return [a.get("value", "") for a in en if a.get("value")]
