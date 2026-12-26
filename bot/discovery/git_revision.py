"""Updates for packages pinned to a git commit, with versions like 1.2.r74.ga0918e8.

Such packages have no release to follow, so they are moved to the HEAD of the upstream
repository. How the version is put together is guessed from pkgver() and then checked:
a package is only updated if the guess yields its current version for its current commit.
"""

from __future__ import annotations

import logging
import re
import tempfile
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path

from packaging.version import InvalidVersion

from bot.discovery.git_snapshot import run_git
from bot.models import Candidate, PkgInfo
from bot.pkgbuild import expand_variables, is_computed, var_ref_regex
from bot.versions import GIT_REVISION_RE, parse_version

log = logging.getLogger(__name__)

SOURCE = "git_revision"
_WORKERS = 8
_TIMEOUT = 300
_PINNED_URL_RE = re.compile(r"git\+(.+)#commit=\$(?:(\w+)|\{(\w+)\})")
_PKGVER_BODY_RE = re.compile(r"^pkgver\s*\(\)\s*\{(.*?)^\}", re.MULTILINE | re.DOTALL)
_DESCRIBE_RE = re.compile(r"(.+)-(\d+)-g([0-9a-f]+)")


class _SkipError(Exception):
    """The package cannot be updated; the message says why."""


@dataclass(frozen=True)
class _Pin:
    url: str
    commit_var: str
    commit: str


def _find_pin(pkg: PkgInfo) -> _Pin:
    urls = [url for raw in pkg.source_urls if (url := raw.split("::", 1)[-1]).startswith("git+")]
    pinned = [url for url in urls if "#commit=" in url]
    m = _PINNED_URL_RE.fullmatch(pinned[0]) if len(pinned) == 1 else None
    if not m:
        raise _SkipError("needs exactly one git source with #commit=${variable}")
    commit_var = m.group(2) or m.group(3)
    if others := set(pkg.pinned_commit_vars) - {commit_var}:
        raise _SkipError(f"other pinned commits: {sorted(others)}")
    url = expand_variables(m.group(1), pkg.variables)
    if is_computed(url):
        raise _SkipError(f"unknown repository URL {url}")
    commit = pkg.variables.get(commit_var, "")
    if not re.fullmatch(r"[0-9a-f]{7,40}", commit):
        raise _SkipError(f"{commit_var} is not a commit")
    return _Pin(url, commit_var, commit)


def _git(bare_dir: Path, *args: str) -> str:
    proc = run_git("-C", str(bare_dir), *args, timeout=_TIMEOUT)
    if proc.returncode != 0:
        raise _SkipError(f"git {args[0]} failed: {proc.stderr.strip()}")
    return proc.stdout.strip()


class _VersionFormat:
    """Builds version strings the way the pkgver() of a package does."""

    def __init__(self, pkg: PkgInfo, bare_dir: Path, commit: str) -> None:
        m = GIT_REVISION_RE.fullmatch(pkg.pkgver)
        assert m is not None
        self._bare_dir = bare_dir
        self._base: str = m["base"] or ""
        self._g: str = m["g"]
        self._abbrev = len(m["hash"])
        self._tag_prefix: str | None = None

        text = (pkg.path / "PKGBUILD").read_text(encoding="utf-8", errors="replace")
        func = _PKGVER_BODY_RE.search(text)
        body = func.group(1) if func else ""
        if "rev-list --count" in body and self._is_fixed_base(body, pkg.variables):
            pass
        elif "git describe" in body and self._base:
            self._describe_args = ["--tags"] if "--tags" in body else []
            tag = self._describe(commit)[0]
            self._tag_prefix = tag.removesuffix(self._base)
        else:
            raise _SkipError("unsupported pkgver()")

        if (current := self.at(commit)) != pkg.pkgver:
            raise _SkipError(f"computed {current} for the current commit instead of {pkg.pkgver}")

    def _is_fixed_base(self, body: str, variables: dict[str, str]) -> bool:
        """True if the part before rNN is written in pkgver(), directly or as a variable."""
        same_value = [name for name, value in variables.items() if value == self._base and name != "pkgver"]
        return self._base in body or bool(same_value and var_ref_regex(same_value).search(body))

    def _describe(self, commit: str) -> tuple[str, str, str]:
        out = _git(self._bare_dir, "describe", "--long", f"--abbrev={self._abbrev}", *self._describe_args, commit)
        m = _DESCRIBE_RE.fullmatch(out)
        assert m is not None  # guaranteed by --long
        return m[1].replace("-", "."), m[2], m[3]

    def at(self, commit: str) -> str:
        if self._tag_prefix is None:
            count = _git(self._bare_dir, "rev-list", "--count", commit)
            short = _git(self._bare_dir, "rev-parse", f"--short={self._abbrev}", commit)
            return f"{self._base}{'.' if self._base else ''}r{count}.{self._g}{short}"
        tag, count, short = self._describe(commit)
        if not re.match(rf"{re.escape(self._tag_prefix)}\d", tag):
            raise _SkipError(f"unexpected tag {tag}")
        return f"{tag.removeprefix(self._tag_prefix)}.r{count}.{self._g}{short}"


def _check(pkg: PkgInfo, min_days: int) -> Candidate | None:
    pin = _find_pin(pkg)
    remote = run_git("ls-remote", pin.url, "HEAD", timeout=60)
    head = remote.stdout.split("\t")[0]
    if remote.returncode != 0 or not head:
        raise _SkipError(f"git ls-remote failed: {remote.stderr.strip()}")
    if head.startswith(pin.commit):
        return None

    with tempfile.TemporaryDirectory(prefix="git-revision-", ignore_cleanup_errors=True) as tmp:
        bare_dir = Path(tmp)
        # commits are enough to count and to describe
        _git(bare_dir, "clone", "-q", "--bare", "--single-branch", "--filter=tree:0", pin.url, ".")
        _git(bare_dir, "merge-base", "--is-ancestor", pin.commit, head)
        old_time, new_time = (int(_git(bare_dir, "log", "-1", "--format=%ct", c)) for c in (pin.commit, head))
        days = (new_time - old_time) // 86400
        if days < min_days:
            raise _SkipError(f"HEAD is only {days} days newer (git_min_days={min_days})")
        new_ver = _VersionFormat(pkg, bare_dir, pin.commit).at(head)

    try:
        parse_version(new_ver)
    except InvalidVersion as exc:
        raise _SkipError(str(exc)) from exc
    meta = {"commit": head, "commit_var": pin.commit_var}
    return Candidate(pkg.pkg_dir, pkg.pkgver, new_ver, SOURCE, pkg=pkg, meta=meta)


def discover(pkgs: list[PkgInfo], min_days: int) -> list[Candidate]:
    def check(pkg: PkgInfo) -> Candidate | None:
        try:
            return _check(pkg, min_days)
        except _SkipError as exc:
            log.info("git_revision: %s skipped: %s", pkg.pkg_dir, exc)
            return None

    with ThreadPoolExecutor(_WORKERS) as pool:
        found = [c for c in pool.map(check, pkgs) if c]
    log.info("git_revision discovered %d candidates in %d packages", len(found), len(pkgs))
    return found
