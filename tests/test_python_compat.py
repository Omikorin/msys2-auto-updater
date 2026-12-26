from __future__ import annotations

import tarfile
from pathlib import Path
from typing import Any

import pytest

from bot import python_compat
from bot.models import Candidate, PkgInfo
from builders import make_candidate, make_pkg, write_sdist
from harness import Server

PREFIX = "mingw-w64-"
PY = f"{PREFIX}python-"


def pypi_pkg(name: str, pkgver: str = "1.0.0", depends: tuple[str, ...] = (), **kwargs: Any) -> PkgInfo:
    return make_pkg(
        f"{PY}{name}",
        pkgver,
        msys2_references=[f"purl: pkg:pypi/{name}"],
        depends=[f"${{MINGW_PACKAGE_PREFIX}}-python-{d}" for d in depends],
        **kwargs,
    )


def publish(server: Server, name: str, version: str, **info: Any) -> None:
    server.json(f"/pypi/{name}/{version}/json", {"info": info})


def check(
    *packages: PkgInfo, updates: dict[str, str], extra: tuple[Candidate, ...] = ()
) -> tuple[list[str], dict[str, str], dict[str, set[str]]]:
    """Run the check; names in updates and in the results are without the prefix."""
    pkgs = {p.pkg_dir: p for p in packages}
    cands = [make_candidate(f"{PY}{n}", v, pkgs[f"{PY}{n}"].pkgver, pkg=pkgs[f"{PY}{n}"]) for n, v in updates.items()]
    kept, skipped, inferred = python_compat.check_repo_python_compat([*cands, *extra], pkgs, PREFIX)
    return (
        [c.pkg_dir.removeprefix(PY) for c in kept],
        {s.pkg_dir.removeprefix(PY): s.reason for s in skipped},
        {k.removeprefix(PY): {d.removeprefix(PY) for d in v} for k, v in inferred.items()},
    )


@pytest.mark.parametrize(
    ("pkgs", "expected"),
    [({"python": "3.13.2"}, "3.13.2"), ({"python": "odd"}, "3.14.0"), ({}, "3.14.0")],
)
def test_detect_python_version(pkgs: dict[str, str], expected: str) -> None:
    infos = {n: make_pkg(n, v) for n, v in pkgs.items()}
    assert python_compat.detect_python_version(infos, "") == expected


def test_pypi_index_prefers_purls_and_skips_docs() -> None:
    yaml = make_pkg(f"{PY}yaml", msys2_references=["purl: pkg:pypi/PyYAML"])
    pkgs = [yaml, make_pkg(f"{PY}Foo_Bar"), make_pkg(f"{PY}foo-docs"), make_pkg(f"{PREFIX}cmake")]
    index = python_compat.build_pypi_index({p.pkg_dir: p for p in pkgs}, PREFIX)
    assert {k: v.pkg_dir for k, v in index.items()} == {"pyyaml": f"{PY}yaml", "foo-bar": f"{PY}Foo_Bar"}


def test_pypi_cache_asks_once_except_after_errors(server: Server) -> None:
    cache = python_compat.PyPICache()
    publish(server, "foo", "1", requires_python=">=3")
    assert cache.get_info("foo", "1") == cache.get_info("Foo", "1") == {"requires_python": ">=3"}
    assert cache.get_info("foo", "2") is None
    assert cache.get_info("foo", "2") is None
    assert (server.hits("/pypi/foo/1/json"), server.hits("/pypi/foo/2/json")) == (1, 1)

    server.json("/pypi/foo/3/json", {}, status=500)
    server.raw("/pypi/foo/4/json", b"<html>")
    for version in ("3", "4"):
        assert cache.get_info("foo", version) is None
        assert cache.get_info("foo", version) is None
        assert server.hits(f"/pypi/foo/{version}/json") == 2


def test_compatible_update_is_kept(server: Server) -> None:
    publish(
        server,
        "foo",
        "1.1",
        requires_python=">=3.10",
        requires_dist=[
            "bar>=1",
            "baz",
            "windows-only; sys_platform == 'linux'",
            "extra-dep; extra == 'test'",
            "not a requirement!",
            "bad-marker; python_version ~= 'x'",
        ],
    )
    foo = pypi_pkg("foo", depends=("bar", "baz>=1"))
    assert check(foo, pypi_pkg("bar"), updates={"foo": "1.1"}) == (["foo"], {}, {})


def test_packages_without_pypi_data_are_kept(server: Server) -> None:
    extra = (make_candidate("x"), Candidate("y", "1", "2", "msys2_api"))
    docs = make_pkg(f"{PY}foo-docs", msys2_references=["purl: pkg:pypi/foo"], depends=["x"])
    kept, skipped, _ = check(pypi_pkg("foo"), docs, updates={"foo": "9", "foo-docs": "9"}, extra=extra)
    assert (kept, skipped) == (["foo", "foo-docs", "x", "y"], {})


@pytest.mark.parametrize(
    ("info", "reason"),
    [
        ({"requires_python": ">=4"}, "requires_python:>=4"),
        ({"requires_python": "nonsense"}, None),
        ({"requires_dist": ["new-dep"]}, "pypi_new_dep:new-dep"),
        ({"requires_dist": ["bar>=2"]}, "dep_version_unsatisfied:bar>=2(repo=1.0.0)"),
        ({"requires_dist": ["odd>=2"]}, None),
    ],
)
def test_forward_check(server: Server, info: dict[str, Any], reason: str | None) -> None:
    publish(server, "foo", "1.1", **info)
    foo = pypi_pkg("foo", depends=("bar", "odd"))
    _, skipped, _ = check(foo, pypi_pkg("bar"), pypi_pkg("odd", "r12-x"), updates={"foo": "1.1"})
    assert skipped == ({"foo": reason} if reason else {})


def test_dependency_updated_in_the_same_run_becomes_a_requirement(server: Server) -> None:
    publish(server, "foo", "1.1", requires_dist=["bar>=2"])
    foo = pypi_pkg("foo", depends=("bar",))
    kept, skipped, inferred = check(foo, pypi_pkg("bar"), updates={"foo": "1.1", "bar": "2.0"})
    assert (kept, skipped, inferred) == (["foo", "bar"], {}, {"foo": {"bar"}})


def test_reverse_dependency_pin_blocks_the_update(server: Server) -> None:
    publish(server, "app", "1.0.0", requires_dist=["other", "lib<2"])
    app = pypi_pkg("app", depends=("lib",))
    _, skipped, _ = check(app, pypi_pkg("lib"), updates={"lib": "2.0"})
    assert skipped == {"lib": f"revdep_pin:{PY}app(<2)"}


@pytest.mark.parametrize("requirement", ["lib<3", "lib", "other<1"])
def test_reverse_dependency_without_a_conflict(server: Server, requirement: str) -> None:
    publish(server, "app", "1.0.0", requires_dist=[requirement])
    unpublished = pypi_pkg("unpublished", depends=("lib",))
    no_pypi = make_pkg(f"{PREFIX}tool", depends=[f"{PY}lib"])
    app = pypi_pkg("app", depends=("lib",))
    assert check(app, unpublished, no_pypi, pypi_pkg("lib"), updates={"lib": "2.0"})[0] == ["lib"]


@pytest.mark.parametrize(
    ("new_app", "blocked"),
    [({"requires_dist": ["lib<3"]}, False), ({"requires_dist": []}, False), ({"requires_dist": ["lib<2"]}, True)],
)
def test_reverse_dependency_updated_in_the_same_run(server: Server, new_app: dict[str, Any], blocked: bool) -> None:
    publish(server, "app", "1.0.0", requires_dist=["lib<2"])
    publish(server, "app", "1.1", **new_app)
    app = pypi_pkg("app", depends=("lib",))
    kept, _, inferred = check(app, pypi_pkg("lib"), updates={"app": "1.1", "lib": "2.0"})
    assert ("lib" in kept, inferred) == (not blocked, {} if blocked else {"lib": {"app"}})


# sdist inspection


def verify(tmp_path: Path, pyproject: str | None, archive: str = "foo-1.0.1.tar.gz", **kwargs: Any) -> str | None:
    write_sdist(tmp_path / archive, pyproject)
    pkg = make_pkg(f"{PY}foo", **kwargs)
    pkgs = {p.pkg_dir: p for p in (pkg, make_pkg(f"{PY}hatchling", "1.5"), make_pkg(f"{PREFIX}cmake", "odd-ver"))}
    return python_compat.verify_downloaded_sdist_pyproject(tmp_path, pkg, pkgs, PREFIX)


BUILD = '[build-system]\nrequires = ["hatchling{}"]\n'


@pytest.mark.parametrize("archive", ["foo.tar.gz", "foo.zip"])
@pytest.mark.parametrize(
    ("pyproject", "makedepends", "expected"),
    [
        (BUILD.format(">=1"), ["python-build", "python-hatchling"], None),
        (BUILD.format(""), ["python-build", "python-hatchling"], None),
        (
            BUILD.format(">=2"),
            ["python-build", "python-hatchling"],
            "pyproject_build_dep_version:hatchling>=2(repo=1.5)",
        ),
        (BUILD.format(""), ["python-build"], "pyproject_new_build_dep:hatchling"),
        (BUILD.format(""), ["python-setuptools"], None),
        ('[build-system]\nrequires = ["cmake>=3"]', ["python-installer", "cmake"], None),
        ('[project]\nrequires-python = ">=4"', [], "pyproject_requires_python:>=4"),
        ('[project]\nrequires-python = ">=3"', [], None),
        ('[project]\nrequires-python = "odd"', [], None),
        ('[project]\ndependencies = ["bar"]', [], "pyproject_new_dep:bar"),
        ('[project]\ndependencies = ["dep"]', [], None),
        ('[project]\ndynamic = ["dependencies"]', [], None),
        ("not toml", [], None),
        (None, [], None),
    ],
)
def test_sdist_pyproject(
    tmp_path: Path, archive: str, pyproject: str | None, makedepends: list[str], expected: str | None
) -> None:
    assert verify(tmp_path, pyproject, archive, makedepends=makedepends, depends=["python-dep"]) == expected


def test_sdist_check_needs_a_readable_archive(tmp_path: Path) -> None:
    pkg = make_pkg("python-foo")
    (tmp_path / "PKGBUILD").touch()
    assert python_compat.verify_downloaded_sdist_pyproject(tmp_path, pkg, {}, "") is None
    (tmp_path / "broken.tar.gz").write_bytes(b"nope")
    (tmp_path / "broken.zip").write_bytes(b"nope")
    assert python_compat.verify_downloaded_sdist_pyproject(tmp_path, pkg, {}, "") is None
    docs = make_pkg("python-foo-docs")
    assert python_compat.verify_downloaded_sdist_pyproject(tmp_path, docs, {}, "") is None


def test_pyproject_that_is_a_directory_is_ignored(tmp_path: Path) -> None:
    with tarfile.open(tmp_path / "foo.tar.gz", "w:gz") as tf:
        member = tarfile.TarInfo("foo/pyproject.toml")
        member.type = tarfile.DIRTYPE
        tf.addfile(member)
    assert python_compat.verify_downloaded_sdist_pyproject(tmp_path, make_pkg("python-foo"), {}, "") is None


def test_msys_python_is_a_cygwin_build(server: Server) -> None:
    publish(server, "foo", "1.1", requires_dist=["win; sys_platform == 'win32'", "cyg; sys_platform == 'cygwin'"])
    foo = make_pkg("python-foo", msys2_references=["purl: pkg:pypi/foo"])
    cand = make_candidate("python-foo", "1.1", pkg=foo)
    _, skipped, _ = python_compat.check_repo_python_compat([cand], {"python-foo": foo}, "")
    assert [s.reason for s in skipped] == ["pypi_new_dep:cyg"]
