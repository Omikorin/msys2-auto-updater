from __future__ import annotations

import fnmatch
import logging
import re
from typing import Any

import requests
from packaging.markers import Marker
from packaging.requirements import InvalidRequirement, Requirement
from packaging.version import InvalidVersion, Version

from bot.models import Candidate, PkgInfo, SkippedItem

log = logging.getLogger(__name__)

_WIN_MARKER_ENV = {
    "os_name": "nt",
    "sys_platform": "win32",
    "platform_system": "Windows",
    "platform_machine": "AMD64",
    "python_version": "3.14",
    "python_full_version": "3.14.0",
    "implementation_name": "cpython",
    "extra": "",
}


def _norm_pypi(name: str) -> str:
    return re.sub(r"[-_.]+", "-", name).lower()


def is_ignored(pkg_dir: str, rules: dict[str, Any]) -> bool:
    globs = rules.get("ignore", {}).get("globs", [])
    return any(fnmatch.fnmatch(pkg_dir, g) for g in globs)


def _pypi_preflight(pkg: PkgInfo, new_ver: str) -> str | None:
    pypi_name = pkg.pypi_name
    if not pypi_name:
        return None
    try:
        r = requests.get(
            f"https://pypi.org/pypi/{pypi_name}/{new_ver}/json",
            timeout=15,
            headers={"User-Agent": "msys2-auto-updater/1.0"},
        )
        if r.status_code == 404:
            return "pypi_release_missing"
        r.raise_for_status()
        info = r.json().get("info", {})
    except requests.RequestException as exc:
        log.warning("PyPI pre-flight network error for %s: %s", pypi_name, exc)
        return None

    # normalize existing PKGBUILD depends names
    existing_deps = set()
    for dep in pkg.depends:
        clean = dep.split(">")[0].split("<")[0].split("=")[0]
        clean = re.sub(r"^\$\{MINGW_PACKAGE_PREFIX\}-", "", clean)
        clean = re.sub(r"^python-", "", clean)
        existing_deps.add(_norm_pypi(clean))

    for raw_req in info.get("requires_dist") or []:
        try:
            req = Requirement(raw_req)
        except InvalidRequirement:
            continue
        if req.marker is not None:
            # skip optional extras and non-Windows / legacy Python deps
            if "extra" in str(req.marker):
                continue
            try:
                if not Marker(str(req.marker)).evaluate(_WIN_MARKER_ENV):
                    continue
            except Exception:
                continue
        norm = _norm_pypi(req.name)
        if norm not in existing_deps:
            return f"pypi_new_dep:{req.name}"

    return None


def filter_candidates(
    candidates: list[Candidate],
    rules: dict[str, Any],
    attempted: dict[str, Any],
    open_pr_pkgs: set[str],
) -> tuple[list[Candidate], list[SkippedItem]]:
    limits = rules.get("limits", {})
    holds = rules.get("hold", {})
    batch_prefixes = tuple(limits.get("batch_prefixes", []))
    max_patches_standalone = int(limits.get("max_patches_standalone", 2))
    max_patches_batch = int(limits.get("max_patches_batch", 1))
    allow_zero_minor = bool(limits.get("allow_zero_minor_bump", False))

    kept: list[Candidate] = []
    skipped: list[SkippedItem] = []

    def skip(c: Candidate, reason: str) -> None:
        skipped.append(SkippedItem(c.pkg_dir, c.old_ver, c.new_ver, c.source, reason))

    for c in candidates:
        pkg = c.pkg
        if pkg is None:
            skip(c, "missing_pkgbuild")
            continue
        if is_ignored(c.pkg_dir, rules):
            skip(c, "ignored")
            continue
        if c.pkg_dir in holds:
            skip(c, f"hold:{holds[c.pkg_dir]}")
            continue
        if c.pkg_dir in open_pr_pkgs:
            skip(c, "open_pr_exists")
            continue
        if attempted.get(c.pkg_dir, {}).get("version") == c.new_ver:
            skip(c, "already_attempted")
            continue
        if pkg.has_pkgver_func or pkg.has_dynamic_pkgver:
            skip(c, "dynamic_pkgver")
            continue

        try:
            v_old = Version(c.old_ver)
            v_new = Version(c.new_ver)
        except InvalidVersion:
            skip(c, "non_pep440_version")
            continue

        if v_new.is_prerelease or v_new.is_devrelease:
            skip(c, "prerelease")
            continue
        if v_new <= v_old:
            skip(c, "not_newer")
            continue
        if v_new.major != v_old.major:
            skip(c, "major_bump")
            continue
        if v_old.major == 0 and v_new.minor != v_old.minor and not allow_zero_minor:
            skip(c, "zero_minor_bump")
            continue

        is_batch = c.pkg_dir.startswith(batch_prefixes)
        max_patches = max_patches_batch if is_batch else max_patches_standalone
        if pkg.patch_count > max_patches:
            skip(c, f"too_many_patches:{pkg.patch_count}")
            continue

        pypi_err = _pypi_preflight(pkg, c.new_ver)
        if pypi_err:
            skip(c, pypi_err)
            continue

        kept.append(c)

    return kept, skipped
