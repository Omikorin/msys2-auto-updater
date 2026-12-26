"""Applies PR plans to the target checkout and opens the pull requests."""

from __future__ import annotations

import logging
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from bot import github_ops
from bot.handlers.base import get_group_handler, get_handler
from bot.models import Candidate, PkgInfo, PRPlan, UpdateResult

log = logging.getLogger(__name__)


@dataclass
class PlanExecutor:
    repo_path: Path
    rules: dict[str, Any]
    pkgs: dict[str, PkgInfo]
    attempted: dict[str, Any]  # updated in place
    save_state: Callable[[], None]

    opened: list[tuple[PRPlan, str]] = field(default_factory=list)
    failures: list[tuple[str, str]] = field(default_factory=list)
    crashed: bool = False

    def __post_init__(self) -> None:
        repo_cfg = self.rules["repo"]
        self.upstream: str = repo_cfg["upstream"]
        self.fork: str = repo_cfg["fork"]
        self.extra_env: dict[str, str] = repo_cfg.get("env", {})
        self.dir_prefix: str = repo_cfg.get("dir_prefix", "")
        self.draft = bool(self.rules["limits"].get("open_as_draft", True))
        self.now = datetime.now(UTC).isoformat()

    def run(self, plans: list[PRPlan]) -> None:
        for plan in plans:
            # one broken plan must not lose the state of PRs that are already open
            try:
                self._execute(plan)
            except Exception as exc:
                log.exception("Plan %s failed", plan.branch)
                self.crashed = True
                self.failures.append((plan.branch, " | ".join(str(exc).splitlines())))
            self.save_state()

    def _execute(self, plan: PRPlan) -> None:
        github_ops.checkout_clean_branch(self.repo_path, plan.branch)

        succeeded = self._apply_group(plan) if plan.handler else self._apply_items(plan)
        succeeded = self._drop_unpaired(plan, succeeded)
        if not succeeded:
            return

        for item in succeeded:
            github_ops.commit_pkg(
                self.repo_path,
                item.pkg_dir,
                item.new_ver,
                is_rebuild=item.is_rebuild,
                rebuild_for=item.rebuild_for,
            )

        plan.items = succeeded
        url = github_ops.push_and_open_pr(
            self.repo_path,
            upstream=self.upstream,
            fork=self.fork,
            plan=plan,
            draft=self.draft,
        )
        self.opened.append((plan, url))
        for item in succeeded:
            if not item.is_rebuild:
                self._record(item, "opened")

    def _apply_group(self, plan: PRPlan) -> list[Candidate]:
        """Run the plan's group handler; returns the items to commit ([] = abort)."""
        assert plan.handler is not None
        members = set(plan.handler_cfg.get("members", []))
        grouped = [c for c in plan.items if c.pkg_dir in members and not c.is_rebuild]
        # rebuilds and packages attached from outside the group use their own handler
        others = [c for c in plan.items if c.pkg_dir not in members or c.is_rebuild]
        group_plan = replace(plan, items=grouped)
        results = get_group_handler(plan.handler).apply_plan(
            self.repo_path, group_plan, self.extra_env
        )
        # Keep primary-first ordering from group handler, followed by the others
        plan.items = [*group_plan.items, *others]

        if all(r.ok for r in results.values()):
            for item in others:
                results[item.pkg_dir] = self._apply_one(item)

        succeeded: list[Candidate] = []
        for item in plan.items:
            res = results.get(item.pkg_dir)
            if res is None:
                return []
            if res.ok:
                succeeded.append(item)
                continue
            self._record_failure(item, res)
            if plan.atomic:
                return []
        return succeeded

    def _apply_items(self, plan: PRPlan) -> list[Candidate]:
        """Run per-package handlers; returns the items to commit ([] = abort)."""
        succeeded: list[Candidate] = []
        for item in plan.items:
            res = self._apply_one(item)
            if res.ok:
                succeeded.append(item)
                continue
            self._record_failure(item, res)
            if plan.atomic:
                return []
        return succeeded

    def _apply_one(self, item: Candidate) -> UpdateResult:
        name, config = self._handler_for(item)
        return get_handler(name).apply(
            self.repo_path / item.pkg_dir,
            item.old_ver,
            item.new_ver,
            self.extra_env,
            pkgs=self.pkgs,
            dir_prefix=self.dir_prefix,
            config=config,
        )

    def _handler_for(self, item: Candidate) -> tuple[str, dict[str, Any] | None]:
        if item.is_rebuild:
            return "rebuild", None
        raw = self.rules.get("handlers", {}).get(item.pkg_dir, "standard")
        if isinstance(raw, dict):
            return str(raw["handler"]), raw
        return str(raw), None

    def _drop_unpaired(
        self, plan: PRPlan, succeeded: list[Candidate]
    ) -> list[Candidate]:
        """Revert packages whose required partner failed (without marking them failed)."""
        while True:
            ok_dirs = {c.pkg_dir for c in succeeded}
            unpaired = [
                c
                for c in succeeded
                if plan.required_pairs.get(c.pkg_dir, set()) - ok_dirs
            ]
            if not unpaired:
                return succeeded
            for c in unpaired:
                github_ops.revert_pkg(self.repo_path, c.pkg_dir)
                self.failures.append(
                    (c.pkg_dir, "reverted because required partner failed")
                )
            succeeded = [c for c in succeeded if c not in unpaired]

    def _record_failure(self, item: Candidate, res: UpdateResult) -> None:
        github_ops.revert_pkg(self.repo_path, item.pkg_dir)
        self.failures.append((item.pkg_dir, res.message))
        if not item.is_rebuild:
            self._record(item, "failed", reason=res.message)

    def _record(self, item: Candidate, status: str, **extra: str) -> None:
        self.attempted[item.pkg_dir] = {
            "version": item.new_ver,
            "status": status,
            "at": self.now,
            **extra,
        }
