"""Racing search legs (Dec 31, 2026): the deepened Wikidata leg,
the Deezer discovery leg and its netting, and choice-time
resolution of a name-only (Deezer) pick. Fakes only, no network."""
import pytest

import playlist.sources.deezer as deezer_mod
from playlist.config import load_config
from playlist.identity import (resolve_bundle, search_candidates_deezer,
                               search_candidates_wikidata)
from playlist.jev_client import JevError
from playlist.runs import LocalJobStore, new_job
from playlist.sources.http import SourceError
from playlist.worker import run_list_job

CFG = load_config()


def _entity(ids: dict) -> dict:
    claims = {}
    if ids.get("spotify"):
        claims["P1902"] = [{"mainsnak": {"datavalue": {"value": ids["spotify"]}}}]
    if ids.get("mbid"):
        claims["P434"] = [{"mainsnak": {"datavalue": {"value": ids["mbid"]}}}]
    return {"claims": claims}


# ------------------------------------------------------------------
# Wikidata leg at depth: 50 hits fetched, ID-carriers netted from
# anywhere in the page, capped at 10.
# ------------------------------------------------------------------

class _DepthWikidata:
    def __init__(self, hits, entities):
        self._hits, self._entities = hits, entities
        self.asked_limit = None

    def search_entities(self, name, limit=10):
        self.asked_limit = limit
        return self._hits[:limit]

    def get_entities(self, qids):
        return {q: self._entities[q] for q in qids if q in self._entities}


def _fifty_hits(carrier_ranks):
    """50 hits Q1..Q50; the 1-indexed ranks in carrier_ranks carry
    a music-source ID, the rest carry nothing."""
    hits, entities = [], {}
    for rank in range(1, 51):
        qid = f"Q{rank}"
        hits.append({"id": qid, "label": f"Artist {rank}",
                     "description": "some entity"})
        entities[qid] = _entity({"mbid": f"mb-{rank}"}
                                if rank in carrier_ranks else {})
    return hits, entities


def test_wikidata_leg_nets_carriers_from_the_full_fifty():
    # Carriers scattered past the old depth of 10 (ranks 11..49):
    # at the old fetch they were never even seen.
    hits, entities = _fifty_hits({3, 11, 17, 26, 38, 49})
    wd = _DepthWikidata(hits, entities)
    cands = search_candidates_wikidata("artist", wd)
    assert wd.asked_limit == 50
    assert [c.name for c in cands] == [f"Artist {r}"
                                       for r in (3, 11, 17, 26, 38, 49)]


def test_wikidata_leg_caps_at_ten_carriers():
    hits, entities = _fifty_hits(set(range(5, 55, 4)))  # 13 carriers
    cands = search_candidates_wikidata("artist",
                                       _DepthWikidata(hits, entities))
    assert len(cands) == 10
    assert cands[0].name == "Artist 5" and cands[-1].name == "Artist 41"


# ------------------------------------------------------------------
# Deezer leg: netting (name match, fan dedup, cap), payload shape,
# and the client failure rule.
# ------------------------------------------------------------------

def _dz(id, name, fans, albums=3):
    return {"id": id, "name": name, "nb_fan": fans,
            "nb_album": albums, "type": "artist"}


class _FakeDeezer:
    def __init__(self, results):
        self._results = results
        self.asked = []

    def search_artists(self, name, limit=25):
        self.asked.append((name, limit))
        return list(self._results)


def test_deezer_net_kills_filler_and_shell_duplicates():
    # Deezer's raw list for "steve lacy": the artist, a
    # similar-artist filler (Tyler — the highest fan count in the
    # list, and not a name match), and a shell duplicate of the
    # artist with a handful of fans.
    dz = _FakeDeezer([
        _dz(11, "Steve Lacy", 520_000, 6),
        _dz(99, "Tyler, The Creator", 9_000_000, 9),
        _dz(12, "Steve Lacy", 140, 1),
    ])
    out = search_candidates_deezer("steve lacy", dz)
    assert dz.asked == [("steve lacy", 25)]
    assert out == [{"name": "Steve Lacy", "deezer_id": 11,
                    "nb_fan": 520_000, "nb_album": 6}]


def test_deezer_fragment_lil_keeps_the_lil_artists():
    dz = _FakeDeezer([
        _dz(1, "Lil Wayne", 15_000_000),
        _dz(2, "Lil Tecca", 3_000_000),
        _dz(3, "Wayne", 4_000),          # no 'lil': not a match
        _dz(4, "Lil B", 900_000),
        _dz(5, "Lilith", 1_200),         # name starts with 'lil'
    ])
    out = search_candidates_deezer("lil", dz)
    assert [c["name"] for c in out] == ["Lil Wayne", "Lil Tecca",
                                        "Lil B", "Lilith"]


def test_deezer_hiatus_keeps_both_hiatus_bands():
    dz = _FakeDeezer([
        _dz(1, "Hiatus Kaiyote", 800_000),
        _dz(2, "The Hiatus", 300_000),   # token containment
        _dz(3, "Kaiyote", 2_000),        # no 'hiatus': not a match
    ])
    out = search_candidates_deezer("hiatus", dz)
    assert [c["name"] for c in out] == ["Hiatus Kaiyote", "The Hiatus"]


def test_deezer_match_folds_diacritics_and_token_prefixes():
    dz = _FakeDeezer([
        _dz(1, "Nilüfer Yanya", 700_000),
        _dz(2, "Yanya", 900),            # missing the 'nilufer' token
    ])
    out = search_candidates_deezer("nilufer y", dz)
    assert [c["name"] for c in out] == ["Nilüfer Yanya"]


def test_deezer_cap_is_ten_in_deezer_order():
    raw = [_dz(i, f"Nova Act {i}", 100_000 - i) for i in range(12)]
    out = search_candidates_deezer("nova", _FakeDeezer(raw))
    assert [c["deezer_id"] for c in out] == list(range(10))


def test_deezer_same_name_fan_tie_keeps_the_first():
    dz = _FakeDeezer([_dz(7, "Tenci", 45_000), _dz(8, "Tenci", 45_000)])
    out = search_candidates_deezer("tenci", dz)
    assert [c["deezer_id"] for c in out] == [7]


def test_deezer_client_failure_is_an_empty_list(monkeypatch):
    def boom(url, params=None, headers=None, limiter=None):
        raise SourceError("GET x -> HTTP 403: Access Denied")

    monkeypatch.setattr(deezer_mod, "get_json", boom)
    c = deezer_mod.DeezerClient(user_agent="Mozilla/5.0")
    assert c.search_artists("steve lacy") == []


def test_deezer_client_error_payload_is_an_empty_list(monkeypatch):
    seen = {}

    def fake(url, params=None, headers=None, limiter=None):
        seen.update(params=params)
        return {"error": {"code": 4, "message": "Quota exceeded"}}

    monkeypatch.setattr(deezer_mod, "get_json", fake)
    c = deezer_mod.DeezerClient(user_agent="Mozilla/5.0")
    assert c.search_artists("steve lacy") == []
    assert seen["params"] == {"q": "steve lacy", "limit": 25}


# ------------------------------------------------------------------
# Choice-time resolution of a name-only (Deezer) pick.
# ------------------------------------------------------------------

class _ResWikidata:
    def __init__(self, hits, entities):
        self._hits, self._entities = hits, entities

    def search_entities(self, name, limit=10):
        return self._hits

    def get_entities(self, qids):
        return {q: self._entities[q] for q in qids if q in self._entities}


class _ResMusicBrainz:
    def __init__(self, artists, spotify_by_mbid=None):
        self._artists = artists
        self._spotify = spotify_by_mbid or {}

    def search_artists(self, name, limit=10):
        return self._artists

    def artist_full(self, mbid, **kwargs):
        sid = self._spotify.get(mbid)
        rels = ([{"url": {"resource":
                          f"https://open.spotify.com/artist/{sid}"}}]
                if sid else [])
        return {"id": mbid, "relations": rels}


def _tenci_sources(twin=True):
    """The Tenci shape: a Wikidata namesake whose entity attests
    nothing (merged first, carries no ID), and two MusicBrainz
    artists of the exact name, score-ranked — the real one first,
    with the Spotify ID in its url-rels. twin=False drops the
    second MusicBrainz artist, leaving a single resolution."""
    wd = _ResWikidata(
        hits=[{"id": "Qtenci", "label": "Tenci",
               "description": "American indie rock band"}],
        entities={"Qtenci": _entity({})})
    artists = [{"id": "mb-tenci-real", "name": "Tenci", "score": 100,
                "type": "Group", "life-span": {"begin": "2019-01-01"}}]
    spotify = {"mb-tenci-real": "sptencireal"}
    if twin:
        artists.append({"id": "mb-tenci-other", "name": "Tenci",
                        "score": 62, "type": "Person"})
        spotify["mb-tenci-other"] = "sptenciother"
    mb = _ResMusicBrainz(artists=artists, spotify_by_mbid=spotify)
    return wd, mb


def test_deezer_pick_resolves_by_name_in_merged_order():
    wd, mb = _tenci_sources()
    bundle = resolve_bundle({"name": "Tenci", "deezer_id": 555,
                             "nb_fan": 45_000}, wd, mb)
    # The ID-less Wikidata namesake is skipped (it resolves
    # nothing); the first ID-carrying exact match in merged
    # order — the score-ranked MusicBrainz artist — wins, and
    # its Spotify ID arrives via the finalist url-rels.
    assert bundle["mbid"] == "mb-tenci-real"
    assert bundle["spotify_id"] == "sptencireal"
    assert bundle["qid"] is None
    assert bundle["deezer_id"] == 555 and bundle["nb_fan"] == 45_000


def test_deezer_pick_with_no_exact_match_fails():
    wd = _ResWikidata(
        hits=[{"id": "Qz", "label": "Zqxwy Band", "description": "band"}],
        entities={"Qz": _entity({"mbid": "mb-zqxwy-band"})})
    mb = _ResMusicBrainz(
        artists=[{"id": "mb-zqxwy-band", "name": "Zqxwy Band",
                  "score": 90, "type": "Group"}])
    with pytest.raises(ValueError, match="could not resolve"):
        resolve_bundle({"name": "Zqxwy", "deezer_id": 1, "nb_fan": 1},
                       wd, mb)


def test_deezer_pick_with_only_idless_namesakes_fails():
    wd = _ResWikidata(
        hits=[{"id": "Qz", "label": "Zqxwy", "description": "musician"}],
        entities={"Qz": _entity({})})
    mb = _ResMusicBrainz(artists=[])
    with pytest.raises(ValueError, match="could not resolve"):
        resolve_bundle({"name": "Zqxwy", "deezer_id": 1, "nb_fan": 1},
                       wd, mb)


def test_deezer_pick_unresolvable_fails_the_job_at_stage_1(tmp_path):
    store = LocalJobStore(tmp_path)
    bundle = {"name": "Nobody Real", "deezer_id": 4242, "nb_fan": 12}
    key, record = new_job("dzfail", bundle)
    store.write_job(key, record)
    payload = run_list_job(
        store, key, bundle, CFG,
        statsfm=object(), jev=object(),
        musicbrainz=_ResMusicBrainz(artists=[]),
        wikidata=_ResWikidata(hits=[], entities={}))
    assert payload["status"] == "failed"
    assert payload["stage"] == "gathering ties"
    assert "could not resolve artist name 'Nobody Real'" in payload["error"]
    assert store.read_job(key)["status"] == "failed"


# ------------------------------------------------------------------
# Same-name twins at resolution: Jev judges (Dec 31, 2026 ruling).
# Merged order alone would silently take the first twin; with two
# ID-carrying exact-name candidates, the pick's catalogue stats
# go to Jev and the higher score wins.
# ------------------------------------------------------------------

class _ScoringJev:
    """Answers the questions in order with the given scores and
    records its calls."""

    def __init__(self, scores):
        self._scores = scores
        self.calls = []

    def ask(self, state, questions):
        self.calls.append((state, questions))
        return {"answers": {k: s for k, s in zip(questions, self._scores)},
                "input_tokens": 10}


class _ExplodingJev:
    def ask(self, state, questions):
        raise AssertionError("Jev must not be called")


class _FailingJev:
    def ask(self, state, questions):
        raise JevError("jev is down")


_TENCI_PICK = {"name": "Tenci", "deezer_id": 555,
               "nb_fan": 45_000, "nb_album": 10}


def test_deezer_pick_same_name_twins_are_judged_by_jev():
    wd, mb = _tenci_sources()
    jev = _ScoringJev([0.2, 0.9])
    warnings = []
    bundle = resolve_bundle(dict(_TENCI_PICK), wd, mb,
                            jev=jev, warnings=warnings)
    # Merged order puts mb-tenci-real first; Jev scored the
    # second candidate higher, so the judgment — not the order —
    # decides, and the winner's IDs complete as usual.
    assert bundle["mbid"] == "mb-tenci-other"
    assert bundle["spotify_id"] == "sptenciother"
    assert len(jev.calls) == 1
    assert warnings == []
    # The pick's catalogue stats reached the judge, stated
    # approximately.
    state, questions = jev.calls[0]
    assert "roughly 45,000 fans and roughly 10 albums" in state
    assert len(questions) == 2
    assert all(q["type"] == "noul" for q in questions.values())


def test_deezer_pick_jev_tie_keeps_merged_order():
    wd, mb = _tenci_sources()
    bundle = resolve_bundle(dict(_TENCI_PICK), wd, mb,
                            jev=_ScoringJev([0.5, 0.5]))
    assert bundle["mbid"] == "mb-tenci-real"


def test_deezer_pick_single_candidate_never_calls_jev():
    wd, mb = _tenci_sources(twin=False)
    bundle = resolve_bundle(dict(_TENCI_PICK), wd, mb,
                            jev=_ExplodingJev())
    assert bundle["mbid"] == "mb-tenci-real"
    assert bundle["spotify_id"] == "sptencireal"


def test_deezer_pick_jev_failure_keeps_first_and_warns():
    wd, mb = _tenci_sources()
    warnings = []
    bundle = resolve_bundle(dict(_TENCI_PICK), wd, mb,
                            jev=_FailingJev(), warnings=warnings)
    assert bundle["mbid"] == "mb-tenci-real"
    assert bundle["spotify_id"] == "sptencireal"
    assert len(warnings) == 1
    assert "jev same-name disambiguation for 'Tenci' failed" in warnings[0]
