from __future__ import annotations

from typing import Any

import pytest

from bot.models import Candidate, PkgInfo, PRPlan
from bot.planner import build_plans
from builders import make_candidate, make_pkg, make_rules


def plan(
    candidates: list[Candidate],
    *,
    slots: int = 10,
    pkgs: dict[str, PkgInfo] | None = None,
    open_prs: set[str] | None = None,
    inferred: dict[str, set[str]] | None = None,
    **sections: Any,
) -> tuple[list[PRPlan], dict[str, str]]:
    """Plan the candidates; returns the plans and the skip reason per package."""
    known = {c.pkg_dir: c.pkg for c in candidates if c.pkg} | (pkgs or {})
    plans, skipped = build_plans(candidates, make_rules(**sections), slots, known, open_prs or set(), inferred)
    return plans, {s.pkg_dir: s.reason for s in skipped}


def dirs(p: PRPlan) -> list[str]:
    return [c.pkg_dir for c in p.items]


def test_nothing_to_plan() -> None:
    assert plan([]) == ([], {})
    assert plan([make_candidate("a")], slots=0) == ([], {})


# standalone packages and batches


def test_standalone_packages_are_ordered_by_risk() -> None:
    patched = make_candidate("a", pkg=make_pkg("a", patch_count=2))
    unknown = Candidate("z", "1.0.0", "1.0.1", "msys2_api")
    plans, _ = plan([unknown, patched, make_candidate("b", "1.1"), make_candidate("mingw-w64-c")])
    assert [dirs(p) for p in plans] == [["mingw-w64-c"], ["b"], ["a"], ["z"]]
    assert (plans[0].kind, plans[0].branch, plans[0].title) == (
        "standalone",
        "auto/mingw-c-1.0.1",
        "c: update to 1.0.1",
    )


def test_slots_limit_standalone_plans() -> None:
    assert len(plan([make_candidate("a"), make_candidate("b")], slots=1)[0]) == 1


def test_batches_are_split_by_size_and_slots() -> None:
    cands = [make_candidate(f"mingw-w64-python-p{i}") for i in range(5)]
    limits = {"batch_size": 4, "batch_prefixes": ["mingw-w64-python-"]}
    plans, _ = plan(cands, limits=limits)
    assert [len(p.items) for p in plans] == [4, 1]
    assert plans[0].title == "python: update 4 packages (p0, p1, p2, ...)"
    assert plans[1].title == "python: update 1 packages (p4)"
    assert plans[1].branch.endswith("-2")
    assert len(plan(cands, limits=limits, slots=1)[0]) == 1


def test_releases_are_planned_before_git_revisions() -> None:
    revision = make_candidate("a", "r9.abcdef2", "r3.abcdef1", source="git_revision")
    plans, _ = plan([revision, make_candidate("b", pkg=make_pkg("b", patch_count=2))])
    assert [dirs(p) for p in plans] == [["b"], ["a"]]


# constraints


@pytest.mark.parametrize(
    ("anchor", "reason"),
    [
        ("1.0.1", None),
        ("1.0.0", "ahead_of:llvm(1.0.0) (keep in sync)"),
        ("weird", "ahead_of_unparseable:llvm(weird) (keep in sync)"),
        (None, "constraint_missing:llvm (keep in sync)"),
    ],
)
def test_not_ahead_of(anchor: str | None, reason: str | None) -> None:
    pkgs = {"llvm": make_pkg("llvm", anchor)} if anchor else {}
    rule = {"packages": ["a", "absent"], "not_ahead_of": "llvm", "reason": "keep in sync"}
    plans, skipped = plan([make_candidate("a")], pkgs=pkgs, constraints=[rule])
    assert skipped == ({"a": reason} if reason else {})
    assert len(plans) == (0 if reason else 1)


def test_requires_puts_partners_into_one_pr() -> None:
    rule = {"package": "astroid", "requires": "pylint", "when": "minor"}
    plans, skipped = plan([make_candidate("astroid", "1.1"), make_candidate("pylint")], constraints=[rule])
    assert not skipped
    assert [(p.kind, dirs(p), p.required_pairs) for p in plans] == [
        ("group", ["astroid", "pylint"], {"astroid": {"pylint"}})
    ]


def test_requires_blocks_a_package_without_its_partner() -> None:
    rule = {"package": "astroid", "requires": ["pylint"], "when": "minor"}
    assert plan([make_candidate("astroid", "1.1")], constraints=[rule])[1] == {"astroid": "constraint_missing:pylint"}
    assert plan([make_candidate("astroid", "1.0.1")], constraints=[rule])[1] == {}


def test_dropped_partner_drops_the_packages_requiring_it() -> None:
    rules = [{"package": "a", "requires": "b"}, {"package": "b", "requires": "c"}]
    _, skipped = plan([make_candidate("a"), make_candidate("b")], constraints=rules)
    assert skipped == {"b": "constraint_missing:c", "a": "constraint_missing:b"}


def test_inferred_requirements() -> None:
    inferred = {"a": {"b"}, "c": {"d"}, "absent": {"a"}}
    plans, skipped = plan([make_candidate(n) for n in "abc"], inferred=inferred)
    assert [dirs(p) for p in plans] == [["a", "b"]]
    assert skipped == {"c": "inferred_dep_dropped:d"}


def test_manual_drop_takes_precedence_over_inferred_requirements() -> None:
    rules = [{"package": "a", "requires": "x"}, {"package": "a", "requires": "y"}]
    _, skipped = plan([make_candidate("a")], constraints=rules, inferred={"a": {"b"}})
    assert skipped == {"a": "constraint_missing:x"}


def test_coupled_clusters_respect_slots() -> None:
    cands = [make_candidate(n) for n in "abcd"]
    assert [dirs(p) for p in plan(cands, inferred={"a": {"b"}, "c": {"d"}}, slots=1)[0]] == [["a", "b"]]


def test_self_requirement_is_not_a_cluster() -> None:
    assert plan([make_candidate("a")], inferred={"a": {"a"}})[0][0].kind == "standalone"


# lockstep groups


def lockstep(*members: str, **cfg: Any) -> dict[str, Any]:
    return {"mode": "lockstep", "members": list(members), **cfg}


def test_lockstep_group_is_one_atomic_plan() -> None:
    group = lockstep("a", "b", "current", handler="shared_tarball", primary="b")
    plans, _ = plan(
        [make_candidate("a"), make_candidate("b")],
        pkgs={"current": make_pkg("current", "1.0.1")},
        groups={"g": group, "absent": lockstep("x")},
    )
    (p,) = plans
    assert (p.kind, dirs(p), p.atomic, p.handler, p.primary) == ("lockstep", ["a", "b"], True, "shared_tarball", "b")
    assert (p.branch, p.title) == ("auto/mingw-g-1.0.1", "g: update 2 packages to 1.0.1")


@pytest.mark.parametrize(
    ("kwargs", "reason"),
    [
        ({"open_prs": {"b"}}, "lockstep_open_pr:b"),
        ({"hold": {"b": "x"}}, "lockstep_blocked:b"),
        ({"ignore": {"globs": ["b"]}}, "lockstep_blocked:b"),
        ({}, "lockstep_missing_dir:b"),
        ({"pkgs": {"b": make_pkg("b")}}, "lockstep_incomplete:b"),
    ],
)
def test_lockstep_group_is_blocked_by_a_member(kwargs: dict[str, Any], reason: str) -> None:
    plans, skipped = plan([make_candidate("a")], groups={"g": lockstep("a", "b")}, **kwargs)
    assert (plans, skipped) == ([], {"a": reason})


def test_lockstep_group_is_blocked_by_a_constrained_member() -> None:
    _, skipped = plan(
        [make_candidate("a"), make_candidate("b")],
        groups={"g": lockstep("a", "b")},
        constraints=[{"package": "b", "not_ahead_of": "gone"}],
    )
    assert skipped == {"b": "constraint_missing:gone", "a": "lockstep_blocked:b"}


def test_lockstep_members_need_the_same_version() -> None:
    _, skipped = plan([make_candidate("a"), make_candidate("b", "1.1")], groups={"g": lockstep("a", "b")})
    assert set(skipped.values()) == {"lockstep_version_mismatch:g"}


def test_blocked_lockstep_group_blocks_packages_requiring_it() -> None:
    _, skipped = plan(
        [make_candidate("a"), make_candidate("c")], groups={"g": lockstep("a", "b")}, inferred={"c": {"a"}}
    )
    assert skipped == {"a": "lockstep_missing_dir:b", "c": "required_partner_skipped:a"}


def test_packages_coupled_to_a_lockstep_member_join_its_pr() -> None:
    plans, _ = plan(
        [make_candidate(n) for n in ("a", "b", "c")], groups={"g": lockstep("a", "b")}, inferred={"c": {"a"}}
    )
    assert [(dirs(p), p.title) for p in plans] == [(["a", "b", "c"], "g: update 2 packages to 1.0.1, c 1.0.1")]


def test_coupled_lockstep_groups_block_each_other() -> None:
    _, skipped = plan(
        [make_candidate("a"), make_candidate("b")],
        groups={"g": lockstep("a"), "h": lockstep("b")},
        inferred={"a": {"b"}},
    )
    assert skipped["a"] == "lockstep_coupled_to_other_group:b"


def test_lockstep_group_without_a_slot_is_not_planned_elsewhere() -> None:
    plans, skipped = plan([make_candidate(n) for n in "ab"], groups={"g": lockstep("a"), "h": lockstep("b")}, slots=1)
    assert ([dirs(p) for p in plans], skipped) == ([["a"]], {})


# soft groups


def test_soft_group_bundles_two_or_more_members() -> None:
    groups = {"g": {"members": ["b", "a", "z"]}, "single": {"mode": "soft", "members": ["c", "y"]}}
    plans, _ = plan([make_candidate(n) for n in "abcd"], groups=groups, inferred={"b": {"d"}})
    assert [(p.kind, dirs(p)) for p in plans] == [("group", ["b", "a", "d"]), ("standalone", ["c"])]
    assert plans[0].title == "g: update b 1.0.1, a 1.0.1, d 1.0.1"
    assert plans[0].required_pairs == {"b": {"d"}}


def test_soft_groups_respect_slots() -> None:
    groups = {"g": {"members": ["a", "b"]}, "h": {"members": ["c", "d"]}}
    assert len(plan([make_candidate(n) for n in "abcd"], groups=groups, slots=1)[0]) == 1


# rebuilds


def rebuild(package: str, *targets: str, when: str = "any") -> dict[str, Any]:
    return {"package": package, "when": when, "rebuild": list(targets)}


def test_rebuild_gets_its_own_atomic_pr() -> None:
    plans, _ = plan(
        [make_candidate("ssl")], pkgs={"nng": make_pkg("nng", "3")}, rebuilds=[rebuild("ssl", "nng", "nng")]
    )
    (p,) = plans
    assert (p.kind, p.atomic, p.title) == ("rebuild", True, "ssl: update to 1.0.1 (rebuild nng)")
    target = p.items[1]
    assert (target.is_rebuild, target.new_ver, target.rebuild_for) == (True, "3", "ssl 1.0.1")


def test_rebuild_targets_that_are_updated_anyway_join_as_updates() -> None:
    plans, _ = plan(
        [make_candidate(n) for n in ("ssl", "nng", "x")],
        rebuilds=[rebuild("ssl", "nng", "x")],
        inferred={"nng": {"x"}},
        groups={"g": {"members": ["none"]}},
    )
    # nng and x require each other, so they already form a cluster of their own
    assert [(p.kind, dirs(p)) for p in plans] == [("group", ["nng", "x"]), ("rebuild", ["ssl", "nng", "x"])]

    plans, _ = plan([make_candidate("ssl"), make_candidate("nng")], rebuilds=[rebuild("ssl", "nng")])
    assert [(dirs(p), p.items[1].is_rebuild) for p in plans] == [(["ssl", "nng"], False)]


@pytest.mark.parametrize(
    ("kwargs", "reason"),
    [
        ({"open_prs": {"nng"}, "pkgs": {"nng": make_pkg("nng")}}, "rebuild_target_open_pr:nng"),
        ({}, "rebuild_target_missing:nng"),
    ],
)
def test_rebuild_is_blocked_by_its_target(kwargs: dict[str, Any], reason: str) -> None:
    assert plan([make_candidate("ssl")], rebuilds=[rebuild("ssl", "nng")], **kwargs) == ([], {"ssl": reason})


def test_rebuild_needs_a_big_enough_bump() -> None:
    rules = [rebuild("ssl", "nng", when="major"), rebuild("absent", "nng")]
    assert plan([make_candidate("ssl", "1.1")], rebuilds=rules)[0][0].kind == "standalone"
    plans, _ = plan([make_candidate("ssl", "2.0")], rebuilds=rules, pkgs={"nng": make_pkg("nng")})
    assert plans[0].kind == "rebuild"


def test_rebuilds_are_attached_to_group_plans() -> None:
    plans, _ = plan(
        [make_candidate("a"), make_candidate("b")],
        groups={"g": {"members": ["a", "b"]}},
        rebuilds=[rebuild("a", "b", "nng"), rebuild("b", "nng")],
        pkgs={"nng": make_pkg("nng")},
    )
    assert [(dirs(p), p.atomic) for p in plans] == [(["a", "b", "nng"], True)]


def test_coupled_rebuild_targets_are_added_once() -> None:
    # no slot is left for the c-d cluster, so it joins the PR that rebuilds both
    plans, _ = plan(
        [make_candidate(n) for n in "abcd"],
        groups={"g": {"members": ["a", "b"]}},
        rebuilds=[rebuild("a", "c", "d")],
        inferred={"c": {"d"}},
        slots=1,
    )
    assert [dirs(p) for p in plans] == [["a", "b", "c", "d"]]


def test_triggered_rebuilds_respect_slots() -> None:
    rules = [rebuild("a", "x"), rebuild("b", "x")]
    plans, _ = plan([make_candidate("a"), make_candidate("b")], rebuilds=rules, pkgs={"x": make_pkg("x")}, slots=1)
    assert [dirs(p) for p in plans] == [["a", "x"]]
