from __future__ import annotations

import logging
from typing import Any

import requests

from bot.models import Candidate, PkgInfo

log = logging.getLogger(__name__)
API_URL = "https://packages.msys2.org/api/outofdate"


def _extract_records(payload: Any) -> list[dict[str, Any]]:
    if isinstance(payload, list):
        return [r for r in payload if isinstance(r, dict)]
    if isinstance(payload, dict):
        for key in ("packages", "items", "data", "outofdate"):
            val = payload.get(key)
            if isinstance(val, list):
                return [r for r in val if isinstance(r, dict)]
    return []


def discover(
    pkgs: dict[str, PkgInfo],
    repo_cfg: dict[str, Any],
) -> list[Candidate]:
    resp = requests.get(
        API_URL, timeout=30, headers={"User-Agent": "msys2-auto-updater/1.0"}
    )
    resp.raise_for_status()
    records = _extract_records(resp.json())
    if not records:
        log.warning(
            "msys2_api returned 0 records; top-level type=%s",
            type(resp.json()).__name__,
        )
        return []

    dir_prefix = repo_cfg.get("dir_prefix", "")
    candidates: list[Candidate] = []
    unmatched_keys_logged = False

    for rec in records:
        # defensive field extraction across packages.msys2.org /api/outofdate schema variants
        name = rec.get("name") or rec.get("base") or rec.get("pkgbase")
        new_ver = (
            rec.get("new_version")
            or rec.get("upstream_version")
            or rec.get("latest_version")
            or rec.get("external_version")
        )
        if not name or not new_ver:
            if not unmatched_keys_logged:
                log.warning("Unexpected msys2_api record keys: %s", sorted(rec.keys()))
                unmatched_keys_logged = True
            continue

        # skip flagged version anomalies if present in payload
        if rec.get("flagged") or rec.get("warning") or rec.get("has_warning"):
            continue

        # match record to the target repo (mingw-w64-* vs bare MSYS2 package dir)
        if dir_prefix and not name.startswith(dir_prefix):
            continue
        if not dir_prefix and name.startswith("mingw-w64-"):
            continue

        pkg = pkgs.get(name)
        if pkg is None:
            continue

        # always compare against actual master PKGBUILD version, not cached API version
        clean_new = str(new_ver).strip()
        if clean_new == pkg.pkgver:
            continue

        candidates.append(
            Candidate(
                pkg_dir=name,
                old_ver=pkg.pkgver,
                new_ver=clean_new,
                source="msys2_api",
                pkg=pkg,
            )
        )

    log.info("msys2_api discovered %d candidates", len(candidates))
    return candidates
