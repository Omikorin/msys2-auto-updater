from __future__ import annotations

import re
from pathlib import Path

from bot.models import PkgInfo

_VAR_RE = re.compile(r"^([A-Za-z_][A-Za-z0-9_]*)=(.*)$")
_PKGVER_FUNC_RE = re.compile(r"^\s*pkgver\s*\(\s*\)", re.MULTILINE)
_ARRAY_RE_CACHE: dict[str, re.Pattern[str]] = {}
_ARRAY_TOKEN_RE = re.compile(r"(?<!\S)#[^\n]*|((?:[^\s'\"]+|'[^']*'|\"[^\"]*\")+)")
_WORD_PART_RE = re.compile(r"'([^']*)'|\"([^\"]*)\"|([^\s'\"]+)")
_FULL_SHA_VAR_RE = re.compile(
    r"^(_[A-Za-z0-9_]+)=['\"]?([0-9a-fA-F]{40})['\"]?\s*(?:#.*)?$",
    re.MULTILINE,
)
_NAMED_COMMIT_VAR_RE = re.compile(
    r"^(_[A-Za-z0-9_]*(?:commit|rev|sha|hash))=['\"]?([0-9a-fA-F]{8,40})['\"]?\s*(?:#.*)?$",
    re.MULTILINE | re.IGNORECASE,
)
_ASSIGN_RE = re.compile(r"^([A-Za-z_][A-Za-z0-9_]*)=(.+)$", re.MULTILINE)


def _pkgver_var_regex(text: str) -> re.Pattern[str]:
    derived = {"pkgver"}
    assignments = _ASSIGN_RE.findall(text)
    changed = True
    while changed:
        changed = False
        var_re = re.compile(
            r"\$(?:"
            + "|".join(rf"{re.escape(v)}\b|\{{{re.escape(v)}\b" for v in derived)
            + r")"
        )
        for var_name, rhs in assignments:
            if var_name not in derived and var_re.search(rhs):
                derived.add(var_name)
                changed = True

    return re.compile(
        r"\$(?:"
        + "|".join(rf"{re.escape(v)}\b|\{{{re.escape(v)}\b" for v in derived)
        + r")"
    )


def _source_uses_pkgver(text: str, sources: list[str]) -> bool:
    if not sources:
        return True
    var_re = _pkgver_var_regex(text)
    return any(var_re.search(s) for s in sources)


def _is_tag_pinned_git_release(text: str, sources: list[str]) -> bool:
    """True when every git+ source is pinned to a #tag= derived from pkgver."""
    git_urls = [
        raw.split("::", 1)[-1]
        for raw in sources
        if raw.split("::", 1)[-1].startswith("git+")
    ]
    if not git_urls:
        return False

    var_re = _pkgver_var_regex(text)
    for url in git_urls:
        if "#tag=" not in url:
            return False
        tag_part = url.split("#tag=", 1)[1].split("?", 1)[0]
        if not var_re.search(tag_part):
            return False
    return True


def _find_pinned_commit_vars(text: str) -> list[str]:
    found: dict[str, None] = {}
    for m in _FULL_SHA_VAR_RE.finditer(text):
        if not m.group(2).isdigit():
            found[m.group(1)] = None
    for m in _NAMED_COMMIT_VAR_RE.finditer(text):
        val = m.group(2)
        if not val.isdigit() or len(val) == 40:
            found[m.group(1)] = None
    return list(found)


def _source_uses_pkgver(text: str, sources: list[str]) -> bool:
    """Return True if any source=() entry references pkgver directly or via a derived var."""
    if not sources:
        return True  # don't false-positive on arch-specific source_*=() arrays

    derived = {"pkgver"}
    assignments = _ASSIGN_RE.findall(text)
    changed = True
    while changed:
        changed = False
        var_re = re.compile(
            r"\$(?:"
            + "|".join(rf"{re.escape(v)}\b|\{{{re.escape(v)}\b" for v in derived)
            + r")"
        )
        for var_name, rhs in assignments:
            if var_name not in derived and var_re.search(rhs):
                derived.add(var_name)
                changed = True

    var_re = re.compile(
        r"\$(?:"
        + "|".join(rf"{re.escape(v)}\b|\{{{re.escape(v)}\b" for v in derived)
        + r")"
    )
    return any(var_re.search(s) for s in sources)


def _strip_quotes(val: str) -> str:
    val = val.strip()
    if len(val) >= 2 and val[0] == val[-1] and val[0] in ("'", '"'):
        return val[1:-1]
    return val


def _extract_array(text: str, name: str) -> list[str]:
    pat = _ARRAY_RE_CACHE.get(name)
    if pat is None:
        pat = re.compile(rf"^\s*{re.escape(name)}=\((.*?)\)", re.MULTILINE | re.DOTALL)
        _ARRAY_RE_CACHE[name] = pat
    m = pat.search(text)
    if not m:
        return []

    results: list[str] = []
    for tok_match in _ARRAY_TOKEN_RE.finditer(m.group(1)):
        raw_word = tok_match.group(1)
        if not raw_word:
            continue  # shell comment
        val = "".join(
            p.group(1) or p.group(2) or p.group(3) or ""
            for p in _WORD_PART_RE.finditer(raw_word)
        )
        if val:
            results.append(val)
    return results


def parse_pkgbuild(pkg_dir_path: Path) -> PkgInfo | None:
    pb = pkg_dir_path / "PKGBUILD"
    if not pb.is_file():
        return None
    text = pb.read_text(encoding="utf-8", errors="replace")

    pkgver = ""
    pkgrel = ""
    repo_url: str | None = None
    for line in text.splitlines():
        m = _VAR_RE.match(line.strip())
        if not m:
            continue
        k, v = m.group(1), m.group(2).split("#", 1)[0].strip()
        if k == "pkgver" and not pkgver:
            pkgver = _strip_quotes(v)
        elif k == "pkgrel" and not pkgrel:
            pkgrel = _strip_quotes(v)
        elif (
            k == "msys2_repository_url"
            and repo_url is None
            or k == "url"
            and repo_url is None
        ):
            repo_url = _strip_quotes(v)

    if not pkgver:
        return None

    has_dynamic = any(tok in pkgver for tok in ("$", "`", "("))
    has_pkgver_func = bool(_PKGVER_FUNC_RE.search(text))
    patch_count = sum(
        1
        for p in pkg_dir_path.iterdir()
        if p.is_file() and p.suffix in (".patch", ".diff")
    )

    refs = _extract_array(text, "msys2_references")
    sources = _extract_array(text, "source")
    depends = _extract_array(text, "depends")
    makedepends = _extract_array(text, "makedepends")
    pinned_commit_vars = _find_pinned_commit_vars(text)
    source_uses_pkgver = _source_uses_pkgver(text, sources)
    git_tag_pinned=_is_tag_pinned_git_release(text, sources)

    return PkgInfo(
        pkg_dir=pkg_dir_path.name,
        path=pkg_dir_path,
        pkgver=pkgver,
        pkgrel=pkgrel or "1",
        patch_count=patch_count,
        has_pkgver_func=has_pkgver_func,
        has_dynamic_pkgver=has_dynamic,
        msys2_references=refs,
        repo_url=repo_url,
        source_urls=sources,
        depends=depends,
        makedepends=makedepends,
        pinned_commit_vars=pinned_commit_vars,
        source_uses_pkgver=source_uses_pkgver,
        git_tag_pinned=git_tag_pinned,
        raw_text=text,
    )


def scan_repo(repo_path: Path) -> dict[str, PkgInfo]:
    pkgs: dict[str, PkgInfo] = {}
    for child in sorted(repo_path.iterdir()):
        if not child.is_dir() or child.name.startswith("."):
            continue
        info = parse_pkgbuild(child)
        if info is not None:
            pkgs[child.name] = info
    return pkgs
