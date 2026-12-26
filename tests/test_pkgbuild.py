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
    ("text", "pkgver", "var"),
    [
        ("_ver=1.2\npkgver=${_ver}", "1.2", "_ver"),
        ("_ver=1.2\npkgver=${_ver/-/}", "1.2", "_ver"),
        ("_base=1\n_ver=$_base.2\npkgver=$_ver", "1.2", None),
        ("pkgver=$_unknown", "$_unknown", None),
        ("_a=1\npkgver=$_a.5", "1.5", None),
    ],
)
def test_parse_resolves_computed_versions(tmp_path: Path, text: str, pkgver: str, var: str | None) -> None:
    pkg = write_pkg(tmp_path, "foo", text)
    assert (pkg.pkgver, pkg.has_dynamic_pkgver, pkg.pkgver_var) == (pkgver, True, var)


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
