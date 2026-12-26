from __future__ import annotations

import fnmatch
import re
from typing import Any

from packaging.version import InvalidVersion

from bot.discovery.git_snapshot import get_snapshot_members
from bot.models import Candidate, PkgInfo, SkippedItem
from bot.pkgbuild import derive_pkg_version, update_candidate
from bot.versions import get_version_rules, parse_version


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

    snapshot_members = get_snapshot_members(rules)
    version_rules = get_version_rules(rules)
    group_max_patches: dict[str, int] = {}
    for gcfg in rules.get("groups", {}).values():
        if "max_patches" in gcfg:
            for member in gcfg.get("members", []):
                group_max_patches[member] = int(gcfg["max_patches"])

    kept: list[Candidate] = []
    skipped: list[SkippedItem] = []

    def skip(c: Candidate, reason: str) -> None:
        skipped.append(c.skip(reason))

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

        is_git_snapshot = c.pkg_dir in snapshot_members and c.source.startswith("git_snapshot:")
        if is_git_snapshot:
            if pkg.patch_count > pkg_patch_limit:
                skip(c, f"too_many_patches:{pkg.patch_count}")
                continue
            old_maj = re.match(r"^(\d+)\.", c.old_ver)
            new_maj = re.match(r"^(\d+)\.", c.new_ver)
            if old_maj and new_maj and old_maj.group(1) != new_maj.group(1) and not allow_major:
                skip(c, "major_bump")
                continue
            kept.append(c)
            continue

        if pkg.has_pkgver_func and not (allow_git_tag_pkgver and pkg.git_tag_pinned and not pkg.pinned_commit_vars):
            skip(c, "dynamic_pkgver")
            continue
        can_express = derive_pkg_version(pkg, c.upstream_ver) is not None
        if pkg.has_dynamic_pkgver and not can_express:
            skip(c, "computed_pkgver")
            continue
        if pkg.pinned_commit_vars and c.pkg_dir not in handlers:
            skip(c, f"pinned_commit_var:{','.join(pkg.pinned_commit_vars)}")
            continue
        if not pkg.source_uses_pkgver and c.pkg_dir not in handlers:
            skip(c, "source_ignores_pkgver")
            continue

        try:
            v_old = parse_version(c.old_ver)
            v_new = parse_version(c.new_ver)
        except InvalidVersion:
            skip(c, "non_pep440_version")
            continue

        if v_new.is_prerelease or v_new.is_devrelease:
            skip(c, "prerelease")
            continue
        if not can_express:
            skip(c, f"hyphenated_version:{c.upstream_ver}")
            continue
        version_rule = version_rules.get(c.pkg_dir)
        violation = version_rule.violation(v_new) if version_rule else None
        if violation:
            skip(c, violation)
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


def keep_newest(kept: list[Candidate], skipped: list[SkippedItem]) -> tuple[list[Candidate], list[SkippedItem]]:
    """Reduce the results of several providers to one entry per package.

    The highest acceptable version wins. Rejected versions are only reported for
    packages without an acceptable one, and only once per version and reason.
    """
    best: dict[str, Candidate] = {}
    for c in kept:
        cur = best.get(c.pkg_dir)
        # only providers with PEP 440 checked versions can return the same package
        if cur is None or parse_version(c.new_ver) > parse_version(cur.new_ver):
            best[c.pkg_dir] = c

    rejected = {(s.pkg_dir, s.new_ver, s.reason): s for s in reversed(skipped) if s.pkg_dir not in best}
    return list(best.values()), list(reversed(rejected.values()))


def propagate_lockstep(
    kept: list[Candidate],
    rules: dict[str, Any],
    attempted: dict[str, Any],
    open_pr_pkgs: set[str],
    pkgs: dict[str, PkgInfo],
) -> tuple[list[Candidate], list[SkippedItem]]:
    """Give lagging members of `propagate_version` groups the version of their peers.

    The added candidates go through the same filters as discovered ones, so a member
    that may not be updated is reported as skipped instead of being forced along.
    """
    by_dir = {c.pkg_dir: c for c in kept}
    missing: list[Candidate] = []
    for group_name, gcfg in rules.get("groups", {}).items():
        # git_snapshot discovery already emits a candidate for every member
        if (
            gcfg.get("mode") != "lockstep"
            or not gcfg.get("propagate_version", False)
            or gcfg.get("handler") == "git_snapshot"
        ):
            continue
        members = gcfg.get("members", [])
        targets = {by_dir[m].new_ver: by_dir[m].upstream_ver for m in members if m in by_dir}
        if len(targets) != 1:
            continue
        [target_ver] = targets.values()
        for m in members:
            pkg = pkgs.get(m)
            if m in by_dir or pkg is None:
                continue
            candidate = update_candidate(pkg, target_ver, f"lockstep:{group_name}")
            if candidate:
                missing.append(candidate)

    added, skipped = filter_candidates(missing, rules, attempted, open_pr_pkgs)
    return [*kept, *added], skipped
