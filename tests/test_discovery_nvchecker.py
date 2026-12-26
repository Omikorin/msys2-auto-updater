from __future__ import annotations

import json
import tomllib
from pathlib import Path
from typing import Any

import pytest

from bot.discovery import nvchecker_gen
from bot.models import PkgInfo
from bot.versions import VersionRule
from builders import make_pkg
from harness import Tools


def add_nvchecker(tools: Tools, versions: dict[str, str], *, noise: str = "") -> Path:
    """Install an nvchecker that reports `versions`; returns where it copies its config."""
    seen = tools.bin_dir / "seen.toml"
    events = [json.dumps({"event": "updated", "name": n, "version": v}) for n, v in versions.items()]
    tools.add(
        "nvchecker",
        "import re, shutil\n"
        f"shutil.copy(sys.argv[2], {str(seen)!r})\n"
        "key = re.search('keyfile = \"(.*)\"', open(sys.argv[2]).read())\n"
        f"if key: shutil.copy(key[1], {str(tools.bin_dir / 'key.toml')!r})\n"
        f"print({chr(10).join([noise, *events])!r})",
    )
    return seen


@pytest.mark.parametrize(
    ("fields", "expected"),
    [
        ({"msys2_references": ["purl: pkg:pypi/foo@1"]}, {"source": "pypi", "pypi": "foo"}),
        ({"msys2_references": ["purl: pkg:cargo/foo"]}, {"source": "cratesio", "cratesio": "foo"}),
        ({"msys2_references": ["purl: pkg:cpan/AUTHOR/Foo::Bar"]}, {"source": "cpan", "cpan": "Foo-Bar"}),
        (
            {"msys2_references": ["cpe: x", "purl: pkg:gem/x", "purl: pkg:github/o/r"]},
            {"source": "github", "github": "o/r", "use_max_tag": True},
        ),
        (
            {"msys2_references": ["archlinux:", "archlinux: foo"]},
            {"source": "archpkg", "archpkg": "foo", "strip_release": True},
        ),
        (
            {
                "source_urls": ["x::https://cpan.org/authors/id/A/AB/$_name-${pkgver}.tar.gz"],
                "variables": {"_name": "Foo-Bar", "pkgver": "1"},
            },
            {"source": "cpan", "cpan": "Foo-Bar"},
        ),
        (
            {"source_urls": ["https://x.org/a"], "repo_url": "https://github.com/o/r.git"},
            {"source": "github", "github": "o/r", "use_max_tag": True},
        ),
        (
            {"repo_url": "https://gitlab.com/o/r.git"},
            {"source": "gitlab", "gitlab": "o/r", "use_max_tag": True},
        ),
        (
            {"repo_url": "https://gitlab.gnome.org/GNOME/gtk/"},
            {"source": "gitlab", "gitlab": "GNOME/gtk", "use_max_tag": True, "host": "gitlab.gnome.org"},
        ),
        ({"repo_url": "https://example.org"}, None),
    ],
)
def test_infers_the_source_of_a_package(
    tools: Tools, tmp_path: Path, fields: dict[str, Any], expected: dict[str, Any] | None
) -> None:
    seen = add_nvchecker(tools, {})
    nvchecker_gen.discover({"foo": make_pkg("foo", **fields)}, None, set())
    config = tomllib.loads(seen.read_text()) if seen.is_file() else {}
    assert config.get("foo") == expected


@pytest.mark.parametrize(
    ("tag", "version"),
    [
        ("v2.0", "2.0"),
        ("foo-2.0", "2.0"),
        ("foo-v2.0", "2.0"),
        ("release-2.0", "2.0"),
        ("2_0_1", "2.0.1"),
        ("2.0_1", "2.0_1"),
        ("version", "version"),
    ],
)
def test_normalizes_tags(tools: Tools, tag: str, version: str) -> None:
    add_nvchecker(tools, {"mingw-w64-foo": tag})
    pkgs = {"mingw-w64-foo": make_pkg("mingw-w64-foo", repo_url="https://github.com/o/r")}
    found = nvchecker_gen.discover(pkgs, None, set())
    assert [(c.new_ver, c.source) for c in found] == [(version, "nvchecker")]


def github_pkgs(*names: str) -> dict[str, PkgInfo]:
    return {n: make_pkg(n, repo_url="https://github.com/o/r") for n in names}


def test_scope_ignored_and_overrides_select_the_packages(tools: Tools, tmp_path: Path) -> None:
    overrides = tmp_path / "overrides.toml"
    overrides.write_text(
        '[off]\ndisabled = true\n[custom]\nsource = "cmd"\ncmd = "echo \\"1\\""\nmax_page = 3\nuse_max_tag = false\n',
        encoding="utf-8",
    )
    seen = add_nvchecker(tools, {})
    pkgs = github_pkgs("found", "ignored", "off", "custom", "plain")

    nvchecker_gen.discover(pkgs, overrides, {"found"}, ignored_dirs={"ignored"})
    config = tomllib.loads(seen.read_text())
    assert set(config) == {"__config__", "custom", "plain"}
    assert config["custom"] == {"source": "cmd", "cmd": 'echo "1"', "max_page": 3, "use_max_tag": False}

    nvchecker_gen.discover(pkgs, tmp_path / "none.toml", {"found"}, scope="all")
    assert set(tomllib.loads(seen.read_text())) == {"__config__", *pkgs}


def test_version_rules_filter_tags_in_every_scope(tools: Tools) -> None:
    seen = add_nvchecker(tools, {"locked": "1.3.9"})
    pkgs = {**github_pkgs("locked", "found"), "pypi": make_pkg("pypi", msys2_references=["purl: pkg:pypi/x"])}
    rules = {"locked": VersionRule(series="1.3"), "pypi": VersionRule(series="1")}
    found = nvchecker_gen.discover(pkgs, None, {"locked", "found"}, version_rules=rules)
    config = tomllib.loads(seen.read_text())
    assert set(config) == {"__config__", "locked", "pypi"}
    assert config["locked"]["include_regex"] == rules["locked"].tag_regex()
    assert "include_regex" not in config["pypi"]  # only tag lists can be filtered
    assert [c.new_ver for c in found] == ["1.3.9"]


def test_does_not_run_without_packages(tools: Tools) -> None:
    add_nvchecker(tools, {})
    assert nvchecker_gen.discover({"foo": make_pkg("foo")}, None, set()) == []
    assert tools.calls("nvchecker") == []


def test_ignores_noise_unknown_and_current_versions(tools: Tools) -> None:
    noise = '\n{broken\nplain text\n{"event": "no-result"}\n{"event": "updated", "name": "a"}'
    add_nvchecker(tools, {"a": "1.0.0", "b": "2.0", "unknown": "3"}, noise=noise)
    assert [c.pkg_dir for c in nvchecker_gen.discover(github_pkgs("a", "b"), None, set())] == ["b"]


def test_reports_a_crash(tools: Tools) -> None:
    tools.add("nvchecker", "sys.exit('Error: No module named packaging')")
    with pytest.raises(RuntimeError, match="nvchecker failed with exit code 1: Error: No module named packaging"):
        nvchecker_gen.discover(github_pkgs("a"), None, set())


def test_github_token_is_passed_in_a_keyfile(tools: Tools, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GH_TOKEN", "secret")
    add_nvchecker(tools, {})
    nvchecker_gen.discover(github_pkgs("a"), None, set())
    assert tomllib.loads((tools.bin_dir / "key.toml").read_text()) == {"keys": {"github": "secret"}}
