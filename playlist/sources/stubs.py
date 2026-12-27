"""Stub sources for v1.

PRO repertories (ASCAP/BMI), WhoSampled and SecondHandSongs have no
practical public API route for this builder: their data is web-only.
These classes define the interface the graph builder calls and return
no links, so the rest of the pipeline is complete and honest about
the gap. They are documented as stubs in the README — nothing here
fabricates data. A future web-scraping implementation can replace
these bodies without changing callers.
"""
from __future__ import annotations


class ProRepertorySource:
    """ASCAP ACE / BMI repertory: authoritative writer/publisher data,
    web-search only in v1."""
    name = "pro_repertory"
    stub = True

    def writing_credits_for_artist(self, artist_name: str) -> list[dict]:
        return []


class WhoSampledSource:
    """Sample relationships, web-only in v1."""
    name = "whosampled"
    stub = True

    def samples_for_artist(self, artist_name: str) -> list[dict]:
        return []


class SecondHandSongsSource:
    """Cover relationships, web-only in v1 (MusicBrainz work relations
    cover part of this in the live pipeline)."""
    name = "secondhandsongs"
    stub = True

    def covers_for_artist(self, artist_name: str) -> list[dict]:
        return []
