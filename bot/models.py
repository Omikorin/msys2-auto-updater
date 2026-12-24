from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path


@dataclass
class PkgInfo:
    pkg_dir: str
    path: Path
    pkgver: str
    pkgrel: str
    patch_count: int
    has_pkgver_func: bool
    has_dynamic_pkgver: bool
    msys2_references: list[str] = field(default_factory=list)
    repo_url: str | None = None
    source_urls: list[str] = field(default_factory=list)
    depends: list[str] = field(default_factory=list)
    raw_text: str = ""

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
    source: str  # "msys2_api" | "nvchecker"
    pkg: PkgInfo | None = None
    notes: list[str] = field(default_factory=list)


@dataclass
class SkippedItem:
    pkg_dir: str
    old_ver: str
    new_ver: str
    source: str
    reason: str


@dataclass
class PRPlan:
    kind: str  # "coupled" | "batch" | "standalone"
    branch: str
    title: str
    items: list[Candidate]


@dataclass
class UpdateResult:
    ok: bool
    message: str = ""
