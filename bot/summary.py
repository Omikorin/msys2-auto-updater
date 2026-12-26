"""Markdown run summary for the GitHub Actions job page."""

from __future__ import annotations

import os
from collections import Counter
from pathlib import Path

from bot.models import PRPlan, SkippedItem

_NOISY_SKIP_BUCKETS = frozenset(
    {
        "already_attempted",
        "not_newer",
        "prerelease",
        "non_pep440_version",
        "computed_pkgver",
    }
)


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
        lines.extend(
            [
                "",
                f"_…and {omitted} more skipped packages omitted to keep the summary compact._",
            ]
        )
    lines.append("</details>")


def write_summary(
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
