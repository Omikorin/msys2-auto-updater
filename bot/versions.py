"""Rules from [versions] that limit which upstream versions a package may follow."""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any

from packaging.version import InvalidVersion, Version

# r74.a0918e8, 1.2.r74.ga0918e8: commits since the start of the project or since a tag
GIT_REVISION_RE = re.compile(r"(?:(?P<base>.+)\.)?r(?P<count>\d+)\.(?P<g>g?)(?P<hash>[0-9a-f]{6,40})")


def parse_version(version: str) -> Version:
    """Parse a pkgver, including the forms that are not valid PEP 440.

    2.0.1_7 stands for the upstream version 2.0.1-7, and 1.2.r74.ga0918e8 is
    treated as the 74th post-release of 1.2.
    """
    if m := GIT_REVISION_RE.fullmatch(version):
        return Version(f"{m['base'] or 0}.post{m['count']}")
    try:
        return Version(version)
    except InvalidVersion:
        return Version(version.replace("_", "-"))


@dataclass(frozen=True)
class VersionRule:
    series: str | None = None  # "1.3" allows 1.3 and 1.3.x only
    even_minor: bool = False  # GNOME style: 4.24.x is stable, 4.25.x is not

    def violation(self, version: Version) -> str | None:
        """Return the skip reason for a version this rule does not allow."""
        if self.series is not None:
            wanted = Version(self.series).release
            if version.release[: len(wanted)] != wanted:
                return f"outside_series:{self.series}"
        if self.even_minor and version.minor % 2:
            return f"odd_minor:{version.major}.{version.minor}"
        return None

    def tag_regex(self) -> str:
        """Regex for whole tag names, so nvchecker finds the newest allowed version."""
        parts = self.series.split(".") if self.series is not None else [r"\d+"]
        if self.even_minor and len(parts) == 1:
            parts.append(r"\d*[02468]")
        return rf"(?:.*[^0-9.])?{'[._-]'.join(parts)}(?:[._-]\d+)*"


def get_version_rules(rules: dict[str, Any]) -> dict[str, VersionRule]:
    return {pkg_dir: VersionRule(**cfg) for pkg_dir, cfg in rules.get("versions", {}).items()}
