"""PKGBUILD editing and tooling helpers shared by the update handlers."""

from __future__ import annotations

import os
import re
import subprocess
import sys
from pathlib import Path

from bot.models import Candidate, PRPlan
from bot.pkgbuild import (
    expand_variables,
    find_pkgver_var,
    is_computed,
    read_variables,
)

_PKGREL_LINE = re.compile(r"^(pkgrel=)(['\"]?)([^'\"\s#]+)(\2)(.*)$", re.MULTILINE)


def _version_line(name: str) -> re.Pattern[str]:
    return re.compile(
        rf"^({re.escape(name)}=)(['\"]?)([^'\"\s#]+)(\2)(.*)$", re.MULTILINE
    )


def set_version(text: str, new_ver: str) -> str | None:
    """Set pkgver and reset pkgrel to 1; None when pkgver cannot be set."""
    m = _version_line("pkgver").search(text)
    if not m:
        return None
    pkgver = m.group(3)
    target = "pkgver"
    if is_computed(pkgver):
        alias = find_pkgver_var(pkgver, read_variables(text))
        if alias is None:
            return None
        target = alias

    out = _version_line(target).sub(rf"\g<1>\g<2>{new_ver}\g<4>\g<5>", text, count=1)
    if target != "pkgver" and expand_variables(pkgver, read_variables(out)) != new_ver:
        return None
    return _PKGREL_LINE.sub(r"\g<1>\g<2>1\g<4>\g<5>", out, count=1)


def set_commit_var(text: str, var_name: str, new_sha: str) -> tuple[str, str] | None:
    """Replace a `<var_name>=<hex>` assignment, returning (new_text, old_sha)."""
    pat = re.compile(
        rf"^({re.escape(var_name)}=)(['\"]?)([0-9a-fA-F]{{7,40}})(\2)(.*)$",
        re.MULTILINE,
    )
    m = pat.search(text)
    if not m:
        return None
    return pat.sub(rf"\g<1>\g<2>{new_sha}\g<4>\g<5>", text, count=1), m.group(3)


def check_syntax(pb: Path) -> str | None:
    """Return an error message when `bash -n` rejects the PKGBUILD."""
    proc = subprocess.run(
        ["bash", "-n", str(pb)], check=False, capture_output=True, text=True
    )
    if proc.returncode != 0:
        return f"bash -n failed: {proc.stderr.strip()}"
    return None


def running_as_root() -> bool:
    return sys.platform != "win32" and os.geteuid() == 0


def run_updpkgsums(
    pkg_dir: Path,
    extra_env: dict[str, str],
    *,
    timeout: int | None = None,
) -> subprocess.CompletedProcess[str]:
    if running_as_root():
        # git runs as root, so files it rewrote between plans are no longer
        # writable by the builder user
        subprocess.run(["chown", "-R", "builder:builder", str(pkg_dir)], check=True)
        # makepkg refuses to run as root
        env_args = [f"{k}={v}" for k, v in extra_env.items()]
        cmd = ["runuser", "-u", "builder", "--", "env", *env_args, "updpkgsums"]
        run_env = os.environ.copy()
    else:
        cmd = ["updpkgsums"]
        run_env = {**os.environ, **extra_env}

    try:
        return subprocess.run(
            cmd,
            check=False,
            cwd=pkg_dir,
            env=run_env,
            capture_output=True,
            text=True,
            timeout=timeout,
        )
    except subprocess.TimeoutExpired:
        return subprocess.CompletedProcess(cmd, 124, "", f"timed out after {timeout}s")


def updpkgsums_error(proc: subprocess.CompletedProcess[str]) -> str | None:
    """Return the last lines of a failed updpkgsums run, or None if it succeeded."""
    if proc.returncode == 0:
        return None
    err = (proc.stderr or proc.stdout).strip().splitlines()
    tail = " | ".join(err[-3:]) if err else "unknown error"
    return f"updpkgsums failed: {tail}"


def clean_untracked(pkg_dir: Path) -> None:
    # -ff is required so bare git clones left by updpkgsums are removed
    subprocess.run(
        ["git", "clean", "-ffdx", "."],
        check=False,
        cwd=pkg_dir,
        capture_output=True,
    )


def move_primary_first(plan: PRPlan) -> tuple[Candidate, list[Candidate]]:
    """Reorder plan.items so the primary is processed and committed first."""
    primary_dir = plan.primary or plan.items[0].pkg_dir
    primary = next((c for c in plan.items if c.pkg_dir == primary_dir), plan.items[0])
    siblings = [c for c in plan.items if c.pkg_dir != primary.pkg_dir]
    plan.items = [primary, *siblings]
    return primary, siblings
