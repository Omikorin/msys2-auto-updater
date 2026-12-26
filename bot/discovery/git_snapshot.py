from __future__ import annotations

import logging
import os
import re
import subprocess
import tempfile
from pathlib import Path
from typing import Any

from bot.models import Candidate, PkgInfo

log = logging.getLogger(__name__)

_HEX_SHA_RE = re.compile(r"^[0-9a-fA-F]{40}$")
_ABBREV_RE = re.compile(r"\.g([0-9a-fA-F]+)$")
_DESCRIBE_RE = re.compile(r"^(.*)-(\d+)-g([0-9a-fA-F]+)$")


def get_snapshot_members(rules: dict[str, Any]) -> set[str]:
    members: set[str] = set()
    for gcfg in rules.get("groups", {}).values():
        if gcfg.get("handler") == "git_snapshot":
            members.update(gcfg.get("members", []))
    return members


def _read_commit_var(pkg: PkgInfo, var_name: str) -> str | None:
    text = (pkg.path / "PKGBUILD").read_text(encoding="utf-8", errors="replace")
    m = re.search(
        rf"^{re.escape(var_name)}=['\"]?([0-9a-fA-F]{{7,40}})['\"]?\s*(?:#.*)?$",
        text,
        re.MULTILINE,
    )
    return m.group(1) if m else None


def run_git(*args: str, timeout: int | None = None) -> subprocess.CompletedProcess[str]:
    # background maintenance would still write to a temporary clone while it is deleted
    cmd = ["git", "-c", "gc.auto=0", "-c", "maintenance.auto=false", *args]
    try:
        # a repository that is gone must fail instead of asking for a password
        env = {**os.environ, "GIT_TERMINAL_PROMPT": "0"}
        return subprocess.run(cmd, check=False, capture_output=True, text=True, timeout=timeout, env=env)
    except subprocess.TimeoutExpired:
        return subprocess.CompletedProcess(cmd, 124, "", f"timed out after {timeout}s")


def _ls_remote_head(repo_url: str, branch: str) -> str | None:
    proc = run_git("ls-remote", repo_url, f"refs/heads/{branch}", timeout=60)
    if proc.returncode != 0:
        log.warning(
            "git_snapshot: ls-remote failed for %s (%s): %s",
            repo_url,
            branch,
            proc.stderr.strip(),
        )
        return None
    for line in proc.stdout.splitlines():
        parts = line.split()
        if parts and _HEX_SHA_RE.match(parts[0]):
            return parts[0]
    return None


def _clone_bare(repo_url: str, branch: str, bare_dir: Path) -> Path | None:
    proc = run_git(
        "clone",
        "--bare",
        "--filter=blob:none",
        "--branch",
        branch,
        repo_url,
        str(bare_dir),
        timeout=300,
    )
    if proc.returncode != 0:
        log.warning("git_snapshot: clone failed for %s: %s", repo_url, proc.stderr.strip())
        return None
    return bare_dir


def _commits_ahead(bare_dir: Path, old_commit: str, head_sha: str, group: str, branch: str) -> int | None:
    """Count commits between old_commit and head_sha; None if it cannot be determined."""
    repo = ("-C", str(bare_dir))
    ancestor = run_git(*repo, "merge-base", "--is-ancestor", old_commit, head_sha)
    if ancestor.returncode != 0:
        log.warning(
            "git_snapshot: %s old commit %s is not an ancestor of %s/%s; skipping",
            group,
            old_commit[:10],
            branch,
            head_sha[:10],
        )
        return None
    count = run_git(*repo, "rev-list", "--count", f"{old_commit}..{head_sha}")
    return int(count.stdout.strip()) if count.returncode == 0 else None


def _format_describe_pkgver(
    bare_dir: Path,
    commit: str,
    tag_prefix: str = "v",
    abbrev: int | None = None,
) -> str | None:
    abbrev_args = [] if abbrev is None else [f"--abbrev={abbrev}"]
    proc = run_git("-C", str(bare_dir), "describe", "--long", *abbrev_args, commit, timeout=60)
    if proc.returncode != 0:
        log.warning(
            "git_snapshot: git describe failed for %s: %s",
            commit,
            proc.stderr.strip(),
        )
        return None

    raw = proc.stdout.strip()
    m = _DESCRIBE_RE.match(raw)
    if not m:
        return None

    tag, rev_count, short_sha = m.groups()
    if tag_prefix and tag.startswith(tag_prefix):
        tag = tag.removeprefix(tag_prefix)
    tag = tag.replace("-", ".")
    return f"{tag}.r{rev_count}.g{short_sha}"


def discover(
    pkgs: dict[str, PkgInfo],
    rules: dict[str, Any],
) -> list[Candidate]:
    groups = rules.get("groups", {})
    snapshot_groups = [(gname, gcfg) for gname, gcfg in groups.items() if gcfg.get("handler") == "git_snapshot"]
    if not snapshot_groups:
        return []

    candidates: list[Candidate] = []
    remote_head_cache: dict[tuple[str, str], str | None] = {}
    clone_cache: dict[tuple[str, str], Path | None] = {}

    with tempfile.TemporaryDirectory(prefix="git-snapshot-", ignore_cleanup_errors=True) as tmp:
        tmp_root = Path(tmp)

        for gname, gcfg in snapshot_groups:
            members: list[str] = list(gcfg.get("members", []))
            repo_url = gcfg.get("repo_url")
            if not members or not repo_url:
                continue

            primary_dir = gcfg.get("primary") or members[0]
            primary_pkg = pkgs.get(primary_dir)
            if primary_pkg is None:
                log.warning("git_snapshot: primary %s missing for group %s", primary_dir, gname)
                continue

            branch = str(gcfg.get("branch", "master"))
            commit_var = str(gcfg.get("commit_var", "_commit"))
            min_commits = int(gcfg.get("min_commits", 30))
            tag_prefix = str(gcfg.get("tag_prefix", "v"))

            old_commit = _read_commit_var(primary_pkg, commit_var)
            if not old_commit:
                log.warning("git_snapshot: could not find %s in %s", commit_var, primary_dir)
                continue

            key = (repo_url, branch)
            if key not in remote_head_cache:
                remote_head_cache[key] = _ls_remote_head(repo_url, branch)
            head_sha = remote_head_cache[key]
            if not head_sha or head_sha == old_commit:
                continue

            if key not in clone_cache:
                clone_cache[key] = _clone_bare(repo_url, branch, tmp_root / f"repo-{len(clone_cache)}.git")
            bare_dir = clone_cache[key]
            if bare_dir is None:
                continue

            ahead = _commits_ahead(bare_dir, old_commit, head_sha, gname, branch)
            if ahead is None:
                continue
            if ahead < min_commits:
                log.info(
                    "git_snapshot: %s is %d commits ahead (min_commits=%d); skipping",
                    gname,
                    ahead,
                    min_commits,
                )
                continue

            # Preserve the exact short-SHA length already used in pkgver
            abbrev: int | None = gcfg.get("abbrev")
            if abbrev is None:
                m_ab = _ABBREV_RE.search(primary_pkg.pkgver)
                if m_ab:
                    abbrev = len(m_ab.group(1))

            new_ver = _format_describe_pkgver(bare_dir, head_sha, tag_prefix=tag_prefix, abbrev=abbrev)
            if not new_ver or new_ver == primary_pkg.pkgver:
                continue

            log.info(
                "git_snapshot: %s %s -> %s (+%d commits, %s)",
                gname,
                primary_pkg.pkgver,
                new_ver,
                ahead,
                head_sha[:10],
            )
            for member in members:
                mpkg = pkgs.get(member)
                if mpkg is None:
                    continue
                candidates.append(
                    Candidate(
                        pkg_dir=member,
                        old_ver=mpkg.pkgver,
                        new_ver=new_ver,
                        source=f"git_snapshot:{gname}",
                        pkg=mpkg,
                        meta={"commit": head_sha, "commits_ahead": ahead},
                    )
                )

    return candidates
