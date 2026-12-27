"""Load the single repo config file (config.yaml at the repo root, or
PLAYLIST_CONFIG pointing elsewhere). Config lives in the repo, never
in a database."""
from __future__ import annotations

import os
from pathlib import Path
from typing import Any

import yaml

_DEFAULT_PATH = Path(__file__).resolve().parent.parent / "config.yaml"


def load_config(path: str | Path | None = None) -> dict[str, Any]:
    p = Path(path or os.environ.get("PLAYLIST_CONFIG") or _DEFAULT_PATH)
    with open(p, encoding="utf-8") as fh:
        cfg = yaml.safe_load(fh)
    if not isinstance(cfg, dict):
        raise ValueError(f"config at {p} did not parse to a mapping")
    return cfg


def require_env(*names: str) -> dict[str, str]:
    """Read required env vars for a live run; fail clearly when absent."""
    missing = [n for n in names if not os.environ.get(n)]
    if missing:
        raise SystemExit(
            "Missing required environment variable(s): " + ", ".join(missing)
            + ". Local runs read credentials from the environment only; see README."
        )
    return {n: os.environ[n] for n in names}
