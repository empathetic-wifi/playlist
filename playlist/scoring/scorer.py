"""Scorer: Jev per candidate track, popularity math in code.

final = base * (1 - penalty), where
  base    = weight_related * related + weight_new * new   (Jev)
  penalty = popularity penalty from Spotify math (graph.popularity)
  — unless the Jev significance answer is at/above the configured
    threshold and the override is enabled, in which case penalty = 0.

Jev calls are BATCHED: candidates are grouped into blocks of
scoring.batch_size (config, default 100) and each block goes in one
Jev call — the same rubric, the same per-track tie facts, with one
question set per track keyed t<i>_related / t<i>_new /
t<i>_is_significant. A block that fails (or answers incompletely)
falls back to per-track calls for its tracks; a track that still
fails is skipped and counted, and the run continues. The per-track
result contract is identical either way: {related, new, significant}
feeding the same math in _finalize.

There is no credit-type ranking and no count x weight formula
anywhere in this module: tie facts are shown to Jev as text, per
the rubric.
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
                       "era-defining, or artist-defining — regardless of commercial success or lack thereof?"},
}

GUIDELINES = (
    "Guidelines: multiple independent ties (different people) accumulate — a track linked "
    "through several people is more embedded in the seed's universe. One person holding "
    "several roles on a single connection is one strong tie, not several ties. "
    "Significance is judged regardless of commercial success or lack thereof."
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


def render_block_state(pool: Pool, block: list[Candidate]) -> str:
    """One Jev state for a whole block: the seed context once, then
    each track's own section (same tie-fact rendering as the
    per-track state) under a numbered heading the block questions
    key off."""
    parts = [f"Seed artist: {pool.seed_artist_name}",
             f"Score each of the {len(block)} tracks below independently.",
             GUIDELINES]
    for i, cand in enumerate(block):
        t = cand.track
        tie_lines = []
        for f in cand.ties:
            tie_lines.append(
                f"- {f.person_name}: roles [{', '.join(f.roles)}], link types "
                f"[{', '.join(f.link_types)}], {f.via}")
        parts.append(
            f"\nTrack {i}: \"{t.title}\" by {', '.join(t.artist_names)} "
            f"({t.release_date}, {t.album_type} \"{t.album_name}\")\n"
            f"Connection to the seed artist:\n"
            + ("\n".join(tie_lines) or "- (none recorded)")
            + f"\nIndependent ties: {cand.independent_tie_count}")
    return "\n".join(parts)


def block_questions(block: list[Candidate]) -> dict:
    """Per-track question sets for a block call: track i answers
    t<i>_related / t<i>_new / t<i>_is_significant, each carrying the
    same instructions as the single-track QUESTIONS."""
    questions: dict = {}
    for i in range(len(block)):
        for key, q in QUESTIONS.items():
            suffix = "is_significant" if key == "is_significant" else key
            questions[f"t{i}_{suffix}"] = {
                "type": q["type"],
                "instructions": f"For track {i} only: {q['instructions']}",
            }
    return questions


class Scorer:
    def __init__(self, jev: JevClient, cfg: dict, on_track=None):
        self.jev = jev
        self.cfg = cfg
        self.jev_calls = 0     # ask() calls made by the latest score_pool
        self.jev_batches = 0   # block calls among them
        # Optional per-track observer, called as each track's
        # scoring settles (from the scoring worker threads):
        # on_track(candidate, ScoredTrack | None) — None is a track
        # whose Jev scoring failed. The worker feeds its job-record
        # event log from it; scoring itself ignores the return.
        self.on_track = on_track

    def _notify(self, cand: Candidate, scored) -> None:
        if self.on_track is not None:
            self.on_track(cand, scored)

    def _finalize(self, pool: Pool, cand: Candidate, a: dict) -> ScoredTrack:
        """The per-track math, shared by the single-track and batched
        paths so both produce identical ScoredTracks for identical
        Jev answers."""
        scfg = self.cfg["scoring"]
        base = float(scfg["weight_related"]) * a.get("related", 0.0) \
            + float(scfg["weight_new"]) * a.get("new", 0.0)
        stats = pool.artist_stats.get(cand.track.artist_ids[0], {}) if cand.track.artist_ids else {}
        penalty = popularity_penalty(cand.track.popularity,
                                     stats.get("popularity"),
                                     stats.get("followers"), self.cfg,
                                     followers_log10_ref=stats.get("followers_log10_ref"))
        sig_cfg = self.cfg["significance"]
        override = bool(sig_cfg["enabled"]) and a.get("is_significant", 0.0) >= float(sig_cfg["threshold"])
        effective_penalty = 0.0 if override else penalty
        return ScoredTrack(
            candidate=cand, related=a.get("related", 0.0), new=a.get("new", 0.0),
            significance=a.get("is_significant", 0.0), base_score=base,
            popularity_penalty=penalty, significance_override=override,
            final_score=base * (1.0 - effective_penalty))

    def score_one(self, pool: Pool, cand: Candidate) -> ScoredTrack:
        self.jev_calls += 1
        res = self.jev.ask(render_state(pool, cand), QUESTIONS)
        return self._finalize(pool, cand, res["answers"])

    def _score_block(self, pool: Pool, block: list[Candidate]) -> list[ScoredTrack | None]:
        """Score one block with a single Jev call. On any block-level
        failure — transport/parse error, or a track whose three
        answers did not all come back — the affected tracks fall
        back to per-track calls; a track that fails there too comes
        back None (the caller counts it as failed)."""
        answers: dict[int, dict] = {}
        try:
            self.jev_calls += 1
            self.jev_batches += 1
            res = self.jev.ask(render_block_state(pool, block), block_questions(block))
            raw = res["answers"]
            for i in range(len(block)):
                try:
                    answers[i] = {key: raw[f"t{i}_{key}"]
                                  for key in ("related", "new", "is_significant")}
                except KeyError:
                    pass  # incomplete for this track -> per-track fallback below
        except JevError:
            answers = {}
        out: list[ScoredTrack | None] = []
        for i, cand in enumerate(block):
            if i in answers:
                out.append(self._finalize(pool, cand, answers[i]))
                continue
            try:
                out.append(self.score_one(pool, cand))
            except JevError:
                out.append(None)
        for cand, res in zip(block, out):
            self._notify(cand, res)
        return out

    def score_pool(self, pool: Pool) -> tuple[list[ScoredTrack], int, dict]:
        """Returns (scored tracks, number of failed tracks, stats).
        Stats carry the Jev usage the job record reports for the
        scoring stage: {jev_calls, jev_batches, tracks_scored,
        tracks_failed, model}."""
        self.jev_calls = 0
        self.jev_batches = 0
        scored: list[ScoredTrack] = []
        failed = 0
        workers = int(self.cfg["scoring"].get("concurrency", 8))
        batch_size = int(self.cfg["scoring"].get("batch_size", 1))

        if batch_size <= 1:
            def run(cand: Candidate):
                try:
                    res = self.score_one(pool, cand)
                except JevError:
                    res = None
                self._notify(cand, res)
                return res

            with ThreadPoolExecutor(max_workers=workers) as ex:
                results: list = list(ex.map(run, pool.candidates))
        else:
            blocks = [pool.candidates[i:i + batch_size]
                      for i in range(0, len(pool.candidates), batch_size)]

            def run_block(block: list[Candidate]):
                return self._score_block(pool, block)

            with ThreadPoolExecutor(max_workers=workers) as ex:
                results = [item for block_out in ex.map(run_block, blocks)
                           for item in block_out]
        for out in results:
            if out is None:
                failed += 1
            else:
                scored.append(out)
        scored.sort(key=lambda s: s.final_score, reverse=True)
        stats = {"jev_calls": self.jev_calls, "jev_batches": self.jev_batches,
                 "tracks_scored": len(scored), "tracks_failed": failed,
                 "model": self.cfg.get("jev", {}).get("model")}
        return scored, failed, stats
