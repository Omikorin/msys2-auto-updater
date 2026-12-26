from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any


def short_name(pkg_dir: str) -> str:
    """Package directory name without the MINGW prefix, for titles and branches."""
    return pkg_dir.removeprefix("mingw-w64-")


@dataclass
class PkgInfo:
    pkg_dir: str
    path: Path
    pkgver: str
    pkgrel: str
    patch_count: int
    has_pkgver_func: bool
    has_dynamic_pkgver: bool
    pkgver_expr: str = ""  # right-hand side of pkgver= as written
    restores_hyphens: bool = False  # uses ${pkgver//_/-}
    msys2_references: list[str] = field(default_factory=list)
    repo_url: str | None = None
    source_urls: list[str] = field(default_factory=list)
    depends: list[str] = field(default_factory=list)
    makedepends: list[str] = field(default_factory=list)
    pinned_commit_vars: list[str] = field(default_factory=list)
    variables: dict[str, str] = field(default_factory=dict)
    source_uses_pkgver: bool = True
    git_tag_pinned: bool = False

    @property
    def pypi_name(self) -> str | None:
        for ref in self.msys2_references:
            if ref.startswith("purl:"):
                val = ref.split(":", 1)[1].strip()
                if val.startswith("pkg:pypi/"):
                    return val.removeprefix("pkg:pypi/").split("@")[0].strip()
        return None


@dataclass
class Candidate:
    pkg_dir: str
    old_ver: str
    new_ver: str
    source: str  # "msys2_api" | "nvchecker" | "lockstep:..." | "rebuild:..."
    pkg: PkgInfo | None = None
    is_rebuild: bool = False
    rebuild_for: str = ""
    meta: dict[str, Any] = field(default_factory=dict)
    upstream_ver: str = ""  # as published upstream; new_ver may have to spell it differently

    def __post_init__(self) -> None:
        self.upstream_ver = self.upstream_ver or self.new_ver

    def skip(self, reason: str) -> SkippedItem:
        return SkippedItem(self.pkg_dir, self.old_ver, self.new_ver, self.source, reason)


@dataclass
class SkippedItem:
    pkg_dir: str
    old_ver: str
    new_ver: str
    source: str
    reason: str


@dataclass
class PRPlan:
    kind: str  # "lockstep" | "group" | "batch" | "standalone"
    branch: str
    title: str
    items: list[Candidate]
    atomic: bool = False
    # maps pkg_dir -> set of partner pkg_dirs that must also succeed in this PR
    required_pairs: dict[str, set[str]] = field(default_factory=dict)
    handler: str | None = None
    primary: str | None = None
    handler_cfg: dict[str, Any] = field(default_factory=dict)


@dataclass
class UpdateResult:
    ok: bool
    message: str = ""
