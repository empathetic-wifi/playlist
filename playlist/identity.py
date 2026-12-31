"""Artist identity: candidate merge, disambiguation, resolution,
and the MBID -> Spotify ID crosswalk.

Identity belongs to Wikidata + MusicBrainz, and it is STATELESS:
records carry per-source IDs only (Wikidata QID, MusicBrainz MBID,
Spotify artist ID). There is no crosswalk registry and no search
cache — every search and every build re-resolves from the sources.

Candidates are NEVER taken top-1. Both sources rank a deceased
namesake first for "Steve Lacy" (the jazz saxophonist, d. 2004);
the modern artist is Wikidata candidate #3 and MusicBrainz's #2.
The product flow shows the candidate list to the user and the
user picks. disambiguate() applies the same evidence mechanically
(batch tooling, tests) with its rationale recorded.

Search runs two racing legs: /search is the Wikidata-only search
(search_candidates_wikidata — 50 name hits netted to the
candidates carrying a music-source ID, capped at 10), and
/search/deezer is the Deezer discovery leg
(search_candidates_deezer — name-matched, fan-deduped names).
The frontend merges what the legs return. The merged search
(search_candidates) is the direct entry point for the CLI and for
bundle resolution — including the name-only resolution of a
Deezer pick at build time.
"""
from __future__ import annotations

import unicodedata
from dataclasses import dataclass, field
from typing import Callable

from .jev_client import JevError
from .sources.wikidata import parse_identity, spotify_ids_from_url_rels

_MUSIC_WORDS = ("singer", "songwriter", "musician", "rapper", "producer",
                "composer", "band", "guitarist", "drummer", "vocalist", "dj")


@dataclass
class Candidate:
    """One possible artist, merged across sources on per-source
    IDs. A field is None/empty when no source attested it."""
    name: str
    qid: str | None = None
    mbid: str | None = None
    spotify_ids: list[str] = field(default_factory=list)
    description: str = ""          # Wikidata description or MB disambiguation
    born: int | None = None
    died: int | None = None
    type: str = ""                 # MusicBrainz type: Person | Group | ...
    search_score: int = 0          # MusicBrainz search score, when from MB
    sources: set[str] = field(default_factory=set)

    @property
    def spotify_id(self) -> str | None:
        return self.spotify_ids[0] if self.spotify_ids else None

    def to_payload(self) -> dict:
        """The /search candidate shape the picker renders."""
        return {"name": self.name, "qid": self.qid, "mbid": self.mbid,
                "spotify_id": self.spotify_id,
                "description": self.description,
                "born": self.born, "died": self.died, "type": self.type}


def _year(date_str: str | None) -> int | None:
    if not date_str:
        return None
    try:
        return int(str(date_str).split("-")[0])
    except ValueError:
        return None


def _normalize_name(name: str) -> str:
    """A name folded for equality tests: case-folded, diacritics
    stripped, whitespace collapsed. Survives 'Nilüfer Yanya' vs
    'Nilufer Yanya' and stray spacing. Never used for display."""
    folded = unicodedata.normalize("NFKD", name or "")
    plain = "".join(ch for ch in folded if not unicodedata.combining(ch))
    return " ".join(plain.casefold().split())


def merge_candidates(wd_hits: list[dict], wd_entities: dict[str, dict],
                     mb_artists: list[dict],
                     mb_spotify: dict[str, list[str]] | None = None) -> list[Candidate]:
    """Merge the Wikidata and MusicBrainz candidate lists.

    Merge keys, in order: a shared Spotify artist ID, then the
    Wikidata entity's P434 MusicBrainz ID. `mb_spotify` maps MBID ->
    Spotify artist IDs read from the finalists' MusicBrainz
    url-rels (the MB-side attestation)."""
    mb_spotify = mb_spotify or {}
    by_spotify: dict[str, Candidate] = {}
    by_mbid: dict[str, Candidate] = {}
    out: list[Candidate] = []

    def register(c: Candidate) -> None:
        out.append(c)
        if c.mbid:
            by_mbid[c.mbid] = c
        for sid in c.spotify_ids:
            by_spotify[sid] = c

    for hit in wd_hits:
        qid = hit.get("id")
        ident = parse_identity(wd_entities.get(qid, {}))
        c = Candidate(
            name=hit.get("label", ""), qid=qid, mbid=ident["mbid"],
            spotify_ids=list(ident["spotify_artist_ids"]),
            description=hit.get("description", ""),
            born=ident["born"], died=ident["died"], sources={"wikidata"})
        register(c)

    for a in mb_artists:
        mbid = a.get("id")
        sids = list(mb_spotify.get(mbid, []))
        target = None
        for sid in sids:
            if sid in by_spotify:
                target = by_spotify[sid]
                break
        if target is None and mbid in by_mbid:
            target = by_mbid[mbid]
        life = a.get("life-span") or {}
        if target is None:
            target = Candidate(name=a.get("name", ""), mbid=mbid,
                               spotify_ids=sids,
                               description=a.get("disambiguation") or "",
                               born=_year(life.get("begin")),
                               died=_year(life.get("end")) if life.get("ended") else None,
                               type=a.get("type") or "",
                               search_score=int(a.get("score") or 0),
                               sources={"musicbrainz"})
            register(target)
        else:
            target.sources.add("musicbrainz")
            if not target.mbid:
                target.mbid = mbid
                by_mbid[mbid] = target
            for sid in sids:
                if sid not in target.spotify_ids:
                    target.spotify_ids.append(sid)
                    by_spotify[sid] = target
            if not target.description:
                target.description = a.get("disambiguation") or ""
            if target.born is None:
                target.born = _year(life.get("begin"))
            if target.died is None and life.get("ended"):
                target.died = _year(life.get("end"))
            if not target.type:
                target.type = a.get("type") or ""
            target.search_score = max(target.search_score,
                                      int(a.get("score") or 0))
    return out


def _wikidata_side(name: str, wikidata, limit: int):
    """The Wikidata half of a search: name hits plus the entity
    batch that carries their identity claims."""
    wd_hits = wikidata.search_entities(name, limit=limit)
    wd_entities = wikidata.get_entities([h["id"] for h in wd_hits]) if wd_hits else {}
    return wd_hits, wd_entities


def search_candidates(name: str, wikidata, musicbrainz,
                      limit: int = 10) -> list[Candidate]:
    """The merged candidate list for a name: Wikidata search +
    entity batch, MusicBrainz search, and url-rels Spotify IDs for
    the MusicBrainz finalists (same-name candidates of a plausible
    music type — the only ones that can attest cross-source
    agreement). Finalist lookups are paced MusicBrainz calls, so
    they are capped.

    This is the slow, complete search (measured ~16s against
    ~1.6s for the Wikidata-only list): the CLI and bundle
    resolution use it directly, where the cross-source evidence
    is the point."""
    wd_hits, wd_entities = _wikidata_side(name, wikidata, limit)
    mb_artists = musicbrainz.search_artists(name, limit=limit)
    mb_spotify: dict[str, list[str]] = {}
    finalists = [a for a in mb_artists
                 if a.get("name", "").casefold() == name.casefold()
                 and a.get("type") in ("Person", "Group", None)][:5]
    for a in finalists:
        try:
            ent = musicbrainz.artist_full(a["id"])
            mb_spotify[a["id"]] = spotify_ids_from_url_rels(ent)
        except Exception:
            mb_spotify[a["id"]] = []
    return merge_candidates(wd_hits, wd_entities, mb_artists, mb_spotify)


def search_candidates_wikidata(name: str, wikidata,
                               limit: int = 10,
                               fetch_limit: int = 50) -> list[Candidate]:
    """/search's candidate list: Wikidata name hits merged with
    their identity claims (description, life dates, P434 MBID,
    P1902 Spotify ID), keeping only the candidates that carry a
    music-source ID — an MBID or a Spotify artist ID. No
    MusicBrainz calls at all: two Wikidata calls total.

    The ID is the whole test. A candidate Wikidata cannot tie to
    a music database is not a candidate, however musical its
    description reads; an unknown or non-artist name returns an
    empty list, which is correct behaviour, not a failure state.
    Candidates carry no MusicBrainz `type` and no search score;
    the picker renders name, description and dates, which all
    come from Wikidata.

    The fetch is deepened to `fetch_limit` (50, the entity-batch
    size) and the ID-carrying survivors capped at `limit` (10):
    at a fetch depth of 10 the net typically held 0–3 artists,
    because Wikidata ranks the name itself, places and
    occupations above them — the artists are in the 50, with
    their IDs."""
    wd_hits, wd_entities = _wikidata_side(name, wikidata, fetch_limit)
    cands = merge_candidates(wd_hits, wd_entities, [], {})
    return [c for c in cands if c.mbid or c.spotify_id][:limit]


def _deezer_name_match(query: str, entry_name: str) -> bool:
    """Does a Deezer entry's name match the query AS A NAME?
    Deezer search appends similar-artist filler after the real
    matches (Tyler, The Creator appears for 'steve lacy'); the
    filler never matches the query as a name. On folded names
    (see _normalize_name), an entry matches when its name equals
    the query, starts with the query, or contains every query
    token as a whole token or the prefix of one. The token
    clauses keep fragments working: 'lil' keeps every Lil artist,
    'hiatus' keeps Hiatus Kaiyote and The Hiatus, 'nilufer y'
    keeps Nilüfer Yanya (the token 'y' prefixes 'yanya')."""
    q = _normalize_name(query)
    e = _normalize_name(entry_name)
    if not q or not e:
        return False
    if e == q or e.startswith(q):
        return True
    e_tokens = e.split()
    return all(any(tok.startswith(qt) for tok in e_tokens)
               for qt in q.split())


def search_candidates_deezer(name: str, deezer,
                             limit: int = 10) -> list[dict]:
    """/search/deezer's candidate list: one Deezer artist search
    (25 results), netted three ways — entries whose name does not
    match the query as a name are dropped (the similar-artist
    filler tail), same-name entries collapse to the highest
    nb_fan (Deezer lists shell duplicates of an artist next to
    the real page; the fan counts separate them, first entry wins
    a tie), and the survivors are capped at `limit` with Deezer's
    order preserved (a survivor sits at its own position in
    Deezer's list).

    Payloads are plain dicts {name, deezer_id, nb_fan, nb_album}:
    a Deezer candidate is a name and a fan count, nothing more.
    No other source recognises its ID, so identity resolution
    happens at choice time in the build (resolve_bundle)."""
    raw = deezer.search_artists(name, limit=25)
    winners: dict[str, tuple[int, dict]] = {}
    for idx, a in enumerate(raw):
        entry_name = a.get("name") or ""
        if not _deezer_name_match(name, entry_name):
            continue
        key = _normalize_name(entry_name)
        prev = winners.get(key)
        if prev is None or int(a.get("nb_fan") or 0) > int(prev[1].get("nb_fan") or 0):
            winners[key] = (idx, a)
    survivors = [a for _idx, a in sorted(winners.values(),
                                         key=lambda t: t[0])]
    return [{"name": a.get("name") or "", "deezer_id": a.get("id"),
             "nb_fan": int(a.get("nb_fan") or 0),
             "nb_album": int(a.get("nb_album") or 0)}
            for a in survivors[:limit]]


def disambiguate(candidates: list[Candidate],
                 resolves_in_statsfm: Callable[[str], bool]) -> tuple[Candidate | None, list[str]]:
    """Pick the seed from merged candidate evidence. Rules, in
    order (the Steve Lacy lesson is rule 3):

    1. Only candidates carrying a Spotify artist ID can be the
       seed — no ID, no way to build Spotify links.
    2. Cross-source agreement: a Spotify ID attested by BOTH
       Wikidata and MusicBrainz outranks a single-source ID.
    3. A living/active candidate outranks one with a recorded
       death year — a deceased namesake is the classic false
       positive. (If every ID candidate is deceased, the
       best-attested one still wins; the rationale records it.)
    4. A candidate whose Spotify ID resolves in stats.fm to an
       artist of the same name outranks one that does not resolve.
    5. Remaining ties break toward a music occupation in the
       description/disambiguation, then the higher MusicBrainz
       search score.
    """
    rationale: list[str] = []
    pool = [c for c in candidates if c.spotify_ids]
    rationale.append(f"{len(pool)} candidate(s) carry a Spotify artist ID "
                     f"of {len(candidates)} merged candidates")
    if not pool:
        return None, rationale + ["no candidate carries a Spotify artist ID"]

    def key(c: Candidate):
        both = len(c.sources) >= 2
        living = c.died is None
        resolves = any(resolves_in_statsfm(sid) for sid in c.spotify_ids)
        music = any(w in c.description.casefold() for w in _MUSIC_WORDS)
        return (both, living, resolves, music, c.search_score)

    ranked = sorted(pool, key=key, reverse=True)
    for c in ranked:
        rationale.append(
            f"spotify:{c.spotify_id} name={c.name!r} sources={sorted(c.sources)} "
            f"died={c.died} score={c.search_score}")
    chosen = ranked[0]
    rationale.append(f"chose spotify:{chosen.spotify_id} ({chosen.name})")
    return chosen, rationale


def _pick_stats(picked: dict) -> str:
    """The pick-side catalogue evidence, in words: a Deezer pick
    carries the entry's fan and album counts, and Jev judges
    scale from them, so they are stated approximately. Empty
    when the pick carried neither."""
    parts = []
    if picked.get("nb_fan") is not None:
        parts.append(f"roughly {int(picked['nb_fan']):,} fans")
    if picked.get("nb_album") is not None:
        parts.append(f"roughly {int(picked['nb_album']):,} albums")
    return " and ".join(parts)


def _candidate_evidence(c: Candidate) -> str:
    """One merged candidate as a judge would need it: the facts
    the candidate already carries — description/disambiguation,
    MusicBrainz type, life years, attesting sources. Nothing is
    fetched or invented for the judging."""
    bits = [f'"{c.name}"']
    if c.description:
        bits.append(f"— {c.description}")
    facts = []
    if c.type:
        facts.append(f"type: {c.type}")
    if c.born is not None:
        facts.append(f"born {c.born}")
    if c.died is not None:
        facts.append(f"died {c.died}")
    if c.sources:
        facts.append("attested by " + " and ".join(sorted(c.sources)))
    if facts:
        bits.append("(" + "; ".join(facts) + ")")
    return " ".join(bits)


def _judge_same_name(picked: dict, matches: list[Candidate], jev) -> Candidate:
    """Jev picks between same-name candidates for a name-only
    (Deezer) pick: one Noul question per candidate, scored
    independently in a single call, against the pick's catalogue
    stats (the entry's fan/album counts are the only evidence
    that separates two artists of one name — the higher-fan
    Deezer entry is usually the act with the deeper catalogue
    record). Highest score wins; a tie keeps merged-search
    order. A missing answer is a Jev failure like any other —
    the caller degrades to the merged-order first candidate."""
    name = picked.get("name", "")
    stats = _pick_stats(picked)
    stats_clause = f" showing {stats}" if stats else ""
    state_lines = [
        f'A visitor picked the artist "{name}" from a streaming '
        f"catalogue entry{stats_clause}. Several different artists "
        "share this exact name; each candidate below is a different "
        "one of them, attested by music databases.",
    ]
    questions: dict[str, dict] = {}
    for i, c in enumerate(matches):
        state_lines.append(f"Candidate {i}: {_candidate_evidence(c)}")
        questions[f"c{i}"] = {
            "type": "noul",
            "instructions":
                f"For candidate {i} only: a visitor picked the artist "
                f'"{name}" from a streaming catalogue entry'
                f"{stats_clause}. How likely is it that candidate {i} "
                "is that same artist?",
        }
    answers = jev.ask("\n".join(state_lines), questions)["answers"]
    best, best_score = None, None
    for i, c in enumerate(matches):
        key = f"c{i}"
        if key not in answers:
            raise JevError(f"Jev answer missing for {key}")
        if best_score is None or answers[key] > best_score:
            best, best_score = c, answers[key]
    return best


def resolve_bundle(picked: dict, wikidata, musicbrainz,
                   jev=None, warnings: list[str] | None = None) -> dict:
    """Fill a picked candidate bundle {qid, mbid, spotify_id, name}
    out to everything the build needs, from whichever IDs the pick
    carried. The pick is the decision — this only completes its
    per-source IDs, it never re-picks.

    A Deezer pick carries no usable ID at all ({name, deezer_id,
    nb_fan, nb_album}: the Deezer ID is provenance, nothing
    downstream reads it), so it starts from the name alone: the
    merged candidate search resolves the name, and the candidates
    whose folded name equals the pick's AND who carry an MBID or
    a Spotify ID are the possible resolutions. (An ID-less
    namesake resolves nothing — its Wikidata entity, if any,
    attests no music ID, so there is nothing to complete from.)
    Exactly one such candidate resolves directly. More than one
    — genuine same-name twins — is a judgment, not an ordering:
    when a Jev client is supplied, Jev judges which candidate
    the pick means, from the pick's catalogue stats against each
    candidate's attested facts (see _judge_same_name); merged
    order alone would silently take whichever twin the search
    ranked first. If the Jev call fails, the merged-order first
    candidate is kept — the pre-judgment behaviour — and a
    warning is appended to `warnings` when a list is supplied.
    The resolved candidate then flows through the same completion
    below as an ID-carrying pick. No exact match, no resolution:
    a ValueError fails the build's first stage rather than
    guessing at a near-name."""
    bundle = {"qid": picked.get("qid"), "mbid": picked.get("mbid"),
              "spotify_id": picked.get("spotify_id"),
              "name": picked.get("name", "")}
    for extra in ("deezer_id", "nb_fan", "nb_album"):
        if picked.get(extra) is not None:
            bundle[extra] = picked[extra]
    if not (bundle["qid"] or bundle["mbid"] or bundle["spotify_id"]):
        matches = [c for c in search_candidates(bundle["name"], wikidata,
                                                musicbrainz)
                   if (c.mbid or c.spotify_id)
                   and _normalize_name(c.name) == _normalize_name(bundle["name"])]
        if not matches:
            raise ValueError(
                f"could not resolve artist name {bundle['name']!r}: "
                "no exact-name candidate carrying a music-source ID")
        match = matches[0]
        if len(matches) > 1 and jev is not None:
            try:
                match = _judge_same_name(picked, matches, jev)
            except JevError as e:
                if warnings is not None:
                    warnings.append(
                        f"jev same-name disambiguation for "
                        f"{bundle['name']!r} failed: {e}; kept the "
                        "first merged candidate")
        bundle.update({"qid": match.qid, "mbid": match.mbid,
                       "spotify_id": match.spotify_id,
                       "name": match.name or bundle["name"]})
    if bundle["qid"] and (not bundle["mbid"] or not bundle["spotify_id"]
                          or not bundle["name"]):
        ent = wikidata.entity(bundle["qid"])
        ident = parse_identity(ent)
        bundle["mbid"] = bundle["mbid"] or ident["mbid"]
        bundle["spotify_id"] = bundle["spotify_id"] or (
            ident["spotify_artist_ids"][0] if ident["spotify_artist_ids"] else None)
        if not bundle["name"]:
            bundle["name"] = ((ent.get("labels") or {}).get("en") or {}).get("value", "")
    if bundle["mbid"] and not bundle["spotify_id"]:
        ent = musicbrainz.artist_full(bundle["mbid"])
        ids = spotify_ids_from_url_rels(ent)
        bundle["spotify_id"] = ids[0] if ids else None
        if not bundle["name"]:
            bundle["name"] = ent.get("name", "")
    if bundle["spotify_id"] and not bundle["mbid"] and bundle["name"]:
        for c in search_candidates(bundle["name"], wikidata, musicbrainz):
            if c.spotify_id == bundle["spotify_id"]:
                bundle["mbid"] = bundle["mbid"] or c.mbid
                bundle["qid"] = bundle["qid"] or c.qid
                break
    return bundle


def crosswalk(mbids: list[str], wikidata, musicbrainz,
              warnings: list[str] | None = None) -> dict[str, dict]:
    """MBID -> {qid, spotify_id} for a build's tied artists.

    Primary: the Wikidata SPARQL batch (50 MBIDs per query).
    Fallback, per MBID the batch could not place: a MusicBrainz
    artist lookup's url-rels. The fallback is non-critical — a
    miss only costs the artist its direct Spotify link — so it
    runs on the client's short retry profile (2 attempts, one
    short sleep) instead of the critical ladder: in bad
    MusicBrainz weather the long ladder, not the lookups, was
    the gather's dominant cost."""
    warnings = warnings if warnings is not None else []
    out: dict[str, dict] = {}
    try:
        out.update(wikidata.spotify_ids_for_mbids(mbids))
    except Exception as e:
        warnings.append(f"wikidata crosswalk batch failed: {e}")
    for mbid in mbids:
        entry = out.get(mbid)
        if entry and entry.get("spotify_id"):
            continue
        try:
            ent = musicbrainz.artist_full(mbid, attempts=2, max_sleep_s=2.0)
            ids = spotify_ids_from_url_rels(ent)
        except Exception as e:
            warnings.append(f"musicbrainz url-rels for {mbid}: {e}")
            continue
        if ids:
            out[mbid] = {"qid": (entry or {}).get("qid"),
                         "spotify_id": ids[0]}
    return out
