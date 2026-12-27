"""Shared response builder for the API Lambdas (search, request,
status). The API uses Lambda proxy integration, so API Gateway's
own CORS configuration only answers the OPTIONS preflight — the
headers on the actual response are whatever the Lambda returns.
Every handler response is built here so the
Access-Control-Allow-Origin header is present on success and error
paths alike; without it the browser refuses to let the frontend
read the response, even a 200.

The origin is the single value from config (api.cors_allow_origin)
— the same value the template's CorsAllowOrigin parameter mirrors
for the preflight and gateway-generated error responses.
"""
from __future__ import annotations

import json

from playlist.config import load_config

_origin: str | None = None


def cors_origin() -> str:
    """The one browser origin allowed to read API responses, from
    config. Cached: config is fixed for the life of the process."""
    global _origin
    if _origin is None:
        _origin = str(load_config()["api"]["cors_allow_origin"])
    return _origin


def respond(status: int, payload: dict) -> dict:
    """An API Gateway proxy response: JSON body, JSON content type,
    and the CORS header the browser requires to expose the response
    to the calling page."""
    return {"statusCode": status,
            "headers": {"Content-Type": "application/json",
                        "Access-Control-Allow-Origin": cors_origin()},
            "body": json.dumps(payload)}
