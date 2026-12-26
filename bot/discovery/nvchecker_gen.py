from __future__ import annotations

import json
import logging
import os
import re
import subprocess
import tempfile
import tomllib
from pathlib import Path
from typing import Any

from bot.models import Candidate, PkgInfo, short_name
from bot.pkgbuild import expand_variables, update_candidate
from bot.versions import VersionRule

log = logging.getLogger(__name__)

_GH_RE = re.compile(r"https?://github\.com/([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+)")
_GL_RE = re.compile(
    r"https?://(gitlab\.com|gitlab\.gnome\.org|gitlab\.freedesktop\.org)/([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+)"
)
_CPAN_RE = re.compile(r"cpan\.org/authors/id/.+/([A-Za-z0-9_.-]+)-v?\$\{?pkgver\}?")


def _toml_quote(s: str) -> str:
    escaped = s.replace("\\", "\\\\").replace('"', '\\"')
    return f'"{escaped}"'


def _infer_nvchecker_entry(pkg: PkgInfo) -> dict[str, Any] | None:
    # prefer explicit msys2_references metadata
    for ref in pkg.msys2_references:
        if ref.startswith("purl:"):
            purl = ref.split(":", 1)[1].strip().split("@")[0]
            if purl.startswith("pkg:pypi/"):
                return {"source": "pypi", "pypi": purl.removeprefix("pkg:pypi/")}
            if purl.startswith("pkg:cargo/"):
                return {
                    "source": "cratesio",
                    "cratesio": purl.removeprefix("pkg:cargo/"),
                }
            if purl.startswith("pkg:cpan/"):
                # pkg:cpan/<AUTHOR>/<Distribution>
                dist = purl.rstrip("/").rsplit("/", 1)[-1].replace("::", "-")
                return {"source": "cpan", "cpan": dist}
            if purl.startswith("pkg:github/"):
                slug = purl.removeprefix("pkg:github/").rstrip("/")
                return {"source": "github", "github": slug, "use_max_tag": True}
        elif ref.startswith("archlinux:"):
            arch_pkg = ref.split(":", 1)[1].strip()
            if arch_pkg:
                return {"source": "archpkg", "archpkg": arch_pkg, "strip_release": True}

    # fallback to source=() URLs and msys2_repository_url / url
    urls = list(pkg.source_urls)
    if pkg.repo_url:
        urls.append(pkg.repo_url)

    # keep ${pkgver} itself, it marks where the name ends in CPAN file names
    variables = {k: v for k, v in pkg.variables.items() if k != "pkgver"}
    for raw in urls:
        url = expand_variables(raw.split("::", 1)[-1], variables)
        m = _CPAN_RE.search(url)
        if m:
            return {"source": "cpan", "cpan": m.group(1)}
        m = _GH_RE.search(url)
        if m:
            slug = m.group(1).removesuffix(".git")
            return {"source": "github", "github": slug, "use_max_tag": True}
        m = _GL_RE.search(url)
        if m:
            host, slug = m.group(1), m.group(2).removesuffix(".git")
            entry: dict[str, Any] = {
                "source": "gitlab",
                "gitlab": slug,
                "use_max_tag": True,
            }
            if host != "gitlab.com":
                entry["host"] = host
            return entry

    return None


def _normalize_tag(tag: str, pkg_dir: str) -> str:
    v = tag.strip()
    base = short_name(pkg_dir)
    for prefix in (f"{base}-v", f"{base}-", f"{base}_", "release-", "rel-", "v", "V"):
        if v.startswith(prefix) and len(v) > len(prefix) and v[len(prefix)].isdigit():
            v = v[len(prefix) :]
            break
    # convert underscore tags like 1_2_3 only if no dots exist
    if "_" in v and "." not in v and all(part.isdigit() for part in v.split("_")):
        v = v.replace("_", ".")
    return v


def _render_toml(entries: dict[str, dict[str, Any]], keyfile: Path | None) -> str:
    lines = ["[__config__]", "max_concurrency = 20"]
    if keyfile is not None:
        lines.append(f"keyfile = {_toml_quote(str(keyfile))}")
    lines.append("")

    for name, cfg in sorted(entries.items()):
        lines.append(f"[{_toml_quote(name)}]")
        for k, v in cfg.items():
            if isinstance(v, bool):
                lines.append(f"{k} = {'true' if v else 'false'}")
            elif isinstance(v, int):
                lines.append(f"{k} = {v}")
            else:
                lines.append(f"{k} = {_toml_quote(str(v))}")
        lines.append("")
    return "\n".join(lines)


def discover(
    pkgs: dict[str, PkgInfo],
    overrides_path: Path | None,
    already_found: set[str],
    scope: str = "missing",
    ignored_dirs: set[str] | None = None,
    version_rules: dict[str, VersionRule] | None = None,
) -> list[Candidate]:
    """Ask nvchecker for new versions.

    Packages with a version rule are checked in every scope, because the other
    providers only know the newest version and not the newest allowed one.
    """
    overrides: dict[str, dict[str, Any]] = {}
    if overrides_path and overrides_path.is_file():
        overrides = tomllib.loads(overrides_path.read_text(encoding="utf-8"))

    ignored = ignored_dirs or set()
    version_rules = version_rules or {}
    entries: dict[str, dict[str, Any]] = {}
    for pkg_dir, pkg in pkgs.items():
        if pkg_dir in ignored:
            continue
        if scope == "missing" and pkg_dir in already_found and pkg_dir not in version_rules:
            continue
        if pkg_dir in overrides:
            ov = dict(overrides[pkg_dir])
            if ov.pop("disabled", False):
                continue
            entries[pkg_dir] = ov
            continue
        inferred = _infer_nvchecker_entry(pkg)
        if inferred is not None:
            if pkg_dir in version_rules and inferred.get("use_max_tag"):
                inferred["include_regex"] = version_rules[pkg_dir].tag_regex()
            entries[pkg_dir] = inferred

    if not entries:
        return []

    log.info("Running nvchecker for %d packages (scope=%s)", len(entries), scope)
    with tempfile.TemporaryDirectory(prefix="nvcheck-") as tmp:
        tmp_path = Path(tmp)
        keyfile: Path | None = None
        gh_token = os.environ.get("GITHUB_TOKEN") or os.environ.get("GH_TOKEN")
        if gh_token:
            keyfile = tmp_path / "keyfile.toml"
            keyfile.write_text(f"[keys]\ngithub = {_toml_quote(gh_token)}\n", encoding="utf-8")

        cfg_path = tmp_path / "nvchecker.toml"
        cfg_path.write_text(_render_toml(entries, keyfile), encoding="utf-8")

        proc = subprocess.run(
            ["nvchecker", "-c", str(cfg_path), "--logger=json"],
            capture_output=True,
            text=True,
            check=False,
        )
    # packages that cannot be checked do not change the exit code, so this is a broken config or setup
    if proc.returncode != 0:
        raise RuntimeError(f"nvchecker failed with exit code {proc.returncode}: {proc.stderr.strip()}")

    candidates: list[Candidate] = []
    for line in proc.stdout.splitlines():
        line = line.strip()
        if not line.startswith("{"):
            continue
        try:
            ev = json.loads(line)
        except json.JSONDecodeError:
            continue
        if ev.get("event") not in ("updated", "up-to-date"):
            continue
        pkg_dir = ev.get("name")
        raw_ver = ev.get("version")
        if not pkg_dir or not raw_ver or pkg_dir not in pkgs:
            continue

        candidate = update_candidate(pkgs[pkg_dir], _normalize_tag(str(raw_ver), pkg_dir), "nvchecker")
        if candidate:
            candidates.append(candidate)

    log.info("nvchecker discovered %d candidates", len(candidates))
    return candidates
