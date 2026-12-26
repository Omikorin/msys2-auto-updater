from __future__ import annotations

import logging
from typing import Any

import requests

from bot.http import USER_AGENT
from bot.models import Candidate, PkgInfo

log = logging.getLogger(__name__)
API_URL = "https://packages.msys2.org/api/outofdate"


def _extract_records(payload: object) -> list[dict[str, Any]]:
    if isinstance(payload, list):
        return [r for r in payload if isinstance(r, dict)]
    if isinstance(payload, dict):
        for key in ("packages", "items", "data", "outofdate"):
            val = payload.get(key)
            if isinstance(val, list):
                return [r for r in val if isinstance(r, dict)]
    return []


def _matches_repo(rec: dict[str, Any], upstream: str, dir_prefix: str) -> bool:
    repo_url = rec.get("repo_url")
    if repo_url:
        norm = str(repo_url).strip().rstrip("/").removesuffix(".git").lower()
        return norm.endswith(f"/{upstream.lower()}")

    name = str(rec.get("repo_path") or rec.get("name") or "")
    if dir_prefix:
        return name.startswith(dir_prefix)
    return not name.startswith("mingw-w64-")


def discover(
    pkgs: dict[str, PkgInfo],
    repo_cfg: dict[str, Any],
) -> list[Candidate]:
    resp = requests.get(API_URL, timeout=30, headers={"User-Agent": USER_AGENT})
    resp.raise_for_status()
    records = _extract_records(resp.json())
    if not records:
        log.warning(
            "msys2_api returned 0 records; top-level type=%s",
            type(resp.json()).__name__,
        )
        return []

    upstream = repo_cfg["upstream"]
    dir_prefix = repo_cfg.get("dir_prefix", "")
    candidates: list[Candidate] = []
    unmatched_keys_logged = False

    for rec in records:
        if "version_upstream" not in rec:
            if not unmatched_keys_logged:
                log.warning("Unexpected msys2_api record keys: %s", sorted(rec.keys()))
                unmatched_keys_logged = True
            continue

        new_ver = rec.get("version_upstream")
        if not new_ver:
            continue

        if not _matches_repo(rec, upstream, dir_prefix):
            continue

        raw_path = str(rec.get("repo_path") or "").strip("/")
        pkg_dir = raw_path if raw_path in pkgs else str(rec.get("name") or "")
        pkg = pkgs.get(pkg_dir)
        if pkg is None:
            continue

        # always compare against actual master PKGBUILD version, not cached version_git
        clean_new = str(new_ver).strip()
        if clean_new == pkg.pkgver:
            continue

        candidates.append(
            Candidate(
                pkg_dir=pkg_dir,
                old_ver=pkg.pkgver,
                new_ver=clean_new,
                source="msys2_api",
                pkg=pkg,
            )
        )

    log.info("msys2_api discovered %d candidates", len(candidates))
    return candidates
