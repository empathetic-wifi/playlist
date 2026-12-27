"""Scorer: Jev per candidate track, popularity math in code.

final = base * (1 - penalty), where
  base    = weight_related * related + weight_new * new   (Jev)
  penalty = popularity penalty from Spotify math (graph.popularity)
  — unless the Jev significance answer is at/above the configured
    threshold and the override is enabled, in which case penalty = 0.

Per-track Jev failures are tolerated: the track is skipped and
counted, the run continues. There is no credit-type ranking and no
count x weight formula anywhere in this module: tie facts are shown
to Jev as text, per the rubric.
"""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from ..jev_client import JevClient, JevError
from ..models import Pool, ScoredTrack, Candidate
from ..graph.popularity import popularity_penalty

_RUBRIC_PATH = Path(__file__).with_name("rubric.md")

QUESTIONS = {
    "related": {"type": "noul", "instructions":
                "Is this track specifically relevant to understanding the seed artist and their "
                "musical universe, through the people who made it and its connection to the seed "
                "artist, rather than being generically similar music?"},
    "new": {"type": "noul", "instructions":
            "Would this track expand the music taste of an average listener who likes the seed "
            "artist — a discovery for them rather than something they have already absorbed?"},
    "is_significant": {"type": "noul", "instructions":
                       "Is this track significant in the sense of being influential, genre-changing, "
                       "era-defining, or artist-defining — rather than merely commercially successful?"},
}

GUIDELINES = (
    "Guidelines: multiple independent ties (different people) accumulate — a track linked "
    "through several people is more embedded in the seed's universe. One person holding "
    "several roles on a single connection is one strong tie, not several ties. "
    "Significance is never commercial success alone."
)


def render_state(pool: Pool, cand: Candidate) -> str:
    t = cand.track
    tie_lines = []
    for f in cand.ties:
        tie_lines.append(
            f"- {f.person_name}: roles [{', '.join(f.roles)}], link types "
            f"[{', '.join(f.link_types)}], {f.via}")
    return (
        f"Seed artist: {pool.seed_artist_name}\n"
        f"Candidate track: \"{t.title}\" by {', '.join(t.artist_names)} "
        f"({t.release_date}, {t.album_type} \"{t.album_name}\")\n"
        f"Connection to the seed artist:\n" + ("\n".join(tie_lines) or "- (none recorded)")
        + f"\nIndependent ties: {cand.independent_tie_count}\n{GUIDELINES}"
    )


class Scorer:
    def __init__(self, jev: JevClient, cfg: dict):
        self.jev = jev
        self.cfg = cfg

    def score_one(self, pool: Pool, cand: Candidate) -> ScoredTrack:
        res = self.jev.ask(render_state(pool, cand), QUESTIONS)
        a = res["answers"]
        scfg = self.cfg["scoring"]
        base = float(scfg["weight_related"]) * a.get("related", 0.0) \
            + float(scfg["weight_new"]) * a.get("new", 0.0)
        stats = pool.artist_stats.get(cand.track.artist_ids[0], {}) if cand.track.artist_ids else {}
        penalty = popularity_penalty(cand.track.popularity,
                                     int(stats.get("popularity", 0)),
                                     int(stats.get("followers", 0)), self.cfg)
        sig_cfg = self.cfg["significance"]
        override = bool(sig_cfg["enabled"]) and a.get("is_significant", 0.0) >= float(sig_cfg["threshold"])
        effective_penalty = 0.0 if override else penalty
        return ScoredTrack(
            candidate=cand, related=a.get("related", 0.0), new=a.get("new", 0.0),
            significance=a.get("is_significant", 0.0), base_score=base,
            popularity_penalty=penalty, significance_override=override,
            final_score=base * (1.0 - effective_penalty))

    def score_pool(self, pool: Pool) -> tuple[list[ScoredTrack], int]:
        """Returns (scored tracks, number of failed tracks)."""
        scored: list[ScoredTrack] = []
        failed = 0
        workers = int(self.cfg["scoring"].get("concurrency", 8))

        def run(cand: Candidate):
            try:
                return self.score_one(pool, cand)
            except JevError:
                return None

        with ThreadPoolExecutor(max_workers=workers) as ex:
            for out in ex.map(run, pool.candidates):
                if out is None:
                    failed += 1
                else:
                    scored.append(out)
        scored.sort(key=lambda s: s.final_score, reverse=True)
        return scored, failed
