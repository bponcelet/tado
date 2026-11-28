"""Minimal JSON HTTP client on top of urllib (no third-party dependencies)."""

from __future__ import annotations

import json
import urllib.error
import urllib.parse
import urllib.request
from typing import Any, NamedTuple

USER_AGENT = "tado-monitor/0.1"


class HttpResponse(NamedTuple):
    status: int
    headers: dict[str, str]
    body: Any


def request(
    method: str,
    url: str,
    *,
    params: dict[str, Any] | None = None,
    headers: dict[str, str] | None = None,
    timeout: float = 30,
) -> HttpResponse:
    """Send a request and return status, lower-cased headers and decoded body.

    HTTP error statuses are returned, not raised. Network errors (URLError,
    timeouts) propagate to the caller.
    """
    if params:
        url = f"{url}?{urllib.parse.urlencode(params)}"
    req = urllib.request.Request(
        url,
        method=method,
        headers={"User-Agent": USER_AGENT, "Accept": "application/json", **(headers or {})},
        data=b"" if method == "POST" else None,
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return _build(resp.status, resp.headers, resp.read())
    except urllib.error.HTTPError as err:
        return _build(err.code, err.headers, err.read())


def _build(status: int, headers, raw: bytes) -> HttpResponse:
    text = raw.decode("utf-8", errors="replace") if raw else ""
    try:
        body = json.loads(text) if text else None
    except ValueError:
        body = text
    lowered = {k.lower(): v for k, v in (headers or {}).items()}
    return HttpResponse(status, lowered, body)
