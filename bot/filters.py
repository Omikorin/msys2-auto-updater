from __future__ import annotations

import fnmatch
import logging
import re
from typing import Any

from packaging.version import InvalidVersion, Version

from bot.models import Candidate, SkippedItem

log = logging.getLogger(__name__)

_WIN_MARKER_ENV = {
    "os_name": "nt",
    "sys_platform": "win32",
    "platform_system": "Windows",
    "platform_machine": "AMD64",
    "python_version": "3.14",
    "python_full_version": "3.14.0",
    "implementation_name": "cpython",
    "extra": "",
}


def _norm_pypi(name: str) -> str:
    return re.sub(r"[-_.]+", "-", name).lower()


def is_ignored(pkg_dir: str, rules: dict[str, Any]) -> bool:
    globs = rules.get("ignore", {}).get("globs", [])
    return any(fnmatch.fnmatch(pkg_dir, g) for g in globs)


def filter_candidates(
    candidates: list[Candidate],
    rules: dict[str, Any],
    attempted: dict[str, Any],
    open_pr_pkgs: set[str],
) -> tuple[list[Candidate], list[SkippedItem]]:
    limits = rules.get("limits", {})
    holds = rules.get("hold", {})
    handlers = rules.get("handlers", {})
    batch_prefixes = tuple(limits.get("batch_prefixes", []))
    max_patches_standalone = int(limits.get("max_patches_standalone", 2))
    max_patches_batch = int(limits.get("max_patches_batch", 1))
    allow_git_tag_pkgver = bool(limits.get("allow_git_tag_pkgver", True))
    allow_zero_minor = bool(limits.get("allow_zero_minor_bump", False))
    allow_major_globs = list(limits.get("allow_major_globs", []))

    snapshot_members: set[str] = set()
    group_max_patches: dict[str, int] = {}
    for gcfg in rules.get("groups", {}).values():
        if gcfg.get("handler") == "git_snapshot":
            snapshot_members.update(gcfg.get("members", []))
        if "max_patches" in gcfg:
            for member in gcfg.get("members", []):
                group_max_patches[member] = int(gcfg["max_patches"])

    kept: list[Candidate] = []
    skipped: list[SkippedItem] = []

    def skip(c: Candidate, reason: str) -> None:
        skipped.append(SkippedItem(c.pkg_dir, c.old_ver, c.new_ver, c.source, reason))

    for c in candidates:
        pkg = c.pkg
        if pkg is None:
            skip(c, "missing_pkgbuild")
            continue
        if is_ignored(c.pkg_dir, rules):
            skip(c, "ignored")
            continue
        if c.pkg_dir in holds:
            skip(c, f"hold:{holds[c.pkg_dir]}")
            continue
        if c.pkg_dir in open_pr_pkgs:
            skip(c, "open_pr_exists")
            continue
        if attempted.get(c.pkg_dir, {}).get("version") == c.new_ver:
            skip(c, "already_attempted")
            continue

        is_batch = c.pkg_dir.startswith(batch_prefixes)
        default_max_patches = max_patches_batch if is_batch else max_patches_standalone
        pkg_patch_limit = group_max_patches.get(c.pkg_dir, default_max_patches)
        allow_major = any(fnmatch.fnmatch(c.pkg_dir, g) for g in allow_major_globs)

        is_git_snapshot = c.pkg_dir in snapshot_members and c.source.startswith(
            "git_snapshot:"
        )
        if is_git_snapshot:
            if pkg.patch_count > pkg_patch_limit:
                skip(c, f"too_many_patches:{pkg.patch_count}")
                continue
            old_maj = re.match(r"^(\d+)\.", c.old_ver)
            new_maj = re.match(r"^(\d+)\.", c.new_ver)
            if (
                old_maj
                and new_maj
                and old_maj.group(1) != new_maj.group(1)
                and not allow_major
            ):
                skip(c, "major_bump")
                continue
            kept.append(c)
            continue

        if pkg.has_pkgver_func and not (
            allow_git_tag_pkgver and pkg.git_tag_pinned and not pkg.pinned_commit_vars
        ):
            skip(c, "dynamic_pkgver")
            continue
        if pkg.pinned_commit_vars and c.pkg_dir not in handlers:
            skip(c, f"pinned_commit_var:{','.join(pkg.pinned_commit_vars)}")
            continue
        if not pkg.source_uses_pkgver and c.pkg_dir not in handlers:
            skip(c, "source_ignores_pkgver")
            continue

        try:
            v_old = Version(c.old_ver)
            v_new = Version(c.new_ver)
        except InvalidVersion:
            skip(c, "non_pep440_version")
            continue

        if v_new.is_prerelease or v_new.is_devrelease:
            skip(c, "prerelease")
            continue
        if v_new <= v_old:
            skip(c, "not_newer")
            continue
        if v_new.major != v_old.major and not allow_major:
            skip(c, "major_bump")
            continue
        if v_old.major == 0 and v_new.minor != v_old.minor and not allow_zero_minor:
            skip(c, "zero_minor_bump")
            continue
        if pkg.patch_count > pkg_patch_limit:
            skip(c, f"too_many_patches:{pkg.patch_count}")
            continue

        kept.append(c)

    return kept, skipped
