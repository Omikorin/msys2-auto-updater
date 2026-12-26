from __future__ import annotations

import json
import subprocess
from pathlib import Path

from bot.models import PRPlan, short_name


def _run(cmd: list[str], cwd: Path | None = None, check: bool = True) -> str:
    proc = subprocess.run(cmd, check=False, cwd=cwd, capture_output=True, text=True)
    if check and proc.returncode != 0:
        raise RuntimeError(f"`{' '.join(cmd[:3])}` failed: {proc.stderr.strip()}")
    return proc.stdout.strip()


def count_my_open_prs(upstream: str, *, include_drafts: bool = True) -> int:
    out = _run(
        [
            "gh",
            "pr",
            "list",
            "--repo",
            upstream,
            "--author",
            "@me",
            "--state",
            "open",
            "--limit",
            "100",
            "--json",
            "number,isDraft",
        ]
    )
    prs = json.loads(out or "[]")
    if include_drafts:
        return len(prs)
    return sum(1 for pr in prs if not pr.get("isDraft", False))


def list_open_pr_packages(upstream: str) -> set[str]:
    """Return top-level package directories already touched by any open PR."""
    out = _run(
        [
            "gh",
            "pr",
            "list",
            "--repo",
            upstream,
            "--state",
            "open",
            "--limit",
            "150",
            "--json",
            "files",
        ]
    )
    pkgs: set[str] = set()
    for pr in json.loads(out or "[]"):
        for f in pr.get("files", []):
            path = f.get("path", "")
            if "/" in path:
                pkgs.add(path.split("/", 1)[0])
    return pkgs


def checkout_clean_branch(repo_path: Path, branch: str) -> None:
    _run(["git", "reset", "--hard", "origin/master"], cwd=repo_path)
    _run(["git", "clean", "-fdx"], cwd=repo_path)
    _run(["git", "checkout", "-B", branch, "origin/master"], cwd=repo_path)


def revert_pkg(repo_path: Path, pkg_dir: str) -> None:
    _run(["git", "checkout", "--", pkg_dir], cwd=repo_path, check=False)
    _run(["git", "clean", "-fdx", pkg_dir], cwd=repo_path, check=False)


def commit_pkg(
    repo_path: Path,
    pkg_dir: str,
    new_ver: str,
    *,
    is_rebuild: bool = False,
    rebuild_for: str = "",
) -> None:
    short = short_name(pkg_dir)
    msg = (
        f"{short}: rebuild for {rebuild_for}"
        if is_rebuild
        else f"{short}: update to {new_ver}"
    )
    _run(["git", "add", pkg_dir], cwd=repo_path)
    _run(["git", "commit", "-m", msg], cwd=repo_path)


def _free_branch_name(repo_path: Path, branch: str) -> str:
    """Return branch, or branch-2, branch-3, ... if the fork already has it."""
    out = _run(["git", "ls-remote", "--heads", "fork", f"{branch}*"], cwd=repo_path)
    taken = {
        line.split("\t", 1)[1].removeprefix("refs/heads/") for line in out.splitlines()
    }
    name, n = branch, 2
    while name in taken:
        name, n = f"{branch}-{n}", n + 1
    return name


def push_and_open_pr(
    repo_path: Path,
    upstream: str,
    fork: str,
    plan: PRPlan,
    draft: bool,
) -> str:
    fork_owner = fork.split("/", 1)[0]
    # an existing branch may back an open PR, so never overwrite it
    plan.branch = _free_branch_name(repo_path, plan.branch)
    _run(
        ["git", "push", "fork", f"HEAD:refs/heads/{plan.branch}"],
        cwd=repo_path,
    )

    rows = []
    for c in plan.items:
        new_col = (
            f"rebuild (`pkgrel+1` for `{c.rebuild_for}`)"
            if c.is_rebuild
            else f"`{c.new_ver}`"
        )
        patches = c.pkg.patch_count if c.pkg else "?"
        rows.append(
            f"| `{c.pkg_dir}` | `{c.old_ver}` | {new_col} | {patches} | `{c.source}` |"
        )

    footer = (
        "_Atomic PR: all packages in this group/rebuild must be updated together (one commit per package)._"
        if plan.atomic
        else "_One commit per package; failing packages in a batch can be dropped independently._"
    )
    body = "\n".join(
        [
            "Automated version update.",
            "",
            "| Package | Old | New | Patches | Source |",
            "|---|---|---|---|---|",
            *rows,
            "",
            footer,
        ]
    )

    cmd = [
        "gh",
        "pr",
        "create",
        "--repo",
        upstream,
        "--head",
        f"{fork_owner}:{plan.branch}",
        "--base",
        "master",
        "--title",
        plan.title,
        "--body",
        body,
    ]
    if draft:
        cmd.append("--draft")
    return _run(cmd, cwd=repo_path)
