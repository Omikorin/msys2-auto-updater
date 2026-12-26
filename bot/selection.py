"""Updating packages chosen by hand (--packages) instead of everything that is outdated."""

from __future__ import annotations

import re
from typing import Any

from bot import filters
from bot.models import Candidate, PkgInfo, SkippedItem

_SOURCE = "manual"
_NO_LIMIT = 10**6


def parse_names(raw: str) -> list[str]:
    """Split a list like `mingw-w64-uv,uv, python-setuptools`."""
    return list(dict.fromkeys(name for name in re.split(r"[\s,]+", raw) if name))


def with_partners(names: list[str], rules: dict[str, Any], pkgs: dict[str, PkgInfo]) -> set[str]:
    """Add the packages that have to be updated together with the chosen ones."""
    links: list[tuple[set[str], set[str]]] = []  # (any of these is chosen, all of these are needed)
    for group in rules.get("groups", {}).values():
        if group.get("mode") == "lockstep":
            members = set(group.get("members", []))
            links.append((members, members))
    for rule in rules.get("constraints", []):
        needed = rule.get("requires", [])
        links.append((set(filters.rule_targets(rule)), {needed} if isinstance(needed, str) else set(needed)))

    chosen = set(names)
    while True:
        needed = set().union(*(partners for triggers, partners in links if triggers & chosen))
        if needed <= chosen:
            return chosen & pkgs.keys()
        chosen |= needed


def relax_rules(rules: dict[str, Any], names: list[str], scope: set[str], pkgs: dict[str, PkgInfo]) -> dict[str, Any]:
    """Rules for a manual run over `scope`, the chosen packages and their partners.

    Choosing a package overrides its hold or ignore entry and everything that only limits
    how risky or noisy an update may be. Partners nobody asked for keep their holds.
    """
    groups: dict[str, dict[str, Any]] = {}
    for group_name, group in rules.get("groups", {}).items():
        if scope.isdisjoint(group.get("members", [])):
            continue
        groups[group_name] = {**group, "max_patches": _NO_LIMIT, "min_commits": 1}
    return {
        **rules,
        "groups": groups,
        "hold": {name: why for name, why in rules.get("hold", {}).items() if name not in names},
        "ignore": {"globs": [name for name in pkgs if name not in names and filters.is_ignored(name, rules)]},
        "limits": {
            **rules["limits"],
            "allow_major_globs": ["*"],
            "allow_zero_minor_bump": True,
            "max_patches_standalone": _NO_LIMIT,
            "max_patches_batch": _NO_LIMIT,
            "git_min_days": 0,
        },
        "discovery": {**rules.get("discovery", {}), "nvchecker_scope": "all"},
    }


def report_missing(names: list[str], candidates: list[Candidate], pkgs: dict[str, PkgInfo]) -> list[SkippedItem]:
    """Explain why a chosen package does not show up anywhere else in the summary."""
    found = {c.pkg_dir for c in candidates}
    out: list[SkippedItem] = []
    for name in names:
        pkg = pkgs.get(name)
        if pkg is None:
            out.append(SkippedItem(name, "-", "-", _SOURCE, "not_in_repo"))
        elif name not in found:
            out.append(SkippedItem(name, pkg.pkgver, "-", _SOURCE, "no_update_found"))
    return out
