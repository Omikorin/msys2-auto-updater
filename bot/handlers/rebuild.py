from __future__ import annotations

import re
import subprocess
from pathlib import Path
from typing import Any

from bot.handlers.base import register
from bot.models import PkgInfo, UpdateResult

_PKGREL_INT = re.compile(r"^(pkgrel=)(['\"]?)(\d+)(\2)(.*)$", re.MULTILINE)


class RebuildHandler:
    name = "rebuild"

    def apply(
        self,
        pkg_dir: Path,
        old_ver: str,
        new_ver: str,
        extra_env: dict[str, str],
        pkgs: dict[str, PkgInfo] | None = None,
        dir_prefix: str = "",
        config: dict[str, Any] | None = None
    ) -> UpdateResult:
        pb = pkg_dir / "PKGBUILD"
        text = pb.read_text(encoding="utf-8")

        m = _PKGREL_INT.search(text)
        if not m:
            return UpdateResult(False, "could not locate integer pkgrel= assignment")

        next_rel = int(m.group(3)) + 1
        new_text = _PKGREL_INT.sub(rf"\g<1>\g<2>{next_rel}\g<4>\g<5>", text, count=1)
        pb.write_text(new_text, encoding="utf-8")

        syn = subprocess.run(
            ["bash", "-n", str(pb)], check=False, capture_output=True, text=True
        )
        if syn.returncode != 0:
            return UpdateResult(False, f"bash -n failed: {syn.stderr.strip()}")

        return UpdateResult(True, f"bumped pkgrel to {next_rel} for rebuild")


register(RebuildHandler())
