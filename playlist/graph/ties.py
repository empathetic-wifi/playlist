"""Role-string parsing and tie-fact assembly.

Credits sources (Discogs extraartists, MusicBrainz relationships,
Deezer composers) return raw role strings. They are parsed into the
v1 link types here — parsing only, no ranking: every type is kept,
and scoring (not code) decides what a tie is worth."""
from __future__ import annotations

import re
from typing import Iterable

from ..models import TieFact

# Substring rules, first match wins, checked in this order so that
# e.g. "Remix" is not swallowed by a generic production rule.
_ROLE_RULES: list[tuple[str, str]] = [
    ("remix", "remix"),
    ("sample", "sample"),
    ("cover", "cover"),
    ("executive producer", "production"),
    ("vocal producer", "production"),
    ("programmer", "production"),
    ("programming", "production"),
    ("producer", "production"),
    ("arranger", "production"),
    ("orchestrat", "production"),
    ("conductor", "production"),
    ("composer", "writing"),
    ("songwriter", "writing"),
    ("lyric", "writing"),
    ("writer", "writing"),
    ("written-by", "writing"),
    ("engineer", "technical"),
    ("mix", "technical"),
    ("mastering", "technical"),
    ("recorded by", "technical"),
    ("vocals", "performance"),
    ("vocal", "performance"),
    ("guitar", "performance"),
    ("bass", "performance"),
    ("drums", "performance"),
    ("percussion", "performance"),
    ("keyboards", "performance"),
    ("piano", "performance"),
    ("synth", "performance"),
    ("strings", "performance"),
    ("horn", "performance"),
    ("brass", "performance"),
    ("performer", "performance"),
    ("featuring", "featured"),
    ("featured", "featured"),
]


def classify_role(role: str) -> str | None:
    r = role.casefold()
    for needle, link_type in _ROLE_RULES:
        if needle in r:
            return link_type
    return None


def norm_person_id(name: str, artist_id: str = "") -> str:
    if artist_id:
        return f"artist:{artist_id}"
    slug = re.sub(r"[^a-z0-9]+", "-", name.casefold()).strip("-")
    return f"name:{slug}"


def assemble_tie_facts(raw_links: Iterable[dict]) -> list[TieFact]:
    """Collapse raw link records into TieFacts: one fact per person.
    A person appearing in several roles on the same connection keeps
    all roles in one fact (one strong tie); distinct people stay
    distinct facts (independent ties accumulate).

    Raw link record shape:
      {person_name, person_id (optional), role, via (optional)}"""
    by_person: dict[str, TieFact] = {}
    for link in raw_links:
        name = link.get("person_name", "")
        if not name:
            continue
        pid = norm_person_id(name, link.get("person_id", ""))
        role = link.get("role", "")
        link_type = link.get("link_type") or classify_role(role) or "performance"
        fact = by_person.get(pid)
        if fact is None:
            fact = TieFact(person_id=pid, person_name=name, via=link.get("via", ""))
            by_person[pid] = fact
        if role and role not in fact.roles:
            fact.roles.append(role)
        if link_type not in fact.link_types:
            fact.link_types.append(link_type)
        if not fact.via and link.get("via"):
            fact.via = link["via"]
    return list(by_person.values())
