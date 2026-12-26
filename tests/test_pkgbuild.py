from __future__ import annotations

from pathlib import Path

import pytest

from bot import pkgbuild
from builders import NEW_SHA, OLD_SHA, write_pkg


def test_read_variables_takes_the_first_scalar_assignment() -> None:
    text = "a=1\na=2\nb='x y'\nc=\"$a\" # note\nd=$(date)\ne=(1 2)\n"
    assert pkgbuild.read_variables(text) == {"a": "1", "b": "x y", "c": "$a"}


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("$name-${ver}", "foo-1.2-3"),
        ("${ver/-/.}", "1.2.3"),
        ("${dashes//-/}", "abc"),
        ("${dashes/-}", "ab-c"),
        ("$url/x", "https://foo/x"),
        ("${unknown}", "${unknown}"),
        ("${ver%.*}", "${ver%.*}"),
        ("$loop", "$loop"),
    ],
)
def test_expand_variables(value: str, expected: str) -> None:
    variables = {"name": "foo", "ver": "1.2-3", "dashes": "a-b-c", "url": "https://$name", "loop": "$loop"}
    assert pkgbuild.expand_variables(value, variables) == expected


def test_expand_variables_stops_on_growing_cycles() -> None:
    assert pkgbuild.expand_variables("$a", {"a": "x$a"}).count("x") == 10


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("source=(a 'b c' \"d $x\")", ["a", "b c", "d $x"]),
        ("source=(a # comment )\n  b)", ["a", "b"]),
        ("source=(a # comment without an end", ["a"]),
        ("source=(a\\\n  b)", ["a", "b"]),
        ('source=("${_name}"::"git+https://x"{,.sig})', ["${_name}::git+https://x{,.sig}"]),
        ('source=("a-$(echo ")")" b)', ['a-$(echo ")")', "b"]),
        ("source=($(cmd 'a)b' \\) (x)) b)", ["$(cmd 'a)b' \\) (x))", "b"]),
        ('source=(a $([[ x ]] || echo "b" "c") d)', ["a", "b", "c", "d"]),
        ("source=(${x:-$(y)} z)", ["${x:-$(y)}", "z"]),
        ('source=("a\\"b" c)', ['a\\"b', "c"]),
        ("source=('unterminated", ["unterminate"]),
        ('source=("unterminated', ["unterminate"]),
        ("source=($(cmd 'unterminated", ["$(cmd 'unterminated"]),
        ("source=($(unterminated", ["$(unterminated"]),
        ("other=(a)", []),
    ],
)
def test_extract_array(text: str, expected: list[str]) -> None:
    assert pkgbuild.extract_array(text, "source") == expected


def test_find_array_returns_the_body_position() -> None:
    text = "x=1\nsums=('a')\n"
    found = pkgbuild.find_array(text, "sums")
    assert found is not None
    words, start, end = found
    assert (words, text[start:end]) == (["a"], "'a'")


METADATA = """
_realname=foo
pkgver='1.2.3' # comment
pkgver=9
pkgrel="4"
pkgrel=9
url='https://foo.org'
msys2_repository_url='https://github.com/foo/foo'
msys2_references=('purl: pkg:pypi/foo')
depends=("${MINGW_PACKAGE_PREFIX}-bar")
makedepends=('git')
source=("https://foo.org/$pkgver.tar.gz" fix.patch)
"""


def test_parse_reads_metadata(tmp_path: Path) -> None:
    (tmp_path / "mingw-w64-foo").mkdir()
    for name in ("001-fix.patch", "002-fix.diff"):
        (tmp_path / "mingw-w64-foo" / name).touch()
    pkg = write_pkg(tmp_path, "mingw-w64-foo", METADATA)
    assert (pkg.pkgver, pkg.pkgrel, pkg.patch_count) == ("1.2.3", "4", 2)
    assert pkg.repo_url == "https://github.com/foo/foo"
    assert pkg.pypi_name == "foo"
    assert pkg.depends == ["${MINGW_PACKAGE_PREFIX}-bar"]
    assert pkg.makedepends == ["git"]
    assert pkg.source_uses_pkgver
    assert not pkg.has_pkgver_func
    assert not pkg.has_dynamic_pkgver


def test_parse_defaults(tmp_path: Path) -> None:
    pkg = write_pkg(tmp_path, "foo", "pkgver=1\n")
    assert (pkg.pkgrel, pkg.repo_url, pkg.source_uses_pkgver, pkg.git_tag_pinned) == ("1", None, True, False)


def test_parse_ignores_directories_without_a_version(tmp_path: Path) -> None:
    assert pkgbuild.parse_pkgbuild(tmp_path) is None
    (tmp_path / "PKGBUILD").write_text("pkgname=x\n", encoding="utf-8")
    assert pkgbuild.parse_pkgbuild(tmp_path) is None


@pytest.mark.parametrize(
    ("text", "pkgver"),
    [
        ("_ver=1.2\npkgver=${_ver/-/}", "1.2"),
        ("_base=1\n_ver=$_base.2\npkgver=$_ver", "1.2"),
        ("pkgver=$_unknown", "$_unknown"),
        ("_a=1\npkgver=$_a.5", "1.5"),
    ],
)
def test_parse_resolves_computed_versions(tmp_path: Path, text: str, pkgver: str) -> None:
    pkg = write_pkg(tmp_path, "foo", text)
    assert (pkg.pkgver, pkg.has_dynamic_pkgver) == (pkgver, True)


def test_parse_follows_the_variable_behind_a_computed_version(tmp_path: Path) -> None:
    text = "_ver=2025-11-05\npkgver=${_ver//-/}\nsource=(https://x/$_ver.tar.gz)\n"
    assert write_pkg(tmp_path, "foo", text).source_uses_pkgver


# (assignments, upstream version, resulting pkgver, edits); taken from real packages
@pytest.mark.parametrize(
    ("text", "upstream", "pkgver", "edits"),
    [
        ("pkgver=1.0", "1.1", "1.1", {"pkgver": "1.1"}),
        ("_v=4.2.2\npkgver=${_v}", "4.3", "4.3", {"_v": "4.3"}),
        ("_v=6.10.1\npkgver=${_v/-/}", "6.11.0", "6.11.0", {"_v": "6.11.0"}),
        ("_v=2025-11-05\npkgver=${_v//-/}", "2026-01-10", "20260110", {"_v": "2026-01-10"}),
        ("_v=1.53.0-1\npkgver=${_v/-/.}", "1.54.0-0", "1.54.0.0", {"_v": "1.54.0-0"}),
        ("_v=26.0.0\npkgver=20${_v}", "26.1.0", "2026.1.0", {"_v": "26.1.0"}),
        ("_v=26.0.0\npkgver=20${_v}", "2026.1.0", "2026.1.0", {"_v": "26.1.0"}),
        ("_b=9.2\n_p=1571\npkgver=${_b}.${_p}", "9.2.1600", "9.2.1600", {"_p": "1600"}),
        ("_b=8.3\n_p=006\npkgver=${_b}.${_p}", "8.3.007", "8.3.007", {"_p": "007"}),
        ("_b=7.1.2\n_r=-39\npkgver=${_b}${_r//-/.}", "7.1.2-40", "7.1.2.40", {"_r": "-40"}),
        ("_b=3.2\npkgver=${_b}.11", "3.2.12", "3.2.12", {"pkgver": "${_b}.12"}),
        ("_v=23.1.8\n_rc=\npkgver=${_v}${_rc/-/}", "24.1.0", "24.1.0", {"_v": "24.1.0"}),
        # hyphens
        ("pkgver=1.8.7_r2\nx=${pkgver//_/-}", "1.8.7-r3", "1.8.7_r3", {"pkgver": "1.8.7_r3"}),
        ("pkgver=2.0\n_v=$pkgver-7", "2.0-7", "2.0", {}),
        ("pkgver=2.0\n_v=${pkgver}-7", "2.1-1", "2.1_1", {"pkgver": "2.1_1", "_v": "${pkgver//_/-}"}),
    ],
)
def test_derive_version(tmp_path: Path, text: str, upstream: str, pkgver: str, edits: dict[str, str]) -> None:
    pkg = write_pkg(tmp_path, "foo", text)
    assert pkgbuild.derive_pkg_version(pkg, upstream) == pkgbuild.VersionEdit(pkgver, edits)


@pytest.mark.parametrize(
    ("text", "upstream"),
    [
        ("_v=2025-11-05\npkgver=${_v//-/}", "20260110"),  # the hyphens of the tag are unknown
        ("_b=9.2\n_p=1571\npkgver=${_b}.${_p}", "9.3.1"),  # not only the last part changed
        ("_b=8.3\n_p=006\npkgver=${_b}.${_p}", "8.3.7"),  # padding is unknown
        ("_v=26.0.0\npkgver=20${_v}", "27.1"),
        ("_v=1.0\npkgver=${_v}", "1.1-2"),  # would put a hyphen into pkgver
        ("_b=1\n_v=$_b.2\npkgver=$_v", "1.3"),
        ("_b=1\npkgver=${_b}rc", "2rc"),
        ("pkgver=$_unknown", "1.0"),
        ("pkgver=${_unknown}.1", "1.2"),
        ("pkgver=1.0", "1.0-2"),  # the source URL could not restore the hyphen
        ("pkgver=1.0", "1:2.0"),
    ],
)
def test_derive_version_refuses_to_guess(tmp_path: Path, text: str, upstream: str) -> None:
    assert pkgbuild.derive_pkg_version(write_pkg(tmp_path, "foo", text), upstream) is None


def test_update_candidate(tmp_path: Path) -> None:
    pkg = write_pkg(tmp_path, "foo", "_v=1.0-1\npkgver=${_v//-/_}")
    assert pkgbuild.update_candidate(pkg, "1.0-1", "x") is None
    cand = pkgbuild.update_candidate(pkg, "1.0-2", "x")
    assert cand is not None
    assert (cand.old_ver, cand.new_ver, cand.upstream_ver, cand.source) == ("1.0_1", "1.0_2", "1.0-2", "x")
    unsupported = pkgbuild.update_candidate(pkg, "1.0.2", "x")
    assert unsupported is not None
    assert unsupported.new_ver == "1.0.2"


@pytest.mark.parametrize(
    ("source", "uses_pkgver", "tag_pinned"),
    [
        ('"https://x/$_tag.tar.gz"', True, False),
        ('"https://x/fixed.tar.gz"', False, False),
        ('"foo::git+https://x#tag=v${pkgver}"', True, True),
        ('"git+https://x#tag=$_tag?signed"', True, True),
        ('"git+https://x#tag=v1"', False, False),
        ('"git+https://x#commit=$_c"', False, False),
        ('"git+https://x#tag=$_tag" "git+https://y"', True, False),
    ],
)
def test_parse_classifies_sources(tmp_path: Path, source: str, uses_pkgver: bool, tag_pinned: bool) -> None:
    pkg = write_pkg(tmp_path, "foo", head="_major=${pkgver%%.*}\n_tag=rel-$_major", source=source)
    assert (pkg.source_uses_pkgver, pkg.git_tag_pinned) == (uses_pkgver, tag_pinned)


def test_source_through_the_aliased_variable_counts_as_using_pkgver(tmp_path: Path) -> None:
    pkg = write_pkg(tmp_path, "foo", head="_v=1.0", pkgver="$_v", source='"https://x/$_v.tar.gz"')
    assert pkg.source_uses_pkgver


def test_parse_finds_pinned_commits_and_pkgver_function(tmp_path: Path) -> None:
    pkg = write_pkg(
        tmp_path,
        "foo",
        head="\n".join(
            [
                f"_a={OLD_SHA}",
                f"_b='{'1' * 40}'",
                "_some_commit=abcdef12",
                "_date_rev=20250101",
                f"_num_sha={'2' * 40}",
                f"_c={NEW_SHA} # note",
            ]
        ),
        tail="pkgver() {\n  echo 1\n}",
    )
    assert pkg.pinned_commit_vars == ["_a", "_c", "_some_commit", "_num_sha"]
    assert pkg.has_pkgver_func


def test_scan_repo_skips_files_hidden_and_unversioned_directories(tmp_path: Path) -> None:
    write_pkg(tmp_path, "b")
    write_pkg(tmp_path, "a")
    write_pkg(tmp_path, ".hidden")
    (tmp_path / "docs").mkdir()
    (tmp_path / "README.md").touch()
    assert list(pkgbuild.scan_repo(tmp_path)) == ["a", "b"]
