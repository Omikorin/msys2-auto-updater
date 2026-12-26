from __future__ import annotations

import argparse
import json
import logging
import os
import tomllib
from collections import Counter
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from bot import filters, github_ops, pkgbuild, planner, python_compat
from bot.discovery import git_snapshot, msys2_api, nvchecker_gen
from bot.handlers import git_snapshot as _git_snapshot_handler  # noqa: F401
from bot.handlers import github_submodule as _github_submodule_handler  # noqa: F401
from bot.handlers import rebuild as _rebuild_handler  # noqa: F401  # noqa: F401
from bot.handlers import shared_tarball as _shared_tarball_handler  # noqa: F401
from bot.handlers import standard as _standard_handler  # noqa: F401
from bot.handlers.base import get_group_handler, get_handler
from bot.models import Candidate, PRPlan, SkippedItem

_NOISY_SKIP_BUCKETS = frozenset(
    {
        "already_attempted",
        "not_newer",
        "prerelease",
        "non_pep440_version",
    }
)

logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
log = logging.getLogger("bot.main")


def _load_json(path: Path) -> dict[str, Any]:
    if not path.is_file():
        return {}
    return json.loads(path.read_text(encoding="utf-8"))


def _save_json(path: Path, data: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, indent=2, sort_keys=True) + "\n", encoding="utf-8")


def _md_cell(val: str) -> str:
    return val.replace("|", "\\|").replace("\n", " ")


def _append_skipped_summary(
    lines: list[str],
    skipped: list[SkippedItem],
    *,
    dry_run: bool,
) -> None:
    if not skipped:
        return

    counts = Counter(s.reason.split(":", 1)[0] for s in skipped)
    lines.extend(
        [
            "",
            "### Skipped Summary",
            "",
            "| Reason | Count |",
            "|---|---|",
        ]
    )
    for reason, count in sorted(counts.items(), key=lambda kv: (-kv[1], kv[0])):
        lines.append(f"| `{_md_cell(reason)}` | {count} |")

    # keep actionable reasons (ignored, hold, ahead_of, constraint_missing,
    # lockstep_*, pinned_commit_var, etc.) ahead of noisy buckets if truncated
    ordered = sorted(
        skipped,
        key=lambda s: (
            1 if s.reason.split(":", 1)[0] in _NOISY_SKIP_BUCKETS else 0,
            s.reason,
            s.pkg_dir,
        ),
    )
    max_rows = 500 if dry_run else 150
    shown = ordered[:max_rows]
    omitted = len(ordered) - len(shown)

    lines.extend(
        [
            "",
            "<details>",
            f"<summary>Skipped package details ({len(skipped)})</summary>",
            "",  # blank line required for GitHub to render the table inside <details>
            "| Package | Old | New | Source | Reason |",
            "|---|---|---|---|---|",
        ]
    )
    for s in shown:
        lines.append(
            f"| `{_md_cell(s.pkg_dir)}` "
            f"| `{_md_cell(s.old_ver)}` "
            f"| `{_md_cell(s.new_ver)}` "
            f"| `{_md_cell(s.source)}` "
            f"| `{_md_cell(s.reason)}` |"
        )
    if omitted > 0:
        lines.append("")
        lines.append(
            f"_…and {omitted} more skipped packages omitted to keep the summary compact._"
        )
    lines.append("</details>")


def _write_summary(
    repo_name: str,
    dry_run: bool,
    open_prs: int,
    slots: int,
    plans: list[PRPlan],
    opened_urls: list[tuple[PRPlan, str]],
    skipped: list[SkippedItem],
    failures: list[tuple[str, str]],
) -> None:
    suffix = " (DRY RUN)" if dry_run else ""
    lines = [
        f"## `{repo_name}` update run{suffix}",
        f"- Open PRs by me: **{open_prs}** | Available slots: **{slots}** | Planned PRs: **{len(plans)}**",
        "",
    ]

    if opened_urls:
        lines += ["### Opened PRs", ""]
        for plan, url in opened_urls:
            lines.append(f"- **{plan.title}** — {url}")
        lines.append("")
    elif plans:
        lines += ["### Planned PRs", ""]
        for plan in plans:
            pkgs = ", ".join(
                f"`{c.pkg_dir}` ({'rebuild (pkgrel+1)' if c.is_rebuild else f'{c.old_ver} -> {c.new_ver}'}, {c.source})"
                for c in plan.items
            )
            lines.append(f"- **{plan.kind}** `{plan.title}`: {pkgs}")
        lines.append("")

    if failures:
        lines += ["### Update Failures", ""]
        for pkg_dir, msg in failures:
            lines.append(f"- `{pkg_dir}`: {msg}")
        lines.append("")

    if skipped:
        _append_skipped_summary(lines, skipped, dry_run=dry_run)
        lines.append("")

    summary_file = os.environ.get("GITHUB_STEP_SUMMARY")
    text = "\n".join(lines) + "\n"
    if summary_file:
        with Path(summary_file).open("a", encoding="utf-8") as fh:
            fh.write(text)
    else:
        print(text)


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--repo", type=Path, required=True)
    ap.add_argument("--rules", type=Path, required=True)
    ap.add_argument("--state", type=Path, required=True)
    ap.add_argument(
        "--overrides", type=Path, default=Path("repos/nvchecker-overrides.toml")
    )
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--max-prs", type=int, default=None)
    ap.add_argument(
        "--new-prs",
        type=int,
        default=None,
        help="Open up to N new PRs regardless of current open PR count or max_open_prs",
    )
    args = ap.parse_args()

    rules = tomllib.loads(args.rules.read_text(encoding="utf-8"))
    repo_cfg = rules["repo"]
    limits = rules["limits"]
    disc_cfg = rules.get("discovery", {})

    upstream = repo_cfg["upstream"]
    fork = repo_cfg["fork"]
    max_open = args.max_prs if args.max_prs is not None else int(limits["max_open_prs"])

    count_drafts = bool(limits.get("count_drafts", True))
    open_prs = github_ops.count_my_open_prs(upstream, include_drafts=count_drafts)
    if args.new_prs is not None:
        slots = max(0, args.new_prs)
        log.info(
            "Forcing up to %d new PRs on %s (currently %d open; cap %d bypassed)",
            slots,
            upstream,
            open_prs,
            max_open,
        )
    else:
        slots = max(0, max_open - open_prs)
        log.info(
            "Open PRs on %s: %d / %d (slots=%d)", upstream, open_prs, max_open, slots
        )

    if slots == 0 and not args.dry_run:
        _write_summary(repo_cfg["name"], False, open_prs, 0, [], [], [], [])
        return

    pkgs = pkgbuild.scan_repo(args.repo)
    open_pr_pkgs = github_ops.list_open_pr_packages(upstream)
    attempted = _load_json(args.state)

    # discovery pipeline
    candidates_by_dir: dict[str, Candidate] = {}
    providers = disc_cfg.get("providers", ["msys2_api"])
    snapshot_members = git_snapshot.get_snapshot_members(rules)

    if "msys2_api" in providers:
        for c in msys2_api.discover(pkgs, repo_cfg):
            if c.pkg_dir not in snapshot_members:
                candidates_by_dir[c.pkg_dir] = c

    if "nvchecker" in providers:
        ignored_dirs = {
            d for d in pkgs if filters.is_ignored(d, rules)
        } | snapshot_members
        nv_cands = nvchecker_gen.discover(
            pkgs=pkgs,
            overrides_path=args.overrides,
            already_found=set(candidates_by_dir.keys()),
            scope=disc_cfg.get("nvchecker_scope", "missing"),
            ignored_dirs=ignored_dirs,
        )
        for c in nv_cands:
            candidates_by_dir.setdefault(c.pkg_dir, c)

    for c in git_snapshot.discover(pkgs, rules):
        candidates_by_dir[c.pkg_dir] = c

    dir_prefix = repo_cfg.get("dir_prefix", "")

    kept, skipped = filters.filter_candidates(
        list(candidates_by_dir.values()), rules, attempted, open_pr_pkgs
    )
    kept, py_skipped, inferred_reqs = python_compat.check_repo_python_compat(
        kept, pkgs=pkgs, dir_prefix=dir_prefix
    )
    skipped.extend(py_skipped)

    effective_slots = (
        slots if args.new_prs is not None else (max_open if args.dry_run else slots)
    )
    plans, plan_skipped = planner.build_plans(
        kept,
        rules,
        effective_slots,
        pkgs=pkgs,
        open_pr_pkgs=open_pr_pkgs,
        inferred_reqs=inferred_reqs,
    )
    skipped.extend(plan_skipped)

    opened_urls: list[tuple[PRPlan, str]] = []
    failures: list[tuple[str, str]] = []
    now = datetime.now(UTC).isoformat()
    extra_env = repo_cfg.get("env", {})
    handler_map = rules.get("handlers", {})

    if not args.dry_run:
        for plan in plans:
            github_ops.checkout_clean_branch(args.repo, plan.branch)
            succeeded: list[Candidate] = []
            aborted = False

            if plan.handler:
                non_rebuilds = [c for c in plan.items if not c.is_rebuild]
                rebuilds = [c for c in plan.items if c.is_rebuild]
                group_plan = replace(plan, items=non_rebuilds)
                group_results = get_group_handler(plan.handler).apply_plan(
                    args.repo, group_plan, extra_env
                )
                # Keep primary-first ordering from group handler, followed by rebuilds
                plan.items = [*group_plan.items, *rebuilds]

                if rebuilds and all(r.ok for r in group_results.values()):
                    rebuild_handler = get_handler("rebuild")
                    for item in rebuilds:
                        group_results[item.pkg_dir] = rebuild_handler.apply(
                            args.repo / item.pkg_dir,
                            item.old_ver,
                            item.new_ver,
                            extra_env,
                            pkgs=pkgs,
                            dir_prefix=dir_prefix,
                        )

                for item in plan.items:
                    res = group_results.get(item.pkg_dir)
                    if res is None:
                        aborted = True
                        break
                    if res.ok:
                        succeeded.append(item)
                    else:
                        github_ops.revert_pkg(args.repo, item.pkg_dir)
                        failures.append((item.pkg_dir, res.message))
                        if not item.is_rebuild:
                            attempted[item.pkg_dir] = {
                                "version": item.new_ver,
                                "status": "failed",
                                "reason": res.message,
                                "at": now,
                            }
                        if plan.atomic:
                            aborted = True
                            break
            else:
                for item in plan.items:
                    raw_handler = handler_map.get(item.pkg_dir, "standard")
                    if item.is_rebuild:
                        handler_name = "rebuild"
                        handler_cfg = None
                    elif isinstance(raw_handler, dict):
                        handler_name = str(raw_handler["handler"])
                        handler_cfg = raw_handler
                    else:
                        handler_name = str(raw_handler)
                        handler_cfg = None

                    res = get_handler(handler_name).apply(
                        args.repo / item.pkg_dir,
                        item.old_ver,
                        item.new_ver,
                        extra_env,
                        pkgs=pkgs,
                        dir_prefix=dir_prefix,
                        config=handler_cfg,
                    )
                    if res.ok:
                        succeeded.append(item)
                    else:
                        github_ops.revert_pkg(args.repo, item.pkg_dir)
                        failures.append((item.pkg_dir, res.message))
                        if not item.is_rebuild:
                            attempted[item.pkg_dir] = {
                                "version": item.new_ver,
                                "status": "failed",
                                "reason": res.message,
                                "at": now,
                            }
                        if plan.atomic:
                            aborted = True
                            break

            if aborted or not succeeded:
                continue

            # drop any surviving package whose directional partner failed (do NOT mark it failed)
            if plan.required_pairs:
                while True:
                    ok_dirs = {c.pkg_dir for c in succeeded}
                    invalid = [
                        c
                        for c in succeeded
                        if not plan.required_pairs.get(c.pkg_dir, set()).issubset(
                            ok_dirs
                        )
                    ]
                    if not invalid:
                        break
                    for c in invalid:
                        github_ops.revert_pkg(args.repo, c.pkg_dir)
                        succeeded.remove(c)
                        failures.append(
                            (c.pkg_dir, "reverted because required partner failed")
                        )

            if not succeeded:
                continue

            for item in succeeded:
                github_ops.commit_pkg(
                    args.repo,
                    item.pkg_dir,
                    item.new_ver,
                    is_rebuild=item.is_rebuild,
                    rebuild_for=item.rebuild_for,
                )
                if not item.is_rebuild:
                    attempted[item.pkg_dir] = {
                        "version": item.new_ver,
                        "status": "opened",
                        "at": now,
                    }

            plan.items = succeeded
            url = github_ops.push_and_open_pr(
                args.repo,
                upstream=upstream,
                fork=fork,
                plan=plan,
                draft=bool(limits.get("open_as_draft", True)),
            )
            opened_urls.append((plan, url))

        _save_json(args.state, attempted)

    _write_summary(
        repo_cfg["name"],
        args.dry_run,
        open_prs,
        slots,
        plans,
        opened_urls,
        skipped,
        failures,
    )


if __name__ == "__main__":
    main()
