from __future__ import annotations

import logging
import re
import tarfile
import tomllib
import zipfile
from collections import defaultdict
from pathlib import Path
from typing import Any

import requests
from packaging.markers import Marker
from packaging.requirements import InvalidRequirement, Requirement
from packaging.specifiers import InvalidSpecifier, SpecifierSet
from packaging.version import InvalidVersion, Version

from bot.models import Candidate, PkgInfo, SkippedItem

log = logging.getLogger(__name__)

_DEP_OP_RE = re.compile(r"[<>=!~].*$")
_PREFIX_RE = re.compile(r"^\$\{?MINGW_PACKAGE_PREFIX\}?-")
_ARCHIVE_SUFFIXES = (".tar.gz", ".tgz", ".tar.xz", ".tar.bz2", ".zip")
_PEP517_FRONTENDS = {"build", "installer", "pip", "gpep517"}


# build-time packages that don't always follow a 1:1 python-<name> mapping
_BUILD_DEP_ALIASES = {
    "wheel": "wheel",
    "setuptools": "setuptools",
    "setuptools-scm": "setuptools-scm",
    "flit-core": "flit-core",
    "hatchling": "hatchling",
    "poetry-core": "poetry-core",
    "pdm-backend": "pdm-backend",
    "uv-build": "uv-build",
    "meson-python": "meson-python",
    "scikit-build-core": "scikit-build-core",
    "maturin": "maturin",
    "cython": "cython",
    "cmake": "cmake",
    "ninja": "ninja",
}


def _is_doc_package(pkg_dir: str) -> bool:
    return pkg_dir.endswith(("-docs", "-doc"))


def norm_pypi(name: str) -> str:
    return re.sub(r"[-_.]+", "-", name).lower()


def _dep_to_pkg_dir(raw_dep: str, dir_prefix: str) -> str:
    clean = _DEP_OP_RE.sub("", raw_dep).strip()
    clean = _PREFIX_RE.sub("", clean)
    return (
        f"{dir_prefix}{clean}"
        if dir_prefix and not clean.startswith(dir_prefix)
        else clean
    )


def _dep_to_pypi(raw_dep: str) -> str:
    clean = _DEP_OP_RE.sub("", raw_dep).strip()
    clean = _PREFIX_RE.sub("", clean)
    clean = re.sub(r"^python-", "", clean)
    return norm_pypi(clean)


def detect_python_version(pkgs: dict[str, PkgInfo], dir_prefix: str) -> str:
    py_pkg = pkgs.get(f"{dir_prefix}python")
    if py_pkg:
        try:
            v = Version(py_pkg.pkgver)
            return f"{v.major}.{v.minor}.{v.micro}"
        except InvalidVersion:
            pass
    return "3.14.0"


def _marker_env(py_full: str) -> dict[str, str]:
    parts = py_full.split(".")
    py_mm = ".".join(parts[:2])
    return {
        "os_name": "nt",
        "sys_platform": "win32",
        "platform_system": "Windows",
        "platform_machine": "AMD64",
        "python_version": py_mm,
        "python_full_version": py_full,
        "implementation_name": "cpython",
        "extra": "",
    }


class PyPICache:
    def __init__(self) -> None:
        self._cache: dict[tuple[str, str], dict[str, Any] | None] = {}

    def get_info(self, pypi_name: str, ver: str) -> dict[str, Any] | None:
        key = (norm_pypi(pypi_name), ver)
        if key in self._cache:
            return self._cache[key]
        try:
            r = requests.get(
                f"https://pypi.org/pypi/{pypi_name}/{ver}/json",
                timeout=15,
                headers={"User-Agent": "msys2-auto-updater/1.0"},
            )
            if r.status_code == 404:
                self._cache[key] = None
                return None
            r.raise_for_status()
            info = r.json().get("info", {})
        except requests.RequestException as exc:
            log.warning("PyPI lookup failed for %s==%s: %s", pypi_name, ver, exc)
            return None
        self._cache[key] = info
        return info


def build_pypi_index(pkgs: dict[str, PkgInfo], dir_prefix: str) -> dict[str, PkgInfo]:
    """Map normalized PyPI package name -> PkgInfo in the repo."""
    idx: dict[str, PkgInfo] = {}
    py_prefix = f"{dir_prefix}python-"
    for pkg_dir, pkg in pkgs.items():
        if _is_doc_package(pkg_dir):
            continue
        if pkg.pypi_name:
            idx[norm_pypi(pkg.pypi_name)] = pkg
        elif pkg_dir.startswith(py_prefix):
            idx.setdefault(norm_pypi(pkg_dir.removeprefix(py_prefix)), pkg)
    return idx


def _active_requirements(raw_reqs: list[str], env: dict[str, str]) -> list[Requirement]:
    out: list[Requirement] = []
    for raw in raw_reqs:
        try:
            req = Requirement(raw)
        except InvalidRequirement:
            continue
        if req.marker is not None:
            if "extra" in str(req.marker):
                continue
            try:
                if not Marker(str(req.marker)).evaluate(env):
                    continue
            except Exception:
                continue
        out.append(req)
    return out


def check_repo_python_compat(
    candidates: list[Candidate],
    pkgs: dict[str, PkgInfo],
    dir_prefix: str,
) -> tuple[list[Candidate], list[SkippedItem], dict[str, set[str]]]:
    """Run forward + reverse PyPI version compatibility across all candidates.

    Returns (kept_candidates, skipped_items, inferred_required_pairs).
    """
    py_full = detect_python_version(pkgs, dir_prefix)
    py_ver = Version(py_full)
    env = _marker_env(py_full)
    pypi_idx = build_pypi_index(pkgs, dir_prefix)
    cache = PyPICache()

    # reverse-dependency map: pkg_dir -> list of PkgInfo that depend on it
    rev_deps: dict[str, list[PkgInfo]] = defaultdict(list)
    for pkg in pkgs.values():
        if _is_doc_package(pkg.pkg_dir):
            continue
        for dep in pkg.depends:
            target = _dep_to_pkg_dir(dep, dir_prefix)
            if target in pkgs:
                rev_deps[target].append(pkg)

    by_dir = {c.pkg_dir: c for c in candidates}
    skipped: list[SkippedItem] = []
    inferred_reqs: dict[str, set[str]] = defaultdict(set)

    # forward check: requires-python, new deps, and dependency version bounds
    for pkg_dir in list(by_dir):
        cand = by_dir[pkg_dir]
        pkg = cand.pkg
        if pkg is None or not pkg.pypi_name or _is_doc_package(pkg_dir):
            continue

        info = cache.get_info(pkg.pypi_name, cand.new_ver)
        if info is None:
            continue

        req_py = info.get("requires_python")
        if req_py:
            try:
                if py_ver not in SpecifierSet(req_py):
                    skipped.append(
                        SkippedItem(
                            pkg_dir,
                            cand.old_ver,
                            cand.new_ver,
                            cand.source,
                            f"requires_python:{req_py}",
                        )
                    )
                    del by_dir[pkg_dir]
                    continue
            except InvalidSpecifier:
                pass

        existing_deps = {_dep_to_pypi(d) for d in pkg.depends}
        reason: str | None = None
        for req in _active_requirements(info.get("requires_dist") or [], env):
            dep_norm = norm_pypi(req.name)
            if dep_norm not in existing_deps:
                reason = f"pypi_new_dep:{req.name}"
                break

            dep_pkg = pypi_idx.get(dep_norm)
            if dep_pkg is None or not str(req.specifier):
                continue
            try:
                cur_v = Version(dep_pkg.pkgver)
            except InvalidVersion:
                continue
            if cur_v not in req.specifier:
                # allowed if that dependency is also updating in this run to a compatible version
                dep_cand = by_dir.get(dep_pkg.pkg_dir)
                if dep_cand and Version(dep_cand.new_ver) in req.specifier:
                    inferred_reqs[pkg_dir].add(dep_pkg.pkg_dir)
                else:
                    reason = f"dep_version_unsatisfied:{req.name}{req.specifier}(repo={dep_pkg.pkgver})"
                    break

        if reason:
            skipped.append(
                SkippedItem(pkg_dir, cand.old_ver, cand.new_ver, cand.source, reason)
            )
            del by_dir[pkg_dir]

    # reverse check: does any repo package pin an upper bound broken by cand.new_ver?
    for pkg_dir in list(by_dir):
        cand = by_dir[pkg_dir]
        pkg = cand.pkg
        if pkg is None or not pkg.pypi_name or _is_doc_package(pkg_dir):
            continue
        cand_norm = norm_pypi(pkg.pypi_name)
        new_v = Version(cand.new_ver)

        reason = None
        for rpkg in rev_deps.get(pkg_dir, []):
            if not rpkg.pypi_name:
                continue
            rinfo = cache.get_info(rpkg.pypi_name, rpkg.pkgver)
            if not rinfo:
                continue

            pin = next(
                (
                    r
                    for r in _active_requirements(rinfo.get("requires_dist") or [], env)
                    if norm_pypi(r.name) == cand_norm
                ),
                None,
            )
            if pin is None or not str(pin.specifier) or new_v in pin.specifier:
                continue

            # existing rev-dep blocks this bump; check if rev-dep is also updating in this run
            rcand = by_dir.get(rpkg.pkg_dir)
            if rcand:
                new_rinfo = cache.get_info(rpkg.pypi_name, rcand.new_ver)
                new_pin = (
                    next(
                        (
                            r
                            for r in _active_requirements(
                                new_rinfo.get("requires_dist") or [], env
                            )
                            if norm_pypi(r.name) == cand_norm
                        ),
                        None,
                    )
                    if new_rinfo
                    else None
                )
                if new_pin is None or new_v in new_pin.specifier:
                    inferred_reqs[pkg_dir].add(rpkg.pkg_dir)
                    continue

            reason = f"revdep_pin:{rpkg.pkg_dir}({pin.specifier})"
            break

        if reason:
            skipped.append(
                SkippedItem(pkg_dir, cand.old_ver, cand.new_ver, cand.source, reason)
            )
            del by_dir[pkg_dir]

    return list(by_dir.values()), skipped, dict(inferred_reqs)


def _read_pyproject_from_archive(archive: Path) -> dict[str, Any] | None:
    """Read top-level <pkg-ver>/pyproject.toml from an sdist without extracting to disk."""
    name = archive.name.lower()
    try:
        if name.endswith(".zip"):
            with zipfile.ZipFile(archive) as zf:
                matches = [
                    m
                    for m in zf.namelist()
                    if m.endswith("/pyproject.toml") and m.count("/") == 1
                ]
                if matches:
                    return tomllib.loads(zf.read(matches[0]).decode("utf-8"))
        elif name.endswith((".tar.gz", ".tgz", ".tar.xz", ".tar.bz2")):
            with tarfile.open(archive, "r:*") as tf:
                for member in tf.getmembers():
                    clean = member.name.lstrip("./")
                    if clean.endswith("/pyproject.toml") and clean.count("/") == 1:
                        fh = tf.extractfile(member)
                        if fh is not None:
                            return tomllib.loads(fh.read().decode("utf-8"))
    except Exception as exc:
        log.warning("Could not inspect pyproject.toml in %s: %s", archive.name, exc)
    return None


def verify_downloaded_sdist_pyproject(
    pkg_dir: Path,
    pkg: PkgInfo,
    pkgs: dict[str, PkgInfo],
    dir_prefix: str,
) -> str | None:
    """Inspect pyproject.toml inside the freshly downloaded sdist before git clean.

    Returns an error string if [build-system] or [project] is incompatible, else None.
    """
    if _is_doc_package(pkg.pkg_dir):
        return None

    archives = [
        p
        for p in pkg_dir.iterdir()
        if p.is_file() and p.name.lower().endswith(_ARCHIVE_SUFFIXES)
    ]
    if not archives:
        return None

    data: dict[str, Any] | None = None
    for arc in archives:
        data = _read_pyproject_from_archive(arc)
        if data is not None:
            break
    if data is None:
        return None

    py_full = detect_python_version(pkgs, dir_prefix)
    py_ver = Version(py_full)
    env = _marker_env(py_full)
    pypi_idx = build_pypi_index(pkgs, dir_prefix)

    # check [build-system].requires only if PKGBUILD actually uses a PEP 517 frontend
    existing_make = {_dep_to_pypi(d) for d in pkg.makedepends}
    existing_make.update(_dep_to_pypi(d) for d in pkg.depends)

    if existing_make & _PEP517_FRONTENDS:
        build_reqs = data.get("build-system", {}).get("requires") or []
        for req in _active_requirements(build_reqs, env):
            dep_norm = _BUILD_DEP_ALIASES.get(norm_pypi(req.name), norm_pypi(req.name))
            # non-Python build tools like cmake/ninja live directly in makedepends
            if dep_norm not in existing_make:
                return f"pyproject_new_build_dep:{req.name}"

            dep_pkg = pypi_idx.get(dep_norm) or pkgs.get(f"{dir_prefix}{dep_norm}")
            if dep_pkg and str(req.specifier):
                try:
                    if Version(dep_pkg.pkgver) not in req.specifier:
                        return f"pyproject_build_dep_version:{req.name}{req.specifier}(repo={dep_pkg.pkgver})"
                except InvalidVersion:
                    pass

    # fallback check for static [project] metadata (useful for non-PyPI GitHub tarballs)
    proj = data.get("project", {})
    req_py = proj.get("requires-python")
    if req_py:
        try:
            if py_ver not in SpecifierSet(req_py):
                return f"pyproject_requires_python:{req_py}"
        except InvalidSpecifier:
            pass

    if "dependencies" not in (proj.get("dynamic") or []):
        existing_deps = {_dep_to_pypi(d) for d in pkg.depends}
        for req in _active_requirements(proj.get("dependencies") or [], env):
            if norm_pypi(req.name) not in existing_deps:
                return f"pyproject_new_dep:{req.name}"

    return None
