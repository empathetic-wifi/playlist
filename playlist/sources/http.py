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
        # Include a bounded snippet of the provider's error body so a
        # failure is diagnosable from logs alone (the status code by
        # itself hid Spotify's "invalid limit" message for the
        # Personal-tier albums cap). Response body only — headers,
        # which carry the Authorization token, are never read here.
        body = e.read().decode("utf-8", "replace")[:300]
        raise SourceError(f"GET {url} -> HTTP {e.code}: {body}") from e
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
        raise SourceError(f"POST {url} -> HTTP {e.code}: {e.read().decode('utf-8', 'replace')[:200]}") from e
    except urllib.error.URLError as e:
        raise SourceError(f"POST {url} -> {e}") from e
