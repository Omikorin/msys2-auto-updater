from __future__ import annotations

import re
from pathlib import Path
from typing import Any

from bot.handlers.base import register, register_group
from bot.handlers.common import (
    check_syntax,
    clean_untracked,
    move_primary_first,
    run_updpkgsums,
    set_commit_var,
    set_version,
    updpkgsums_error,
)
from bot.models import PkgInfo, PRPlan, UpdateResult
from bot.pkgbuild import extract_array, find_array, var_ref_regex

_HEX64_RE = re.compile(r"^[0-9a-fA-F]{64}$")
_UPDPKGSUMS_TIMEOUT = 600


def _find_git_source_index(sources: list[str], commit_var: str) -> int | None:
    var_pat = var_ref_regex([commit_var])
    fallback: int | None = None
    for idx, raw in enumerate(sources):
        url = raw.split("::", 1)[-1]
        if not url.startswith("git+"):
            continue
        if var_pat.search(url):
            return idx
        if fallback is None:
            fallback = idx
    return fallback


def _get_git_sha256(text: str, commit_var: str) -> str | None:
    sources = extract_array(text, "source")
    sums = extract_array(text, "sha256sums")
    idx = _find_git_source_index(sources, commit_var)
    if idx is None or idx >= len(sums):
        return None
    return sums[idx]


def _rewrite_vars(text: str, new_ver: str, commit_var: str, new_commit: str) -> tuple[str | None, str]:
    versioned = set_version(text, new_ver)
    if versioned is None:
        return None, "could not locate pkgver= assignment"
    replaced = set_commit_var(versioned, commit_var, new_commit)
    if replaced is None:
        return None, f"could not locate {commit_var}=<sha> assignment"
    return replaced[0], ""


def _replace_sha256_in_array(text: str, old_sum: str, new_sum: str) -> str | None:
    found = find_array(text, "sha256sums")
    if found is None or text.count(old_sum, found[1], found[2]) != 1:
        return None
    _, start, end = found
    return text[:start] + text[start:end].replace(old_sum, new_sum) + text[end:]


def _refresh_checksums(pkg_dir: Path, extra_env: dict[str, str]) -> str | None:
    try:
        proc = run_updpkgsums(pkg_dir, extra_env, timeout=_UPDPKGSUMS_TIMEOUT)
    finally:
        clean_untracked(pkg_dir)
    return updpkgsums_error(proc)


class GitSnapshotHandler:
    name = "git_snapshot"

    def apply_plan(
        self,
        repo_path: Path,
        plan: PRPlan,
        extra_env: dict[str, str],
    ) -> dict[str, UpdateResult]:
        if not plan.items:
            return {}

        commit_var = str(plan.handler_cfg.get("commit_var", "_commit"))
        new_commit = next(
            (str(c.meta["commit"]) for c in plan.items if c.meta.get("commit")),
            "",
        )
        if not new_commit:
            return {
                c.pkg_dir: UpdateResult(False, "missing target commit SHA in candidate metadata") for c in plan.items
            }

        # primary goes first so it computes the git archive checksum once
        primary, siblings = move_primary_first(plan)
        results: dict[str, UpdateResult] = {}

        err, old_sum, new_sum = self._update_primary(
            repo_path / primary.pkg_dir,
            primary.new_ver,
            commit_var,
            new_commit,
            extra_env,
        )
        if err is not None:
            results[primary.pkg_dir] = UpdateResult(False, err)
            return results
        results[primary.pkg_dir] = UpdateResult(True, f"updated to {primary.new_ver} ({new_commit[:10]})")

        # propagate version, commit, and git source sha256sum to siblings
        for sib in siblings:
            err, note = self._update_sibling(
                repo_path / sib.pkg_dir,
                sib.new_ver,
                commit_var,
                new_commit,
                extra_env,
                old_sum,
                new_sum,
            )
            if err is not None:
                results[sib.pkg_dir] = UpdateResult(False, err)
                return results
            results[sib.pkg_dir] = UpdateResult(True, f"updated to {sib.new_ver} ({new_commit[:10]}; {note})")

        return results

    def _update_primary(
        self,
        pkg_dir: Path,
        new_ver: str,
        commit_var: str,
        new_commit: str,
        extra_env: dict[str, str],
    ) -> tuple[str | None, str | None, str | None]:
        """Update the primary PKGBUILD; returns (error, old_git_sum, new_git_sum)."""
        pb = pkg_dir / "PKGBUILD"
        old_text = pb.read_text(encoding="utf-8")
        old_sum = _get_git_sha256(old_text, commit_var)

        new_text, err = _rewrite_vars(old_text, new_ver, commit_var, new_commit)
        if new_text is None:
            return err, None, None
        pb.write_text(new_text, encoding="utf-8")

        sums_err = _refresh_checksums(pkg_dir, extra_env)
        if sums_err is not None:
            return sums_err, None, None

        new_sum = _get_git_sha256(pb.read_text(encoding="utf-8"), commit_var)
        if old_sum and old_sum != "SKIP" and new_sum == old_sum:
            return (
                "updpkgsums succeeded but git source sha256sum did not change",
                None,
                None,
            )
        return check_syntax(pb), old_sum, new_sum

    def _update_sibling(
        self,
        pkg_dir: Path,
        new_ver: str,
        commit_var: str,
        new_commit: str,
        extra_env: dict[str, str],
        primary_old_sum: str | None,
        primary_new_sum: str | None,
    ) -> tuple[str | None, str]:
        """Update a sibling PKGBUILD; returns (error, note)."""
        pb = pkg_dir / "PKGBUILD"
        old_text = pb.read_text(encoding="utf-8")
        old_sum = _get_git_sha256(old_text, commit_var)

        new_text, err = _rewrite_vars(old_text, new_ver, commit_var, new_commit)
        if new_text is None:
            return err, ""

        if old_sum == "SKIP":
            pb.write_text(new_text, encoding="utf-8")
            return check_syntax(pb), "shared commit (SKIP checksum)"

        if (
            primary_old_sum
            and primary_new_sum
            and _HEX64_RE.match(primary_old_sum)
            and _HEX64_RE.match(primary_new_sum)
            and old_sum == primary_old_sum
        ):
            replaced = _replace_sha256_in_array(new_text, primary_old_sum, primary_new_sum)
            if replaced is not None:
                pb.write_text(replaced, encoding="utf-8")
                return check_syntax(pb), "reused git source sha256sum"

        pb.write_text(new_text, encoding="utf-8")
        sums_err = _refresh_checksums(pkg_dir, extra_env)
        if sums_err is not None:
            return sums_err, ""
        return check_syntax(pb), "updpkgsums fallback ok"


class GitRevisionHandler:
    """Moves a single package to the commit chosen by the git_revision discovery."""

    name = "git_revision"

    def __init__(self) -> None:
        self._snapshot = GitSnapshotHandler()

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
        err, _, _ = self._snapshot._update_primary(pkg_dir, new_ver, cfg["commit_var"], cfg["commit"], extra_env)
        if err is not None:
            return UpdateResult(False, err)
        return UpdateResult(True, f"updated to {new_ver} ({cfg['commit'][:10]})")


register(GitRevisionHandler())
register_group(GitSnapshotHandler())
