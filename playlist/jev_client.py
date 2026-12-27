"""Jev (TypeSafe) client — duplicated deliberately from the pipeline
repo's Jev adapter contract (endpoint, model pin, Bearer auth,
System One request/response shape). This module is plumbing only:
auth, call, retry, parse. It contains no rubric and no product logic.

Duplication decision: the shared client is NOT extracted into a
library. Extraction trigger: a third consumer appears, or the same
TypeSafe API fix is needed in both copies. See README.

API contract mirrored from pipeline/lambda/classifier/jev.js:
  POST https://api.typesafe.ai/v1/systemone
  headers: Authorization: Bearer <key>, Content-Type: application/json
  body: {"model": "jev-1.14.0", "state": <state>, "questions": {...},
         "assets": {...optional}}
  questions are Noul questions: {"type": "noul", "instructions": "..."}
  response: {"answers": {key: {"type": "noul", "noul": 0..1} | 0..1},
             "usage": {"input_tokens": n}}
"""
from __future__ import annotations

import json
import os
import time
import urllib.request
import urllib.error
from typing import Any, Callable

JEV_HOST = "api.typesafe.ai"
JEV_PATH = "/v1/systemone"
JEV_MODEL = "jev-1.14.0"          # pinned, as in the pipeline adapter
JEV_TIMEOUT_S = 30


class JevError(RuntimeError):
    pass


def parse_noul_answer(value: Any, key: str) -> float:
    """Accept both the live nested {type:'noul', noul:p} shape and a
    flat number, as the pipeline adapter does."""
    if isinstance(value, (int, float)):
        return float(value)
    if isinstance(value, dict) and isinstance(value.get("noul"), (int, float)):
        return float(value["noul"])
    raise JevError(f"Jev answer for {key} is not a Noul probability: {str(value)[:80]}")


def parse_jev_response(body: str | dict) -> dict[str, Any]:
    data = json.loads(body) if isinstance(body, str) else body
    answers = data.get("answers")
    if not isinstance(answers, dict):
        raise JevError("Jev response has no answers map")
    probs: dict[str, float] = {}
    for k, v in answers.items():
        p = parse_noul_answer(v, k)
        if p < 0 or p > 1:
            raise JevError(f"Jev answer for {k} is not a 0-1 probability: {p}")
        probs[k] = p
    usage = data.get("usage") or {}
    input_tokens = usage.get("input_tokens", usage.get("inputTokens", 0))
    if not isinstance(input_tokens, (int, float)) or input_tokens < 0:
        raise JevError("Jev response has no usable input token count")
    return {"answers": probs, "input_tokens": int(input_tokens)}


def build_request_body(state: str, questions: dict[str, Any],
                       assets: dict[str, Any] | None = None) -> dict[str, Any]:
    body: dict[str, Any] = {"model": JEV_MODEL, "state": state, "questions": questions}
    if assets:
        body["assets"] = assets
    return body


def _default_post(api_key: str, body: dict[str, Any]) -> str:
    payload = json.dumps(body).encode("utf-8")
    req = urllib.request.Request(
        f"https://{JEV_HOST}{JEV_PATH}",
        data=payload,
        method="POST",
        headers={
            "Authorization": f"Bearer {api_key}",
            "Content-Type": "application/json",
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=JEV_TIMEOUT_S) as res:
            return res.read().decode("utf-8")
    except urllib.error.HTTPError as e:
        raise JevError(f"Jev HTTP {e.code}: {e.read().decode('utf-8', 'replace')[:300]}") from e
    except urllib.error.URLError as e:
        raise JevError(f"Jev transport error: {e}") from e


class JevClient:
    """One batched System One call per ask(). Retries transport/parse
    failures up to max_retries; a final failure raises JevError and the
    caller decides what to skip (the scorer tolerates per-track
    failures)."""

    def __init__(self, api_key: str | None = None, max_retries: int = 2,
                 post: Callable[[str, dict], str] | None = None,
                 sleep: Callable[[float], None] = time.sleep):
        self.api_key = api_key if api_key is not None else os.environ.get("TYPESAFE_API_KEY", "")
        self.max_retries = max_retries
        self._post = post or _default_post
        self._sleep = sleep

    @classmethod
    def from_env(cls, **kw: Any) -> "JevClient":
        if not os.environ.get("TYPESAFE_API_KEY"):
            raise SystemExit("Missing required environment variable: TYPESAFE_API_KEY. "
                             "Local runs read credentials from the environment only; see README.")
        return cls(**kw)

    def ask(self, state: str, questions: dict[str, Any]) -> dict[str, Any]:
        if not self.api_key:
            raise JevError("no TypeSafe API key configured")
        body = build_request_body(state, questions)
        last: Exception | None = None
        for attempt in range(self.max_retries + 1):
            try:
                return parse_jev_response(self._post(self.api_key, body))
            except JevError as e:
                last = e
                if attempt < self.max_retries:
                    self._sleep(0.5 * (attempt + 1))
        raise JevError(str(last))
