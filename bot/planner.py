from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

from packaging.version import Version

from bot.models import Candidate, PRPlan


def _risk_sort_key(c: Candidate) -> tuple[int, int, str]:
    v_old, v_new = Version(c.old_ver), Version(c.new_ver)
    is_minor = 1 if v_new.minor != v_old.minor else 0
    patches = c.pkg.patch_count if c.pkg else 99
    return (patches, is_minor, c.pkg_dir)


def build_plans(
    candidates: list[Candidate],
    rules: dict[str, Any],
    slots: int,
) -> list[PRPlan]:
    if slots <= 0 or not candidates:
        return []

    limits = rules.get("limits", {})
    repo_name = rules["repo"]["name"]
    batch_size = int(limits.get("batch_size", 6))
    batch_prefixes = list(limits.get("batch_prefixes", []))
    coupled_groups: dict[str, list[str]] = rules.get("coupled_groups", {})

    by_dir = {c.pkg_dir: c for c in candidates}
    used: set[str] = set()
    plans: list[PRPlan] = []
    stamp = datetime.now(UTC).strftime("%Y%m%d")

    # coupled groups always get their own PR (never split into batches)
    for group_name, members in coupled_groups.items():
        if len(plans) >= slots:
            break
        group_items = [by_dir[m] for m in members if m in by_dir]
        if not group_items:
            continue
        used.update(c.pkg_dir for c in group_items)
        summary = ", ".join(
            f"{c.pkg_dir.removeprefix('mingw-w64-')} {c.new_ver}" for c in group_items
        )
        plans.append(
            PRPlan(
                kind="coupled",
                branch=f"auto/{repo_name}-group-{group_name}-{stamp}",
                title=f"{group_name}: update {summary}",
                items=group_items,
            )
        )

    # ecosystem batches (e.g. up to 6 python-* or perl-* packages per PR)
    batch_idx = 1
    for prefix in batch_prefixes:
        if len(plans) >= slots:
            break
        eligible = sorted(
            [
                c
                for c in candidates
                if c.pkg_dir not in used and c.pkg_dir.startswith(prefix)
            ],
            key=_risk_sort_key,
        )
        label = prefix.removeprefix("mingw-w64-").rstrip("-")
        for i in range(0, len(eligible), batch_size):
            if len(plans) >= slots:
                break
            chunk = eligible[i : i + batch_size]
            used.update(c.pkg_dir for c in chunk)
            short_names = [c.pkg_dir.removeprefix(prefix) for c in chunk]
            title = (
                f"{label}: update {len(chunk)} packages ({', '.join(short_names[:3])}"
                + (", ..." if len(short_names) > 3 else "")
                + ")"
            )
            plans.append(
                PRPlan(
                    kind="batch",
                    branch=f"auto/{repo_name}-{label}-batch-{stamp}-{batch_idx}",
                    title=title,
                    items=chunk,
                )
            )
            batch_idx += 1

    # remaining standalone packages
    standalone = sorted(
        [c for c in candidates if c.pkg_dir not in used],
        key=_risk_sort_key,
    )
    for c in standalone:
        if len(plans) >= slots:
            break
        short = c.pkg_dir.removeprefix("mingw-w64-")
        plans.append(
            PRPlan(
                kind="standalone",
                branch=f"auto/{repo_name}-{short}-{c.new_ver}",
                title=f"{short}: update to {c.new_ver}",
                items=[c],
            )
        )

    return plans
