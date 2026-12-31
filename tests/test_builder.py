"""Graph builder: seed bundle -> gathered ties -> stats.fm pool,
with fake source clients (no network). Covers the two-stage split
the worker times, tie collection from MusicBrainz relations, the
Wikidata crosswalk, stats.fm resolution (verified vs fallback),
seed-primary exclusion, and popularity source counting."""
from playlist.graph.builder import GraphBuilder
from playlist.sources.statsfm import StatsFmClient


class FakeStatsFm:
    max_workers = 4
    calls = 0

    def __init__(self):
        self.artists = {
            "Seed": {"id": 1, "name": "Seed", "followers": 1000,
                     "spotifyPopularity": 50,
                     "externalIds": {"spotify": ["seedsp"]}},
            "Pal": {"id": 2, "name": "Pal", "followers": 100,
                    "spotifyPopularity": 20,
                    "externalIds": {"spotify": ["palsp"]}},
            "Prod": {"id": 3, "name": "Prod", "followers": 10,
                     "spotifyPopularity": 5,
                     "externalIds": {"spotify": ["prodsp"]}},
        }
        self.tracks = {
            2: [{"id": 21, "name": "Pal Song", "isrc": "P1",
                 "spotifyPopularity": 30, "durationMs": 200000,
                 "artists": [{"name": "Pal",
                              "externalIds": {"spotify": ["palsp"]}}],
                 "albums": [{"name": "Pal Album", "image": ""}],
                 "externalIds": {"spotify": ["paltrack"]}},
                {"id": 22, "name": "Seed Song", "isrc": "S1",
                 "spotifyPopularity": 90, "durationMs": 100000,
                 "artists": [{"name": "Seed",
                              "externalIds": {"spotify": ["seedsp"]}}],
                 "albums": [{"name": "Seed Album", "image": ""}],
                 "externalIds": {"spotify": ["seedtrack"]}}],
            3: [{"id": 31, "name": "Prod Song", "isrc": "R1",
                 "spotifyPopularity": 10, "durationMs": 180000,
                 "artists": [{"name": "Prod",
                              "externalIds": {"spotify": ["prodsp"]}}],
                 "albums": [{"name": "Prod Album", "image": ""}],
                 "externalIds": {"spotify": ["prodtrack"]}}],
        }

    def search_artists(self, name, limit=10):
        self.calls += 1
        a = self.artists.get(name)
        return [a] if a else []

    def artist(self, statsfm_id):
        self.calls += 1
        return next(a for a in self.artists.values() if a["id"] == statsfm_id)

    def top_tracks_parallel(self, ids, limit=10):
        self.calls += len(ids)
        return {i: self.tracks.get(i, []) for i in ids}

    match_by_spotify = staticmethod(StatsFmClient.match_by_spotify)
    match_exact_name = staticmethod(StatsFmClient.match_exact_name)
    spotify_ids_of = staticmethod(StatsFmClient.spotify_ids_of)


class FakeMusicBrainz:
    calls = 0

    def artist_full(self, mbid):
        self.calls += 1
        if mbid == "seedmb":
            return {"id": "seedmb", "name": "Seed", "relations": [
                {"type": "member of band", "direction": "forward",
                 "artist": {"id": "bandmb", "name": "The Band"}}]}
        if mbid == "bandmb":
            return {"id": "bandmb", "name": "The Band", "relations": [
                {"type": "member of band",
                 "artist": {"id": "palm", "name": "Pal"}}]}
        return {"id": mbid, "relations": []}

    def artist_recordings(self, mbid, limit=100, max_items=None):
        self.calls += 1
        return [{"title": "Seed Song", "relations": [
            {"target-type": "artist", "type": "producer",
             "artist": {"id": "prodm", "name": "Prod"}}]}]


class FakeWikidata:
    calls = 0

    def spotify_ids_for_mbids(self, mbids):
        self.calls += 1
        table = {"palm": {"qid": "Qpal", "spotify_id": "palsp"},
                 "prodm": {"qid": "Qprod", "spotify_id": "prodsp"},
                 "bandmb": {"qid": "Qband", "spotify_id": "bandsp"}}
        return {m: table[m] for m in mbids if m in table}


BUNDLE = {"qid": "Qseed", "mbid": "seedmb", "spotify_id": "seedsp",
          "name": "Seed"}


def _builder():
    return GraphBuilder(statsfm=FakeStatsFm(), musicbrainz=FakeMusicBrainz(),
                        wikidata=FakeWikidata(),
                        cfg={"build": {"candidate_artists_cap": 10,
                                       "tracks_per_artist": 10,
                                       "seed_recordings_limit": 100}})


def test_gather_collects_ties_and_crosswalk():
    g = _builder().gather(BUNDLE)
    by_name = {t["name"]: t for t in g.tied}
    assert set(by_name) == {"Pal", "Prod", "The Band"}
    assert by_name["Pal"]["spotify_id"] == "palsp"
    assert by_name["Pal"]["ties"][0].link_types == ["membership"]
    assert by_name["Prod"]["ties"][0].link_types == ["production"]
    assert g.seed_statsfm_id == 1
    assert g.artist_stats["seedsp"] == {"popularity": 50, "followers": 1000}


def test_pool_from_builds_candidates():
    b = _builder()
    pool = b.pool_from(b.gather(BUNDLE))
    assert pool.seed_artist_id == "seedsp"
    assert pool.seed_ids == {"qid": "Qseed", "mbid": "seedmb",
                             "spotify": "seedsp", "statsfm": 1}
    by_id = {c.track.id: c for c in pool.candidates}
    # The seed-primary track on Pal's list is excluded; Pal's and
    # Prod's own tracks are in.
    assert set(by_id) == {"paltrack", "prodtrack"}
    pal = by_id["paltrack"]
    assert pal.track.link_kind == "track"
    assert pal.track.statsfm_id == 21 and pal.track.isrc == "P1"
    assert pal.ties[0].link_types == ["membership"]
    assert pool.artist_stats["palsp"]["popularity"] == 20
    assert pool.popularity_stats["coverage_pct"] == 100.0
    assert any("The Band" in w for w in pool.warnings)  # no stats.fm match


def test_build_end_to_end():
    pool = _builder().build(BUNDLE)
    assert len(pool.candidates) == 2
