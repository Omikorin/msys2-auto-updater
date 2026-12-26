"""Shared HTTP client for every API the bot talks to."""

from __future__ import annotations

from collections.abc import Mapping
from functools import cache

import httpx2

USER_AGENT = "msys2-auto-updater/1.0"


@cache
def _client() -> httpx2.Client:
    # one client for the whole run, so lookups on the same host reuse connections
    return httpx2.Client(headers={"User-Agent": USER_AGENT}, follow_redirects=True)


def get(
    url: str,
    *,
    params: Mapping[str, str] | None = None,
    headers: Mapping[str, str] | None = None,
    timeout: float = 30,
) -> httpx2.Response:
    """Send a GET request; raises httpx2.HTTPError when no response is received."""
    return _client().get(url, params=params, headers=headers, timeout=timeout)
