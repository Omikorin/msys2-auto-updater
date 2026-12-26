from __future__ import annotations

import io
import tarfile

import pytest

from bot.published import PublishedVersions
from builders import make_candidate, make_pkg
from harness import Server
from test_planner import plan


def make_db(*packages: tuple[str, str], base: bool = True) -> bytes:
    """A pacman database; packages are (pkgbase, version) pairs."""
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:zst") as db:
        for name, version in packages:
            db.addfile(tarfile.TarInfo(f"{name}-{version}"))
            fields = {"FILENAME": "x", "NAME": f"ucrt-{name}" if base else name, "VERSION": version}
            if base:
                fields["BASE"] = name
            desc = "".join(f"%{k}%\n{v}\n\n" for k, v in fields.items()).encode()
            info = tarfile.TarInfo(f"{name}-{version}/desc")
            info.size = len(desc)
            db.addfile(info, io.BytesIO(desc))
    return buf.getvalue()


@pytest.fixture
def published(server: Server) -> PublishedVersions:
    """Two environments that both have to be up to date."""
    server.raw("/a.db", make_db(("ecm", "6.2.0-1")))
    server.raw("/b.db", make_db(("ecm", "6.2.0-1")))
    return PublishedVersions([f"{server.url}/a.db", f"{server.url}/b.db"])


@pytest.mark.parametrize(
    ("version", "pending"),
    [
        ("6.2.0-1", None),
        ("6.2.0-2", None),
        ("6.3.0-1", None),  # the checkout is older than the repository
        ("1~6.2.0-1", None),
        ("1:6.2.0-1", None),
        ("6.1.0-3", "6.1.0"),
        ("1~6.1.0-3", "6.1.0"),
        ("nightly-1", "unavailable"),
        ("broken", "6.2.0-0"),
    ],
)
def test_every_environment_has_to_catch_up(
    server: Server, published: PublishedVersions, version: str, pending: str | None
) -> None:
    # a version without pkgrel is not usable, so only the other package of the base counts
    server.raw("/b.db", make_db(("ecm", version), *([("ecm", "6.2.0-0")] if version == "broken" else [])))
    assert published.pending(make_pkg("ecm", "6.2.0")) == pending


def test_the_oldest_version_is_reported(server: Server) -> None:
    server.raw("/a.db", make_db(("ecm", "6.10.0-1"), ("ecm", "6.9.0-1"), ("ecm", "6.9.0-2")))
    versions = PublishedVersions([f"{server.url}/a.db"])
    assert versions.pending(make_pkg("ecm", "6.11.0")) == "6.9.0"
    assert versions.pending(make_pkg("ecm", "6.10.0")) == "6.9.0"


def test_pending_rebuilds_count(published: PublishedVersions) -> None:
    assert published.pending(make_pkg("ecm", "6.2.0", pkgrel="2")) == "6.2.0-1"


def test_local_versions_only_match_exactly(server: Server) -> None:
    server.raw("/a.db", make_db(("qt5", "5.15.19+kde+r96-4"), base=False))
    versions = PublishedVersions([f"{server.url}/a.db"])
    assert versions.pending(make_pkg("qt5", "5.15.19+kde+r96", pkgrel="4")) is None
    assert versions.pending(make_pkg("qt5", "5.15.19+kde+r97")) == "5.15.19+kde+r96"


def test_packages_are_found_by_pkgbase(published: PublishedVersions) -> None:
    named = {"_realname": "ecm", "pkgbase": "${_realname}"}
    assert published.pending(make_pkg("other-dir", "6.2.0", variables=named)) is None
    assert published.pending(make_pkg("ecm", "6.2.0", variables={"pkgbase": "$_unknown"})) is None
    assert published.pending(make_pkg("other-dir", "6.2.0")) == "unavailable"


@pytest.mark.parametrize(("body", "status"), [(b"", 500), (b"not a database", 200)])
def test_one_unreadable_database_makes_everything_unavailable(
    server: Server, published: PublishedVersions, body: bytes, status: int
) -> None:
    server.raw("/b.db", body, status)
    assert published.pending(make_pkg("ecm", "6.2.0")) == "unavailable"


# the constraint


def wave(server: Server, anchor: str = "6.2.0", *, wait: bool = True) -> tuple[int, dict[str, str]]:
    """Plan three packages behind `ecm`; returns the number of plans and the skip reasons."""
    names = ["kconfig", "karchive", "attica"]
    plans, skipped = plan(
        [make_candidate(name, "6.2.0", "6.1.0") for name in names],
        pkgs={"ecm": make_pkg("ecm", anchor)},
        repo={"name": "mingw", "pacman_dbs": [f"{server.url}/a.db", f"{server.url}/b.db"]},
        constraints=[{"packages": names, "not_ahead_of": "ecm", "wait_for_repo": wait}],
    )
    return len(plans), skipped


@pytest.mark.usefixtures("published")
def test_wave_starts_once_the_anchor_is_published(server: Server) -> None:
    assert wave(server) == (3, {})
    assert (server.hits("/a.db"), server.hits("/b.db")) == (1, 1)

    server.raw("/b.db", make_db(("ecm", "6.1.0-1")))
    assert wave(server) == (0, dict.fromkeys(["kconfig", "karchive", "attica"], "waiting_for_repo:ecm(6.1.0)"))


@pytest.mark.usefixtures("published")
def test_git_version_is_checked_first(server: Server) -> None:
    assert set(wave(server, "6.1.0")[1].values()) == {"ahead_of:ecm(6.1.0)"}
    assert server.requests == []


def test_without_wait_for_repo_nothing_is_downloaded(server: Server) -> None:
    assert wave(server, wait=False) == (3, {})
    assert server.requests == []


def test_wave_waits_if_the_lookup_fails(server: Server) -> None:
    assert set(wave(server)[1].values()) == {"waiting_for_repo:ecm(unavailable)"}
    assert server.hits("/a.db") == 1
