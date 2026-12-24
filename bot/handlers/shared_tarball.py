from __future__ import annotations

import os
import re
import subprocess
import sys
import tempfile
from pathlib import Path

from bot.handlers.base import register_group
from bot.handlers.standard import StandardHandler, bump_pkgbuild_version
from bot.models import Candidate, PRPlan, UpdateResult
from bot.pkgbuild import parse_pkgbuild

_HASH_TOKEN = re.compile(r"['\"]([0-9a-fA-F]{32,128})['\"]")
_SKIP_SUFFIXES = (".sig", ".asc", ".sign")


def _extract_hash_map(pkg_dir: Path) -> dict[str, str]:
    """Read old_hash -> new_hash pairs from git diff on the primary PKGBUILD."""
    diff = subprocess.run(
        ["git", "diff", "-U0", "--", "PKGBUILD"],
        check=False,
        cwd=pkg_dir,
        capture_output=True,
        text=True,
    ).stdout

    old_hashes: list[str] = []
    new_hashes: list[str] = []
    for line in diff.splitlines():
        if line.startswith("-") and not line.startswith("---"):
            old_hashes.extend(_HASH_TOKEN.findall(line))
        elif line.startswith("+") and not line.startswith("+++"):
            new_hashes.extend(_HASH_TOKEN.findall(line))

    if not old_hashes or len(old_hashes) != len(new_hashes):
        return {}
    return {
        old: new for old, new in zip(old_hashes, new_hashes, strict=True) if old != new
    }


def _count_hashed_remote_sources(pkg_dir: Path) -> int:
    """Count remote source=() entries that expect a real checksum (not SKIP/VCS)."""
    info = parse_pkgbuild(pkg_dir)
    if info is None:
        return -1
    count = 0
    for raw in info.source_urls:
        url = raw.split("::", 1)[-1]
        if "://" not in url or url.startswith("git+"):
            continue
        clean_url = url.split("#", 1)[0].split("?", 1)[0].lower()
        if clean_url.endswith(_SKIP_SUFFIXES):
            continue
        count += 1
    return count


class SharedTarballHandler:
    name = "shared_tarball"

    def __init__(self) -> None:
        self._standard = StandardHandler()

    def apply_plan(
        self,
        repo_path: Path,
        plan: PRPlan,
        extra_env: dict[str, str],
    ) -> dict[str, UpdateResult]:
        if not plan.items:
            return {}

        # put primary first so it always runs updpkgsums and commits first
        primary_dir = plan.primary or plan.items[0].pkg_dir
        primary = next(
            (c for c in plan.items if c.pkg_dir == primary_dir), plan.items[0]
        )
        siblings = [c for c in plan.items if c.pkg_dir != primary.pkg_dir]
        plan.items = [primary, *siblings]

        results: dict[str, UpdateResult] = {}

        with tempfile.TemporaryDirectory(prefix="msys2-srcdest-") as tmp_srcdest:
            if sys.platform != "win32" and os.geteuid() == 0:
                subprocess.run(["chown", "builder:builder", tmp_srcdest], check=True)
            shared_env = {**extra_env, "SRCDEST": tmp_srcdest}

            # run updpkgsums once on the primary package
            p_path = repo_path / primary.pkg_dir
            p_res = self._standard.apply(
                p_path, primary.old_ver, primary.new_ver, shared_env
            )
            results[primary.pkg_dir] = p_res
            if not p_res.ok:
                return results

            hash_map = _extract_hash_map(p_path)

            # propagate hashes to siblings; fall back to cached SRCDEST updpkgsums if needed
            for item in siblings:
                s_path = repo_path / item.pkg_dir
                results[item.pkg_dir] = self._update_sibling(
                    s_path, item, hash_map, shared_env
                )

        return results

    def _update_sibling(
        self,
        pkg_dir: Path,
        item: Candidate,
        hash_map: dict[str, str],
        shared_env: dict[str, str],
    ) -> UpdateResult:
        pb = pkg_dir / "PKGBUILD"
        remote_count = _count_hashed_remote_sources(pkg_dir)

        if hash_map and remote_count > 0:
            text = pb.read_text(encoding="utf-8")
            matched = 0
            new_text = text
            for old_h, new_h in hash_map.items():
                if old_h in new_text:
                    new_text = new_text.replace(old_h, new_h)
                    matched += 1

            # only skip updpkgsums when every remote tarball in this sibling was matched
            if matched == remote_count:
                pb.write_text(new_text, encoding="utf-8")
                ok, err_msg = bump_pkgbuild_version(pb, item.new_ver)
                if ok:
                    return UpdateResult(
                        True, "reused primary tarball hash (skipped download)"
                    )
                # Revert before fallback if version bump failed
                subprocess.run(
                    ["git", "checkout", "--", "PKGBUILD"], check=False, cwd=pkg_dir
                )
                return UpdateResult(False, err_msg)

        # fallback: sibling has extra remote sources or a different old hash.
        # because SRCDEST holds the primary tarball, the shared archive won't re-download.
        return self._standard.apply(pkg_dir, item.old_ver, item.new_ver, shared_env)


register_group(SharedTarballHandler())
