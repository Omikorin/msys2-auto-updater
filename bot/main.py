from __future__ import annotations

import argparse
import json
import logging
from pathlib import Path
from typing import Any

from bot import filters, github_ops, pkgbuild, planner, python_compat, selection
from bot.config import load_repo_config
from bot.discovery import git_revision, git_snapshot, msys2_api, nvchecker_gen
from bot.executor import PlanExecutor
from bot.models import Candidate, PkgInfo
from bot.summary import write_summary
from bot.versions import GIT_REVISION_RE, get_version_rules

logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
log = logging.getLogger("bot.main")


def _load_json(path: Path) -> dict[str, Any]:
    if not path.is_file():
        return {}
    return json.loads(path.read_text(encoding="utf-8"))


def _save_json(path: Path, data: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, indent=2, sort_keys=True) + "\n", encoding="utf-8")


def _parse_args() -> argparse.Namespace:
    ap = argparse.ArgumentParser()
    ap.add_argument("--repo", type=Path, required=True)
    ap.add_argument("--rules", type=Path, required=True)
    ap.add_argument("--state", type=Path, required=True)
    ap.add_argument("--overrides", type=Path, default=Path("repos/nvchecker-overrides.toml"))
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--max-prs", type=int, default=None)
    ap.add_argument(
        "--new-prs",
        type=int,
        default=None,
        help="Open up to N new PRs regardless of current open PR count or max_open_prs",
    )
    ap.add_argument(
        "--packages",
        type=selection.parse_names,
        default=[],
        metavar="NAME[,NAME...]",
        help="Update only these packages, even if they are on hold, ignored or were tried before. "
        "Names that belong to another repo are reported and skipped",
    )
    return ap.parse_args()


def _compute_slots(upstream: str, open_prs: int, max_open: int, new_prs: int | None) -> int:
    if new_prs is not None:
        slots = max(0, new_prs)
        log.info(
            "Forcing up to %d new PRs on %s (currently %d open; cap %d bypassed)",
            slots,
            upstream,
            open_prs,
            max_open,
        )
        return slots

    slots = max(0, max_open - open_prs)
    log.info("Open PRs on %s: %d / %d (slots=%d)", upstream, open_prs, max_open, slots)
    return slots


def _discover(pkgs: dict[str, PkgInfo], rules: dict[str, Any], overrides_path: Path) -> list[Candidate]:
    """Run every configured provider.

    A package may be returned once per provider; keep_newest picks one after filtering.
    """
    disc_cfg = rules.get("discovery", {})
    providers = disc_cfg.get("providers", ["msys2_api"])
    ignored_dirs = {d for d in pkgs if filters.is_ignored(d, rules)}
    snapshot_members = git_snapshot.get_snapshot_members(rules)
    # release tags say nothing about packages that follow a branch
    revision_dirs = {d for d, p in pkgs.items() if GIT_REVISION_RE.fullmatch(p.pkgver)} - snapshot_members
    follows_git = snapshot_members | revision_dirs
    found: list[Candidate] = []

    if "msys2_api" in providers:
        found += [c for c in msys2_api.discover(pkgs, rules["repo"]) if c.pkg_dir not in follows_git]

    if "nvchecker" in providers:
        found += nvchecker_gen.discover(
            pkgs=pkgs,
            overrides_path=overrides_path,
            # versions the PKGBUILD cannot express may just be spelled differently by nvchecker
            already_found={c.pkg_dir for c in found if c.pkg and pkgbuild.derive_pkg_version(c.pkg, c.upstream_ver)},
            scope=disc_cfg.get("nvchecker_scope", "missing"),
            ignored_dirs=ignored_dirs | follows_git,
            version_rules=get_version_rules(rules),
        )

    if "git_revision" in providers:
        skip_dirs = ignored_dirs | rules.get("hold", {}).keys()
        found += git_revision.discover(
            [pkgs[d] for d in sorted(revision_dirs - skip_dirs)],
            min_days=int(rules["limits"].get("git_min_days", filters.GIT_MIN_DAYS)),
        )

    return [*found, *git_snapshot.discover(pkgs, rules)]


def main() -> None:
    args = _parse_args()

    rules = load_repo_config(args.rules)
    repo_cfg = rules["repo"]
    limits = rules["limits"]
    upstream = repo_cfg["upstream"]

    max_open = args.max_prs if args.max_prs is not None else int(limits["max_open_prs"])
    open_prs = github_ops.count_my_open_prs(upstream, include_drafts=bool(limits.get("count_drafts", True)))
    names: list[str] = args.packages
    new_prs = args.new_prs
    if names and new_prs is None and args.max_prs is None:
        new_prs = len(names)
    slots = _compute_slots(upstream, open_prs, max_open, new_prs)

    if slots == 0 and not args.dry_run:
        write_summary(repo_cfg["name"], False, open_prs, 0, [], [], [], [])
        return

    pkgs = pkgbuild.scan_repo(args.repo)
    open_pr_pkgs = github_ops.list_open_pr_packages(upstream)
    attempted = _load_json(args.state)
    past_attempts, in_scope = attempted, pkgs
    if names:
        scope = selection.with_partners(names, rules, pkgs)
        rules = selection.relax_rules(rules, names, scope, pkgs)
        past_attempts, in_scope = {}, {name: pkgs[name] for name in sorted(scope)}

    candidates = _discover(in_scope, rules, args.overrides)
    kept, skipped = filters.filter_candidates(candidates, rules, past_attempts, open_pr_pkgs)
    kept, skipped = filters.keep_newest(kept, skipped)
    kept, lockstep_skipped = filters.propagate_lockstep(kept, rules, past_attempts, open_pr_pkgs, pkgs)
    reported = {(s.pkg_dir, s.new_ver) for s in skipped}
    skipped.extend(s for s in lockstep_skipped if (s.pkg_dir, s.new_ver) not in reported)
    kept, py_skipped, inferred_reqs = python_compat.check_repo_python_compat(
        kept, pkgs=pkgs, dir_prefix=repo_cfg.get("dir_prefix", "")
    )
    skipped.extend(py_skipped)
    skipped.extend(selection.report_missing(names, [*candidates, *kept], pkgs))

    # a dry run previews a full set of PRs regardless of how many are already open
    plan_slots = max_open if args.dry_run and new_prs is None else slots
    plans, plan_skipped = planner.build_plans(
        kept,
        rules,
        len(kept) if names else plan_slots,
        pkgs=pkgs,
        open_pr_pkgs=open_pr_pkgs,
        inferred_reqs=inferred_reqs,
    )
    skipped.extend(plan_skipped)
    if names:
        # a partner is only updated together with a package that was asked for
        plans = [plan for plan in plans if any(c.pkg_dir in names for c in plan.items)][:plan_slots]

    executor = PlanExecutor(
        args.repo,
        rules,
        pkgs,
        attempted,
        save_state=lambda: _save_json(args.state, attempted),
    )
    if not args.dry_run:
        executor.run(plans)

    write_summary(
        repo_cfg["name"],
        args.dry_run,
        open_prs,
        slots,
        plans,
        executor.opened,
        skipped,
        executor.failures,
    )
    if executor.crashed:
        raise SystemExit(1)


if __name__ == "__main__":
    main()
