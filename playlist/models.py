"""Plain data shapes shared across the package. Dicts at the edges
(source payloads, cache JSON), dataclasses inside."""
from __future__ import annotations

from dataclasses import dataclass, field, asdict
from typing import Any


# V1 link / credit types (the Pareto set). Role strings from credits
# sources are parsed into these in playlist.graph.ties.
LINK_TYPES = (
    "primary", "featured", "writing", "production", "performance",
    "technical", "sample", "cover", "remix", "membership",
)


@dataclass
class Track:
    id: str                                # Spotify track id when known, else a source-scoped id
    title: str
    artist_ids: list[str] = field(default_factory=list)    # primary artist id(s) first (Spotify IDs)
    artist_names: list[str] = field(default_factory=list)
    statsfm_id: int | None = None          # the track's stats.fm ID (its catalogue source)
    link_kind: str = "track"               # track | search_fallback (no Spotify track ID known)
    album_id: str = ""
    album_name: str = ""
    album_type: str = ""                   # album | single | compilation | ep
    release_date: str = ""                 # ISO date or year; string sort is chronological for ISO
    track_number: int = 0
    duration_ms: int = 0
    isrc: str = ""
    popularity: int | None = None          # Spotify 0-100 via stats.fm; None = no source supplied it
                                           # (missing is neutral in the popularity math)
    image_url: str = ""                    # album cover art URL, for the frontend
    spotify_url: str = ""                  # track's page on Spotify (attribution link-back)
    album_url: str = ""                    # album's page on Spotify (attribution link-back)
    explicit: bool = False
    is_playable: bool = True
    version_markers: list[str] = field(default_factory=list)  # live | remix | remaster | sped_up | clean ...

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> "Track":
        return cls(**{k: v for k, v in d.items() if k in cls.__dataclass_fields__})


@dataclass
class TieFact:
    """One person's link between a candidate track and the seed artist.
    Multiple roles for the same person on the same connection collapse
    into one TieFact (one strong tie); different people are independent
    ties and accumulate."""
    person_id: str                         # artist id when resolvable, else normalised name
    person_name: str
    roles: list[str] = field(default_factory=list)        # raw role strings, e.g. "Producer", "Bass"
    link_types: list[str] = field(default_factory=list)   # subset of LINK_TYPES
    via: str = ""                          # human-readable provenance, e.g. "co-writer on seed track 'X'"

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class Candidate:
    track: Track
    ties: list[TieFact] = field(default_factory=list)

    @property
    def independent_tie_count(self) -> int:
        return len({t.person_id for t in self.ties})

    @property
    def link_types(self) -> set[str]:
        out: set[str] = set()
        for t in self.ties:
            out.update(t.link_types)
        return out

    def to_dict(self) -> dict[str, Any]:
        return {"track": self.track.to_dict(), "ties": [t.to_dict() for t in self.ties]}

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> "Candidate":
        return cls(track=Track.from_dict(d["track"]),
                   ties=[TieFact(**t) for t in d.get("ties", [])])


@dataclass
class Pool:
    seed_artist_id: str                    # the seed's Spotify artist ID
    seed_artist_name: str
    seed_ids: dict[str, Any] = field(default_factory=dict)  # per-source seed IDs:
                                                            # {qid, mbid, spotify, statsfm}
    candidates: list[Candidate] = field(default_factory=list)     # deduped, non-seed tracks only
    artist_stats: dict[str, dict] = field(default_factory=dict)   # spotify artist id -> {popularity, followers}
    warnings: list[str] = field(default_factory=list)             # sources that failed/skipped during the build
    popularity_stats: dict[str, Any] = field(default_factory=dict)  # per-field source counts + coverage %,
                                                                    # filled by graph.popularity_provider

    def to_dict(self) -> dict[str, Any]:
        return {
            "seed_artist_id": self.seed_artist_id,
            "seed_artist_name": self.seed_artist_name,
            "seed_ids": self.seed_ids,
            "candidates": [c.to_dict() for c in self.candidates],
            "artist_stats": self.artist_stats,
            "warnings": self.warnings,
            "popularity_stats": self.popularity_stats,
        }

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> "Pool":
        return cls(
            seed_artist_id=d["seed_artist_id"],
            seed_artist_name=d["seed_artist_name"],
            seed_ids=d.get("seed_ids", {}),
            candidates=[Candidate.from_dict(c) for c in d.get("candidates", [])],
            artist_stats=d.get("artist_stats", {}),
            warnings=d.get("warnings", []),
            popularity_stats=d.get("popularity_stats", {}),
        )


@dataclass
class ScoredTrack:
    candidate: Candidate
    related: float = 0.0          # Jev 0-1
    new: float = 0.0              # Jev 0-1
    significance: float = 0.0     # Jev 0-1 (override flag source)
    base_score: float = 0.0
    popularity_penalty: float = 0.0
    significance_override: bool = False
    final_score: float = 0.0
