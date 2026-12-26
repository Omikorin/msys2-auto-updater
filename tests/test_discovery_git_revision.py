from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from bot.discovery import git_revision
from bot.models import Candidate, PkgInfo
from builders import write_pkg
from harness import commit_all, git, init_repo

COUNT = 'printf "r%s.%s" "$(git rev-list --count "${_commit}")" "$(git rev-parse --short "${_commit}")"'
DESCRIBE = "git describe --long --tags ${_commit} | sed 's/\\([^-]*-g\\)/r\\1/;s/-/./g;s/^v//g'"


class Project:
    """Upstream with a pinned commit at day 0, tagged v1.0, and HEAD 40 days later."""

    def __init__(self, root: Path) -> None:
        self.root = root
        self.repo = init_repo(root / "project")
        self.pinned = commit_all(self.repo, "one", date="2026-01-01T00:00:00Z")
        git(self.repo, "tag", "v1.0")
        self.head = commit_all(self.repo, "two", date="2026-02-10T00:00:00Z")

    def pkg(self, pkgver: str, body: str, **kwargs: str) -> PkgInfo:
        fields = {
            "source": '"foo::git+${url}#commit=${_commit}"',
            "head": f"url='file://{self.repo}'\n_commit='{self.pinned}'\n_base=0.1",
            "tail": f'pkgver() {{\n  cd "$srcdir"\n  {body}\n}}',
            **kwargs,
        }
        return write_pkg(self.root / "pkgs", "foo", pkgver=pkgver, **fields)

    def find(self, pkgver: str, body: str, min_days: int = 30, **kwargs: str) -> list[Candidate]:
        return git_revision.discover([self.pkg(pkgver, body, **kwargs)], min_days)


@pytest.fixture
def project(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> Project:
    caplog.set_level("INFO")
    return Project(tmp_path)


def test_follows_head(project: Project) -> None:
    [found] = project.find(f"r1.{project.pinned[:7]}", COUNT)
    assert (found.new_ver, found.source) == (f"r2.{project.head[:7]}", "git_revision")
    assert found.meta == {"commit": project.head, "commit_var": "_commit"}


@pytest.mark.parametrize(
    ("old", "new", "body"),
    [
        ("0.1.r1.g{:.8}", "0.1.r2.g{:.8}", COUNT.replace('"r%s.%s"', '"0.1.r%s.g%s"')),
        ("0.1.r1.{:.7}", "0.1.r2.{:.7}", COUNT.replace('"r%s.%s"', '"${{_base}}.r%s.%s"')),
        ("1.0.r0.g{:.9}", "1.0.r1.g{:.9}", DESCRIBE),
    ],
)
def test_keeps_the_version_format(project: Project, old: str, new: str, body: str) -> None:
    [found] = project.find(old.format(project.pinned), body.replace("{{", "{").replace("}}", "}"))
    assert found.new_ver == new.format(project.head)


def test_abbreviated_commits_are_supported(project: Project) -> None:
    head = f"url='file://{project.repo}'\n_commit='{project.pinned[:7]}'"
    pkg = project.pkg(f"r1.{project.pinned[:7]}", COUNT, head=head)
    assert len(git_revision.discover([pkg], 30)) == 1


def test_new_tags_change_the_base(project: Project) -> None:
    git(project.repo, "tag", "-a", "v1.1-2", "-m", "x")
    [found] = project.find(f"1.0.r0.g{project.pinned[:7]}", DESCRIBE)
    assert found.new_ver == f"1.1.2.r0.g{project.head[:7]}"


def test_nothing_to_do_at_head(project: Project, caplog: pytest.LogCaptureFixture) -> None:
    git(project.repo, "reset", "-q", "--hard", project.pinned)
    assert project.find(f"r1.{project.pinned[:7]}", COUNT) == []
    assert "skipped" not in caplog.text


@pytest.mark.parametrize(
    ("pkgver", "body", "kwargs", "reason"),
    [
        ("r1.{:.7}", COUNT, {"source": '"https://x/foo.tar.gz"'}, "needs exactly one git source"),
        ("r1.{:.7}", COUNT, {"source": '"git+$_nope#commit=$_commit"'}, "unknown repository URL $_nope"),
        ("r1.{:.7}", COUNT, {"tail": f"_other_commit={'c' * 40}"}, "other pinned commits"),
        ("r1.{:.7}", COUNT, {"source": '"git+https://x#commit=$_tag"', "head": "_tag=v1"}, "_tag is not a commit"),
        ("r1.{:.7}", COUNT, {"tail": ""}, "unsupported pkgver()"),
        ("r1.{:.7}", "./version.sh", {}, "unsupported pkgver()"),
        ("r1.{:.7}", DESCRIBE, {}, "unsupported pkgver()"),
        ("7.r1.{:.7}", COUNT, {}, "unsupported pkgver()"),
        ("r9.{:.7}", COUNT, {}, "instead of r9."),
        ("1.0.r0.g{:.7}", DESCRIBE.replace("--tags ", ""), {}, "git describe failed"),
    ],
)
def test_packages_it_does_not_understand_are_left_alone(
    project: Project,
    caplog: pytest.LogCaptureFixture,
    pkgver: str,
    body: str,
    kwargs: dict[str, str],
    reason: str,
) -> None:
    pkg = project.pkg(pkgver.format(project.pinned), body, **kwargs)
    assert git_revision.discover([pkg], 30) == []
    assert reason in caplog.text


@pytest.mark.parametrize(
    ("tag", "reason"),
    [("nightly", "unexpected tag nightly"), ("vv2", "unexpected tag vv2"), ("v2x", "Invalid version")],
)
def test_odd_tags_are_not_turned_into_versions(
    project: Project, caplog: pytest.LogCaptureFixture, tag: str, reason: str
) -> None:
    git(project.repo, "tag", tag)
    assert project.find(f"1.0.r0.g{project.pinned[:7]}", DESCRIBE) == []
    assert reason in caplog.text


def test_waits_until_upstream_is_far_enough_ahead(project: Project, caplog: pytest.LogCaptureFixture) -> None:
    version = f"r1.{project.pinned[:7]}"
    assert project.find(version, COUNT, min_days=41) == []
    assert "HEAD is only 40 days newer" in caplog.text
    assert len(project.find(version, COUNT, min_days=40)) == 1


def test_rewritten_history_and_missing_repositories(project: Project, caplog: pytest.LogCaptureFixture) -> None:
    version = f"r1.{project.pinned[:7]}"
    assert project.find(version, COUNT, source='"git+file:///nonexistent#commit=$_commit"') == []
    assert "git ls-remote failed" in caplog.text
    subprocess.run(["git", "checkout", "-q", "--orphan", "new"], check=True, cwd=project.repo)
    commit_all(project.repo, "rewritten")
    assert project.find(version, COUNT) == []
    assert "git merge-base failed" in caplog.text
