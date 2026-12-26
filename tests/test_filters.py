from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from bot import filters
from bot.models import Candidate
from builders import make_candidate, make_pkg, make_rules


def reasons(*candidates: Candidate, rules: dict[str, Any] | None = None, **state: Any) -> list[str]:
    """Skip reasons for the given candidates ([] = everything was kept)."""
    _, skipped = filters.filter_candidates(
        list(candidates), rules or make_rules(), state.get("attempted", {}), state.get("open_prs", set())
    )
    return [s.reason for s in skipped]


def test_plain_update_is_kept() -> None:
    cand = make_candidate("foo")
    assert filters.filter_candidates([cand], make_rules(), {}, set()) == ([cand], [])


def test_missing_pkgbuild() -> None:
    assert reasons(Candidate("foo", "1", "2", "msys2_api")) == ["missing_pkgbuild"]


def test_ignored_held_open_and_attempted() -> None:
    rules = make_rules(ignore={"globs": ["foo*"]}, hold={"bar": "broken"})
    assert reasons(make_candidate("foobar"), rules=rules) == ["ignored"]
    assert reasons(make_candidate("bar"), rules=rules) == ["hold:broken"]
    assert reasons(make_candidate("baz"), open_prs={"baz"}) == ["open_pr_exists"]
    assert reasons(make_candidate("baz"), attempted={"baz": {"version": "1.0.1"}}) == ["already_attempted"]
    assert reasons(make_candidate("baz"), attempted={"baz": {"version": "1.0.0"}}) == []


@pytest.mark.parametrize(
    ("fields", "reason"),
    [
        ({"has_pkgver_func": True}, "dynamic_pkgver"),
        ({"has_pkgver_func": True, "git_tag_pinned": True}, None),
        ({"has_pkgver_func": True, "git_tag_pinned": True, "pinned_commit_vars": ["_c"]}, "dynamic_pkgver"),
        ({"has_dynamic_pkgver": True, "pkgver_expr": "$(x)"}, "computed_pkgver"),
        ({"has_dynamic_pkgver": True, "pkgver_expr": "$_v", "variables": {"_v": "1.0.0"}}, None),
        ({"pinned_commit_vars": ["_a", "_b"]}, "pinned_commit_var:_a,_b"),
        ({"source_uses_pkgver": False}, "source_ignores_pkgver"),
        ({"patch_count": 2}, None),
        ({"patch_count": 3}, "too_many_patches:3"),
    ],
)
def test_pkgbuild_guards(fields: dict[str, Any], reason: str | None) -> None:
    cand = make_candidate("foo", pkg=make_pkg("foo", **fields))
    assert reasons(cand) == ([reason] if reason else [])


def test_versions_with_restored_hyphens_are_compared_as_post_releases() -> None:
    pkg = make_pkg("foo", "1.0_9", restores_hyphens=True)
    for new, expected in (("1.0_10", []), ("1.0_8", ["not_newer"])):
        cand = make_candidate("foo", new, "1.0_9", pkg=pkg, upstream_ver=new.replace("_", "-"))
        assert reasons(cand) == expected


def test_configured_handler_allows_pinned_commits() -> None:
    pkg = make_pkg("foo", pinned_commit_vars=["_c"], source_uses_pkgver=False)
    assert reasons(make_candidate("foo", pkg=pkg), rules=make_rules(handlers={"foo": "standard"})) == []


@pytest.mark.parametrize(
    ("old", "new", "reason"),
    [
        ("1.0", "nightly", "non_pep440_version"),
        ("1.1.3", "1.1.3.r248.gbeeeef9", "git_revision_version"),
        ("1.0", "1.1rc1", "prerelease"),
        ("1.0", "1.1.dev1", "prerelease"),
        ("1.1", "1.0", "not_newer"),
        ("1.0", "1.0.0", "not_newer"),
        ("1.0", "2.0", "major_bump"),
        ("0.1", "0.2", "zero_minor_bump"),
        ("0.1.1", "0.1.2", None),
        ("1.0", "1.1", None),
        ("1.0", "1.0-2", "hyphenated_version:1.0-2"),
        ("1.0", "1.1-rc1", "prerelease"),
    ],
)
def test_version_guards(old: str, new: str, reason: str | None) -> None:
    assert reasons(make_candidate("foo", new, old)) == ([reason] if reason else [])


@pytest.mark.parametrize(
    ("rule", "old", "new", "reason"),
    [
        ({"series": "1.3"}, "1.3.11", "1.3.12", None),
        ({"series": "1.3"}, "1.3.11", "1.4.5", "outside_series:1.3"),
        ({"even_minor": True}, "4.24.2", "4.25.1", "odd_minor:4.25"),
        ({"even_minor": True}, "4.24.2", "4.26.0", None),
    ],
)
def test_version_rules(rule: dict[str, Any], old: str, new: str, reason: str | None) -> None:
    rules = make_rules(versions={"foo": rule, "other": {"series": "9"}})
    assert reasons(make_candidate("foo", new, old), rules=rules) == ([reason] if reason else [])


def test_limits_relax_the_version_guards() -> None:
    rules = make_rules(limits={"allow_zero_minor_bump": True, "allow_major_globs": ["fo*"]})
    assert reasons(make_candidate("foo", "2.0"), make_candidate("bar", "0.2", "0.1"), rules=rules) == []


def test_batched_packages_allow_fewer_patches_unless_the_group_says_otherwise() -> None:
    name = "mingw-w64-python-foo"
    cand = make_candidate(name, pkg=make_pkg(name, patch_count=2))
    assert reasons(cand) == ["too_many_patches:2"]
    rules = make_rules(groups={"g": {"members": [name], "max_patches": 2}, "h": {"members": ["x"]}})
    assert reasons(cand, rules=rules) == []


@pytest.mark.parametrize(
    ("new", "patches", "reason"),
    [
        ("1.0.r5.gabcdef1", 2, None),
        ("1.0.r5.gabcdef1", 3, "too_many_patches:3"),
        ("2.0.r5.gabcdef1", 0, "major_bump"),
        ("r5.gabcdef1", 0, None),
    ],
)
def test_git_snapshots_have_their_own_checks(new: str, patches: int, reason: str | None) -> None:
    pkg = make_pkg("foo", "1.0.r1.gabc", patch_count=patches, has_pkgver_func=True)
    cand = make_candidate("foo", new, "1.0.r1.gabc", source="git_snapshot:g", pkg=pkg)
    assert reasons(cand) == ([reason] if reason else [])


@pytest.mark.parametrize(
    ("old", "new", "reason"),
    [
        ("0.2.0.r7.gabcdef1", "0.5.0.r1.gabcdef2", "zero_minor_bump"),
        ("0.2.0.r7.gabcdef1", "0.2.1.r1.gabcdef2", None),
        ("0.r3.abcdef1", "0.r5.abcdef2", None),
        ("r3.abcdef1", "r5.abcdef2", None),
    ],
)
def test_git_revisions_before_the_first_stable_release(old: str, new: str, reason: str | None) -> None:
    assert reasons(make_candidate("foo", new, old, source="git_revision")) == ([reason] if reason else [])


def test_git_revisions_rest_after_an_attempt() -> None:
    cand = make_candidate("foo", "r9.abcdef2", "r3.abcdef1", source="git_revision")
    recent, old = (datetime.now(UTC) - timedelta(days=d) for d in (3, 40))
    entry = {"version": "r8.abcdef3", "status": "failed"}
    assert reasons(cand, attempted={"foo": {**entry, "at": recent.isoformat()}}) == ["attempted_recently"]
    assert reasons(cand, attempted={"foo": {**entry, "at": old.isoformat()}}) == []


def test_keep_newest_picks_one_version_per_package() -> None:
    old, new, older = (make_candidate("foo", v) for v in ("1.1", "1.10", "1.2"))
    other = make_candidate("bar")
    rejected = [c.skip("prerelease") for c in (make_candidate("foo", "2rc1"), make_candidate("baz", "2rc1"))]
    again = make_candidate("baz", "2rc1", source="nvchecker").skip("prerelease")
    kept, skipped = filters.keep_newest([old, new, older, other], [*rejected, again])
    assert kept == [new, other]
    assert skipped == [rejected[1]]


def lockstep_rules(**group: Any) -> dict[str, Any]:
    return make_rules(
        groups={"g": {"mode": "lockstep", "propagate_version": True, "members": ["a", "b", "c", "gone"], **group}}
    )


def test_propagate_lockstep_adds_lagging_members() -> None:
    pkgs = {"a": make_pkg("a"), "b": make_pkg("b"), "c": make_pkg("c", "1.0.1")}
    kept, skipped = filters.propagate_lockstep([make_candidate("a")], lockstep_rules(), {}, set(), pkgs)
    assert [(c.pkg_dir, c.new_ver, c.source) for c in kept] == [
        ("a", "1.0.1", "msys2_api"),
        ("b", "1.0.1", "lockstep:g"),
    ]
    assert skipped == []


def test_propagate_lockstep_filters_the_added_members() -> None:
    kept, skipped = filters.propagate_lockstep([make_candidate("a")], lockstep_rules(), {}, {"b"}, {"b": make_pkg("b")})
    assert len(kept) == 1
    assert [(s.pkg_dir, s.reason) for s in skipped] == [("b", "open_pr_exists")]


@pytest.mark.parametrize(
    "group", [{"mode": "soft"}, {"propagate_version": False}, {"handler": "git_snapshot"}, {"members": ["b"]}]
)
def test_propagate_lockstep_leaves_other_groups_alone(group: dict[str, Any]) -> None:
    kept = [make_candidate("a")]
    assert filters.propagate_lockstep(kept, lockstep_rules(**group), {}, set(), {"b": make_pkg("b")}) == (kept, [])
