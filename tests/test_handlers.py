from __future__ import annotations

import os
import subprocess
from pathlib import Path
from typing import Any

import pytest

from bot.handlers import common
from bot.handlers.base import get_group_handler, get_handler
from bot.models import PRPlan, UpdateResult
from bot.pkgbuild import extract_array, scan_repo
from builders import NEW_SHA, OLD_SHA, OLD_SUM, make_candidate, pkgbuild_text, write_pkg, write_sdist
from harness import Server, Tools, commit_all, init_repo


@pytest.fixture
def repo(tmp_path: Path, tools: Tools) -> Path:
    tools.add_updpkgsums()
    return init_repo(tmp_path / "repo")


def apply(name: str, pkg_dir: Path, new_ver: str = "1.0.1", **kwargs: Any) -> UpdateResult:
    commit_all(pkg_dir.parent)
    return get_handler(name).apply(pkg_dir, "1.0.0", new_ver, {}, **kwargs)


def read(pkg_dir: Path) -> str:
    return (pkg_dir / "PKGBUILD").read_text(encoding="utf-8")


def test_unknown_handlers_are_reported() -> None:
    with pytest.raises(KeyError, match=r"Unknown handler 'x'.*standard"):
        get_handler("x")
    with pytest.raises(KeyError, match=r"Unknown group handler 'x'.*shared_tarball"):
        get_group_handler("x")


# editing helpers


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("pkgver=1.0\npkgrel=3\n", "pkgver=2.0\npkgrel=1\n"),
        ("pkgver='1.0' # x\npkgrel=\"3\"\n", "pkgver='2.0' # x\npkgrel=\"1\"\n"),
        ("_v=1.0\npkgver=${_v}\npkgrel=3\n", "_v=2.0\npkgver=${_v}\npkgrel=1\n"),
        ("_a=2\npkgver=$_a.1\npkgrel=3\n", "_a=2\npkgver=$_a.0\npkgrel=1\n"),
        ("_a=1\npkgver=$_a.1\n", None),
        ("_v=1.0\nexport pkgver=1.0\npkgver=$(cat x)\n", None),
        ("pkgname=x\n", None),
    ],
)
def test_set_version(text: str, expected: str | None) -> None:
    assert common.set_version(text, "2.0") == expected


def test_set_version_restores_hyphens_in_other_variables() -> None:
    text = "pkgver=2.0.1\n_pkgver=$pkgver-7 # tag\npkgrel=2\n"
    assert common.set_version(text, "2.0.1-8") == "pkgver=2.0.1_8\n_pkgver=${pkgver//_/-} # tag\npkgrel=1\n"


def test_set_version_gives_up_on_values_it_cannot_replace() -> None:
    assert common.set_version("_v='1.0 2'\npkgver=${_v}\n", "2.0") is None


def test_set_commit_var() -> None:
    assert common.set_commit_var(f"_commit='{OLD_SHA}' # x\n", "_commit", NEW_SHA) == (
        f"_commit='{NEW_SHA}' # x\n",
        OLD_SHA,
    )
    assert common.set_commit_var("_commit=$x\n", "_commit", NEW_SHA) is None


def test_updpkgsums_timeout_is_a_failure(monkeypatch: pytest.MonkeyPatch, tools: Tools, tmp_path: Path) -> None:
    tools.add("updpkgsums", "import time; time.sleep(30)")
    proc = common.run_updpkgsums(tmp_path, {}, timeout=1)
    assert common.updpkgsums_error(proc) == "updpkgsums failed: timed out after 1s"


def test_updpkgsums_error_without_output() -> None:
    assert common.updpkgsums_error(subprocess.CompletedProcess([], 1, "", "")) == "updpkgsums failed: unknown error"


def test_root_drops_privileges_to_the_builder_user(
    monkeypatch: pytest.MonkeyPatch, tools: Tools, tmp_path: Path
) -> None:
    monkeypatch.setattr(os, "geteuid", lambda: 0)
    tools.add("chown", "")
    tools.add("runuser", "")
    assert common.run_updpkgsums(tmp_path, {"MSYSTEM": "UCRT64"}).returncode == 0
    assert tools.calls("chown") == [["-R", "builder:builder", str(tmp_path)]]
    assert tools.calls("runuser") == [["-u", "builder", "--", "env", "MSYSTEM=UCRT64", "updpkgsums"]]


# standard


def test_standard_updates_version_and_checksums(repo: Path) -> None:
    pkg_dir = write_pkg(repo, "foo", pkgrel="4").path
    res = apply("standard", pkg_dir)
    assert res.ok, res.message
    text = read(pkg_dir)
    assert "pkgver=1.0.1\npkgrel=1\n" in text
    assert OLD_SUM not in text


@pytest.mark.parametrize(
    ("kwargs", "message"),
    [
        ({"pkgver": "$_x"}, "could not locate single pkgver= assignment"),
        ({"tail": "if then"}, "bash -n failed"),
        ({"source": '"https://missing/$pkgver"'}, "updpkgsums failed: ==> ERROR: Failure while downloading |"),
        ({"sums": "SKIP"}, "updpkgsums succeeded but no checksum changed"),
    ],
)
def test_standard_failures(repo: Path, kwargs: dict[str, str], message: str) -> None:
    res = apply("standard", write_pkg(repo, "foo", **kwargs).path)
    assert not res.ok
    assert message in res.message


@pytest.mark.parametrize(("dependency", "ok"), [("dep", True), ("other", False)])
def test_standard_checks_the_downloaded_sdist(
    repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, dependency: str, ok: bool
) -> None:
    downloads = tmp_path / "downloads"
    downloads.mkdir()
    write_sdist(downloads / "foo.tar.gz", f'[project]\ndependencies = ["{dependency}"]')
    monkeypatch.setenv("FAKE_DOWNLOADS", str(downloads))
    pkg_dir = write_pkg(repo, "python-foo", tail="depends=(python-dep)").path
    res = apply("standard", pkg_dir, pkgs=scan_repo(repo))
    assert res.ok == ok
    if not ok:
        assert res.message == "pyproject_new_dep:other"
    assert not (pkg_dir / "foo.tar.gz").exists()


def test_standard_does_not_inspect_other_packages(repo: Path) -> None:
    assert apply("standard", write_pkg(repo, "foo").path, pkgs=scan_repo(repo)).ok


# rebuild


def test_rebuild_bumps_pkgrel(repo: Path) -> None:
    pkg_dir = write_pkg(repo, "foo", pkgrel="'4'").path
    assert apply("rebuild", pkg_dir).ok
    assert "pkgver=1.0.0\npkgrel='5'\n" in read(pkg_dir)


@pytest.mark.parametrize(
    ("kwargs", "message"),
    [({"pkgrel": "$x"}, "could not locate integer pkgrel"), ({"tail": "if then"}, "bash -n failed")],
)
def test_rebuild_failures(repo: Path, kwargs: dict[str, str], message: str) -> None:
    res = apply("rebuild", write_pkg(repo, "foo", **kwargs).path)
    assert not res.ok
    assert message in res.message


# github_submodule

SUBMODULE = {"repo": "o/r", "submodules": {"_sub_commit": "/deps/sub"}}
SUBMODULE_PATH = "/github/repos/o/r/contents/deps/sub"


@pytest.mark.parametrize(
    ("sha", "note"), [(NEW_SHA, "_sub_commit: aaaaaaaa -> bbbbbbbb"), (OLD_SHA, "_sub_commit: unchanged (aaaaaaaa)")]
)
def test_submodule_commit_follows_the_release(
    repo: Path, server: Server, monkeypatch: pytest.MonkeyPatch, sha: str, note: str
) -> None:
    monkeypatch.setenv("GITHUB_TOKEN", "secret")
    server.json(SUBMODULE_PATH, {"type": "submodule", "sha": sha})
    pkg_dir = write_pkg(repo, "foo", head=f"_sub_commit={OLD_SHA}").path
    res = apply("github_submodule", pkg_dir, config=SUBMODULE)
    assert res.ok, res.message
    assert note in res.message
    assert f"_sub_commit={sha}" in read(pkg_dir)
    path, headers = server.requests[0]
    assert path == f"{SUBMODULE_PATH}?ref=v1.0.1"
    assert headers["Authorization"] == "Bearer secret"


@pytest.mark.parametrize(
    ("payload", "status", "message"),
    [
        ({}, 404, "GitHub API 404 for o/r@v1.0.1:/deps/sub"),
        ([], 200, "expected submodule at o/r@v1.0.1:/deps/sub, got 'list'"),
        ({"type": "file"}, 200, "got 'file'"),
        ({"type": "submodule", "sha": "x"}, 200, "invalid submodule sha 'x'"),
        ({"type": "submodule", "sha": NEW_SHA}, 200, "could not locate _sub_commit=<hex>"),
    ],
)
def test_submodule_lookup_failures(repo: Path, server: Server, payload: object, status: int, message: str) -> None:
    server.json(SUBMODULE_PATH, payload, status)
    res = apply("github_submodule", write_pkg(repo, "foo").path, config=SUBMODULE)
    assert not res.ok
    assert message in res.message


def test_submodule_reports_connection_errors(repo: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("bot.handlers.github_submodule.API_URL", "http://127.0.0.1:1")
    res = apply("github_submodule", write_pkg(repo, "foo").path, config=SUBMODULE)
    assert "GitHub API request failed" in res.message


def test_submodule_needs_config_and_a_working_update(repo: Path, server: Server) -> None:
    assert "requires 'repo' and 'submodules'" in apply("github_submodule", write_pkg(repo, "foo").path).message
    server.json(SUBMODULE_PATH, {"type": "submodule", "sha": NEW_SHA})
    pkg_dir = write_pkg(repo, "bar", head=f"_sub_commit={OLD_SHA}", sums="SKIP").path
    assert "no checksum changed" in apply("github_submodule", pkg_dir, config=SUBMODULE).message


# group handlers


def apply_group(
    repo: Path, name: str, *members: str, commit: str | None = NEW_SHA, **plan: Any
) -> dict[str, UpdateResult]:
    commit_all(repo)
    meta = {"commit": commit} if commit else {}
    items = [make_candidate(m, meta=meta) for m in members]
    return get_group_handler(name).apply_plan(repo, PRPlan("lockstep", "b", "t", items, **plan), {})


@pytest.mark.parametrize("name", ["git_snapshot", "shared_tarball"])
def test_group_handlers_accept_an_empty_plan(repo: Path, name: str) -> None:
    assert apply_group(repo, name) == {}


GIT_SOURCE = '"https://x/helper.tar.gz" "git+https://x/p.git" "p::git+https://x/p.git#commit=${_commit}"'


def git_pkg(sums: str = f"SKIP SKIP {OLD_SUM}", source: str = GIT_SOURCE, commit: str = OLD_SHA) -> dict[str, str]:
    return {"head": f"_commit={commit}", "source": source, "sums": sums}


def test_git_snapshot_updates_the_primary_and_reuses_its_checksum(repo: Path, tools: Tools) -> None:
    primary = write_pkg(repo, "headers", **git_pkg()).path
    sibling = write_pkg(repo, "crt", **git_pkg()).path
    results = apply_group(repo, "git_snapshot", "crt", "headers", primary="headers")
    assert {k: r.ok for k, r in results.items()} == {"headers": True, "crt": True}
    assert "reused git source sha256sum" in results["crt"].message
    assert len(tools.calls("updpkgsums")) == 1
    for pkg_dir in (primary, sibling):
        assert f"_commit={NEW_SHA}" in read(pkg_dir)
        assert "pkgver=1.0.1" in read(pkg_dir)
    sums = [extract_array(read(p), "sha256sums")[2] for p in (primary, sibling)]
    assert sums[0] == sums[1] != OLD_SUM


@pytest.mark.parametrize(
    ("sibling", "note"),
    [
        (git_pkg(sums="SKIP SKIP SKIP"), "shared commit (SKIP checksum)"),
        (git_pkg(sums=f"SKIP SKIP {'1' * 64}"), "updpkgsums fallback ok"),
        (git_pkg(sums=f"{OLD_SUM} SKIP {OLD_SUM}"), "updpkgsums fallback ok"),  # ambiguous checksum
        (git_pkg(source='"https://x/a"', sums="'x'"), "updpkgsums fallback ok"),
        (git_pkg(source='"git+https://x/a" "git+https://x/b"', sums="x x"), "updpkgsums fallback ok"),
    ],
)
def test_git_snapshot_sibling_variants(repo: Path, sibling: dict[str, str], note: str) -> None:
    write_pkg(repo, "headers", **git_pkg())
    write_pkg(repo, "crt", **sibling)
    results = apply_group(repo, "git_snapshot", "headers", "crt")
    assert results["crt"].ok, results["crt"].message
    assert note in results["crt"].message


@pytest.mark.parametrize(
    ("member", "message"),
    [
        ({**git_pkg(), "pkgver": "$_x"}, "could not locate pkgver= assignment"),
        ({**git_pkg(), "head": ""}, "could not locate _commit=<sha> assignment"),
        (git_pkg(source='"git+https://missing#commit=$_commit"', sums=f"'{'1' * 64}'"), "updpkgsums failed"),
    ],
)
def test_git_snapshot_failures(repo: Path, member: dict[str, str], message: str) -> None:
    write_pkg(repo, "bad", **member)
    write_pkg(repo, "good", **git_pkg())
    results = apply_group(repo, "git_snapshot", "bad", "good")
    assert message in results["bad"].message
    assert "good" not in results
    results = apply_group(repo, "git_snapshot", "good", "bad")
    assert results["good"].ok
    assert message in results["bad"].message


def test_git_snapshot_needs_a_commit_and_a_new_checksum(repo: Path) -> None:
    write_pkg(repo, "foo", **git_pkg(source='"git+https://x/p.git"', sums=f"'{OLD_SUM}'"))
    assert "missing target commit" in apply_group(repo, "git_snapshot", "foo", commit=None)["foo"].message
    first = apply_group(repo, "git_snapshot", "foo")
    assert first["foo"].ok
    # the URL does not contain the commit, so a second run ends with the same checksum
    assert "sha256sum did not change" in apply_group(repo, "git_snapshot", "foo")["foo"].message


def test_git_revision_moves_one_package_to_a_commit(repo: Path) -> None:
    write_pkg(repo, "foo", **git_pkg())
    config = {"commit": NEW_SHA, "commit_var": "_commit"}
    res = apply("git_revision", repo / "foo", "r2.gbbbbbbb", config=config)
    assert res == UpdateResult(True, f"updated to r2.gbbbbbbb ({NEW_SHA[:10]})")
    assert f"_commit={NEW_SHA}" in read(repo / "foo")
    assert "pkgver=r2.gbbbbbbb" in read(repo / "foo")

    res = apply("git_revision", repo / "foo", "r3.gccccccc", config={**config, "commit_var": "_other"})
    assert res == UpdateResult(False, "could not locate _other=<sha> assignment")


def test_shared_tarball_reuses_the_primary_checksum(repo: Path, tools: Tools) -> None:
    source = '"https://x/$pkgver.tar.xz" "https://x/$pkgver.tar.xz.sig" "git+https://x/y" "fix.patch"'
    kwargs = {"source": source, "sums": f"'{OLD_SUM}' SKIP SKIP SKIP"}
    a, b = (write_pkg(repo, n, **kwargs).path for n in "ab")
    results = apply_group(repo, "shared_tarball", "a", "b")
    assert results["b"].message == "reused primary tarball hash (skipped download)"
    assert len(tools.calls("updpkgsums")) == 1
    assert "pkgver=1.0.1" in read(b)
    assert extract_array(read(a), "sha256sums")[0] == extract_array(read(b), "sha256sums")[0]


def test_shared_tarball_falls_back_to_updpkgsums(repo: Path, tools: Tools) -> None:
    write_pkg(repo, "a")
    write_pkg(repo, "different-sum", sums=f"'{'1' * 64}'")
    (repo / "unparsable").mkdir()
    (repo / "unparsable" / "PKGBUILD").write_text("pkgname=x\n", encoding="utf-8")
    results = apply_group(repo, "shared_tarball", "a", "different-sum", "unparsable")
    assert results["different-sum"].message == "updated pkgver, pkgrel=1, and checksums"
    assert not results["unparsable"].ok
    assert len(tools.calls("updpkgsums")) == 2


def test_shared_tarball_restores_a_sibling_it_cannot_bump(repo: Path) -> None:
    write_pkg(repo, "a")
    text = pkgbuild_text("$_x")
    b = write_pkg(repo, "b", text).path
    results = apply_group(repo, "shared_tarball", "a", "b")
    assert "could not locate single pkgver" in results["b"].message
    assert read(b) == text


def test_shared_tarball_stops_when_the_primary_fails(repo: Path) -> None:
    write_pkg(repo, "a", sums="SKIP")
    write_pkg(repo, "b")
    assert list(apply_group(repo, "shared_tarball", "b", "a", primary="a")) == ["a"]


def test_shared_tarball_ignores_ambiguous_checksum_changes(repo: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # the primary gains a checksum, so old and new ones cannot be paired
    write_pkg(repo, "a", sums="SKIP", source='"https://x/$pkgver"', tail=f"md5sums=('{OLD_SUM}')")
    write_pkg(repo, "b")
    pb = repo / "a" / "PKGBUILD"
    monkeypatch.setattr(
        "bot.handlers.standard.run_updpkgsums",
        lambda pkg_dir, env: (
            pb.write_text(pb.read_text().replace("(SKIP)", f"('{'2' * 64}')")) and subprocess.CompletedProcess([], 0)
            if pkg_dir == pb.parent
            else common.run_updpkgsums(pkg_dir, env)
        ),
    )
    results = apply_group(repo, "shared_tarball", "a", "b")
    assert results["b"].message == "updated pkgver, pkgrel=1, and checksums"


def test_shared_tarball_gives_the_download_directory_to_builder(
    repo: Path, tools: Tools, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(os, "geteuid", lambda: 0)
    tools.add("chown", "")
    tools.add("runuser", "sys.exit('no')")
    write_pkg(repo, "a")
    assert not apply_group(repo, "shared_tarball", "a")["a"].ok
    assert "msys2-srcdest-" in tools.calls("chown")[0][1]
