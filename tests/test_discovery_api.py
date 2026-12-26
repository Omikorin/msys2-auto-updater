from __future__ import annotations

from typing import Any

import httpx2
import pytest

from bot.discovery import msys2_api
from builders import make_pkg
from harness import Server

MINGW = {"upstream": "msys2/MINGW-packages", "dir_prefix": "mingw-w64-"}
MSYS = {"upstream": "msys2/MSYS2-packages", "dir_prefix": ""}


def record(name: str, upstream: str = "2.0", **extra: Any) -> dict[str, Any]:
    return {
        "name": name,
        "repo_url": "https://github.com/msys2/MINGW-packages",
        "repo_path": name,
        "version_git": "1.0.0",
        "version_upstream": upstream,
        **extra,
    }


def test_returns_outdated_packages_of_this_repo_only(server: Server) -> None:
    pkgs = {n: make_pkg(n) for n in ("mingw-w64-a", "mingw-w64-b", "mingw-w64-dir", "mingw-w64-other")}
    server.json(
        "/outofdate",
        [
            record("mingw-w64-a", " 2.0 "),
            record("mingw-w64-b", "1.0.0"),  # master is already there, only the API lags
            record("mingw-w64-base", repo_path="/mingw-w64-dir/"),
            record("mingw-w64-other", repo_url="https://github.com/msys2/MSYS2-packages.git/"),
            record("mingw-w64-gone"),
            record("mingw-w64-a", ""),
            "garbage",
        ],
    )
    found = msys2_api.discover(pkgs, MINGW)
    assert [(c.pkg_dir, c.old_ver, c.new_ver, c.source) for c in found] == [
        ("mingw-w64-a", "1.0.0", "2.0", "msys2_api"),
        ("mingw-w64-dir", "1.0.0", "2.0", "msys2_api"),
    ]


def test_records_without_repo_url_are_matched_by_name(server: Server) -> None:
    pkgs = {n: make_pkg(n) for n in ("mingw-w64-a", "b")}
    server.json("/outofdate", {"packages": [record(n, repo_url=None) for n in pkgs]})
    assert [c.pkg_dir for c in msys2_api.discover(pkgs, MINGW)] == ["mingw-w64-a"]
    assert [c.pkg_dir for c in msys2_api.discover(pkgs, MSYS)] == ["b"]


def test_unknown_record_format_is_logged_once(server: Server, caplog: pytest.LogCaptureFixture) -> None:
    server.json("/outofdate", {"meta": 1, "data": [{"x": 1}, {"y": 1}]})
    assert msys2_api.discover({}, MINGW) == []
    assert caplog.text.count("Unexpected msys2_api record keys") == 1


@pytest.mark.parametrize("payload", [[], {"nothing": 1}, "text"])
def test_empty_payload_is_reported(server: Server, caplog: pytest.LogCaptureFixture, payload: object) -> None:
    server.json("/outofdate", payload)
    assert msys2_api.discover({}, MINGW) == []
    assert "returned 0 records" in caplog.text


def test_server_errors_are_raised(server: Server) -> None:
    server.json("/outofdate", [], status=500)
    with pytest.raises(httpx2.HTTPStatusError):
        msys2_api.discover({}, MINGW)
