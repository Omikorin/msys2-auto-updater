from __future__ import annotations

import os
import threading
from collections.abc import Iterator
from pathlib import Path

import pytest

from bot import http, python_compat
from bot.discovery import msys2_api
from bot.handlers import github_submodule
from harness import Server, Tools, start_server


@pytest.fixture(autouse=True)
def isolated_env(monkeypatch: pytest.MonkeyPatch, tmp_path_factory: pytest.TempPathFactory) -> None:
    """Keep the developer's git config, tokens and proxies out of the tests."""
    home = tmp_path_factory.mktemp("home")
    (home / ".gitconfig").write_text("[user]\nname = Test\nemail = test@example.org\n", encoding="utf-8")
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(home / ".gitconfig"))
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    for name in list(os.environ):
        if name.lower().endswith("_proxy") or name in ("GITHUB_TOKEN", "GH_TOKEN", "GITHUB_STEP_SUMMARY"):
            monkeypatch.delenv(name)


@pytest.fixture(scope="session")
def running_server() -> Iterator[Server]:
    httpd, state = start_server()
    thread = threading.Thread(target=httpd.serve_forever)
    thread.start()
    yield state
    httpd.shutdown()
    thread.join()
    httpd.server_close()


@pytest.fixture(autouse=True)
def server(running_server: Server, monkeypatch: pytest.MonkeyPatch) -> Iterator[Server]:
    """Every API the bot uses, served locally; unknown paths answer 404."""
    state = running_server
    state.routes.clear()
    state.requests.clear()
    monkeypatch.setattr(msys2_api, "API_URL", f"{state.url}/outofdate")
    monkeypatch.setattr(python_compat, "PYPI_URL", f"{state.url}/pypi")
    monkeypatch.setattr(github_submodule, "API_URL", f"{state.url}/github")
    yield state
    if http._client.cache_info().currsize:
        http._client().close()
        http._client.cache_clear()


@pytest.fixture
def tools(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Tools:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ['PATH']}")
    return Tools(bin_dir, monkeypatch)
