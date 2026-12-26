"""Versions that users can already install, read from the pacman databases."""

from __future__ import annotations

import io
import logging
import re
import tarfile
from collections import defaultdict
from functools import cached_property
from itertools import pairwise

import httpx2
from packaging.version import InvalidVersion, Version

from bot import http
from bot.models import PkgInfo
from bot.pkgbuild import expand_variables, is_computed
from bot.versions import parse_version

log = logging.getLogger(__name__)

# [epoch:]pkgver-pkgrel; MSYS2 writes the epoch as `1~` because Windows file names have no colons
_VERSION_RE = re.compile(r"(?:\d+[:~])?(.+)-([^-]+)")


def public_version(pkgver: str) -> Version:
    """Version without a local part such as +kde+r96, which is counted per package."""
    return parse_version(pkgver.split("+", 1)[0])


def _parse_desc(text: str) -> dict[str, str]:
    """First value of every field in a `desc` file."""
    lines = text.splitlines()
    return {key: value for key, value in pairwise(lines) if re.fullmatch(r"%\w+%", key)}


def _read_db(url: str) -> list[tuple[str, str, str]]:
    """Return (pkgbase, pkgver, pkgrel) of every package in a pacman database."""
    resp = http.get(url, timeout=60)
    resp.raise_for_status()
    out: list[tuple[str, str, str]] = []
    with tarfile.open(fileobj=io.BytesIO(resp.content), mode="r:*") as db:
        for member in db:
            fh = db.extractfile(member) if member.name.endswith("/desc") else None
            if fh is None:
                continue
            desc = _parse_desc(fh.read().decode("utf-8"))
            m = _VERSION_RE.fullmatch(desc["%VERSION%"])
            if m:
                out.append((desc.get("%BASE%", desc["%NAME%"]), m.group(1), m.group(2)))
    return out


def _is_behind(pkgver: str, pkgrel: str, pkg: PkgInfo) -> bool:
    if pkgver == pkg.pkgver:
        return Version(pkgrel) < Version(pkg.pkgrel)
    return public_version(pkgver) <= public_version(pkg.pkgver)


class PublishedVersions:
    """The databases are downloaded on first use and then kept for the whole run."""

    def __init__(self, db_urls: list[str]) -> None:
        self._db_urls = db_urls

    @cached_property
    def _by_base(self) -> dict[str, set[tuple[str, str]]]:
        """Published versions per pkgbase; empty unless every database could be read."""
        found: dict[str, set[tuple[str, str]]] = defaultdict(set)
        for url in self._db_urls:
            try:
                for base, pkgver, pkgrel in _read_db(url):
                    found[base].add((pkgver, pkgrel))
            except (httpx2.HTTPError, tarfile.TarError, OSError, EOFError, ValueError, KeyError) as exc:
                log.warning("Could not read package database %s: %s", url, exc)
                return {}
        return dict(found)

    def pending(self, pkg: PkgInfo) -> str | None:
        """Return the oldest published version of a package if it lags behind its PKGBUILD.

        The package counts as lagging as long as any environment has an older version. The
        result is "unavailable" if that cannot be told.
        """
        pkgbase = expand_variables(pkg.variables.get("pkgbase", pkg.pkg_dir), pkg.variables)
        versions = self._by_base.get(pkg.pkg_dir if is_computed(pkgbase) else pkgbase)
        if not versions:
            return "unavailable"
        try:
            behind = [v for v in versions if _is_behind(*v, pkg)]
            if not behind:
                return None
            pkgver, pkgrel = min(behind, key=lambda v: (public_version(v[0]), Version(v[1])))
        except InvalidVersion:
            return "unavailable"
        # the release number only matters when the rest is the same
        return f"{pkgver}-{pkgrel}" if pkgver == pkg.pkgver else pkgver
