"""Graph builder: seed artist -> candidate pool (1 hop).

Steps:
  1. Resolve the seed artist on Spotify (exact-name match preferred;
     Spotify search returns wrong artists for common names).
  2. Enumerate the seed's full discography from Spotify, in release
     order with album track order preserved, deduped by recording.
  3. Collect links from the seed to other artists, 1 hop only:
       - Spotify track artist credits on seed tracks (primary/featured)
       - Deezer per-track composers on seed tracks (writing)
       - MusicBrainz recording/artist relationships (sample, cover,
         remix, production, performance, technical, membership)
       - Discogs release extraartists (production, performance,
         technical, arrangement — raw roles parsed in ties.py)
       - PRO / WhoSampled / SecondHandSongs sources (stubbed in v1;
         they return no links — see sources/stubs.py and README)
  4. Enumerate each linked artist's Spotify discography. Every track
     becomes a candidate carrying tie facts: the artist-level links
     that connect its primary artist to the seed, plus a featured tie
     when the seed appears on the candidate track itself. (Per-track
     credit enumeration for every candidate track is out of scope for
     v1; the tie facts are the artist-level connection, stated plainly.)
  5. Dedup candidates by recording, drop seed-primary tracks, attach
     Spotify popularity/followers per artist for the popularity math.

A failing optional source is recorded in pool.warnings and skipped;
the build continues with what the remaining sources returned.
"""
from __future__ import annotations

from typing import Any

from ..models import Pool, Track, Candidate
from ..sources.http import SourceError
from ..sources.spotify import track_from_spotify
from .dedup import dedup_tracks
from .ties import assemble_tie_facts


class GraphBuilder:
    def __init__(self, spotify, deezer=None, musicbrainz=None, discogs=None,
                 wikidata=None, extra_sources: list | None = None):
        self.spotify = spotify
        self.deezer = deezer
        self.musicbrainz = musicbrainz
        self.discogs = discogs
        self.wikidata = wikidata
        self.extra_sources = extra_sources or []

    # -- discography ------------------------------------------------
    def _discography(self, artist_id: str) -> list[Track]:
        albums = self.spotify.artist_albums(artist_id)
        albums = sorted(albums, key=lambda a: (a.get("release_date", ""), a.get("name", "")))
        tracks: list[Track] = []
        seen_albums: set[str] = set()
        for alb in albums:
            if alb.get("id") in seen_albums:
                continue
            seen_albums.add(alb.get("id"))
            full = self.spotify.tracks([t["id"] for t in self.spotify.album_tracks(alb["id"])]) \
                if hasattr(self.spotify, "tracks") else []
            raw = full or self.spotify.album_tracks(alb["id"])
            for t in sorted(raw, key=lambda x: x.get("track_number", 0)):
                tracks.append(Track.from_dict(track_from_spotify(t, alb)))
        return dedup_tracks(tracks)

    # -- link collection ---------------------------------------------
    def _collect_links(self, seed_name: str, seed_id: str,
                         seed_tracks: list[Track], warnings: list[str]) -> dict[str, dict]:
        """Returns {person_key: {name, spotify_id, raw_links:[...]}}."""
        linked: dict[str, dict] = {}

        def add(name: str, spotify_id: str, role: str, via: str, link_type: str = ""):
            if not name or (spotify_id and spotify_id == seed_id) or name.casefold() == seed_name.casefold():
                return
            key = spotify_id or name.casefold()
            entry = linked.setdefault(key, {"name": name, "spotify_id": spotify_id, "raw_links": []})
            entry["raw_links"].append({"person_name": name, "person_id": spotify_id,
                                       "role": role, "via": via, "link_type": link_type})

        # Spotify artist credits on seed tracks
        for t in seed_tracks:
            for aid, aname in zip(t.artist_ids, t.artist_names):
                role = "Primary" if aid == t.artist_ids[0] else "Featuring"
                add(aname, aid, role, f"credited on seed track '{t.title}'",
                    "primary" if aid == t.artist_ids[0] else "featured")

        # Deezer composers on seed tracks (writing)
        if self.deezer is not None:
            try:
                dz = self.deezer.search_artist(seed_name)
                if dz:
                    for alb in self.deezer.artist_albums(dz["id"]):
                        for tr in self.deezer.album_tracks(alb["id"]):
                            full = self.deezer.track(tr["id"])
                            for comp in (full.get("contributors") or []):
                                if comp.get("role") == "Composer":
                                    add(comp.get("name", ""), "", "Composer",
                                        f"composer on seed track '{tr.get('title', '')}'", "writing")
            except SourceError as e:
                warnings.append(f"deezer: {e}")

        # MusicBrainz relationships for the seed artist
        if self.musicbrainz is not None:
            try:
                mb = self.musicbrainz.search_artist(seed_name)
                if mb:
                    rel_artist = self.musicbrainz.artist_with_relations(mb["id"])
                    for rel in rel_artist.get("relations", []):
                        target = (rel.get("artist") or {}).get("name", "")
                        rtype = rel.get("type", "")
                        lt = "membership" if rtype == "member of band" else ""
                        add(target, "", rtype, f"MusicBrainz artist relation '{rtype}'", lt)
                    for rec in self.musicbrainz.artist_recordings(mb["id"]):
                        for rel in rec.get("relations", []):
                            target = ((rel.get("recording") or {}).get("title")
                                      or (rel.get("artist") or {}).get("name") or "")
                            add(target, "", rel.get("type", ""),
                                f"MusicBrainz relation on '{rec.get('title', '')}'")
            except SourceError as e:
                warnings.append(f"musicbrainz: {e}")

        # Discogs extraartists on seed releases
        if self.discogs is not None:
            try:
                hit = self.discogs.search_artist(seed_name)
                if hit:
                    for rel in self.discogs.artist_releases(hit["id"])[:50]:
                        full = self.discogs.release(rel["id"])
                        for ea in full.get("extraartists", []):
                            add(ea.get("name", ""), "", ea.get("role", ""),
                                f"credited on seed release '{full.get('title', '')}'")
            except SourceError as e:
                warnings.append(f"discogs: {e}")

        # Stubbed web sources (PRO / WhoSampled / SecondHandSongs):
        # interface present, returns no links in v1 by design.
        for src in self.extra_sources:
            try:
                for fn in ("writing_credits_for_artist", "samples_for_artist", "covers_for_artist"):
                    if hasattr(src, fn):
                        for link in getattr(src, fn)(seed_name):
                            add(link.get("person_name", ""), link.get("person_id", ""),
                                link.get("role", ""), link.get("via", ""), link.get("link_type", ""))
            except Exception as e:  # a stub must never break the build
                warnings.append(f"{getattr(src, 'name', 'source')}: {e}")
        return linked

    # -- build ---------------------------------------------------------
    def build(self, seed_artist_name: str) -> Pool:
        warnings: list[str] = []
        seed = self.spotify.search_artist(seed_artist_name)
        if not seed:
            raise ValueError(f"seed artist not found on Spotify: {seed_artist_name}")
        seed_id, seed_name = seed["id"], seed["name"]
        artist_stats = {seed_id: {"popularity": seed.get("popularity", 0),
                                  "followers": (seed.get("followers") or {}).get("total", 0)}}
        seed_tracks = self._discography(seed_id)
        linked = self._collect_links(seed_name, seed_id, seed_tracks, warnings)

        seed_track_ids = {t.id for t in seed_tracks}
        candidates: list[Candidate] = []
        for entry in linked.values():
            sp_id = entry["spotify_id"]
            if not sp_id:
                # Name-only link (credits databases): resolve on Spotify by exact name.
                found = self.spotify.search_artist(entry["name"])
                if not found:
                    continue
                sp_id = found["id"]
                for raw in entry["raw_links"]:
                    raw["person_id"] = sp_id
            try:
                aobj = self.spotify.artist(sp_id)
                artist_stats[sp_id] = {"popularity": aobj.get("popularity", 0),
                                       "followers": (aobj.get("followers") or {}).get("total", 0)}
            except SourceError as e:
                warnings.append(f"spotify artist {entry['name']}: {e}")
            ties = assemble_tie_facts(entry["raw_links"])
            for t in self._discography(sp_id):
                if t.id in seed_track_ids:
                    continue
                track_ties = list(ties)
                if seed_id in t.artist_ids:  # seed features on the candidate track itself
                    track_ties = track_ties + assemble_tie_facts([{
                        "person_name": seed_name, "person_id": seed_id,
                        "role": "Featuring", "via": f"seed artist credited on '{t.title}'",
                        "link_type": "featured"}])
                    # The seed is not a tie to itself for scoring; keep the
                    # linked artist's ties, which are already in the list.
                    track_ties = ties
                candidates.append(Candidate(track=t, ties=track_ties))

        # Dedup candidates by recording, preserving first occurrence.
        seen_keys: dict[tuple, int] = {}
        deduped: list[Candidate] = []
        from .dedup import dedup_key
        for c in candidates:
            k = dedup_key(c.track)
            if k in seen_keys:
                continue
            seen_keys[k] = 1
            deduped.append(c)
        return Pool(seed_artist_id=seed_id, seed_artist_name=seed_name,
                    seed_discography=seed_tracks, candidates=deduped,
                    artist_stats=artist_stats, warnings=warnings)
