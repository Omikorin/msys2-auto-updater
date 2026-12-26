from __future__ import annotations

import httpx2
import pytest

from bot import http
from harness import Server


def test_get_sends_params_headers_and_user_agent(server: Server) -> None:
    server.json("/x", {"ok": True})
    resp = http.get(f"{server.url}/x", params={"ref": "v1"}, headers={"Accept": "text/x"})
    assert resp.json() == {"ok": True}
    path, headers = server.requests[0]
    assert path == "/x?ref=v1"
    assert headers["Accept"] == "text/x"
    assert headers["User-Agent"] == http.USER_AGENT


def test_get_raises_httperror_without_a_response() -> None:
    with pytest.raises(httpx2.HTTPError):
        http.get("http://127.0.0.1:1/")
