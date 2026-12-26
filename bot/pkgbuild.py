from __future__ import annotations

import re
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path

from bot.models import Candidate, PkgInfo

_VAR_RE = re.compile(r"^([A-Za-z_][A-Za-z0-9_]*)=(.*)$")
_PKGVER_FUNC_RE = re.compile(r"^\s*pkgver\s*\(\s*\)", re.MULTILINE)
_ECHO_RE = re.compile(r"(?:^|(?<=[\s;|&]))echo(?=\s)")
_FULL_SHA_VAR_RE = re.compile(
    r"^(_[A-Za-z0-9_]+)=['\"]?([0-9a-fA-F]{40})['\"]?\s*(?:#.*)?$",
    re.MULTILINE,
)
_NAMED_COMMIT_VAR_RE = re.compile(
    r"^(_[A-Za-z0-9_]*(?:commit|rev|sha|hash))=['\"]?([0-9a-fA-F]{8,40})['\"]?\s*(?:#.*)?$",
    re.MULTILINE | re.IGNORECASE,
)
_ASSIGN_RE = re.compile(r"^([A-Za-z_][A-Za-z0-9_]*)=(.+)$", re.MULTILINE)

# top-level scalar assignments; anything with command substitution is left out
_SCALAR_RE = re.compile(
    r"^([A-Za-z_][A-Za-z0-9_]*)="
    r"(?:'([^'\n]*)'|\"([^\"\n`]*)\"|([^\s'\"`#;()]*))[ \t]*(?:#.*)?$",
    re.MULTILINE,
)
# $var, ${var}, ${var/old/new} and ${var//old/new} with a literal pattern
_EXPANSION_RE = re.compile(
    r"\$(?:([A-Za-z_]\w*)"
    r"|\{([A-Za-z_]\w*)(?:(//?)([^/}*?\[\]\\$#%]+)(?:/([^}$]*))?)?\})"
)

# ${pkgver//_/-}, used where upstream has a hyphen that pkgver must not contain
_HYPHEN_RESTORE_RE = re.compile(r"\$\{pkgver//?_/-\}")
_HYPHEN_SUFFIX_RE = re.compile(r"\$(?:pkgver|\{pkgver\})-\d+")
_VALID_PKGVER_RE = re.compile(r"[^\s:/-]+")


def read_variables(text: str) -> dict[str, str]:
    """Return raw values of top-level scalar assignments (the first one wins)."""
    out: dict[str, str] = {}
    for name, single, double, bare in _SCALAR_RE.findall(text):
        out.setdefault(name, single or double or bare)
    return out


def expand_variables(value: str, variables: dict[str, str]) -> str:
    """Expand simple shell references; unsupported or unknown ones stay as they are."""

    def replace(m: re.Match[str]) -> str:
        name = m.group(1) or m.group(2)
        if name not in variables:
            return m.group(0)
        val = variables[name]
        if m.group(3):
            count = -1 if m.group(3) == "//" else 1
            val = val.replace(m.group(4), m.group(5) or "", count)
        return val

    for _ in range(10):  # nested references; the bound guards against cycles
        expanded = _EXPANSION_RE.sub(replace, value)
        if expanded == value:
            break
        value = expanded
    return value


def has_hyphen_restore(text: str) -> bool:
    return bool(_HYPHEN_RESTORE_RE.search(text))


def is_computed(value: str) -> bool:
    return any(tok in value for tok in ("$", "`", "("))


@dataclass(frozen=True)
class VersionEdit:
    """How to bring a PKGBUILD to an upstream version."""

    pkgver: str  # what makepkg will see
    assignments: dict[str, str]  # variable -> new right-hand side


def _find_version_part(expr: str, variables: dict[str, str]) -> tuple[str, int] | None:
    """Locate the part of a computed pkgver that changes between releases.

    Returns the variable to edit and where its part starts in the expression. That is
    the last expansion in `${_pkgver//-/}`, `20${_ver}` or `${_base}.${_patch}`, or the
    number in `${_base}.11`, which belongs to pkgver itself. Expansions at the end that
    are empty for this release (`${_version}${_rc/-/}`) are ignored.
    """
    if m := re.fullmatch(r"(.*\.)\d+", expr):
        return "pkgver", m.end(1)

    end = len(expr)
    for m in reversed(list(_EXPANSION_RE.finditer(expr))):
        if m.end() != end:
            break
        name = m.group(1) or m.group(2)
        if name in variables and not expand_variables(m.group(0), variables):
            end = m.start()
            continue
        if is_computed(variables.get(name, "$")):
            break
        return name, m.start()
    return None


def _same_shape(old: str, new: str) -> bool:
    """True if both have the same separators, like 2025-11-05 and 2026-01-10."""
    if re.sub(r"\d+", "0", old) != re.sub(r"\d+", "0", new):
        return False
    padded = any(len(n) > 1 and n.startswith("0") for n in re.findall(r"\d+", old))
    return not padded or len(old) == len(new)


def _derive_computed(expr: str, variables: dict[str, str], upstream: str) -> VersionEdit | None:
    part = _find_version_part(expr, variables)
    current = expand_variables(expr, variables)
    if part is None or is_computed(current):
        return None
    name, start = part
    head = expand_variables(expr[:start], variables)
    # a head like the century in 20${_ver} may be missing upstream
    if not upstream.startswith(head) and not head.isdigit():
        return None
    value = upstream.removeprefix(head)

    prefix = expr[:start] if name == "pkgver" else ""
    old = expr[start:] if name == "pkgver" else variables[name]
    edited = {**variables, name: prefix + value}
    pkgver = expand_variables(edited["pkgver"] if name == "pkgver" else expr, edited)
    # providers may report 20251105 for 2025-11-05, which would break the source URL;
    # only a variable that is used unchanged can take a version of any shape
    verbatim = not head and current == old and pkgver == value
    if not verbatim and not _same_shape(old, value):
        return None
    return VersionEdit(pkgver, {name: prefix + value})


def derive_version(
    expr: str, variables: dict[str, str], upstream: str, *, restores_hyphens: bool = False
) -> VersionEdit | None:
    """Work out the edits for an upstream version; None if the PKGBUILD cannot express it.

    `expr` is the right-hand side of pkgver=. makepkg does not allow hyphens in pkgver, so
    a literal one gets an underscore instead, provided that the PKGBUILD turns it back.
    """
    if is_computed(expr):
        edit = _derive_computed(expr, variables, upstream)
    elif "-" not in upstream:
        edit = VersionEdit(upstream, {"pkgver": upstream})
    else:
        pkgver = upstream.replace("-", "_")
        # `_pkgver=$pkgver-7` has the suffix hardcoded
        suffixed = [name for name, value in variables.items() if _HYPHEN_SUFFIX_RE.fullmatch(value)]
        if any(expand_variables(variables[name], variables) == upstream for name in suffixed):
            edit = VersionEdit(expr, {})
        elif suffixed or restores_hyphens:
            edit = VersionEdit(pkgver, {"pkgver": pkgver, **dict.fromkeys(suffixed, "${pkgver//_/-}")})
        else:
            edit = None
    if edit is None or not _VALID_PKGVER_RE.fullmatch(edit.pkgver):
        return None
    return edit


def derive_pkg_version(pkg: PkgInfo, upstream: str) -> VersionEdit | None:
    return derive_version(pkg.pkgver_expr, pkg.variables, upstream, restores_hyphens=pkg.restores_hyphens)


def update_candidate(pkg: PkgInfo, upstream: str, source: str) -> Candidate | None:
    """Candidate for an upstream version, or None if the package already has it.

    A version the PKGBUILD cannot express is still returned, so that the filters can
    report why the package is skipped.
    """
    edit = derive_pkg_version(pkg, upstream)
    new_ver = edit.pkgver if edit else upstream
    if new_ver == pkg.pkgver:
        return None
    return Candidate(pkg.pkg_dir, pkg.pkgver, new_ver, source, pkg=pkg, upstream_ver=upstream)


def var_ref_regex(names: Iterable[str]) -> re.Pattern[str]:
    """Match `$name` or `${name...}` for any of the given shell variables."""
    alternatives = "|".join(rf"{re.escape(v)}\b|\{{{re.escape(v)}\b" for v in names)
    return re.compile(rf"\$(?:{alternatives})")


def _pkgver_var_regex(text: str, pkgver_var: str) -> re.Pattern[str]:
    """Match references to pkgver or to any variable derived from it."""
    derived = {"pkgver", pkgver_var}
    assignments = _ASSIGN_RE.findall(text)
    while True:
        var_re = var_ref_regex(derived)
        new = {name for name, rhs in assignments if var_re.search(rhs)} - derived
        if not new:
            return var_re
        derived |= new


def _is_tag_pinned_git_release(sources: list[str], pkgver_re: re.Pattern[str]) -> bool:
    """True when every git+ source is pinned to a #tag= derived from pkgver."""
    git_urls = [raw.split("::", 1)[-1] for raw in sources if raw.split("::", 1)[-1].startswith("git+")]
    if not git_urls:
        return False

    for url in git_urls:
        if "#tag=" not in url:
            return False
        tag_part = url.split("#tag=", 1)[1].split("?", 1)[0]
        if not pkgver_re.search(tag_part):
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


def _source_uses_pkgver(sources: list[str], pkgver_re: re.Pattern[str]) -> bool:
    """Return True if any source=() entry references pkgver directly or via a derived var."""
    if not sources:
        return True  # don't false-positive on arch-specific source_*=() arrays
    return any(pkgver_re.search(s) for s in sources)


def _strip_quotes(val: str) -> str:
    val = val.strip()
    if len(val) >= 2 and val[0] == val[-1] and val[0] in ("'", '"'):
        return val[1:-1]
    return val


def _skip_nested(text: str, i: int, opener: str, closer: str) -> int:
    """Return the index after the closer matching an already consumed opener."""
    depth = 1
    while i < len(text):
        c = text[i]
        if c == "\\":
            i += 1
        elif c == "'":
            i = text.find("'", i + 1)
            if i < 0:
                break
        elif c == '"':
            i = _skip_double_quoted(text, i + 1)
            continue
        elif c == opener:
            depth += 1
        elif c == closer:
            depth -= 1
            if depth == 0:
                return i + 1
        i += 1
    return len(text)


def _skip_double_quoted(text: str, i: int) -> int:
    """Return the index after the closing quote of an already opened string."""
    while i < len(text):
        c = text[i]
        if c == "\\":
            i += 2
        elif c == '"':
            return i + 1
        elif text.startswith("$(", i):
            i = _skip_nested(text, i + 2, "(", ")")
        else:
            i += 1
    return len(text)


def _echoed_words(command: str) -> list[str]:
    """Words printed by `[[ cond ]] || echo "a" "b"`, whatever the condition is."""
    out: list[str] = []
    for m in _ECHO_RE.finditer(command):
        words, _ = _scan_words(command, m.end(), ";|&")
        out.extend(words)
    return out


def _scan_words(text: str, i: int, terminators: str) -> tuple[list[str], int]:
    """Split shell words from i up to an unquoted terminator; returns its index too."""
    words: list[str] = []
    word: str | None = None
    while i < len(text) and text[i] not in terminators:
        c = text[i]
        end = i + 1
        if c.isspace() or text.startswith("\\\n", i):
            if word:
                words.append(word)
            word = None
        elif c == "#" and word is None:
            newline = text.find("\n", i)
            end = len(text) if newline < 0 else newline
        elif c == "'":
            close = text.find("'", i + 1)
            end = len(text) if close < 0 else close + 1
            word = (word or "") + text[i + 1 : end - 1]
        elif c == '"':
            end = _skip_double_quoted(text, i + 1)
            word = (word or "") + text[i + 1 : end - 1]
        elif text.startswith("$(", i):
            end = _skip_nested(text, i + 2, "(", ")")
            echoed = _echoed_words(text[i + 2 : end - 1]) if word is None else []
            if echoed:
                words.extend(echoed)
            else:
                word = (word or "") + text[i:end]
        elif text.startswith("${", i):
            end = _skip_nested(text, i + 2, "{", "}")
            word = (word or "") + text[i:end]
        else:
            word = (word or "") + c
        i = end
    if word:
        words.append(word)
    return words, i


def find_array(text: str, name: str) -> tuple[list[str], int, int] | None:
    """Return (words, body_start, body_end) of the first `name=(...)` assignment."""
    m = re.search(rf"^\s*{re.escape(name)}=\(", text, re.MULTILINE)
    if not m:
        return None
    words, end = _scan_words(text, m.end(), ")")
    return words, m.end(), end


def extract_array(text: str, name: str) -> list[str]:
    found = find_array(text, name)
    return found[0] if found else []


def parse_pkgbuild(pkg_dir_path: Path) -> PkgInfo | None:
    pb = pkg_dir_path / "PKGBUILD"
    if not pb.is_file():
        return None
    text = pb.read_text(encoding="utf-8", errors="replace")

    pkgver = ""
    pkgrel = ""
    urls: dict[str, str] = {}
    for line in text.splitlines():
        m = _VAR_RE.match(line.strip())
        if not m:
            continue
        k, v = m.group(1), m.group(2).split("#", 1)[0].strip()
        if k == "pkgver" and not pkgver:
            pkgver = _strip_quotes(v)
        elif k == "pkgrel" and not pkgrel:
            pkgrel = _strip_quotes(v)
        elif k in ("msys2_repository_url", "url"):
            urls.setdefault(k, _strip_quotes(v))

    if not pkgver:
        return None

    variables = read_variables(text)
    has_dynamic = is_computed(pkgver)
    pkgver_expr = pkgver
    version_part = _find_version_part(pkgver, variables) if has_dynamic else None
    if has_dynamic:
        resolved = expand_variables(pkgver, variables)
        if not is_computed(resolved):
            pkgver = resolved
    has_pkgver_func = bool(_PKGVER_FUNC_RE.search(text))
    patch_count = sum(1 for p in pkg_dir_path.iterdir() if p.is_file() and p.suffix in (".patch", ".diff"))

    refs = extract_array(text, "msys2_references")
    sources = extract_array(text, "source")
    depends = extract_array(text, "depends")
    makedepends = extract_array(text, "makedepends")
    pkgver_re = _pkgver_var_regex(text, version_part[0] if version_part else "pkgver")

    return PkgInfo(
        pkg_dir=pkg_dir_path.name,
        path=pkg_dir_path,
        pkgver=pkgver,
        pkgrel=pkgrel or "1",
        patch_count=patch_count,
        has_pkgver_func=has_pkgver_func,
        has_dynamic_pkgver=has_dynamic,
        pkgver_expr=pkgver_expr,
        restores_hyphens=has_hyphen_restore(text),
        msys2_references=refs,
        repo_url=urls.get("msys2_repository_url") or urls.get("url"),
        source_urls=sources,
        depends=depends,
        makedepends=makedepends,
        variables=variables,
        pinned_commit_vars=_find_pinned_commit_vars(text),
        source_uses_pkgver=_source_uses_pkgver(sources, pkgver_re),
        git_tag_pinned=_is_tag_pinned_git_release(sources, pkgver_re),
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
