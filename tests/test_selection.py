from __future__ import annotations

from bot import filters, selection
from builders import make_candidate, make_pkg, make_rules

PKGS = {name: make_pkg(name) for name in ("a", "b", "c", "d", "e", "libc++")}
RULES = make_rules(
    groups={
        "lock": {"mode": "lockstep", "members": ["a", "b", "absent"], "max_patches": 1},
        "soft": {"members": ["c", "d"]},
        "snap": {"mode": "lockstep", "handler": "git_snapshot", "members": ["e"], "min_commits": 30},
    },
    constraints=[
        {"packages": ["b"], "requires": ["c"]},
        {"package": "d", "requires": "e"},
        {"package": "c", "not_ahead_of": "e"},
    ],
    hold={"a": "x", "b": "y"},
    ignore={"globs": ["*"]},
)


def test_parse_names() -> None:
    assert selection.parse_names(" uv,mingw-w64-uv\n  uv ,") == ["uv", "mingw-w64-uv"]
    assert selection.parse_names("") == []


def test_partners_are_found_transitively() -> None:
    assert selection.with_partners(["a", "absent2"], RULES, PKGS) == {"a", "b", "c"}
    assert selection.with_partners(["d"], RULES, PKGS) == {"d", "e"}
    assert selection.with_partners(["c"], RULES, PKGS) == {"c"}


def test_relaxed_rules_only_open_up_the_chosen_packages() -> None:
    rules = selection.relax_rules(RULES, ["a", "libc++"], {"a", "b", "c", "libc++"}, PKGS)
    assert rules["hold"] == {"b": "y"}
    assert [name for name in PKGS if not filters.is_ignored(name, rules)] == ["a", "libc++"]
    assert set(rules["groups"]) == {"lock", "soft"}
    assert RULES["groups"]["lock"]["max_patches"] == 1

    pkg = make_pkg("a", "0.1", patch_count=9)
    cand = make_candidate("a", "2.0", "0.1", pkg=pkg)
    assert filters.filter_candidates([cand], rules, {}, set()) == ([cand], [])


def test_relaxed_snapshot_groups_follow_every_commit() -> None:
    rules = selection.relax_rules(RULES, ["e"], {"e"}, PKGS)
    assert rules["groups"]["snap"]["min_commits"] == 1


def test_report_missing() -> None:
    out = selection.report_missing(["a", "b", "nope"], [make_candidate("a")], PKGS)
    assert [(s.pkg_dir, s.old_ver, s.reason) for s in out] == [
        ("b", "1.0.0", "no_update_found"),
        ("nope", "-", "not_in_repo"),
    ]
