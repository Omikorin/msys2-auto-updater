from __future__ import annotations

import fnmatch
import re
from datetime import UTC, datetime, timedelta
from typing import Any

from packaging.version import InvalidVersion

from bot.models import Candidate, PkgInfo, SkippedItem
from bot.pkgbuild import derive_pkg_version, update_candidate
from bot.versions import GIT_REVISION_RE, get_version_rules, parse_version

GIT_MIN_DAYS = 30


def is_ignored(pkg_dir: str, rules: dict[str, Any]) -> bool:
    globs = rules.get("ignore", {}).get("globs", [])
    return any(fnmatch.fnmatch(pkg_dir, g) for g in globs)


def rule_targets(rule: dict[str, Any]) -> list[str]:
    """Packages a [[constraints]] entry applies to."""
    targets = list(rule.get("packages", []))
    if "package" in rule:
        targets.append(rule["package"])
    return targets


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

    # HEAD always moves on, so a rejected or failed git update has to rest for a while
    retry_after = (datetime.now(UTC) - timedelta(days=int(limits.get("git_min_days", GIT_MIN_DAYS)))).isoformat()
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

        if c.source == "git_revision" and attempted.get(c.pkg_dir, {}).get("at", "") > retry_after:
            skip(c, "attempted_recently")
            continue
        if c.source.startswith(("git_snapshot:", "git_revision")):
            if pkg.patch_count > pkg_patch_limit:
                skip(c, f"too_many_patches:{pkg.patch_count}")
                continue
            # major and minor of the tag; versions without a tag (r74.a0918e8) have neither
            old_tag, new_tag = (re.match(r"(\d+)\.(?:(\d+)\.)?", v) for v in (c.old_ver, c.new_ver))
            if old_tag and new_tag:
                if old_tag[1] != new_tag[1] and not allow_major:
                    skip(c, "major_bump")
                    continue
                if old_tag[1] == new_tag[1] == "0" and old_tag[2] != new_tag[2] and not allow_zero_minor:
                    skip(c, "zero_minor_bump")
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
        if GIT_REVISION_RE.fullmatch(c.new_ver):
            skip(c, "git_revision_version")  # a package with releases must not move to a snapshot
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
