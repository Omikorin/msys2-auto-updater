from __future__ import annotations

import os
import re
import subprocess
import sys
from pathlib import Path
from typing import Any

from bot.handlers.base import register
from bot.models import PkgInfo, UpdateResult
from bot.python_compat import verify_downloaded_sdist_pyproject

_PKGVER_LINE = re.compile(r"^(pkgver=)(['\"]?)([^'\"\s#]+)(\2)(.*)$", re.MULTILINE)
_PKGREL_LINE = re.compile(r"^(pkgrel=)(['\"]?)([^'\"\s#]+)(\2)(.*)$", re.MULTILINE)


def bump_pkgbuild_version(pb: Path, new_ver: str) -> tuple[bool, str]:
    text = pb.read_text(encoding="utf-8")
    new_text, n_ver = _PKGVER_LINE.subn(
        rf"\g<1>\g<2>{new_ver}\g<4>\g<5>", text, count=1
    )
    if n_ver != 1:
        return False, "could not locate single pkgver= assignment"
    new_text, _ = _PKGREL_LINE.subn(r"\g<1>\g<2>1\g<4>\g<5>", new_text, count=1)
    pb.write_text(new_text, encoding="utf-8")

    syn = subprocess.run(
        ["bash", "-n", str(pb)], check=False, capture_output=True, text=True
    )
    if syn.returncode != 0:
        return False, f"bash -n failed: {syn.stderr.strip()}"
    return True, ""


def run_updpkgsums(
    pkg_dir: Path,
    extra_env: dict[str, str],
    *,
    timeout: int | None = None,
) -> subprocess.CompletedProcess[str]:
    env_args = [f"{k}={v}" for k, v in extra_env.items()]
    if sys.platform != "win32" and os.geteuid() == 0:
        cmd = ["runuser", "-u", "builder", "--", "env", *env_args, "updpkgsums"]
        run_env = os.environ.copy()
    else:
        cmd = ["updpkgsums"]
        run_env = {**os.environ, **extra_env}

    return subprocess.run(
        cmd,
        check=False,
        cwd=pkg_dir,
        env=run_env,
        capture_output=True,
        text=True,
        timeout=timeout,
    )


class StandardHandler:
    name = "standard"

    def apply(
        self,
        pkg_dir: Path,
        old_ver: str,
        new_ver: str,
        extra_env: dict[str, str],
        pkgs: dict[str, PkgInfo] | None = None,
        dir_prefix: str = "",
        config: dict[str, Any] | None = None,
    ) -> UpdateResult:
        ok, err_msg = bump_pkgbuild_version(pkg_dir / "PKGBUILD", new_ver)
        if not ok:
            return UpdateResult(False, err_msg)

        proc = run_updpkgsums(pkg_dir, extra_env)

        # Check downloaded sdist pyproject.toml BEFORE git clean deletes the tarball
        sdist_err: str | None = None
        pkg_info = pkgs.get(pkg_dir.name) if pkgs is not None else None
        if (
            proc.returncode == 0
            and pkg_info is not None
            and pkgs is not None
            and (pkg_info.pypi_name or pkg_dir.name.startswith(f"{dir_prefix}python-"))
        ):
            sdist_err = verify_downloaded_sdist_pyproject(
                pkg_dir, pkg_info, pkgs, dir_prefix
            )

        subprocess.run(
            ["git", "clean", "-ffdx", "."],
            check=False,
            cwd=pkg_dir,
            capture_output=True,
        )

        if proc.returncode != 0:
            err = (proc.stderr or proc.stdout).strip().splitlines()
            tail = " | ".join(err[-3:]) if err else "unknown error"
            return UpdateResult(False, f"updpkgsums failed: {tail}")

        if sdist_err is not None:
            return UpdateResult(False, sdist_err)

        diff = subprocess.run(
            ["git", "diff", "--", "PKGBUILD"],
            check=False,
            cwd=pkg_dir,
            capture_output=True,
            text=True,
        ).stdout
        if not re.search(r"^\+.*['\"][0-9a-fA-F]{32,}['\"]", diff, re.MULTILINE):
            return UpdateResult(False, "updpkgsums succeeded but no checksum changed")

        return UpdateResult(True, "updated pkgver, pkgrel=1, and checksums")


register(StandardHandler())
