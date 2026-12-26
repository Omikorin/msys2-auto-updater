from __future__ import annotations

import re
import subprocess
from pathlib import Path
from typing import Any

from bot.handlers.base import register
from bot.handlers.common import (
    check_syntax,
    clean_untracked,
    run_updpkgsums,
    set_version,
    updpkgsums_error,
)
from bot.models import PkgInfo, UpdateResult
from bot.python_compat import verify_downloaded_sdist_pyproject

_CHANGED_CHECKSUM_RE = re.compile(r"^\+.*['\"][0-9a-fA-F]{32,}['\"]", re.MULTILINE)


def bump_pkgbuild_version(pb: Path, new_ver: str) -> str | None:
    """Write the new version to the PKGBUILD; returns an error message on failure."""
    new_text = set_version(pb.read_text(encoding="utf-8"), new_ver)
    if new_text is None:
        return "could not locate single pkgver= assignment"
    pb.write_text(new_text, encoding="utf-8")
    return check_syntax(pb)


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
        err = bump_pkgbuild_version(pkg_dir / "PKGBUILD", new_ver)
        if err is not None:
            return UpdateResult(False, err)

        proc = run_updpkgsums(pkg_dir, extra_env)
        err = updpkgsums_error(proc)

        # Check downloaded sdist pyproject.toml BEFORE git clean deletes the tarball
        pkg_info = pkgs.get(pkg_dir.name) if pkgs is not None else None
        if (
            err is None
            and pkg_info is not None
            and pkgs is not None
            and (pkg_info.pypi_name or pkg_dir.name.startswith(f"{dir_prefix}python-"))
        ):
            err = verify_downloaded_sdist_pyproject(pkg_dir, pkg_info, pkgs, dir_prefix)

        clean_untracked(pkg_dir)
        if err is not None:
            return UpdateResult(False, err)

        diff = subprocess.run(
            ["git", "diff", "--", "PKGBUILD"],
            check=False,
            cwd=pkg_dir,
            capture_output=True,
            text=True,
        ).stdout
        if not _CHANGED_CHECKSUM_RE.search(diff):
            return UpdateResult(False, "updpkgsums succeeded but no checksum changed")

        return UpdateResult(True, "updated pkgver, pkgrel=1, and checksums")


register(StandardHandler())
