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

/search runs the Wikidata-only search (search_candidates_wikidata),
filtered to music entities. The merged search is the direct entry
point for the CLI and bundle resolution.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Callable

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


# The /search music-entity filter's QID sets (labels verified
# against Wikidata when the sets were written, Dec 31, 2026).
# P31 types that make an entity a music GROUP:
MUSIC_GROUP_TYPES = {
    "Q215380",   # musical group
    "Q2088357",  # musical ensemble
    "Q9212979",  # musical duo
    "Q641066",   # girl group
    "Q216337",   # boy band
    "Q215048",   # supergroup
    "Q42998",    # orchestra
    "Q131186",   # choir
    "Q120544",   # vocal group
    "Q207378",   # big band
    "Q207338",   # string quartet
    "Q5741069",  # rock band
}
# P106 occupations that make an entity a music ARTIST:
MUSIC_OCCUPATIONS = {
    "Q177220",    # singer
    "Q639669",    # musician
    "Q2252262",   # rapper
    "Q488205",    # singer-songwriter
    "Q753110",    # songwriter
    "Q36834",     # composer
    "Q183945",    # record producer
    "Q130857",    # disc jockey
    "Q158852",    # conductor
    "Q806349",    # bandleader
    "Q855091",    # guitarist
    "Q486748",    # pianist
    "Q386854",    # drummer
    "Q1259917",   # violinist
    "Q584301",    # bassist
    "Q1214796",   # double-bassist
    "Q12800682",  # saxophonist
    "Q13219637",  # cellist
    "Q12377274",  # trumpeter
    "Q1327329",   # multi-instrumentalist
    "Q1075651",   # keyboardist
    "Q12902372",  # flautist
    "Q118397797", # flutist
    "Q2643890",   # vocalist
    "Q2865819",   # opera singer
    "Q1643514",   # music arranger
    "Q1415090",   # film score composer
    "Q59958430",  # beatboxer
    "Q18277803",  # turntabler
    "Q100493654", # hip-hop musician
}


def _is_music_entity(entity: dict) -> bool:
    """Is this Wikidata entity identifiably a music artist or
    group? Evidence, any one of: a MusicBrainz ID (P434) or
    Spotify artist ID (P1902) — the ID itself is the attestation;
    a group instance-of (P31); a music occupation (P106); or a
    band membership (P463) on a person (P31 human) — P463 alone
    is not enough, because on a company it records organisation
    membership, not band membership (the Chanel fashion house
    carries one)."""
    ident = parse_identity(entity)
    if ident["mbid"] or ident["spotify_artist_ids"]:
        return True
    if MUSIC_GROUP_TYPES.intersection(ident["instance_of"]):
        return True
    if MUSIC_OCCUPATIONS.intersection(ident["occupations"]):
        return True
    return "Q5" in ident["instance_of"] and bool(ident["member_of"])


def search_candidates_wikidata(name: str, wikidata,
                               limit: int = 10) -> list[Candidate]:
    """/search's candidate list: Wikidata name hits merged with
    their identity claims (description, life dates, P434 MBID,
    P1902 Spotify ID), FILTERED to music entities
    (_is_music_entity). No MusicBrainz calls at all — two
    Wikidata calls total. Non-artists and unknown names return
    an empty list, by design: the picker is for artists, and a
    list of namesakes helps nobody pick one. Candidates carry
    no MusicBrainz `type` and no search score; the picker
    renders name, description and dates, which all come from
    Wikidata."""
    wd_hits, wd_entities = _wikidata_side(name, wikidata, limit)
    wd_hits = [h for h in wd_hits
               if _is_music_entity(wd_entities.get(h.get("id"), {}))]
    return merge_candidates(wd_hits, wd_entities, [], {})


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


def resolve_bundle(picked: dict, wikidata, musicbrainz) -> dict:
    """Fill a picked candidate bundle {qid, mbid, spotify_id, name}
    out to everything the build needs, from whichever IDs the pick
    carried. The pick is the decision — this only completes its
    per-source IDs, it never re-picks."""
    bundle = {"qid": picked.get("qid"), "mbid": picked.get("mbid"),
              "spotify_id": picked.get("spotify_id"),
              "name": picked.get("name", "")}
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
