from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

from packaging.version import InvalidVersion

from bot import filters
from bot.models import Candidate, PkgInfo, PRPlan, SkippedItem, short_name
from bot.published import PublishedVersions, public_version
from bot.versions import parse_version

_BUMP_RANK = {"any": 1, "patch": 1, "minor": 2, "major": 3}


def _bump_rank(old_ver: str, new_ver: str) -> int:
    v_old, v_new = parse_version(old_ver), parse_version(new_ver)
    if v_new.major != v_old.major:
        return 3
    if v_new.minor != v_old.minor:
        return 2
    return 1


def _risk_sort_key(c: Candidate) -> tuple[bool, int, int, str]:
    """Order for handing out PR slots: releases before git revisions, simple updates first."""
    v_old, v_new = parse_version(c.old_ver), parse_version(c.new_ver)
    is_minor = 1 if v_new.minor != v_old.minor else 0
    patches = c.pkg.patch_count if c.pkg else 99
    return (c.source == "git_revision", patches, is_minor, c.pkg_dir)


def _with_why(detail: str, rule: dict[str, Any]) -> str:
    why = rule.get("reason", "")
    return f"{detail} ({why})" if why else detail


def _ceiling_violation(
    cand: Candidate, ref_dir: str, ref_pkg: PkgInfo | None, published: PublishedVersions | None
) -> str | None:
    """Return why cand may not be updated under `not_ahead_of = ref_dir`, if at all.

    With `published`, the PKGBUILD version of the reference also has to be installable.
    """
    if ref_pkg is None:
        return f"constraint_missing:{ref_dir}"
    try:
        if public_version(cand.new_ver) > public_version(ref_pkg.pkgver):
            return f"ahead_of:{ref_dir}({ref_pkg.pkgver})"
    except InvalidVersion:
        return f"ahead_of_unparseable:{ref_dir}({ref_pkg.pkgver})"
    if published and (pending := published.pending(ref_pkg)):
        return f"waiting_for_repo:{ref_dir}({pending})"
    return None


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

    # version-ceiling rules (`not_ahead_of = "<ref_pkg>"`) checked against repo master, and
    # against the published packages for `wait_for_repo = true`
    published = PublishedVersions(rules["repo"].get("pacman_dbs", []))
    for rule in constraints:
        ref_dir = rule.get("not_ahead_of")
        if not ref_dir:
            continue
        for pkg_dir in filters.rule_targets(rule):
            cand = by_dir.get(pkg_dir)
            if cand is None:
                continue
            wait = rule.get("wait_for_repo", False)
            detail = _ceiling_violation(cand, ref_dir, pkgs.get(ref_dir), published if wait else None)
            if detail:
                del by_dir[pkg_dir]
                skipped.append(cand.skip(_with_why(detail, rule)))

    # directional `requires` + auto-inferred Python dep/revdep pairs; dropping one
    # candidate can break another's requirement, so repeat until nothing changes
    while True:
        active_reqs: dict[str, set[str]] = defaultdict(set)
        to_drop: dict[str, str] = {}

        # manual [[constraints]] from rules.toml
        for rule in constraints:
            raw_reqs = rule.get("requires")
            if not raw_reqs:
                continue
            reqs = [raw_reqs] if isinstance(raw_reqs, str) else list(raw_reqs)
            threshold = _BUMP_RANK.get(rule.get("when", "any"), 1)

            for pkg_dir in filters.rule_targets(rule):
                cand = by_dir.get(pkg_dir)
                if cand is None or pkg_dir in to_drop:
                    continue
                if _bump_rank(cand.old_ver, cand.new_ver) < threshold:
                    continue

                missing = [r for r in reqs if r not in by_dir]
                if missing:
                    detail = f"constraint_missing:{','.join(missing)}"
                    to_drop[pkg_dir] = _with_why(detail, rule)
                else:
                    active_reqs[pkg_dir].update(reqs)

        # auto-inferred Python dep/revdep pairs from python_compat
        for pkg_dir, inferred_dirs in inferred.items():
            if pkg_dir not in by_dir or pkg_dir in to_drop:
                continue
            missing = sorted(r for r in inferred_dirs if r not in by_dir)
            if missing:
                to_drop[pkg_dir] = f"inferred_dep_dropped:{','.join(missing)}"
            else:
                active_reqs[pkg_dir].update(inferred_dirs)

        if not to_drop:
            return list(by_dir.values()), skipped, dict(active_reqs)

        for pkg_dir, reason in to_drop.items():
            skipped.append(by_dir.pop(pkg_dir).skip(reason))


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
            skipped.append(by_dir.pop(pkg_dir).skip(blocked))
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


def _version_summary(items: list[Candidate]) -> str:
    return ", ".join(f"{short_name(c.pkg_dir)} {c.new_ver}" for c in items)


@dataclass
class _PlanBuilder:
    """Turns candidates into PR plans, one planning stage per method.

    Stages run in priority order. A package claimed by a stage is recorded in `used`
    so later stages leave it alone; every stage stops once `slots` plans exist.
    """

    rules: dict[str, Any]
    slots: int
    pkgs: dict[str, PkgInfo]
    open_pr_pkgs: set[str]
    candidates: list[Candidate]
    active_reqs: dict[str, set[str]]
    active_rebuilds: dict[str, list[str]]
    skipped: list[SkippedItem]

    plans: list[PRPlan] = field(default_factory=list)
    used: set[str] = field(default_factory=set)

    def __post_init__(self) -> None:
        self.repo_name: str = self.rules["repo"]["name"]
        self.groups: dict[str, dict[str, Any]] = self.rules.get("groups", {})
        self.by_dir = {c.pkg_dir: c for c in self.candidates}
        self.constraint_blocked = {s.pkg_dir for s in self.skipped}
        self.stamp = datetime.now(UTC).strftime("%Y%m%d")

        # undirected adjacency for active directional requirements so required pairs
        # always land in the same PR (even if no explicit [groups.*] entry exists)
        self.req_graph: dict[str, set[str]] = defaultdict(set)
        for src, targets in self.active_reqs.items():
            for dst in targets:
                self.req_graph[src].add(dst)
                self.req_graph[dst].add(src)

    @property
    def full(self) -> bool:
        return len(self.plans) >= self.slots

    def build(self) -> list[PRPlan]:
        self._drop_orphans()
        self._plan_lockstep_groups()
        self._plan_soft_groups()
        self._plan_coupled_clusters()
        self._attach_rebuilds()
        self._plan_triggered_rebuilds()
        self._plan_batches()
        self._plan_standalone()
        return self.plans

    def _required_pairs(self, item_dirs: set[str]) -> dict[str, set[str]]:
        return {k: set(v) for k, v in self.active_reqs.items() if k in item_dirs}

    def _block(self, items: list[Candidate], reason: str) -> None:
        """Skip candidates together with everything that requires them."""
        for c in items:
            del self.by_dir[c.pkg_dir]
            self.skipped.append(c.skip(reason))
        self._drop_orphans()

    def _drop_orphans(self) -> None:
        """Skip candidates whose required partner is no longer being updated."""
        while True:
            orphans = {
                src: sorted(reqs - self.by_dir.keys())
                for src, reqs in self.active_reqs.items()
                if src in self.by_dir and reqs - self.by_dir.keys()
            }
            if not orphans:
                return
            for src, missing in orphans.items():
                reason = f"required_partner_skipped:{','.join(missing)}"
                self.skipped.append(self.by_dir.pop(src).skip(reason))

    def _coupled_with(self, pkg_dir: str) -> list[str]:
        """Unclaimed candidates connected to pkg_dir through active requirements."""
        pool = set(self.by_dir) - self.used
        return _collect_connected_component(pkg_dir, pool, self.req_graph)

    # lockstep groups (atomic, same target version, never split)
    def _plan_lockstep_groups(self) -> None:
        lockstep_members = {
            m for gcfg in self.groups.values() if gcfg.get("mode") == "lockstep" for m in gcfg.get("members", [])
        }
        for group_name, gcfg in self.groups.items():
            if gcfg.get("mode") != "lockstep":
                continue
            members = list(gcfg.get("members", []))
            present = [self.by_dir[m] for m in members if m in self.by_dir]
            if not present:
                continue

            items, blocked_reason = self._lockstep_items(group_name, gcfg, present)

            # packages coupled to a member through a requirement join the same PR
            coupled: set[str] = set()
            for c in items:
                coupled.update(self._coupled_with(c.pkg_dir))
            coupled.difference_update(members)
            foreign = sorted(coupled & lockstep_members)
            if foreign:
                blocked_reason = f"lockstep_coupled_to_other_group:{foreign[0]}"

            if blocked_reason:
                self._block(present, blocked_reason)
                continue
            self.used.update(c.pkg_dir for c in present)
            self.used.update(coupled)
            if self.full or not items:
                continue

            target_ver = present[0].new_ver
            extra = [self.by_dir[m] for m in sorted(coupled)]
            title = f"{group_name}: update {len(items)} packages to {target_ver}"
            if extra:
                title += f", {_version_summary(extra)}"
            self.plans.append(
                PRPlan(
                    kind="lockstep",
                    branch=f"auto/{self.repo_name}-{group_name}-{target_ver}",
                    title=title,
                    items=[*items, *extra],
                    atomic=True,
                    handler=gcfg.get("handler"),
                    primary=gcfg.get("primary"),
                    handler_cfg=dict(gcfg),
                )
            )

    def _lockstep_items(
        self, group_name: str, gcfg: dict[str, Any], present: list[Candidate]
    ) -> tuple[list[Candidate], str | None]:
        """Return (members to update, None), or ([], reason) if the group is blocked."""
        if len({c.new_ver for c in present}) != 1:
            return [], f"lockstep_version_mismatch:{group_name}"

        target_ver = present[0].new_ver
        holds = self.rules.get("hold", {})
        items: list[Candidate] = []

        for m in gcfg.get("members", []):
            if m in self.open_pr_pkgs:
                return [], f"lockstep_open_pr:{m}"
            if m in holds or m in self.constraint_blocked or filters.is_ignored(m, self.rules):
                return [], f"lockstep_blocked:{m}"
            if m in self.by_dir:
                items.append(self.by_dir[m])
                continue
            pkg = self.pkgs.get(m)
            if pkg is None:
                return [], f"lockstep_missing_dir:{m}"
            if pkg.pkgver == target_ver:
                continue  # already up to date on master
            # propagate_lockstep already added every member that may be updated
            return [], f"lockstep_incomplete:{m}"
        return items, None

    # soft groups (bundle when 2+ members are outdated; singletons fall through)
    def _plan_soft_groups(self) -> None:
        for group_name, gcfg in self.groups.items():
            if self.full:
                break
            if gcfg.get("mode", "soft") != "soft":
                continue
            all_members = gcfg.get("members", [])
            members = [m for m in all_members if m in self.by_dir and m not in self.used]
            if len(members) < 2:
                continue

            # pull in any transitively required partner outside the group
            expanded: set[str] = set()
            for m in members:
                expanded.update(self._coupled_with(m))
            self.used.update(expanded)

            member_order = {m: i for i, m in enumerate(all_members)}
            ordered = sorted(expanded, key=lambda m: (member_order.get(m, 999), m))
            items = [self.by_dir[m] for m in ordered]
            self.plans.append(
                PRPlan(
                    kind="group",
                    branch=f"auto/{self.repo_name}-group-{group_name}-{self.stamp}",
                    title=f"{group_name}: update {_version_summary(items)}",
                    items=items,
                    required_pairs=self._required_pairs(expanded),
                )
            )

    # any remaining active constraint clusters not already covered by a soft group
    def _plan_coupled_clusters(self) -> None:
        for src in sorted(self.active_reqs):
            if self.full:
                break
            if src in self.used or src not in self.by_dir:
                continue
            cluster = self._coupled_with(src)
            if len(cluster) < 2:
                continue
            self.used.update(cluster)
            items = [self.by_dir[m] for m in cluster]
            self.plans.append(
                PRPlan(
                    kind="group",
                    branch=f"auto/{self.repo_name}-coupled-{short_name(src)}-{self.stamp}",
                    title=f"update {_version_summary(items)}",
                    items=items,
                    required_pairs=self._required_pairs(set(cluster)),
                )
            )

    def _rebuild_candidates(self, trigger: Candidate, targets: list[str]) -> list[Candidate]:
        short_trigger = short_name(trigger.pkg_dir)
        out: list[Candidate] = []
        for t in targets:
            if t in {c.pkg_dir for c in out}:
                continue
            if t in self.by_dir and t not in self.used:
                # updated in this PR as well, along with anything coupled to it
                coupled = self._coupled_with(t)
                self.used.update(coupled)
                out.extend(self.by_dir[m] for m in coupled)
            else:
                tpkg = self.pkgs[t]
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
            self.used.add(t)
        return out

    # attach rebuild targets to triggers already placed in a lockstep/group plan
    def _attach_rebuilds(self) -> None:
        for plan in self.plans:
            extra: list[Candidate] = []
            in_plan = {c.pkg_dir for c in plan.items}
            for item in plan.items:
                targets = [t for t in self.active_rebuilds.get(item.pkg_dir, []) if t not in in_plan]
                if targets:
                    extra.extend(self._rebuild_candidates(item, targets))
                    in_plan.update(c.pkg_dir for c in extra)
                    plan.atomic = True
            plan.items.extend(extra)

    # dedicated PRs for remaining triggered rebuilds (e.g. wasmtime -> tree-sitter)
    def _plan_triggered_rebuilds(self) -> None:
        for trigger_dir, targets in self.active_rebuilds.items():
            if self.full:
                break
            if trigger_dir in self.used or trigger_dir not in self.by_dir:
                continue
            trigger = self.by_dir[trigger_dir]
            self.used.add(trigger_dir)
            rebuilds = self._rebuild_candidates(trigger, targets)
            short = short_name(trigger_dir)
            r_names = ", ".join(short_name(c.pkg_dir) for c in rebuilds)
            self.plans.append(
                PRPlan(
                    kind="rebuild",
                    branch=f"auto/{self.repo_name}-{short}-{trigger.new_ver}",
                    title=f"{short}: update to {trigger.new_ver} (rebuild {r_names})",
                    items=[trigger, *rebuilds],
                    atomic=True,
                )
            )

    # ecosystem batches (e.g. up to 6 python-* or perl-* packages per PR)
    def _plan_batches(self) -> None:
        limits = self.rules.get("limits", {})
        batch_size = int(limits.get("batch_size", 6))
        batch_idx = 1
        for prefix in limits.get("batch_prefixes", []):
            eligible = sorted(
                (c for c in self.by_dir.values() if c.pkg_dir not in self.used and c.pkg_dir.startswith(prefix)),
                key=_risk_sort_key,
            )
            label = short_name(prefix).rstrip("-")
            for i in range(0, len(eligible), batch_size):
                if self.full:
                    return
                chunk = eligible[i : i + batch_size]
                self.used.update(c.pkg_dir for c in chunk)
                names = [c.pkg_dir.removeprefix(prefix) for c in chunk]
                shown = ", ".join(names[:3]) + (", ..." if len(names) > 3 else "")
                self.plans.append(
                    PRPlan(
                        kind="batch",
                        branch=f"auto/{self.repo_name}-{label}-batch-{self.stamp}-{batch_idx}",
                        title=f"{label}: update {len(chunk)} packages ({shown})",
                        items=chunk,
                    )
                )
                batch_idx += 1

    # remaining standalone packages
    def _plan_standalone(self) -> None:
        standalone = sorted(
            (c for c in self.by_dir.values() if c.pkg_dir not in self.used),
            key=_risk_sort_key,
        )
        for c in standalone:
            if self.full:
                break
            short = short_name(c.pkg_dir)
            self.plans.append(
                PRPlan(
                    kind="standalone",
                    branch=f"auto/{self.repo_name}-{short}-{c.new_ver}",
                    title=f"{short}: update to {c.new_ver}",
                    items=[c],
                )
            )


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

    # enforce directional, version-ceiling, and PyPI-inferred constraints first
    candidates, skipped, active_reqs = _apply_constraints(candidates, rules, pkgs=pkgs, inferred_reqs=inferred_reqs)
    candidates, rebuild_skipped, active_rebuilds = _resolve_rebuilds(
        candidates, rules, pkgs=pkgs, open_pr_pkgs=open_pr_pkgs
    )

    builder = _PlanBuilder(
        rules=rules,
        slots=slots,
        pkgs=pkgs,
        open_pr_pkgs=open_pr_pkgs,
        candidates=candidates,
        active_reqs=active_reqs,
        active_rebuilds=active_rebuilds,
        skipped=[*skipped, *rebuild_skipped],
    )
    return builder.build(), builder.skipped
