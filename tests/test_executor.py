"""Runs plans against a real checkout with a fork to push to; only gh and updpkgsums are faked."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from bot import github_ops
from bot.executor import PlanExecutor
from bot.models import Candidate, PRPlan
from bot.pkgbuild import scan_repo
from builders import NEW_SHA, OLD_SHA, make_candidate, make_rules, write_pkg
from harness import Checkout, Tools, commit_all, git


def fill(root: Path) -> None:
    for name in ("a", "b", "c"):
        write_pkg(root, name)
    write_pkg(root, "broken", source='"https://missing/$pkgver"')
    write_pkg(root, "sub", head=f"_commit={OLD_SHA}")
    for name in ("snap", "snap2"):
        write_pkg(root, name, head=f"_commit={OLD_SHA}", source='"git+https://x#commit=$_commit"')


@pytest.fixture
def checkout(tmp_path: Path, tools: Tools) -> Checkout:
    tools.add_gh()
    tools.add_updpkgsums()
    return Checkout.create(tmp_path, fill)


class Run:
    def __init__(self, checkout: Checkout, *plans: PRPlan, **sections: Any) -> None:
        self.saves = 0
        self.attempted: dict[str, Any] = {}
        self.executor = PlanExecutor(
            checkout.path, make_rules(**sections), scan_repo(checkout.path), self.attempted, self.save
        )
        self.executor.run(list(plans))
        self.failures = dict(self.executor.failures)
        self.status = {k: v["status"] for k, v in self.attempted.items()}

    def save(self) -> None:
        self.saves += 1


def make_plan(*items: str | Candidate, branch: str = "auto/x", **kwargs: Any) -> PRPlan:
    cands = [make_candidate(i) if isinstance(i, str) else i for i in items]
    return PRPlan("group", branch, "title", cands, **kwargs)


def test_opens_a_draft_pr_with_one_commit_per_package(checkout: Checkout, tools: Tools) -> None:
    rebuild = make_candidate("c", "1.0.0", is_rebuild=True, rebuild_for="a 1.0.1", source="rebuild:a")
    run = Run(checkout, make_plan("a", "b", rebuild, atomic=True))
    assert run.executor.opened[0][1] == "https://github.com/up/repo/pull/1"
    assert checkout.fork_log("auto/x") == ["a: update to 1.0.1", "b: update to 1.0.1", "c: rebuild for a 1.0.1"]
    assert "pkgver=1.0.1" in checkout.fork_file("auto/x", "a/PKGBUILD")
    assert "pkgrel=2" in checkout.fork_file("auto/x", "c/PKGBUILD")
    assert run.status == {"a": "opened", "b": "opened"}
    assert run.saves == 1

    (args,) = tools.calls("gh")
    assert args[:2] == ["pr", "create"]
    assert args[-1] == "--draft"
    assert args[args.index("--head") + 1] == "me:auto/x"
    body = args[args.index("--body") + 1]
    assert "| `a` | `1.0.0` | `1.0.1` | 0 | `msys2_api` |" in body
    assert "| `c` | `1.0.0` | rebuild (`pkgrel+1` for `a 1.0.1`) | 0 | `rebuild:a` |" in body
    assert "Atomic PR" in body


def test_failed_package_is_left_out_of_a_batch(checkout: Checkout, tools: Tools) -> None:
    run = Run(checkout, make_plan("broken", "a"), limits={"open_as_draft": False})
    assert checkout.fork_log("auto/x") == ["a: update to 1.0.1"]
    assert run.status == {"broken": "failed", "a": "opened"}
    assert "Failure while downloading" in run.attempted["broken"]["reason"]
    assert "--draft" not in tools.calls("gh")[0]


def test_failed_package_aborts_an_atomic_plan(checkout: Checkout) -> None:
    run = Run(checkout, make_plan("a", "broken", atomic=True))
    assert checkout.fork_branches() == set()
    assert run.status == {"broken": "failed"}
    assert not run.executor.crashed


def test_failed_rebuild_is_not_recorded_as_attempted(checkout: Checkout) -> None:
    write_pkg(checkout.upstream, "a", pkgrel="$x")
    commit_all(checkout.upstream)
    git(checkout.path, "fetch", "-q", "origin")
    run = Run(checkout, make_plan(make_candidate("a", is_rebuild=True)))
    assert (run.status, list(run.failures)) == ({}, ["a"])


def test_partners_of_a_failed_package_are_reverted(checkout: Checkout) -> None:
    pairs = {"a": {"broken"}, "b": {"a"}}
    run = Run(checkout, make_plan("a", "b", "c", "broken", required_pairs=pairs))
    assert checkout.fork_log("auto/x") == ["c: update to 1.0.1"]
    assert run.failures["b"] == "reverted because required partner failed"
    assert run.status == {"broken": "failed", "c": "opened"}


def test_crash_does_not_stop_later_plans(checkout: Checkout) -> None:
    run = Run(checkout, make_plan("absent", branch="auto/1"), make_plan("a", branch="auto/2"))
    assert run.executor.crashed
    assert "PKGBUILD" in run.failures["auto/1"]
    assert checkout.fork_branches() == {"auto/2"}
    assert run.saves == 2


def test_existing_branches_are_never_overwritten(checkout: Checkout) -> None:
    for _ in range(3):
        Run(checkout, make_plan("a"))
    assert checkout.fork_branches() == {"auto/x", "auto/x-2", "auto/x-3"}


@pytest.mark.parametrize("handler", ["rebuild", {"handler": "rebuild"}])
def test_configured_handler_is_used(checkout: Checkout, handler: object) -> None:
    Run(checkout, make_plan("a"), handlers={"a": handler})
    assert "pkgrel=2" in checkout.fork_file("auto/x", "a/PKGBUILD")


def group_plan(*items: Candidate, **kwargs: Any) -> PRPlan:
    cfg = {"members": ["snap", "snap2"]}
    return make_plan(*items, handler="git_snapshot", primary="snap2", handler_cfg=cfg, **kwargs)


def snap(name: str) -> Candidate:
    return make_candidate(name, meta={"commit": NEW_SHA})


def test_group_handler_updates_members_and_others_use_their_own(checkout: Checkout) -> None:
    run = Run(checkout, group_plan(snap("snap"), snap("snap2"), make_candidate("a")))
    assert checkout.fork_log("auto/x") == [f"{n}: update to 1.0.1" for n in ("snap2", "snap", "a")]
    assert run.failures == {}


def test_group_handler_failures(checkout: Checkout) -> None:
    # the primary fails, so the handler returns nothing for its sibling
    no_commit = make_candidate("sub", meta={"commit": NEW_SHA})
    broken = group_plan(no_commit, snap("snap"))
    broken.handler_cfg = {"members": ["sub", "snap"], "commit_var": "_other"}
    broken.primary = "sub"
    assert Run(checkout, broken).status == {"sub": "failed"}

    atomic = group_plan(snap("snap"), make_candidate("broken"), atomic=True)
    assert Run(checkout, atomic).status == {"broken": "failed"}
    assert checkout.fork_branches() == set()

    Run(checkout, group_plan(snap("snap"), make_candidate("broken")))
    assert checkout.fork_log("auto/x") == ["snap: update to 1.0.1"]


# gh queries


def test_open_pr_queries(tools: Tools) -> None:
    files = [{"path": "foo/PKGBUILD"}, {"path": "README.md"}]
    tools.add_gh(open_prs=[{"number": 1, "isDraft": True, "files": files}, {"number": 2, "isDraft": False}])
    assert github_ops.count_my_open_prs("up/repo") == 2
    assert github_ops.count_my_open_prs("up/repo", include_drafts=False) == 1
    assert github_ops.list_open_pr_packages("up/repo") == {"foo"}


def test_failing_command_raises_with_its_output(tools: Tools) -> None:
    tools.add("gh", "sys.exit('not logged in')")
    with pytest.raises(RuntimeError, match="`gh pr list` failed: not logged in"):
        github_ops.count_my_open_prs("up/repo")


def test_pr_body_without_pkgbuild_details(checkout: Checkout, tools: Tools) -> None:
    git(checkout.path, "commit", "-q", "--allow-empty", "-m", "x")
    plan = make_plan(Candidate("a", "1", "2", "nvchecker"))
    github_ops.push_and_open_pr(checkout.path, "up/repo", "me/repo", plan, draft=False)
    assert "| `a` | `1` | `2` | ? | `nvchecker` |" in json.dumps(tools.calls("gh"))
