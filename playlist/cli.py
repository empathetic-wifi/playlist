"""Local CLI: python -m playlist <command>

  search   Artist picker candidates for a name: the full merged
           Wikidata + MusicBrainz search, never top-1. (The
           GET /search endpoint runs the Wikidata-only search,
           keeping only candidates that carry a music-source ID;
           the CLI prints the merged
           list because its cross-source evidence is what the
           build command disambiguates on.)
  build    Full live list build for a name: the merged candidates
           are disambiguated by the recorded rules (the product
           flow lets the user pick instead), then the worker core
           runs against a local job store and the finished list
           payload is printed. Needs TYPESAFE_API_KEY in the
           environment for scoring.
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from .config import load_config


def _clients(cfg):
    from .sources.musicbrainz import MusicBrainzClient
    from .sources.statsfm import StatsFmClient
    from .sources.wikidata import WikidataClient
    return {
        "musicbrainz": MusicBrainzClient(
            user_agent=cfg["sources"]["musicbrainz"]["user_agent"],
            rate_limit_per_sec=float(cfg["sources"]["musicbrainz"]["rate_limit_per_sec"])),
        "wikidata": WikidataClient(
            rate_limit_per_sec=float(cfg["sources"]["wikidata"]["rate_limit_per_sec"])),
        "statsfm": StatsFmClient(
            max_workers=int(cfg["sources"]["statsfm"]["max_workers"])),
    }


def cmd_search(args) -> int:
    cfg = load_config(args.config)
    from .identity import search_candidates
    clients = _clients(cfg)
    cands = search_candidates(args.query, clients["wikidata"],
                              clients["musicbrainz"],
                              limit=int(cfg["search"]["default_limit"]))
    for c in cands:
        print(json.dumps(c.to_payload(), ensure_ascii=False))
    if not cands:
        print("no candidates")
    return 0


def cmd_build(args) -> int:
    cfg = load_config(args.config)
    from .identity import disambiguate, search_candidates
    from .jev_client import JevClient
    from .runs import LocalJobStore, new_job
    from .worker import run_list_job
    import uuid

    clients = _clients(cfg)
    cands = search_candidates(args.query, clients["wikidata"],
                              clients["musicbrainz"],
                              limit=int(cfg["search"]["default_limit"]))
    sf = clients["statsfm"]

    def resolves(sid: str) -> bool:
        try:
            hits = sf.search_artists(args.query)
        except Exception:
            return False
        return sf.match_by_spotify(hits, {sid}) is not None

    chosen, rationale = disambiguate(cands, resolves)
    for line in rationale:
        print(f"resolution: {line}", file=sys.stderr)
    if chosen is None:
        print("resolution failed: no candidate carries a Spotify artist ID",
              file=sys.stderr)
        return 1
    bundle = {"qid": chosen.qid, "mbid": chosen.mbid,
              "spotify_id": chosen.spotify_id, "name": chosen.name}
    store = LocalJobStore(Path(args.jobs_dir))
    key, record = new_job(uuid.uuid4().hex, bundle)
    store.write_job(key, record)
    payload = run_list_job(
        store, key, bundle, cfg,
        jev=JevClient.from_env(model=cfg["jev"]["model"],
                               timeout_s=cfg["jev"]["timeout_s"]),
        **clients)
    print(json.dumps(payload, indent=1, ensure_ascii=False))
    return 0 if payload["status"] == "done" else 1


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="playlist",
                                 description="imsoniche list-mode backend")
    ap.add_argument("--config", default=None,
                    help="path to config.yaml (default: repo config)")
    sub = ap.add_subparsers(dest="command", required=True)
    p = sub.add_parser("search")
    p.add_argument("query", help="artist name to search for")
    p = sub.add_parser("build")
    p.add_argument("query", help="artist name to build a list for")
    p.add_argument("--jobs-dir", default="jobs",
                   help="local job-record directory (default: ./jobs)")
    args = ap.parse_args(argv)
    if args.command == "search":
        return cmd_search(args)
    return cmd_build(args)


if __name__ == "__main__":
    sys.exit(main())
