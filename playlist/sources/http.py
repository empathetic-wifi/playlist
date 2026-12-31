"""Shared HTTP helper for source clients: JSON GET with a token-bucket
rate limiter and clear errors. Standard library only."""
from __future__ import annotations

import json
import threading
import time
import urllib.parse
import urllib.request
import urllib.error
from typing import Any


class RateLimiter:
    def __init__(self, per_second: float):
        self.min_interval = 1.0 / per_second if per_second > 0 else 0.0
        self._last = 0.0
        self._lock = threading.Lock()

    def wait(self) -> None:
        if self.min_interval <= 0:
            return
        with self._lock:
            now = time.monotonic()
            delta = self.min_interval - (now - self._last)
            if delta > 0:
                time.sleep(delta)
            self._last = time.monotonic()


class SourceError(RuntimeError):
    pass


class RateLimitError(SourceError):
    """HTTP 429 from a source provider, with the two signals that
    decide how a caller should react kept as structured fields:

      reason      — the provider's machine-readable reason, parsed
                    from the error body when it sends one; a plain
                    rate-limit 429 carries no reason.
      retry_after — the Retry-After response header, in whole
                    seconds, when the provider sent one — the
                    authoritative signal for when to call again.

    Callers retry a 429 with backoff (MusicBrainz sheds load this
    way under its global cap). Only the Retry-After header is ever
    read off an error response — no other headers, and never
    anything credential-shaped."""

    def __init__(self, message: str, reason: str | None = None,
                 retry_after: int | None = None):
        super().__init__(message)
        self.reason = reason
        self.retry_after = retry_after


def _parse_reason(body_text: str) -> str | None:
    """The provider's `reason` field from an error body, at the top
    level ({"reason": ...}) or nested under "error" ({"error":
    {"reason": ...}}). None when the body is not JSON or carries no
    reason — a plain rate-limit 429 carries none."""
    try:
        payload = json.loads(body_text)
    except (ValueError, TypeError):
        return None
    if not isinstance(payload, dict):
        return None
    reason = payload.get("reason")
    if reason is None and isinstance(payload.get("error"), dict):
        reason = payload["error"].get("reason")
    return str(reason) if reason else None


def _retry_after(error: urllib.error.HTTPError) -> int | None:
    """Retry-After (whole seconds) off an HTTP error response — the
    only header ever read here. None when absent or unparsable."""
    headers = getattr(error, "headers", None) or getattr(error, "hdrs", None)
    get = getattr(headers, "get", None)
    if get is None:
        return None
    try:
        raw = get("Retry-After")
    except Exception:
        return None
    if raw is None:
        return None
    try:
        return max(0, int(str(raw).strip()))
    except ValueError:
        return None


def _raise_http_error(method: str, url: str,
                      error: urllib.error.HTTPError) -> None:
    """Raise the SourceError for an HTTP error response, keeping a
    bounded snippet of the provider's body in the message (a failure
    must be diagnosable from logs alone — a bare status code hides
    the provider's actual complaint). A 429 raises RateLimitError
    instead, carrying the parsed reason and Retry-After as
    structured fields."""
    body = error.read().decode("utf-8", "replace")
    message = f"{method} {url} -> HTTP {error.code}: {body[:300]}"
    if error.code == 429:
        raise RateLimitError(message, reason=_parse_reason(body),
                             retry_after=_retry_after(error)) from error
    raise SourceError(message) from error


def get_json(url: str, params: dict[str, Any] | None = None,
             headers: dict[str, str] | None = None,
             limiter: RateLimiter | None = None, timeout: int = 30) -> Any:
    if params:
        url = url + "?" + urllib.parse.urlencode(params)
    if limiter:
        limiter.wait()
    req = urllib.request.Request(url, headers=headers or {})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as res:
            return json.loads(res.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        _raise_http_error("GET", url, e)
    except urllib.error.URLError as e:
        raise SourceError(f"GET {url} -> {e}") from e


def post_json(url: str, body: dict[str, Any], headers: dict[str, str] | None = None,
              timeout: int = 30) -> Any:
    data = json.dumps(body).encode("utf-8")
    req = urllib.request.Request(url, data=data, method="POST",
                                 headers={"Content-Type": "application/json", **(headers or {})})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as res:
            raw = res.read().decode("utf-8")
            return json.loads(raw) if raw else {}
    except urllib.error.HTTPError as e:
        _raise_http_error("POST", url, e)
    except urllib.error.URLError as e:
        raise SourceError(f"POST {url} -> {e}") from e
