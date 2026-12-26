"""Builders for the inputs the bot works on: PKGBUILDs, candidates, rules and archives."""

from __future__ import annotations

import io
import tarfile
import zipfile
from pathlib import Path
from typing import Any

from bot.models import Candidate, PkgInfo
from bot.pkgbuild import parse_pkgbuild

OLD_SHA = "a" * 40
NEW_SHA = "b" * 40
OLD_SUM = "0" * 64


def pkgbuild_text(
    pkgver: str = "1.0.0",
    *,
    pkgrel: str = "1",
    source: str = '"https://example.org/foo-${pkgver}.tar.gz"',
    sums: str = f"'{OLD_SUM}'",
    head: str = "",
    tail: str = "",
) -> str:
    return (
        f"{head}\n"
        f"pkgver={pkgver}\n"
        f"pkgrel={pkgrel}\n"
        "pkgdesc='test package'\n"
        f"source=({source})\n"
        f"sha256sums=({sums})\n"
        f"{tail}\n"
    )


def write_pkg(root: Path, name: str, text: str | None = None, **kwargs: str) -> PkgInfo:
    """Write a package directory and return it as parsed by the bot."""
    pkg_dir = root / name
    pkg_dir.mkdir(parents=True, exist_ok=True)
    (pkg_dir / "PKGBUILD").write_text(pkgbuild_text(**kwargs) if text is None else text, encoding="utf-8")
    info = parse_pkgbuild(pkg_dir)
    assert info is not None
    return info


def make_pkg(name: str, pkgver: str = "1.0.0", **kwargs: Any) -> PkgInfo:
    """PkgInfo without files on disk, for code that never opens the PKGBUILD."""
    fields: dict[str, Any] = {
        "path": Path(name),
        "pkgrel": "1",
        "patch_count": 0,
        "has_pkgver_func": False,
        "has_dynamic_pkgver": False,
        **kwargs,
    }
    return PkgInfo(pkg_dir=name, pkgver=pkgver, **fields)


def make_candidate(
    name: str,
    new_ver: str = "1.0.1",
    old_ver: str = "1.0.0",
    *,
    source: str = "msys2_api",
    pkg: PkgInfo | None = None,
    **kwargs: Any,
) -> Candidate:
    return Candidate(name, old_ver, new_ver, source, pkg=pkg or make_pkg(name, old_ver), **kwargs)


def make_rules(**sections: Any) -> dict[str, Any]:
    return {
        "repo": {"name": "mingw", "upstream": "up/repo", "fork": "me/repo", "dir_prefix": "mingw-w64-"},
        "limits": {"max_open_prs": 5, "batch_prefixes": ["mingw-w64-python-"]},
        **sections,
    }


def write_sdist(path: Path, pyproject: str | None) -> Path:
    """Write an sdist (.zip or any tar flavour) with an optional pyproject.toml."""
    files = {"foo-1.0.1/PKG-INFO": "Name: foo\n"}
    if pyproject is not None:
        files["foo-1.0.1/pyproject.toml"] = pyproject
    if path.suffix == ".zip":
        with zipfile.ZipFile(path, "w") as zf:
            for name, text in files.items():
                zf.writestr(name, text)
        return path
    with tarfile.open(path, "w:gz") as tf:
        for name, text in files.items():
            info = tarfile.TarInfo(name)
            info.size = len(text.encode())
            tf.addfile(info, io.BytesIO(text.encode()))
    return path
