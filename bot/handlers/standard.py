from __future__ import annotations

import os
import re
import subprocess
import sys
from pathlib import Path

from bot.handlers.base import register
from bot.models import UpdateResult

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


class StandardHandler:
    name = "standard"

    def apply(
        self,
        pkg_dir: Path,
        old_ver: str,
        new_ver: str,
        extra_env: dict[str, str],
    ) -> UpdateResult:
        ok, err_msg = bump_pkgbuild_version(pkg_dir / "PKGBUILD", new_ver)
        if not ok:
            return UpdateResult(False, err_msg)

        # run updpkgsums as non-root 'builder' user inside Arch container
        env_args = [f"{k}={v}" for k, v in extra_env.items()]
        if sys.platform != "win32" and os.geteuid() == 0:
            cmd = ["runuser", "-u", "builder", "--", "env", *env_args, "updpkgsums"]
            run_env = os.environ.copy()
        else:
            cmd = ["updpkgsums"]
            run_env = {**os.environ, **extra_env}

        proc = subprocess.run(
            cmd, check=False, cwd=pkg_dir, env=run_env, capture_output=True, text=True
        )
        # always remove downloaded tarballs so they are never committed
        subprocess.run(
            ["git", "clean", "-fdx", "."], check=False, cwd=pkg_dir, capture_output=True
        )

        if proc.returncode != 0:
            err = (proc.stderr or proc.stdout).strip().splitlines()
            tail = " | ".join(err[-3:]) if err else "unknown error"
            return UpdateResult(False, f"updpkgsums failed: {tail}")

        # verify at least one checksum line actually changed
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
