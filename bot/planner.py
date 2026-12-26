from __future__ import annotations

from collections import defaultdict
from datetime import UTC, datetime
from typing import Any

from packaging.version import InvalidVersion, Version

from bot import filters
from bot.models import Candidate, PkgInfo, PRPlan, SkippedItem

_BUMP_RANK = {"any": 1, "patch": 1, "minor": 2, "major": 3}


def _bump_rank(old_ver: str, new_ver: str) -> int:
    v_old, v_new = Version(old_ver), Version(new_ver)
    if v_new.major != v_old.major:
        return 3
    if v_new.minor != v_old.minor:
        return 2
    return 1


def _risk_sort_key(c: Candidate) -> tuple[int, int, str]:
    v_old, v_new = Version(c.old_ver), Version(c.new_ver)
    is_minor = 1 if v_new.minor != v_old.minor else 0
    patches = c.pkg.patch_count if c.pkg else 99
    return (patches, is_minor, c.pkg_dir)


def _apply_constraints(
    candidates: list[Candidate],
    rules: dict[str, Any],
    pkgs: dict[str, PkgInfo],
    inferred_reqs: dict[str, set[str]] | None = None,
) -> tuple[list[Candidate], list[SkippedItem], dict[str, set[str]]]:
    """Filter out candidates whose version-ceiling, directional, or inferred constraints are unmet.

    Returns (remaining_candidates, newly_skipped, active_required_pairs).
    """
    constraints = rules.get("constraints", [])
    inferred = inferred_reqs or {}
    by_dir = {c.pkg_dir: c for c in candidates}
    skipped: list[SkippedItem] = []

    # version-ceiling rules (`not_ahead_of = "<ref_pkg>"`) checked against repo master
    for rule in constraints:
        ref_dir = rule.get("not_ahead_of")
        if not ref_dir:
            continue
        targets = list(rule.get("packages", []))
        if "package" in rule:
            targets.append(rule["package"])
        why = rule.get("reason", "")
        ref_pkg = pkgs.get(ref_dir)

        for pkg_dir in targets:
            cand = by_dir.get(pkg_dir)
            if cand is None:
                continue
            if ref_pkg is None:
                detail = f"constraint_missing:{ref_dir}"
                reason = f"{detail} ({why})" if why else detail
                by_dir.pop(pkg_dir)
                skipped.append(
                    SkippedItem(
                        cand.pkg_dir, cand.old_ver, cand.new_ver, cand.source, reason
                    )
                )
                continue
            try:
                if Version(cand.new_ver) > Version(ref_pkg.pkgver):
                    detail = f"ahead_of:{ref_dir}({ref_pkg.pkgver})"
                    reason = f"{detail} ({why})" if why else detail
                    by_dir.pop(pkg_dir)
                    skipped.append(
                        SkippedItem(
                            cand.pkg_dir,
                            cand.old_ver,
                            cand.new_ver,
                            cand.source,
                            reason,
                        )
                    )
            except InvalidVersion:
                detail = f"ahead_of_unparseable:{ref_dir}({ref_pkg.pkgver})"
                reason = f"{detail} ({why})" if why else detail
                by_dir.pop(pkg_dir)
                skipped.append(
                    SkippedItem(
                        cand.pkg_dir, cand.old_ver, cand.new_ver, cand.source, reason
                    )
                )

    # directional `requires` + auto-inferred Python dep/revdep pairs
    while True:
        active_reqs: dict[str, set[str]] = defaultdict(set)
        to_drop: dict[str, str] = {}

        # manual [[constraints]] from rules.toml
        for rule in constraints:
            raw_reqs = rule.get("requires")
            if not raw_reqs:
                continue
            reqs = [raw_reqs] if isinstance(raw_reqs, str) else list(raw_reqs)
            targets = list(rule.get("packages", []))
            if "package" in rule:
                targets.append(rule["package"])
            threshold = _BUMP_RANK.get(rule.get("when", "any"), 1)
            why = rule.get("reason", "")

            for pkg_dir in targets:
                cand = by_dir.get(pkg_dir)
                if cand is None or pkg_dir in to_drop:
                    continue
                if _bump_rank(cand.old_ver, cand.new_ver) < threshold:
                    continue

                missing = [r for r in reqs if r not in by_dir]
                if missing:
                    detail = f"constraint_missing:{','.join(missing)}"
                    to_drop[pkg_dir] = f"{detail} ({why})" if why else detail
                else:
                    active_reqs[pkg_dir].update(reqs)

        # auto-inferred Python dep/revdep pairs from python_compat
        for pkg_dir, reqs in inferred.items():
            if pkg_dir not in by_dir or pkg_dir in to_drop:
                continue
            missing = sorted(r for r in reqs if r not in by_dir)
            if missing:
                to_drop[pkg_dir] = f"inferred_dep_dropped:{','.join(missing)}"
            else:
                active_reqs[pkg_dir].update(reqs)

        if not to_drop:
            return list(by_dir.values()), skipped, dict(active_reqs)

        for pkg_dir, reason in to_drop.items():
            c = by_dir.pop(pkg_dir)
            skipped.append(
                SkippedItem(c.pkg_dir, c.old_ver, c.new_ver, c.source, reason)
            )


def _resolve_rebuilds(
    candidates: list[Candidate],
    rules: dict[str, Any],
    pkgs: dict[str, PkgInfo],
    open_pr_pkgs: set[str],
) -> tuple[list[Candidate], list[SkippedItem], dict[str, list[str]]]:
    """Check [[rebuilds]] triggers and block any whose target has an open PR."""
    rebuild_rules = rules.get("rebuilds", [])
    by_dir = {c.pkg_dir: c for c in candidates}
    skipped: list[SkippedItem] = []
    active_rebuilds: dict[str, list[str]] = defaultdict(list)

    for rule in rebuild_rules:
        pkg_dir = rule["package"]
        cand = by_dir.get(pkg_dir)
        if cand is None:
            continue
        threshold = _BUMP_RANK.get(rule.get("when", "major"), 3)
        if _bump_rank(cand.old_ver, cand.new_ver) < threshold:
            continue

        targets: list[str] = list(rule.get("rebuild", []))
        blocked: str | None = None
        for t in targets:
            if t in open_pr_pkgs:
                blocked = f"rebuild_target_open_pr:{t}"
                break
            if t not in pkgs:
                blocked = f"rebuild_target_missing:{t}"
                break

        if blocked:
            c = by_dir.pop(pkg_dir)
            skipped.append(
                SkippedItem(c.pkg_dir, c.old_ver, c.new_ver, c.source, blocked)
            )
        else:
            for t in targets:
                if t not in active_rebuilds[pkg_dir]:
                    active_rebuilds[pkg_dir].append(t)

    return list(by_dir.values()), skipped, dict(active_rebuilds)


def _collect_connected_component(
    seed: str,
    pool: set[str],
    edges: dict[str, set[str]],
) -> list[str]:
    visited: set[str] = set()
    stack = [seed]
    while stack:
        node = stack.pop()
        if node in visited or node not in pool:
            continue
        visited.add(node)
        stack.extend(edges.get(node, ()))
    return sorted(visited)


def build_plans(
    candidates: list[Candidate],
    rules: dict[str, Any],
    slots: int,
    pkgs: dict[str, PkgInfo],
    open_pr_pkgs: set[str],
    inferred_reqs: dict[str, set[str]] | None = None,
) -> tuple[list[PRPlan], list[SkippedItem]]:
    if slots <= 0 or not candidates:
        return [], []

    limits = rules.get("limits", {})
    holds = rules.get("hold", {})
    repo_name = rules["repo"]["name"]
    batch_size = int(limits.get("batch_size", 6))
    batch_prefixes = list(limits.get("batch_prefixes", []))
    groups: dict[str, dict[str, Any]] = rules.get("groups", {})

    # enforce directional, version-ceiling, and PyPI-inferred constraints first
    candidates, constraint_skipped, active_reqs = _apply_constraints(
        candidates, rules, pkgs=pkgs, inferred_reqs=inferred_reqs
    )
    candidates, rebuild_skipped, active_rebuilds = _resolve_rebuilds(
        candidates, rules, pkgs=pkgs, open_pr_pkgs=open_pr_pkgs
    )
    constraint_skipped.extend(rebuild_skipped)
    constraint_blocked = {s.pkg_dir for s in constraint_skipped}

    by_dir = {c.pkg_dir: c for c in candidates}
    used: set[str] = set()
    plans: list[PRPlan] = []
    stamp = datetime.now(UTC).strftime("%Y%m%d")

    # lockstep groups (atomic, same target version, never split)
    for group_name, gcfg in groups.items():
        if gcfg.get("mode") != "lockstep":
            continue
        members: list[str] = list(gcfg.get("members", []))
        present = [by_dir[m] for m in members if m in by_dir]
        if not present:
            continue

        # every member is reserved by this lockstep group even if we end up skipping it
        used.update(m for m in members if m in by_dir)

        target_vers = {c.new_ver for c in present}
        if len(target_vers) != 1:
            for c in present:
                constraint_skipped.append(
                    SkippedItem(
                        c.pkg_dir,
                        c.old_ver,
                        c.new_ver,
                        c.source,
                        f"lockstep_version_mismatch:{group_name}",
                    )
                )
            continue

        target_ver = next(iter(target_vers))
        ref_cand = next((c for c in present if c.meta), present[0])
        propagate = bool(gcfg.get("propagate_version", False))
        blocked_reason: str | None = None
        lockstep_items: list[Candidate] = []

        for m in members:
            if m in open_pr_pkgs:
                blocked_reason = f"lockstep_open_pr:{m}"
                break
            if m in holds or m in constraint_blocked or filters.is_ignored(m, rules):
                blocked_reason = f"lockstep_blocked:{m}"
                break
            if m in by_dir:
                lockstep_items.append(by_dir[m])
                continue
            pkg = pkgs.get(m)
            if pkg is None:
                blocked_reason = f"lockstep_missing_dir:{m}"
                break
            if pkg.pkgver == target_ver:
                continue  # already up to date on master
            if propagate:
                lockstep_items.append(
                    Candidate(
                        pkg_dir=m,
                        old_ver=pkg.pkgver,
                        new_ver=target_ver,
                        source=f"lockstep:{group_name}",
                        pkg=pkg,
                        meta=dict(ref_cand.meta),
                    )
                )
            else:
                blocked_reason = f"lockstep_incomplete:{m}"
                break

        if blocked_reason:
            for c in present:
                constraint_skipped.append(
                    SkippedItem(
                        c.pkg_dir, c.old_ver, c.new_ver, c.source, blocked_reason
                    )
                )
            continue

        if len(plans) < slots and lockstep_items:
            plans.append(
                PRPlan(
                    kind="lockstep",
                    branch=f"auto/{repo_name}-{group_name}-{target_ver}",
                    title=f"{group_name}: update {len(lockstep_items)} packages to {target_ver}",
                    items=lockstep_items,
                    atomic=True,
                    handler=gcfg.get("handler"),
                    primary=gcfg.get("primary"),
                    handler_cfg=dict(gcfg),
                )
            )

    # build undirected adjacency for active directional requirements so required pairs
    # always land in the same PR (even if no explicit [groups.*] entry exists).
    req_graph: dict[str, set[str]] = defaultdict(set)
    for src, targets in active_reqs.items():
        for dst in targets:
            req_graph[src].add(dst)
            req_graph[dst].add(src)

    def _plan_reqs(item_dirs: set[str]) -> dict[str, set[str]]:
        return {k: set(v) for k, v in active_reqs.items() if k in item_dirs}

    # soft groups (bundle when 2+ members are outdated; singletons fall through)
    for group_name, gcfg in groups.items():
        if len(plans) >= slots:
            break
        if gcfg.get("mode", "soft") != "soft":
            continue
        members = [m for m in gcfg.get("members", []) if m in by_dir and m not in used]
        if len(members) < 2:
            continue

        # pull in any transitively required partner outside the group
        pool = set(by_dir.keys()) - used
        expanded: set[str] = set()
        for m in members:
            expanded.update(_collect_connected_component(m, pool, req_graph))

        member_order = {m: i for i, m in enumerate(gcfg.get("members", []))}
        ordered = sorted(expanded, key=lambda m: (member_order.get(m, 999), m))
        group_items = [by_dir[m] for m in ordered]
        used.update(expanded)
        summary = ", ".join(
            f"{c.pkg_dir.removeprefix('mingw-w64-')} {c.new_ver}" for c in group_items
        )
        plans.append(
            PRPlan(
                kind="group",
                branch=f"auto/{repo_name}-group-{group_name}-{stamp}",
                title=f"{group_name}: update {summary}",
                items=group_items,
                atomic=False,
                required_pairs=_plan_reqs(expanded),
            )
        )

    # any remaining active constraint clusters not already covered by a soft group
    for src in sorted(active_reqs):
        if len(plans) >= slots:
            break
        if src in used or src not in by_dir:
            continue
        pool = set(by_dir.keys()) - used
        cluster = _collect_connected_component(src, pool, req_graph)
        if len(cluster) < 2:
            continue
        cluster_set = set(cluster)
        used.update(cluster_set)
        items = [by_dir[m] for m in cluster]
        summary = ", ".join(
            f"{c.pkg_dir.removeprefix('mingw-w64-')} {c.new_ver}" for c in items
        )
        short = src.removeprefix("mingw-w64-")
        plans.append(
            PRPlan(
                kind="group",
                branch=f"auto/{repo_name}-coupled-{short}-{stamp}",
                title=f"update {summary}",
                items=items,
                atomic=False,
                required_pairs=_plan_reqs(cluster_set),
            )
        )

    def _build_rebuild_candidates(
        trigger: Candidate, targets: list[str]
    ) -> list[Candidate]:
        short_trigger = trigger.pkg_dir.removeprefix("mingw-w64-")
        out: list[Candidate] = []
        for t in targets:
            if t in by_dir and t not in used:
                used.add(t)
                out.append(by_dir[t])
            else:
                tpkg = pkgs[t]
                used.add(t)
                out.append(
                    Candidate(
                        pkg_dir=t,
                        old_ver=tpkg.pkgver,
                        new_ver=tpkg.pkgver,
                        source=f"rebuild:{short_trigger}",
                        pkg=tpkg,
                        is_rebuild=True,
                        rebuild_for=f"{short_trigger} {trigger.new_ver}",
                    )
                )
        return out

    # attach rebuild targets to triggers already placed in a lockstep/group plan
    for plan in plans:
        extra: list[Candidate] = []
        in_plan = {c.pkg_dir for c in plan.items}
        for item in list(plan.items):
            targets = [
                t for t in active_rebuilds.get(item.pkg_dir, []) if t not in in_plan
            ]
            if targets:
                extra.extend(_build_rebuild_candidates(item, targets))
                in_plan.update(targets)
                plan.atomic = True
        plan.items.extend(extra)

    # create dedicated PRs for remaining triggered rebuilds (e.g. wasmtime -> tree-sitter)
    for trigger_dir, targets in active_rebuilds.items():
        if len(plans) >= slots:
            break
        if trigger_dir in used or trigger_dir not in by_dir:
            continue
        trigger = by_dir[trigger_dir]
        used.add(trigger_dir)
        rebuilds = _build_rebuild_candidates(trigger, targets)
        short = trigger_dir.removeprefix("mingw-w64-")
        r_names = ", ".join(c.pkg_dir.removeprefix("mingw-w64-") for c in rebuilds)
        plans.append(
            PRPlan(
                kind="rebuild",
                branch=f"auto/{repo_name}-{short}-{trigger.new_ver}",
                title=f"{short}: update to {trigger.new_ver} (rebuild {r_names})",
                items=[trigger, *rebuilds],
                atomic=True,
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

    return plans, constraint_skipped
