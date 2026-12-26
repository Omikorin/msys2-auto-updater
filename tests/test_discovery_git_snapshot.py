from __future__ import annotations

import subprocess
from pathlib import Path
from typing import Any

import pytest

from bot.discovery import git_snapshot
from bot.models import PkgInfo
from builders import make_rules, write_pkg
from harness import commit_all, git, init_repo


@pytest.fixture
def upstream(tmp_path: Path) -> Path:
    """Project with tag v1.0 two commits behind HEAD."""
    repo = init_repo(tmp_path / "project")
    commit_all(repo, "one")
    git(repo, "tag", "-a", "v1.0", "-m", "1.0")
    commit_all(repo, "two")
    commit_all(repo, "three")
    return repo


def snapshot_rules(upstream: Path, **group: Any) -> dict[str, Any]:
    cfg = {
        "handler": "git_snapshot",
        "members": ["head", "crt", "absent"],
        "repo_url": f"file://{upstream}",
        "min_commits": 1,
        **group,
    }
    return make_rules(groups={"soft": {"members": ["x"]}, "snap": cfg})


def write_members(tmp_path: Path, commit: str, pkgver: str = "1.0.r0.gabcdef12") -> dict[str, PkgInfo]:
    return {n: write_pkg(tmp_path, n, pkgver=pkgver, head=f"_commit='{commit}' # pin") for n in ("head", "crt")}


def test_updates_every_member_to_head(tmp_path: Path, upstream: Path) -> None:
    head = git(upstream, "rev-parse", "HEAD")
    pkgs = write_members(tmp_path, git(upstream, "rev-parse", "v1.0^{}"))
    found = git_snapshot.discover(pkgs, snapshot_rules(upstream))
    expected = f"1.0.r2.g{head[:8]}"  # keeps the abbreviation length of the current version
    assert [(c.pkg_dir, c.new_ver, c.source) for c in found] == [
        ("head", expected, "git_snapshot:snap"),
        ("crt", expected, "git_snapshot:snap"),
    ]
    assert found[0].meta == {"commit": head, "commits_ahead": 2}
    assert git_snapshot.get_snapshot_members(snapshot_rules(upstream)) == {"head", "crt", "absent"}


def test_version_without_a_hash_uses_gits_abbreviation(tmp_path: Path, upstream: Path) -> None:
    pkgs = write_members(tmp_path, git(upstream, "rev-parse", "v1.0^{}"), pkgver="1.0")
    found = git_snapshot.discover(pkgs, snapshot_rules(upstream, primary="crt", tag_prefix=""))
    assert found[0].new_ver == f"v1.0.r2.g{git(upstream, 'rev-parse', '--short', 'HEAD')}"


def test_groups_on_the_same_branch_share_one_clone(
    tmp_path: Path, upstream: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[str] = []
    real_git = git_snapshot.run_git

    def counting(*args: str, timeout: int | None = None) -> subprocess.CompletedProcess[str]:
        calls.append(args[0])
        return real_git(*args, timeout=timeout)

    monkeypatch.setattr(git_snapshot, "run_git", counting)
    rules = snapshot_rules(upstream, abbrev=12)
    rules["groups"]["second"] = {**rules["groups"]["snap"], "members": ["crt"]}
    pkgs = write_members(tmp_path, git(upstream, "rev-parse", "v1.0^{}"))
    assert len(git_snapshot.discover(pkgs, rules)) == 3
    assert (calls.count("ls-remote"), calls.count("clone")) == (1, 1)


@pytest.mark.parametrize(
    "group",
    [
        {"members": []},
        {"repo_url": None},
        {"primary": "absent"},
        {"commit_var": "_other"},
        {"min_commits": 3},
        {"branch": "missing"},
        {"repo_url": "file:///nonexistent"},
    ],
)
def test_groups_that_cannot_be_updated_are_left_alone(tmp_path: Path, upstream: Path, group: dict[str, Any]) -> None:
    pkgs = write_members(tmp_path, git(upstream, "rev-parse", "v1.0^{}"))
    assert git_snapshot.discover(pkgs, snapshot_rules(upstream, **group)) == []


def test_nothing_to_do_at_head_or_without_groups(tmp_path: Path, upstream: Path) -> None:
    head = git(upstream, "rev-parse", "HEAD")
    pkgs = write_members(tmp_path, head)
    assert git_snapshot.discover(pkgs, snapshot_rules(upstream)) == []
    assert git_snapshot.discover(pkgs, make_rules()) == []


def test_commit_from_another_branch_is_skipped(
    tmp_path: Path, upstream: Path, caplog: pytest.LogCaptureFixture
) -> None:
    git(upstream, "checkout", "-q", "-b", "side", "v1.0")
    side = commit_all(upstream, "side")
    git(upstream, "checkout", "-q", "master")
    assert git_snapshot.discover(write_members(tmp_path, side), snapshot_rules(upstream)) == []
    assert "is not an ancestor" in caplog.text


def test_project_without_tags_is_skipped(tmp_path: Path, upstream: Path, caplog: pytest.LogCaptureFixture) -> None:
    old = git(upstream, "rev-parse", "v1.0^{}")
    git(upstream, "tag", "-d", "v1.0")
    assert git_snapshot.discover(write_members(tmp_path, old), snapshot_rules(upstream)) == []
    assert "git describe failed" in caplog.text


@pytest.mark.parametrize("command", ["ls-remote", "clone", "describe", "rev-list"])
def test_failing_git_commands_are_survived(
    tmp_path: Path, upstream: Path, monkeypatch: pytest.MonkeyPatch, command: str
) -> None:
    real_git = git_snapshot.run_git

    def failing(*args: str, timeout: int | None = None) -> subprocess.CompletedProcess[str]:
        if command in args:
            # ls-remote and describe "succeed" with output that makes no sense
            failed = command in ("clone", "rev-list")
            return subprocess.CompletedProcess(args, int(failed), "odd", "boom")
        return real_git(*args, timeout=timeout)

    monkeypatch.setattr(git_snapshot, "run_git", failing)
    pkgs = write_members(tmp_path, git(upstream, "rev-parse", "v1.0^{}"))
    assert git_snapshot.discover(pkgs, snapshot_rules(upstream)) == []


def test_git_timeout_is_reported_as_failure(monkeypatch: pytest.MonkeyPatch) -> None:
    def expire(cmd: list[str], **kwargs: Any) -> None:
        raise subprocess.TimeoutExpired(cmd, kwargs["timeout"])

    monkeypatch.setattr(subprocess, "run", expire)
    proc = git_snapshot.run_git("fetch", timeout=3)
    assert (proc.returncode, proc.stderr) == (124, "timed out after 3s")
