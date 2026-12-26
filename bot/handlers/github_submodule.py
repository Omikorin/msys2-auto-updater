from __future__ import annotations

import os
import re
from pathlib import Path
from typing import Any

import requests

from bot.handlers.base import register
from bot.handlers.common import set_commit_var
from bot.handlers.standard import StandardHandler
from bot.http import USER_AGENT
from bot.models import PkgInfo, UpdateResult

_SHA_RE = re.compile(r"^[0-9a-fA-F]{40}$")


def _fetch_submodule_sha(repo: str, sub_path: str, tag: str) -> tuple[str | None, str]:
    url = f"https://api.github.com/repos/{repo}/contents/{sub_path.lstrip('/')}"
    headers = {
        "Accept": "application/vnd.github+json",
        "User-Agent": USER_AGENT,
    }
    token = os.environ.get("GITHUB_TOKEN") or os.environ.get("GH_TOKEN")
    if token:
        headers["Authorization"] = f"Bearer {token}"

    try:
        resp = requests.get(url, params={"ref": tag}, headers=headers, timeout=20)
    except requests.RequestException as exc:
        return None, f"GitHub API request failed for {repo}@{tag}:{sub_path}: {exc}"

    if resp.status_code != 200:
        return None, f"GitHub API {resp.status_code} for {repo}@{tag}:{sub_path}"

    data = resp.json()
    if not isinstance(data, dict) or data.get("type") != "submodule":
        got = data.get("type") if isinstance(data, dict) else type(data).__name__
        return None, f"expected submodule at {repo}@{tag}:{sub_path}, got {got!r}"

    sha = str(data.get("sha", ""))
    if not _SHA_RE.match(sha):
        return None, f"invalid submodule sha {sha!r} at {repo}@{tag}:{sub_path}"
    return sha, ""


class GitHubSubmoduleHandler:
    name = "github_submodule"

    def __init__(self) -> None:
        self._standard = StandardHandler()

    def apply(
        self,
        pkg_dir: Path,
        old_ver: str,
        new_ver: str,
        extra_env: dict[str, str],
        pkgs: dict[str, PkgInfo] | None = None,
        dir_prefix: str = "",
        config: dict[str, Any] | None = None,
    ) -> UpdateResult:
        cfg = config or {}
        repo = cfg.get("repo")
        submodules: dict[str, str] = cfg.get("submodules") or {}
        if not repo or not submodules:
            return UpdateResult(
                False,
                "github_submodule handler requires 'repo' and 'submodules' config",
            )

        tag = str(cfg.get("tag_template", "v{version}")).format(version=new_ver)
        pb = pkg_dir / "PKGBUILD"
        text = pb.read_text(encoding="utf-8")
        notes: list[str] = []

        for var_name, sub_path in submodules.items():
            sha, err = _fetch_submodule_sha(repo, sub_path, tag)
            if sha is None:
                return UpdateResult(False, err)

            replaced = set_commit_var(text, var_name, sha)
            if replaced is None:
                return UpdateResult(
                    False, f"could not locate {var_name}=<hex> assignment in PKGBUILD"
                )
            text, old_sha = replaced
            if old_sha != sha:
                notes.append(f"{var_name}: {old_sha[:8]} -> {sha[:8]}")
            else:
                notes.append(f"{var_name}: unchanged ({sha[:8]})")

        pb.write_text(text, encoding="utf-8")

        res = self._standard.apply(
            pkg_dir,
            old_ver,
            new_ver,
            extra_env,
            pkgs=pkgs,
            dir_prefix=dir_prefix,
            config=config,
        )
        if not res.ok:
            return res
        return UpdateResult(True, f"{res.message}; {', '.join(notes)}")


register(GitHubSubmoduleHandler())
