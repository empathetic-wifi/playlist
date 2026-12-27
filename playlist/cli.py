"""Local CLI: python -m playlist <command>

  run      Full live flow (needs SPOTIFY_*, DISCOGS_TOKEN, TYPESAFE_API_KEY
           in the environment): build pool -> score -> select -> create playlist.
  build    Live graph build only; writes the pool JSON to the cache dir.
           Both take the seed as a positional artist name, or preferably
           --artist-id <spotify artist id> (the picker path: the seed is
           fetched by ID, no name search; the ID wins if both are given).
  search   Artist picker candidates for a name fragment (needs SPOTIFY_*):
           prints id, name, followers, popularity for every match — the
           same list the GET /search endpoint returns.
  dry-run  Fixture-driven end-to-end run with NO vendor calls: the fixture
           supplies a pool (seed discography + candidates with tie facts and
           per-track fixture Jev scores). Exercises dedup, scoring math,
           selection and output ordering, and prints the resulting playlist
           track list instead of creating one.
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from .config import load_config
from .models import Pool


def _live_builder(cfg):
    from .sources.spotify import SpotifyClient
    from .sources.deezer import DeezerClient
    from .sources.musicbrainz import MusicBrainzClient
    from .sources.discogs import DiscogsClient
    from .sources.wikidata import WikidataClient
    from .sources.stubs import ProRepertorySource, WhoSampledSource, SecondHandSongsSource
    from .graph.builder import GraphBuilder
    spotify = SpotifyClient.from_env(page_size=int(cfg["sources"]["spotify"]["page_size"]))
    return GraphBuilder(
        spotify=spotify,
        deezer=DeezerClient(rate_limit_per_sec=float(cfg["sources"]["deezer"]["rate_limit_per_sec"])),
        musicbrainz=MusicBrainzClient(user_agent=cfg["sources"]["musicbrainz"]["user_agent"],
                                      rate_limit_per_sec=float(cfg["sources"]["musicbrainz"]["rate_limit_per_sec"])),
        discogs=DiscogsClient.from_env(rate_limit_per_min=int(cfg["sources"]["discogs"]["rate_limit_per_min"])),
        wikidata=WikidataClient(rate_limit_per_sec=float(cfg["sources"]["wikidata"]["rate_limit_per_sec"])),
        extra_sources=[ProRepertorySource(), WhoSampledSource(), SecondHandSongsSource()],
    ), spotify


def cmd_build(args) -> int:
    cfg = load_config(args.config)
    builder, _ = _live_builder(cfg)
    pool = builder.build(args.artist, artist_id=args.artist_id)
    from .graph.cache import LocalPoolCache
    cache = LocalPoolCache(cfg["cache"]["local_dir"], ttl_hours=float(cfg["cache"]["ttl_hours"]))
    path = cache.put(pool)
    print(f"seed: {pool.seed_artist_name} ({pool.seed_artist_id})")
    print(f"discography tracks: {len(pool.seed_discography)}")
    print(f"candidates: {len(pool.candidates)}")
    for w in pool.warnings:
        print(f"warning: {w}")
    print(f"pool written: {path}")
    return 0


def cmd_search(args) -> int:
    cfg = load_config(args.config)
    from .sources.spotify import SpotifyClient
    spotify = SpotifyClient.from_env(page_size=int(cfg["sources"]["spotify"]["page_size"]))
    scfg = cfg.get("search", {})
    limit = args.limit if args.limit is not None else int(scfg.get("default_limit", 10))
    artists = spotify.search_artists(args.query, limit=limit)
    for a in artists:
        print(f"{a['id']}  {a['name']}  followers={a['followers']:,}  popularity={a['popularity']}")
    if not artists:
        print("no matching artists")
    return 0


def cmd_run(args) -> int:
    cfg = load_config(args.config)
    builder, spotify = _live_builder(cfg)
    pool = builder.build(args.artist, artist_id=args.artist_id)
    from .jev_client import JevClient
    from .scoring.scorer import Scorer
    from .selection.select import select_top
    from .output.playlist import create_playlist
    scored, failed = Scorer(
        JevClient.from_env(model=cfg["jev"]["model"], timeout_s=cfg["jev"]["timeout_s"]),
        cfg).score_pool(pool)
    print(f"scored: {len(scored)}  failed: {failed}")
    selected = select_top(scored, cfg)
    from .graph.cache import LocalPlaylistRegistry
    registry = LocalPlaylistRegistry(cfg["cache"]["local_dir"],
                                     filename=cfg["cache"].get("registry_file", "registry.json"))
    result = create_playlist(spotify, pool, selected, cfg, registry=registry)
    print(json.dumps(result, indent=1))
    return 0


def cmd_dry_run(args) -> int:
    """Fixture-driven run: no vendor calls. Scores come from each
    candidate's fixture_scores; the same popularity/override math as
    the live scorer is applied, then selection and output ordering
    are printed instead of creating a playlist."""
    cfg = load_config(args.config)
    raw = json.loads(Path(args.fixture).read_text(encoding="utf-8"))
    fixture_scores = {c["track"]["id"]: c.get("fixture_scores", {})
                      for c in raw.get("candidates", [])}
    pool = Pool.from_dict(raw)
    from .graph.dedup import is_duplicate
    deduped = []
    for c in pool.candidates:
        if not any(is_duplicate(c.track, d.track) for d in deduped):
            deduped.append(c)
    pool.candidates = deduped

    from .models import ScoredTrack
    from .graph.popularity import popularity_penalty
    from .selection.select import select_top
    from .output.playlist import ordered_tracks, description_for, name_for
    scored = []
    for cand in pool.candidates:
        a = fixture_scores.get(cand.track.id, {})
        scfg = cfg["scoring"]
        base = float(scfg["weight_related"]) * a.get("related", 0.0) \
            + float(scfg["weight_new"]) * a.get("new", 0.0)
        stats = pool.artist_stats.get(cand.track.artist_ids[0], {}) if cand.track.artist_ids else {}
        penalty = popularity_penalty(cand.track.popularity, stats.get("popularity"),
                                     stats.get("followers"), cfg,
                                     followers_log10_ref=stats.get("followers_log10_ref"))
        sig = cfg["significance"]
        override = bool(sig["enabled"]) and a.get("is_significant", 0.0) >= float(sig["threshold"])
        scored.append(ScoredTrack(candidate=cand, related=a.get("related", 0.0), new=a.get("new", 0.0),
                                  significance=a.get("is_significant", 0.0), base_score=base,
                                  popularity_penalty=penalty, significance_override=override,
                                  final_score=base * (1.0 - (0.0 if override else penalty))))
    scored.sort(key=lambda s: s.final_score, reverse=True)
    selected = select_top(scored, cfg)
    tracks = ordered_tracks(selected, pool)
    print(f"seed: {pool.seed_artist_name}")
    print(f"pool candidates (deduped): {len(pool.candidates)}")
    print(f"selected: {len(selected)}")
    print(f"name: {name_for(pool, cfg)}")
    print(f"description: {description_for(pool, cfg, selected_count=len(selected))}")
    print("playlist order:")
    for i, t in enumerate(tracks, 1):
        section = "scored" if i <= len(selected) else "discog"
        print(f"{i:3d}. [{section}] {t.title} \u2014 {', '.join(t.artist_names)}")
    return 0


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="playlist", description="Artist-universe playlist generator")
    ap.add_argument("--config", default=None, help="path to config.yaml (default: repo config)")
    sub = ap.add_subparsers(dest="command", required=True)
    for name in ("run", "build"):
        p = sub.add_parser(name)
        p.add_argument("artist", nargs="?", default=None,
                       help="seed artist name (fallback; prefer --artist-id)")
        p.add_argument("--artist-id", default=None,
                       help="Spotify artist ID of the seed (picker path; wins over the name)")
    p = sub.add_parser("search")
    p.add_argument("query", help="artist name fragment to search for")
    p.add_argument("--limit", type=int, default=None,
                   help="max candidates (default: config search.default_limit)")
    p = sub.add_parser("dry-run")
    p.add_argument("--fixture", required=True, help="fixture pool JSON")
    args = ap.parse_args(argv)
    if args.command in ("run", "build") and not args.artist and not args.artist_id:
        ap.error(f"{args.command} requires an artist name or --artist-id")
    if args.command == "run":
        return cmd_run(args)
    if args.command == "build":
        return cmd_build(args)
    if args.command == "search":
        return cmd_search(args)
    return cmd_dry_run(args)


if __name__ == "__main__":
    sys.exit(main())
