"""Real git repositories, a local HTTP server and stand-ins for external programs."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from collections.abc import Callable
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import pytest


def git(cwd: Path, *args: str) -> str:
    proc = subprocess.run(["git", *args], check=True, cwd=cwd, capture_output=True, text=True)
    return proc.stdout.strip()


def commit_all(repo: Path, message: str = "commit", *, date: str | None = None) -> str:
    """Commit everything in the work tree and return the new commit id."""
    git(repo, "add", "-A")
    env = os.environ if date is None else {**os.environ, "GIT_COMMITTER_DATE": date, "GIT_AUTHOR_DATE": date}
    subprocess.run(["git", "commit", "-qm", message, "--allow-empty"], check=True, cwd=repo, env=env)
    return git(repo, "rev-parse", "HEAD")


def init_repo(path: Path) -> Path:
    path.mkdir(parents=True, exist_ok=True)
    git(path, "init", "-q", "-b", "master")
    # partial clones over file:// need this, like they do on a real server
    git(path, "config", "uploadpack.allowFilter", "true")
    return path


@dataclass
class Checkout:
    """A clone of the package repository with `origin` and `fork` remotes."""

    path: Path
    upstream: Path
    fork: Path

    @classmethod
    def create(cls, root: Path, fill: Callable[[Path], object]) -> Checkout:
        upstream = init_repo(root / "upstream")
        fill(upstream)
        commit_all(upstream, "initial")
        fork = root / "fork.git"
        git(root, "clone", "-q", "--bare", str(upstream), str(fork))
        path = root / "target"
        git(root, "clone", "-q", str(upstream), str(path))
        git(path, "remote", "add", "fork", str(fork))
        return cls(path, upstream, fork)

    def fork_branches(self) -> set[str]:
        return set(git(self.fork, "branch", "--format=%(refname:short)").splitlines()) - {"master"}

    def fork_log(self, branch: str) -> list[str]:
        """Subjects of the commits on a pushed branch, oldest first."""
        return git(self.fork, "log", "--reverse", "--format=%s", f"master..{branch}").splitlines()

    def fork_file(self, branch: str, path: str) -> str:
        return git(self.fork, "show", f"{branch}:{path}")


@dataclass
class Tools:
    """Directory in front of PATH holding stand-ins for programs we cannot run in tests."""

    bin_dir: Path
    monkeypatch: pytest.MonkeyPatch

    def add(self, name: str, body: str) -> None:
        """Install a Python script that logs its arguments and then runs `body`."""
        script = self.bin_dir / name
        log = self.bin_dir / f"{name}.log"
        script.write_text(
            f"#!{sys.executable}\n"
            "import json, os, pathlib, sys\n"
            f"with open({str(log)!r}, 'a') as fh:\n"
            "    fh.write(json.dumps(sys.argv[1:]) + '\\n')\n"
            f"{body}\n",
            encoding="utf-8",
        )
        script.chmod(0o755)

    def calls(self, name: str) -> list[list[str]]:
        log = self.bin_dir / f"{name}.log"
        return [json.loads(line) for line in log.read_text().splitlines()] if log.is_file() else []

    def add_gh(self, *, open_prs: list[dict[str, Any]] | None = None) -> None:
        """`gh pr list` prints open_prs, `gh pr create` prints a URL."""
        self.add(
            "gh",
            f"prs = {open_prs or []!r}\n"
            "print(json.dumps(prs) if sys.argv[2] == 'list' else 'https://github.com/up/repo/pull/1')",
        )

    def add_updpkgsums(self) -> None:
        """Rewrites sha256sums from the expanded source=() like the real tool.

        Remote files are never downloaded; their checksum is derived from the URL, so it
        changes whenever the URL does. URLs containing `missing` fail to download.
        """
        self.add(
            "updpkgsums",
            r"""
import hashlib, re, shutil, subprocess
pb = pathlib.Path("PKGBUILD")
text = pb.read_text()
out = subprocess.run(
    ["bash", "-c", 'source ./PKGBUILD; printf "%s\\n" "${source[@]}"; echo ---; printf "%s\\n" "${sha256sums[@]}"'],
    capture_output=True, text=True, check=True,
).stdout
sources, old = (part.split() for part in out.split("---"))
if any("missing" in s for s in sources):
    sys.exit("==> ERROR: Failure while downloading\n    Aborting...")
for extra in pathlib.Path(os.environ.get("FAKE_DOWNLOADS", "/nonexistent")).glob("*"):
    shutil.copy(extra, ".")
sums = [o if o == "SKIP" else hashlib.sha256(s.encode()).hexdigest() for s, o in zip(sources, old)]
body = "\n".join(f"  '{s}'" for s in sums)
pb.write_text(re.sub(r"sha256sums=\([^)]*\)", f"sha256sums=(\n{body}\n)", text))
""",
        )


@dataclass
class Server:
    """Local HTTP server answering from a routing table and recording its requests."""

    url: str
    routes: dict[str, tuple[int, bytes]] = field(default_factory=dict)
    requests: list[tuple[str, dict[str, str]]] = field(default_factory=list)

    def json(self, path: str, payload: object, status: int = 200) -> None:
        self.routes[path] = (status, json.dumps(payload).encode())

    def raw(self, path: str, body: bytes, status: int = 200) -> None:
        self.routes[path] = (status, body)

    def hits(self, path: str) -> int:
        return sum(1 for requested, _ in self.requests if urlsplit(requested).path == path)


def start_server() -> tuple[ThreadingHTTPServer, Server]:
    """Bind a server on a free port; the caller runs and closes it."""

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            state.requests.append((self.path, dict(self.headers)))
            status, body = state.routes.get(urlsplit(self.path).path, (404, b"{}"))
            self.send_response(status)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, format: str, *args: object) -> None:
            pass

    httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    state = Server(f"http://127.0.0.1:{httpd.server_address[1]}")
    return httpd, state
