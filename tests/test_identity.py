"""Identity: candidate merge and disambiguation.

The Steve Lacy fixture uses the values the live sources returned
for the real build (verified in the Dec 31, 2026 smoke run):
modern artist — Wikidata Q56733980, MusicBrainz
b29020d6-5dbf-4c99-b16f-c009f8a712ff, Spotify
57vWImR43h4CaDao012Ofp, search score 85; the jazz saxophonist
(1934–2004) — Wikidata Q504641, MusicBrainz
ca9766a0-1c30-43e6-a213-bac1334efc4a, Spotify
1BEsuwAkTQMG50TeHB5qny, search score 100. Both finalists attested
by both sources; the death year breaks the tie.
"""
from playlist.identity import (Candidate, disambiguate, merge_candidates,
                               search_candidates)

MODERN_SPOTIFY = "57vWImR43h4CaDao012Ofp"
MODERN_MBID = "b29020d6-5dbf-4c99-b16f-c009f8a712ff"
MODERN_QID = "Q56733980"
JAZZ_SPOTIFY = "1BEsuwAkTQMG50TeHB5qny"
JAZZ_MBID = "ca9766a0-1c30-43e6-a213-bac1334efc4a"
JAZZ_QID = "Q504641"


def _steve_lacy():
    wd_hits = [
        {"id": JAZZ_QID, "label": "Steve Lacy",
         "description": "American jazz saxophonist (1934-2004)"},
        {"id": "Qother", "label": "Steve Lacy",
         "description": "American politician"},
        {"id": MODERN_QID, "label": "Steve Lacy",
         "description": "American singer, musician and record producer"},
    ]
    wd_entities = {
        JAZZ_QID: {"claims": {
            "P1902": [{"mainsnak": {"datavalue": {"value": JAZZ_SPOTIFY}}}],
            "P434": [{"mainsnak": {"datavalue": {"value": JAZZ_MBID}}}],
            "P569": [{"mainsnak": {"datavalue": {"value": {"time": "+1934-07-23T00:00:00Z"}}}}],
            "P570": [{"mainsnak": {"datavalue": {"value": {"time": "+2004-06-04T00:00:00Z"}}}}],
        }},
        "Qother": {"claims": {}},
        MODERN_QID: {"claims": {
            "P1902": [{"mainsnak": {"datavalue": {"value": MODERN_SPOTIFY}}}],
            "P434": [{"mainsnak": {"datavalue": {"value": MODERN_MBID}}}],
            "P569": [{"mainsnak": {"datavalue": {"value": {"time": "+1998-05-23T00:00:00Z"}}}}],
        }},
    }
    mb_artists = [
        {"id": JAZZ_MBID, "name": "Steve Lacy", "score": 100, "type": "Person",
         "disambiguation": "jazz saxophonist",
         "life-span": {"begin": "1934-07-23", "end": "2004-06-04", "ended": True}},
        {"id": MODERN_MBID, "name": "Steve Lacy", "score": 85, "type": "Person",
         "disambiguation": "",
         "life-span": {"begin": "1998-05-23", "ended": False}},
    ]
    mb_spotify = {JAZZ_MBID: [JAZZ_SPOTIFY], MODERN_MBID: [MODERN_SPOTIFY]}
    return merge_candidates(wd_hits, wd_entities, mb_artists, mb_spotify)


def test_merge_candidates_merges_both_sources():
    cands = _steve_lacy()
    assert len(cands) == 3  # jazz, politician, modern — merged, not duplicated
    modern = next(c for c in cands if c.spotify_id == MODERN_SPOTIFY)
    assert modern.qid == MODERN_QID and modern.mbid == MODERN_MBID
    assert modern.sources == {"wikidata", "musicbrainz"}
    assert modern.born == 1998 and modern.died is None
    jazz = next(c for c in cands if c.spotify_id == JAZZ_SPOTIFY)
    assert jazz.died == 2004 and jazz.search_score == 100


def test_disambiguate_steve_lacy_picks_the_modern_artist():
    chosen, rationale = disambiguate(_steve_lacy(), lambda sid: True)
    assert chosen is not None
    assert chosen.spotify_id == MODERN_SPOTIFY
    assert chosen.mbid == MODERN_MBID and chosen.qid == MODERN_QID
    assert any("chose spotify:" + MODERN_SPOTIFY in r for r in rationale)


def test_disambiguate_never_picks_without_spotify_id():
    cands = [Candidate(name="Nobody", qid="Q1", sources={"wikidata"})]
    chosen, rationale = disambiguate(cands, lambda sid: False)
    assert chosen is None
    assert any("no candidate carries a Spotify artist ID" in r for r in rationale)


def test_disambiguate_cross_source_agreement_outranks_single_source():
    both = Candidate(name="Both", spotify_ids=["s-both"], died=None,
                     sources={"wikidata", "musicbrainz"}, search_score=10)
    single = Candidate(name="Single", spotify_ids=["s-single"], died=None,
                       sources={"musicbrainz"}, search_score=100)
    chosen, _ = disambiguate([single, both], lambda sid: False)
    assert chosen.spotify_id == "s-both"


def test_candidate_payload_shape():
    modern = next(c for c in _steve_lacy() if c.spotify_id == MODERN_SPOTIFY)
    payload = modern.to_payload()
    assert payload == {"name": "Steve Lacy", "qid": MODERN_QID,
                       "mbid": MODERN_MBID, "spotify_id": MODERN_SPOTIFY,
                       "description": "American singer, musician and record producer",
                       "born": 1998, "died": None, "type": "Person"}


class _FakeWikidata:
    def __init__(self):
        self.entities_calls = 0

    def search_entities(self, name, limit=10):
        return [{"id": MODERN_QID, "label": "Steve Lacy",
                 "description": "American singer, musician and record producer"}]

    def get_entities(self, qids):
        self.entities_calls += 1
        return {MODERN_QID: {"claims": {
            "P1902": [{"mainsnak": {"datavalue": {"value": MODERN_SPOTIFY}}}],
            "P434": [{"mainsnak": {"datavalue": {"value": MODERN_MBID}}}]}}}


class _FakeMusicBrainz:
    def __init__(self):
        self.full_calls = []

    def search_artists(self, name, limit=10):
        return [{"id": MODERN_MBID, "name": "Steve Lacy", "score": 85,
                 "type": "Person", "life-span": {"begin": "1998-05-23"}}]

    def artist_full(self, mbid):
        self.full_calls.append(mbid)
        return {"relations": [
            {"url": {"resource": f"https://open.spotify.com/artist/{MODERN_SPOTIFY}"}}]}


def test_search_candidates_end_to_end_with_fakes():
    wd, mb = _FakeWikidata(), _FakeMusicBrainz()
    cands = search_candidates("Steve Lacy", wd, mb)
    assert len(cands) == 1
    c = cands[0]
    assert c.spotify_id == MODERN_SPOTIFY and c.mbid == MODERN_MBID
    assert c.sources == {"wikidata", "musicbrainz"}
    assert mb.full_calls == [MODERN_MBID]  # finalist url-rels lookup happened
