"""Latency fixes (Dec 31, 2026): crosswalk-after-cap, the
Wikidata Retry-After cap, right-sized MusicBrainz retry profiles,
and the /search music-entity filter. Fakes only, no network."""
import playlist.sources.musicbrainz as mb_mod
import playlist.sources.wikidata as wd_mod
from playlist.graph.builder import GraphBuilder
from playlist.identity import (resolve_bundle, search_candidates_wikidata)
from playlist.sources.http import RateLimitError, SourceError
from playlist.sources.statsfm import StatsFmClient


# ------------------------------------------------------------------
# 1. Crosswalk after the cap
# ------------------------------------------------------------------

class _CapStatsFm:
    max_workers = 4
    calls = 0

    def search_artists(self, name, limit=10):
        self.calls += 1
        return []

    def artist(self, statsfm_id):
        return {}

    def top_tracks_parallel(self, ids, limit=10):
        return {i: [] for i in ids}

    match_by_spotify = staticmethod(StatsFmClient.match_by_spotify)
    match_exact_name = staticmethod(StatsFmClient.match_exact_name)
    spotify_ids_of = staticmethod(StatsFmClient.spotify_ids_of)


class _CapMusicBrainz:
    """Seed with 15 recording-credit ties; A15 gets two extra
    recordings, so strength ranks it first despite being added
    last. artist_full doubles as the crosswalk fallback and
    records the retry profile it was called with."""

    def __init__(self):
        self.calls = 0
        self.fallback_profiles = []

    def artist_full(self, mbid, **kwargs):
        self.calls += 1
        if mbid == "seedmb":
            return {"id": "seedmb", "name": "Seed", "relations": []}
        self.fallback_profiles.append((mbid, kwargs))
        return {"relations": [
            {"url": {"resource": f"https://open.spotify.com/artist/sp{mbid}"}}]}

    def artist_recordings(self, mbid, limit=100, max_items=None):
        self.calls += 1
        artists = [{"target-type": "artist", "type": "producer",
                    "artist": {"id": f"a{i}", "name": f"Artist {i}"}}
                   for i in range(1, 16)]
        return [{"title": "Rec 1", "relations": artists},
                {"title": "Rec 2", "relations": artists[-1:]},
                {"title": "Rec 3", "relations": artists[-1:]}]


class _CapWikidata:
    """SPARQL batch places nobody, so every capped artist falls
    to the url-rels fallback; records what it was asked for."""

    def __init__(self):
        self.calls = 0
        self.asked = []

    def spotify_ids_for_mbids(self, mbids):
        self.calls += 1
        self.asked.append(list(mbids))
        return {}


def test_crosswalk_runs_only_for_the_capped_set():
    mb, wd = _CapMusicBrainz(), _CapWikidata()
    b = GraphBuilder(statsfm=_CapStatsFm(), musicbrainz=mb, wikidata=wd,
                     cfg={"build": {"candidate_artists_cap": 10,
                                    "tracks_per_artist": 10,
                                    "seed_recordings_limit": 100}})
    g = b.gather({"qid": "Qseed", "mbid": "seedmb",
                  "spotify_id": "seedsp", "name": "Seed"})
    assert len(g.tied) == 15  # the full tied set is still reported
    # A15 (strength 3) ranks first; the rest follow in tie order.
    expected_order = ["a15"] + [f"a{i}" for i in range(1, 10)]
    expected_used = set(expected_order)
    assert wd.asked == [expected_order]  # one batch, capped set only, ranked
    # Fallback lookups: exactly the capped set, on the short ladder.
    assert {m for m, _kw in mb.fallback_profiles} == expected_used
    assert all(kw == {"attempts": 2, "max_sleep_s": 2.0}
               for _m, kw in mb.fallback_profiles)
    # Used artists carry their fallback Spotify IDs; the discarded
    # five were never resolved.
    by_mbid = {t["mbid"]: t for t in g.tied}
    for m in expected_used:
        assert by_mbid[m]["spotify_id"] == f"sp{m}"
    for i in range(10, 15):
        assert by_mbid[f"a{i}"]["spotify_id"] is None


# ------------------------------------------------------------------
# 2. Wikidata Retry-After cap
# ------------------------------------------------------------------

def test_retry_after_beyond_cap_fails_immediately(monkeypatch):
    attempts = {"n": 0}
    waits = []

    def fake(url, params=None, headers=None, limiter=None):
        attempts["n"] += 1
        raise RateLimitError("429", retry_after=390)

    monkeypatch.setattr(wd_mod, "get_json", fake)
    c = wd_mod.WikidataClient(user_agent="test", rate_limit_per_sec=1000,
                              sleep=waits.append)
    try:
        c.search_entities("X")
        raise AssertionError("should have raised")
    except RateLimitError:
        pass
    assert attempts["n"] == 1 and waits == []  # no sleep, no retry


def test_retry_after_at_cap_is_honoured(monkeypatch):
    attempts = {"n": 0}
    waits = []

    def fake(url, params=None, headers=None, limiter=None):
        attempts["n"] += 1
        if attempts["n"] == 1:
            raise RateLimitError("429", retry_after=30)
        return {"search": []}

    monkeypatch.setattr(wd_mod, "get_json", fake)
    c = wd_mod.WikidataClient(user_agent="test", rate_limit_per_sec=1000,
                              sleep=waits.append)
    assert c.search_entities("X") == []
    assert attempts["n"] == 2 and waits == [30]


# ------------------------------------------------------------------
# 4. MusicBrainz retry profiles
# ------------------------------------------------------------------

def _always_503(url, params=None, headers=None, limiter=None):
    raise SourceError("GET x -> HTTP 503: busy")


def test_mb_critical_profile_caps_total_backoff(monkeypatch):
    waits = []
    monkeypatch.setattr(mb_mod, "get_json", _always_503)
    c = mb_mod.MusicBrainzClient(user_agent="test",
                                 rate_limit_per_sec=1000,
                                 sleep=waits.append)
    try:
        c.artist_full("m1")
        raise AssertionError("should have raised")
    except SourceError:
        pass
    assert c.calls == 5
    assert waits == [2.0, 4.0, 6.0, 8.0]  # total backoff capped at 20s


def test_mb_light_profile_two_attempts_short_sleep(monkeypatch):
    waits = []
    monkeypatch.setattr(mb_mod, "get_json", _always_503)
    c = mb_mod.MusicBrainzClient(user_agent="test",
                                 rate_limit_per_sec=1000,
                                 sleep=waits.append)
    try:
        c.artist_full("m1", attempts=2, max_sleep_s=2.0)
        raise AssertionError("should have raised")
    except SourceError:
        pass
    assert c.calls == 2 and waits == [2.0]


# ------------------------------------------------------------------
# 3. /search music-entity filter
# ------------------------------------------------------------------

MODERN = {"qid": "Q56733980", "mbid": "b29020d6-5dbf-4c99-b16f-c009f8a712ff",
          "spotify": "57vWImR43h4CaDao012Ofp"}
JAZZ = {"qid": "Q504641", "mbid": "ca9766a0-1c30-43e6-a213-bac1334efc4a",
        "spotify": "1BEsuwAkTQMG50TeHB5qny"}


def _item_claims(qids):
    return [{"mainsnak": {"datavalue": {"value": {"id": q}}}}
            for q in qids]


def _entity(ids: dict) -> dict:
    claims = {}
    if ids.get("spotify"):
        claims["P1902"] = [{"mainsnak": {"datavalue": {"value": ids["spotify"]}}}]
    if ids.get("mbid"):
        claims["P434"] = [{"mainsnak": {"datavalue": {"value": ids["mbid"]}}}]
    if ids.get("instance_of"):
        claims["P31"] = _item_claims(ids["instance_of"])
    if ids.get("occupations"):
        claims["P106"] = _item_claims(ids["occupations"])
    if ids.get("member_of"):
        claims["P463"] = _item_claims(ids["member_of"])
    return {"claims": claims}


class _SearchWikidata:
    def __init__(self, hits, entities):
        self._hits, self._entities = hits, entities

    def search_entities(self, name, limit=10):
        return self._hits

    def get_entities(self, qids):
        return {q: self._entities[q] for q in qids if q in self._entities}


class _ExplodingMusicBrainz:
    def search_artists(self, name, limit=10):
        raise AssertionError("MusicBrainz must not be called")

    def artist_full(self, mbid, **kwargs):
        raise AssertionError("MusicBrainz must not be called")


def test_search_filter_denzel_shape():
    # Sam's live screenshot: the unfiltered Wikidata list for
    # "denzel" led with the name itself, an actor and athletes;
    # the rapper was fifth. Only the music entities survive,
    # in their original order.
    hits = [
        {"id": "Qd1", "label": "Denzel", "description": "male given name"},
        {"id": "Qd2", "label": "Denzel", "description": "family name"},
        {"id": "Qd3", "label": "Denzel Washington",
         "description": "American actor (born 1954)"},
        {"id": "Qd4", "label": "Denzel Dumfries",
         "description": "Dutch association football player (born 1996)"},
        {"id": "Qd5", "label": "Denzel Curry",
         "description": "American rapper from Florida (born 1995)"},
        {"id": "Qd6", "label": "Denzel Baptiste",
         "description": "American record producer and songwriter"},
        {"id": "Qd7", "label": "Denzel Obasi", "description": ""},
        {"id": "Qd8", "label": "Denzel Mahoney",
         "description": "American basketball player (b. 1998)"},
    ]
    entities = {
        "Qd1": _entity({"instance_of": ["Q202444"]}),    # male given name
        "Qd2": _entity({"instance_of": ["Q101352"]}),    # family name
        "Qd3": _entity({"occupations": ["Q33999"]}),     # actor
        "Qd4": _entity({"occupations": ["Q937857"]}),    # football player
        "Qd5": _entity({"spotify": "sp-curry"}),         # P1902 attests
        "Qd6": _entity({"occupations": ["Q183945"]}),    # record producer
        "Qd7": _entity({}),
        "Qd8": _entity({"occupations": ["Q3665646"]}),   # basketball player
    }
    cands = search_candidates_wikidata("denzel",
                                       _SearchWikidata(hits, entities))
    assert [c.name for c in cands] == ["Denzel Curry", "Denzel Baptiste"]
    assert cands[0].spotify_id == "sp-curry"


def test_search_filter_chanel_shape():
    # The other screenshot: a fashion house, name entries and a
    # 1910 badminton player around the one singer.
    hits = [
        {"id": "Qc1", "label": "Chanel",
         "description": "French fashion house"},
        {"id": "Qc2", "label": "Chanel",
         "description": "female given name"},
        {"id": "Qc3", "label": "Chanel Terrero",
         "description": "Spanish-Cuban singer and actress (b. 1991)"},
        {"id": "Qc4", "label": "Chanel", "description": "family name"},
        {"id": "Qc5", "label": "Chanel",
         "description": "badminton player (b. 1910)"},
    ]
    entities = {
        # The fashion house carries a P463 (organisation
        # membership) — that must not make it a music entity.
        "Qc1": _entity({"instance_of": ["Q4830453"],
                        "member_of": ["Q29016640"]}),
        "Qc2": _entity({"instance_of": ["Q202444"]}),
        "Qc3": _entity({"spotify": "sp-terrero"}),
        "Qc4": _entity({"instance_of": ["Q101352"]}),
        "Qc5": _entity({"occupations": ["Q3665646"]}),   # athlete, non-music
    }
    cands = search_candidates_wikidata("chanel",
                                       _SearchWikidata(hits, entities))
    assert [c.name for c in cands] == ["Chanel Terrero"]
    assert cands[0].spotify_id == "sp-terrero"


def test_search_filter_nonsense_returns_empty():
    # No music signals anywhere: an empty list, by design — not
    # the unfiltered list, not an error.
    hits = [
        {"id": "Qn1", "label": "Zqxwy", "description": "family name"},
        {"id": "Qn2", "label": "Zqxwy", "description": "village"},
    ]
    entities = {
        "Qn1": _entity({"instance_of": ["Q101352"]}),
        "Qn2": _entity({"instance_of": ["Q532"]}),       # village
    }
    assert search_candidates_wikidata(
        "zqxwy", _SearchWikidata(hits, entities)) == []


def _lacy_wikidata():
    hits = [
        {"id": JAZZ["qid"], "label": "Steve Lacy",
         "description": "American jazz saxophonist (1934-2004)"},
        {"id": MODERN["qid"], "label": "Steve Lacy",
         "description": "American singer, musician and record producer"},
        {"id": "Qthird", "label": "Steve Lacy",
         "description": "American racing driver"},
        {"id": "Qfourth", "label": "Steve Lacy",
         "description": "American football player"},
    ]
    entities = {
        JAZZ["qid"]: _entity(JAZZ), MODERN["qid"]: _entity(MODERN),
        "Qthird": _entity({"occupations": ["Q1424105"]}),   # racing driver
        "Qfourth": _entity({"occupations": ["Q937857"]}),   # football player
    }
    return _SearchWikidata(hits, entities)


def test_search_filter_both_steve_lacys_survive():
    cands = search_candidates_wikidata("Steve Lacy", _lacy_wikidata())
    assert [c.qid for c in cands] == [JAZZ["qid"], MODERN["qid"]]
    by_qid = {c.qid: c for c in cands}
    modern = by_qid[MODERN["qid"]]
    assert modern.mbid == MODERN["mbid"] and modern.spotify_id == MODERN["spotify"]
    assert modern.sources == {"wikidata"} and modern.type == ""
    assert by_qid[JAZZ["qid"]].spotify_id == JAZZ["spotify"]


def test_search_filter_band_and_member_survive():
    # A group typed only by P31 (no IDs, no occupations), and a
    # person whose only music signal is a band membership (P463).
    hits = [
        {"id": "Qband", "label": "The Examples",
         "description": "American rock band"},
        {"id": "Qmember", "label": "Pat Example",
         "description": "American musician"},
        {"id": "Qother", "label": "Example",
         "description": "software company"},
    ]
    entities = {
        "Qband": _entity({"instance_of": ["Q215380"]}),   # musical group
        "Qmember": _entity({"instance_of": ["Q5"],        # human
                            "member_of": ["Qband"]}),
        "Qother": _entity({"instance_of": ["Q4830453"]}),
    }
    cands = search_candidates_wikidata("example",
                                       _SearchWikidata(hits, entities))
    assert [c.qid for c in cands] == ["Qband", "Qmember"]


def test_search_pick_is_a_sufficient_bundle():
    cands = search_candidates_wikidata("Steve Lacy", _lacy_wikidata())
    modern = next(c for c in cands if c.qid == MODERN["qid"])
    bundle = resolve_bundle(modern.to_payload(), _lacy_wikidata(),
                            _ExplodingMusicBrainz())
    assert bundle == {"qid": MODERN["qid"], "mbid": MODERN["mbid"],
                      "spotify_id": MODERN["spotify"], "name": "Steve Lacy"}
