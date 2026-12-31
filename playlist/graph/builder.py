"""Graph builder: seed artist -> candidate pool (1 hop), in the
two stages the job record times separately.

Stage 1 — gather (identity + ties):
  1. The picked candidate bundle {qid, mbid, spotify_id} is
     completed by playlist.identity.resolve_bundle — the pick is
     the decision; this only fills its per-source IDs.
  2. The seed's stats.fm record is resolved (Spotify-ID match,
     exact-name fallback) for its popularity/followers. This is
     independent of the tie collection, so it runs concurrently
     with step 3 instead of adding its calls to the critical path.
  3. Ties are collected from MusicBrainz relationships, 1 hop:
       - artist relations: band memberships (and fellow band
         members through the band), collaborations;
       - recording relations on the seed's recordings: credits
         (production, writing, performance, technical), samples,
         covers, remixes;
       - work relations behind those recordings: writers.
     Every connection is recorded as raw links naming the tied
     artist, then collapsed per person by graph.ties — several
     roles for one person on one connection are one strong tie;
     distinct people are independent ties and accumulate.
  4. The tied artists are ranked by strength, and only the ones
     the pool will use (the top build.candidate_artists_cap) get
     their MBIDs converted to Spotify IDs, by the Wikidata
     crosswalk (batch; per-artist MusicBrainz url-rels only for
     the residue). Crosswalking the full tied set was the
     gather's dominant cost (measured Dec 31, 2026: ~23 of ~26
     logical MusicBrainz calls, most of them for artists the cap
     then discarded); artists past the cap never enter the pool,
     so their IDs are never resolved.

Stage 2 — pool (tracks):
  5. The strongest tied artists (config build.candidate_artists_cap)
     are resolved on stats.fm — Spotify-ID match counts as verified
     identity, exact-name match is the marked fallback — and their
     top tracks are fetched in parallel. Each track becomes a
     candidate carrying the tied artist's tie facts, plus a
     featured tie when the seed appears on the track itself.
  6. Candidates are deduped by recording; seed-primary tracks are
     excluded; popularity fields are counted per source on the
     pool (graph.popularity_provider).

A failing optional source is recorded in pool.warnings and
skipped; the build continues with what the remaining sources
returned. Discogs is not a source: MusicBrainz relationships
carry the credit evidence (the per-release liner-note depth
Discogs adds at the long tail is the accepted trade).
"""
from __future__ import annotations

import urllib.parse
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field

from .. import identity
from ..models import Pool, Track, Candidate, TieFact
from ..sources.http import SourceError
from . import popularity_provider as pop
from .dedup import is_duplicate
from .ties import assemble_tie_facts


@dataclass
class Gathered:
    """Stage 1's output: the resolved seed and its tied artists,
    each with collapsed tie facts and (where the crosswalk placed
    them) Spotify IDs."""
    bundle: dict
    seed_statsfm_id: int | None = None
    seed_statsfm: dict = field(default_factory=dict)
    tied: list[dict] = field(default_factory=list)  # {mbid, name, strength,
                                                    #  ties: [TieFact],
                                                    #  spotify_id, qid}
    warnings: list[str] = field(default_factory=list)
    counts: dict = field(default_factory=dict)
    artist_stats: dict = field(default_factory=dict)


class GraphBuilder:
    def __init__(self, statsfm, musicbrainz, wikidata, cfg: dict | None = None,
                 log=None, jev=None):
        self.statsfm = statsfm
        self.musicbrainz = musicbrainz
        self.wikidata = wikidata
        # The Jev client is used at exactly one point: judging
        # between same-name candidates when a name-only (Deezer)
        # pick resolves (identity.resolve_bundle). None (CLI,
        # tests) leaves merged-order resolution in place.
        self.jev = jev
        self.cfg = cfg or {}
        # Optional event-log sink (the worker's job-record log):
        # a one-string callable, fed from state the build already
        # computes. None (CLI, tests) means no lines are emitted.
        self._log = log
        bcfg = self.cfg.get("build", {})
        self.candidate_artists_cap = int(bcfg.get("candidate_artists_cap", 10))
        self.tracks_per_artist = int(bcfg.get("tracks_per_artist", 10))
        self.seed_recordings_limit = int(bcfg.get("seed_recordings_limit", 100))

    def _emit(self, line: str) -> None:
        if self._log is not None:
            self._log(line)

    # -- stage 1: gather ---------------------------------------------
    def _seed_statsfm(self, seed_name: str, seed_spotify: str | None):
        """The seed's stats.fm record: (statsfm_id, record,
        warning). Runs on its own thread during tie collection
        (see gather), so it touches nothing but the stats.fm
        client and returns its warning instead of appending it."""
        try:
            cands = self.statsfm.search_artists(seed_name) if seed_name else []
            match = None
            if seed_spotify:
                match = self.statsfm.match_by_spotify(cands, {seed_spotify})
            if match is None:
                match = self.statsfm.match_exact_name(cands, seed_name)
            if match is not None:
                return match["id"], self.statsfm.artist(match["id"]), None
            return None, {}, f"stats.fm: no artist match for seed '{seed_name}'"
        except SourceError as e:
            return None, {}, f"stats.fm seed lookup: {e}"

    def gather(self, bundle: dict) -> Gathered:
        warnings: list[str] = []
        counts = pop.new_counts()
        resolved = identity.resolve_bundle(bundle, self.wikidata,
                                           self.musicbrainz,
                                           jev=self.jev, warnings=warnings)
        g = Gathered(bundle=resolved, warnings=warnings, counts=counts)
        seed_name = resolved.get("name", "")
        seed_spotify = resolved.get("spotify_id")

        # The seed's stats.fm resolution is independent of the
        # MusicBrainz tie collection: it runs concurrently with
        # it, and its warning is spliced in afterwards at the
        # position it would have had sequentially (first).
        with ThreadPoolExecutor(max_workers=1) as ex:
            seed_future = ex.submit(self._seed_statsfm, seed_name,
                                    seed_spotify)
            raw: dict[str, dict] = {}
            mbid = resolved.get("mbid")
            if mbid:
                try:
                    self._collect_ties(mbid, seed_name, raw, warnings)
                except SourceError as e:
                    warnings.append(f"musicbrainz ties: {e}")
            else:
                warnings.append("no MusicBrainz MBID for the seed; "
                                "tie collection skipped")
            seed_id, seed_rec, seed_warn = seed_future.result()
        if seed_warn:
            warnings.insert(0, seed_warn)
        g.seed_statsfm_id = seed_id
        g.seed_statsfm = seed_rec
        if seed_spotify:
            g.artist_stats[seed_spotify] = pop.resolve_artist_stats(
                g.seed_statsfm, counts)

        # Rank first, crosswalk second: only the artists the pool
        # will use get their Spotify IDs resolved. Entries past
        # the cap keep spotify_id/qid None — pool_from slices them
        # off before reading either.
        ranked = sorted(raw.values(), key=lambda t: -t["strength"])
        used = ranked[: self.candidate_artists_cap]
        self._emit(f"keeping top {len(used)} ties")
        mbids = [t["mbid"] for t in used if t.get("mbid")]
        walked = identity.crosswalk(mbids, self.wikidata, self.musicbrainz,
                                    warnings) if mbids else {}
        self._emit(f"crosswalked {len(walked)} artists")
        for entry in ranked:
            w = walked.get(entry.get("mbid") or "", {})
            entry["spotify_id"] = w.get("spotify_id")
            entry["qid"] = w.get("qid")
            entry["ties"] = assemble_tie_facts(
                [{**link, "person_id": entry["spotify_id"] or entry.get("mbid") or ""}
                 for link in entry["raw_links"]])
        g.tied = ranked
        return g

    def _collect_ties(self, seed_mbid: str, seed_name: str,
                      tied: dict[str, dict], warnings: list[str]) -> None:
        """Fill `tied` ({key: {mbid, name, strength, raw_links}})
        from the seed's MusicBrainz relationships."""

        def add(mbid, name, role, via, link_type=""):
            if not name or (mbid and mbid == seed_mbid) \
                    or name.casefold() == seed_name.casefold():
                return
            key = mbid or ("name:" + name.casefold())
            is_new = key not in tied
            slot = tied.setdefault(key, {"mbid": mbid or "", "name": name,
                                         "strength": 0, "raw_links": []})
            slot["raw_links"].append({"person_name": name, "role": role,
                                      "via": via, "link_type": link_type})
            slot["strength"] += 1
            if is_new:
                # A tie is logged once, when it is first discovered,
                # with the evidence that found it; later links for
                # the same person only add strength.
                self._emit(f"tie added: {name} — {via or role}")

        mb = self.musicbrainz
        # Artist-level relations: memberships + collaborations.
        try:
            seed_ent = mb.artist_full(seed_mbid)
        except SourceError as e:
            warnings.append(f"musicbrainz seed artist fetch failed: {e}")
            seed_ent = {}
        band_mbids = []
        for rel in seed_ent.get("relations", []):
            rtype = (rel.get("type") or "").casefold()
            artist = rel.get("artist") or {}
            if "member of band" in rtype and rel.get("direction") != "backward":
                band_mbids.append((artist.get("id"), artist.get("name")))
                add(artist.get("id"), artist.get("name"), "member of band",
                    f"{seed_name} is a member of {artist.get('name')}", "membership")
            elif rtype in ("collaboration", "vocal supporting", "instrument supporting"):
                add(artist.get("id"), artist.get("name"), rel.get("type") or "",
                    f"MusicBrainz artist relation: {rel.get('type')}")
        # Bandmates: members of the seed's bands are tied through the band.
        for band_mbid, band_name in band_mbids:
            if not band_mbid:
                continue
            try:
                band_ent = mb.artist_full(band_mbid)
            except SourceError as e:
                warnings.append(f"musicbrainz band fetch {band_name}: {e}")
                continue
            for rel in band_ent.get("relations", []):
                if "member" not in (rel.get("type") or "").casefold():
                    continue
                artist = rel.get("artist") or {}
                add(artist.get("id"), artist.get("name"), "band member",
                    f"fellow member of {band_name} with {seed_name}", "membership")

        # Recording-level relations on the seed's recordings.
        try:
            recordings = mb.artist_recordings(
                seed_mbid, limit=100, max_items=self.seed_recordings_limit)
        except SourceError as e:
            warnings.append(f"musicbrainz seed recordings fetch failed: {e}")
            recordings = []
        for rec in recordings:
            title = rec.get("title", "")
            credit = "".join(
                ((c.get("artist") or {}).get("name") or c.get("name", ""))
                + (c.get("joinphrase") or "")
                for c in rec.get("artist-credit") or []).strip()
            self._emit(f"inspecting '{title}' — {credit or seed_name}")
            for rel in rec.get("relations", []):
                target = rel.get("target-type")
                rtype = (rel.get("type") or "").casefold()
                if target == "artist" and rel.get("artist"):
                    a = rel["artist"]
                    add(a.get("id"), a.get("name"), rel.get("type") or "",
                        f"{rel.get('type')} on seed recording \"{title}\"")
                elif target == "recording" and rel.get("recording"):
                    lt = ("sample" if "sample" in rtype else
                          "cover" if "cover" in rtype else
                          "remix" if "remix" in rtype else None)
                    if lt:
                        for c in rel["recording"].get("artist-credit") or []:
                            a = c.get("artist") or {}
                            add(a.get("id"), a.get("name"), rel.get("type") or "",
                                f"seed recording \"{title}\" — {rel.get('type')} — "
                                f"\"{rel['recording'].get('title')}\"", lt)
                elif target == "work" and rel.get("work"):
                    for wrel in rel["work"].get("relations", []) or []:
                        if wrel.get("target-type") == "artist" and wrel.get("artist"):
                            a = wrel["artist"]
                            role = wrel.get("type") or "writer"
                            add(a.get("id"), a.get("name"), role,
                                f"{role} of the work behind seed recording \"{title}\"",
                                "writing")

    # -- stage 2: pool -------------------------------------------------
    def pool_from(self, g: Gathered) -> Pool:
        warnings = g.warnings
        counts = g.counts
        seed_name = g.bundle.get("name", "")
        seed_spotify = g.bundle.get("spotify_id")
        tied = g.tied[: self.candidate_artists_cap]

        # Resolve every tied artist on stats.fm (searches in parallel).
        def resolve(entry):
            try:
                cands = self.statsfm.search_artists(entry["name"])
            except SourceError as e:
                return entry, None, False, f"stats.fm search for '{entry['name']}': {e}"
            match = None
            if entry.get("spotify_id"):
                match = self.statsfm.match_by_spotify(cands, {entry["spotify_id"]})
            verified = match is not None
            if match is None:
                match = self.statsfm.match_exact_name(cands, entry["name"])
            if match is None:
                return entry, None, False, f"stats.fm: no artist match for tied artist '{entry['name']}'"
            return entry, match, verified, ""

        resolved: list[tuple[dict, dict, bool]] = []
        if tied:
            with ThreadPoolExecutor(max_workers=self.statsfm.max_workers) as ex:
                for entry, match, verified, warn in ex.map(resolve, tied):
                    if warn:
                        warnings.append(warn)
                    if match is not None:
                        resolved.append((entry, match, verified))

        # Artist records + top tracks, in parallel.
        artist_records: dict[int, dict] = {}
        if resolved:
            with ThreadPoolExecutor(max_workers=self.statsfm.max_workers) as ex:
                for (entry, match, _v), record in zip(
                        resolved,
                        ex.map(lambda item: self._artist_or_empty(item[1]["id"]),
                               resolved)):
                    artist_records[match["id"]] = record
        top = self.statsfm.top_tracks_parallel(
            [m["id"] for _e, m, _v in resolved], limit=self.tracks_per_artist)
        for entry, match, _v in resolved:
            self._emit(f"{len(top.get(match['id'], []))} tracks · "
                       f"{entry['name']}")

        candidates: list[Candidate] = []
        for entry, match, verified in resolved:
            record = artist_records.get(match["id"], {})
            tied_spotify = entry.get("spotify_id") \
                or (self.statsfm.spotify_ids_of(match) or [None])[0]
            stats_key = tied_spotify or f"statsfm:{match['id']}"
            g.artist_stats[stats_key] = pop.resolve_artist_stats(record, counts)
            entry["identity_verified"] = verified
            for tr in top.get(match["id"], []):
                cand = self._candidate(tr, entry, match, tied_spotify,
                                       seed_name, seed_spotify)
                if cand is not None:
                    candidates.append(cand)

        deduped: list[Candidate] = []
        for c in candidates:
            if any(is_duplicate(c.track, d.track) for d in deduped):
                continue
            deduped.append(c)
        self._emit(f"pool: {len(deduped)} tracks")
        for c in deduped:
            pop.note_track_popularity(c.track, counts)
        return Pool(seed_artist_id=seed_spotify or "",
                    seed_artist_name=seed_name,
                    seed_ids={"qid": g.bundle.get("qid"),
                              "mbid": g.bundle.get("mbid"),
                              "spotify": seed_spotify,
                              "statsfm": g.seed_statsfm_id},
                    candidates=deduped, artist_stats=g.artist_stats,
                    warnings=warnings,
                    popularity_stats=pop.finish_counts(counts, len(deduped)))

    def _artist_or_empty(self, statsfm_id: int) -> dict:
        try:
            return self.statsfm.artist(statsfm_id)
        except Exception:
            return {}

    def _candidate(self, tr: dict, entry: dict, match: dict,
                   tied_spotify: str | None, seed_name: str,
                   seed_spotify: str | None) -> Candidate | None:
        artists = tr.get("artists") or []
        if not artists:
            return None
        primary = artists[0]
        primary_name = primary.get("name", "")
        primary_spotify = (self.statsfm.spotify_ids_of(primary) or [None])[0] \
            if isinstance(primary, dict) else None
        # Seed-primary tracks are the seed's own discography, not candidates.
        if primary_name.casefold() == seed_name.casefold():
            return None
        if seed_spotify and primary_spotify == seed_spotify:
            return None
        sp_ids = self.statsfm.spotify_ids_of(tr)
        sp_id = sp_ids[0] if sp_ids else None
        album = (tr.get("albums") or [{}])[0]
        track = Track(
            id=sp_id or f"statsfm:{tr.get('id')}",
            title=tr.get("name", ""),
            artist_ids=[primary_spotify or tied_spotify or f"statsfm:{match['id']}"],
            artist_names=[a.get("name", "") for a in artists],
            statsfm_id=tr.get("id"),
            link_kind="track" if sp_id else "search_fallback",
            album_name=album.get("name", ""),
            duration_ms=int(tr.get("durationMs") or 0),
            isrc=tr.get("isrc") or "",
            popularity=tr.get("spotifyPopularity"),
            image_url=album.get("image", ""),
            spotify_url=(f"https://open.spotify.com/track/{sp_id}" if sp_id else
                         "https://open.spotify.com/search/" +
                         urllib.parse.quote(f"{tr.get('name', '')} {primary_name}")),
        )
        ties = list(entry["ties"])
        if any(a.get("name", "").casefold() == seed_name.casefold() for a in artists[1:]):
            ties.append(TieFact(person_id=f"artist:{seed_spotify}" if seed_spotify
                                else "name:" + seed_name.casefold(),
                                person_name=seed_name, roles=["featured artist"],
                                link_types=["featured"],
                                via=f"{seed_name} is a featured artist on this track"))
        return Candidate(track=track, ties=ties)

    # -- both stages ---------------------------------------------------
    def build(self, bundle: dict) -> Pool:
        return self.pool_from(self.gather(bundle))
