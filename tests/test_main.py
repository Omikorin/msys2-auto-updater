"""End-to-end runs of the command line on a small package repository."""

from __future__ import annotations

import json
import tomllib
from pathlib import Path
from typing import Any

import pytest

from bot import main as bot_main
from builders import make_rules, write_pkg
from harness import Checkout, Server, Tools, commit_all, git, init_repo

A, B = "mingw-w64-a", "mingw-w64-b"


def fill(root: Path) -> None:
    write_pkg(root, A)
    write_pkg(root, B, source='"https://github.com/o/b/archive/$pkgver.tar.gz"')
    write_pkg(root, "mingw-w64-broken", source='"https://missing/$pkgver"')


class Cli:
    def __init__(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, checkout: Checkout) -> None:
        self.checkout = checkout
        self.rules = tmp_path / "mingw.toml"
        self.state = tmp_path / "state" / "attempted.json"
        self.monkeypatch = monkeypatch
        self.write_rules()

    def write_rules(self, **sections: Any) -> None:
        # the rules used here only need tables of JSON-like scalars and lists
        lines: list[str] = []
        for section, values in make_rules(**sections).items():
            lines += [f"[{section}]", *(f"{json.dumps(k)} = {json.dumps(v)}" for k, v in values.items())]
        self.rules.write_text("\n".join(lines), encoding="utf-8")
        tomllib.loads(self.rules.read_text())

    def run(self, *args: str) -> None:
        argv = ["bot", "--repo", str(self.checkout.path), "--rules", str(self.rules), "--state", str(self.state)]
        self.monkeypatch.setattr("sys.argv", [*argv, *args])
        bot_main.main()

    @property
    def attempted(self) -> dict[str, str]:
        return {k: v["status"] for k, v in json.loads(self.state.read_text()).items()}


@pytest.fixture
def cli(tmp_path: Path, tools: Tools, monkeypatch: pytest.MonkeyPatch, server: Server) -> Cli:
    tools.add_gh()
    tools.add_updpkgsums()
    tools.add("nvchecker", f"print(json.dumps({{'event': 'updated', 'name': {B!r}, 'version': 'v1.2'}}))")
    outdated = {"repo_url": "https://github.com/up/repo", "version_upstream": "1.0.1"}
    server.json("/outofdate", [{"name": n, **outdated} for n in (A, "mingw-w64-broken")])
    return Cli(tmp_path, monkeypatch, Checkout.create(tmp_path, fill))


def test_opens_prs_and_remembers_the_versions(cli: Cli, capsys: pytest.CaptureFixture[str]) -> None:
    cli.write_rules(discovery={"providers": ["msys2_api", "nvchecker"]})
    cli.run()
    assert cli.checkout.fork_branches() == {"auto/mingw-a-1.0.1", "auto/mingw-b-1.2"}
    assert cli.attempted == {A: "opened", B: "opened", "mingw-w64-broken": "failed"}
    assert "### Opened PRs" in capsys.readouterr().out

    git(cli.checkout.path, "checkout", "-q", "master")
    cli.run()
    assert "| `already_attempted` | 3 |" in capsys.readouterr().out


def test_dry_run_previews_a_full_cap_and_changes_nothing(
    cli: Cli, tools: Tools, capsys: pytest.CaptureFixture[str]
) -> None:
    tools.add_gh(open_prs=[{"number": i} for i in range(5)])
    cli.run("--dry-run")
    out = capsys.readouterr().out
    assert "Available slots: **0** | Planned PRs: **2**" in out
    assert not cli.state.exists()
    assert cli.checkout.fork_branches() == set()


def test_stops_early_without_free_slots(cli: Cli, tools: Tools, server: Server) -> None:
    tools.add_gh(open_prs=[{"number": 1}])
    cli.run("--max-prs", "1")
    assert server.requests == []


def test_new_prs_bypasses_the_cap(cli: Cli, tools: Tools) -> None:
    tools.add_gh(open_prs=[{"number": i} for i in range(9)])
    cli.run("--new-prs", "1")
    assert len(cli.checkout.fork_branches()) == 1


def test_providers_are_optional(cli: Cli, server: Server, capsys: pytest.CaptureFixture[str]) -> None:
    cli.write_rules(discovery={"providers": []})
    cli.run()
    assert server.requests == []
    assert "Planned PRs: **0**" in capsys.readouterr().out


def test_lockstep_skips_are_reported_once(cli: Cli, capsys: pytest.CaptureFixture[str]) -> None:
    group = {"mode": "lockstep", "propagate_version": True, "members": [A, B, "mingw-w64-broken"]}
    cli.write_rules(ignore={"globs": [B, "mingw-w64-broken"]}, groups={})
    cli.rules.write_text(
        cli.rules.read_text() + "\n[groups.g]\n" + "\n".join(f"{k} = {json.dumps(v)}" for k, v in group.items())
    )
    cli.run("--dry-run")
    out = capsys.readouterr().out
    assert out.count("| `mingw-w64-broken` |") == 1
    assert out.count(f"| `{B}` |") == 1


def test_packages_that_follow_git_ignore_release_tags(
    cli: Cli, tmp_path: Path, server: Server, tools: Tools, capsys: pytest.CaptureFixture[str]
) -> None:
    project = init_repo(tmp_path / "ntldd")
    pinned = commit_all(project, "one", date="2026-01-01T00:00:00Z")
    head = commit_all(project, "two", date="2026-03-01T00:00:00Z")
    name = "mingw-w64-ntldd"
    write_pkg(
        cli.checkout.upstream,
        name,
        pkgver=f"r1.g{pinned[:7]}",
        head=f"_commit={pinned}",
        source=f'"git+file://{project}#commit=$_commit"',
        tail='pkgver() {\n  printf "r%s.g%s" "$(git rev-list --count HEAD)" "$(git rev-parse --short HEAD)"\n}',
    )
    commit_all(cli.checkout.upstream, "add ntldd")
    git(cli.checkout.path, "pull", "-q", "origin", "master")
    server.json("/outofdate", [{"name": name, "version_upstream": "250831"}])
    tools.add("nvchecker", f"print(json.dumps({{'event': 'updated', 'name': {name!r}, 'version': 'v250831'}}))")

    cli.write_rules(discovery={"providers": ["msys2_api", "nvchecker", "git_revision"]})
    cli.run()
    [branch] = cli.checkout.fork_branches()
    assert f"_commit={head}" in cli.checkout.fork_file(branch, f"{name}/PKGBUILD")
    assert cli.checkout.fork_log(branch)[-1].endswith(f"r2.g{head[:7]}")
    assert "250831" not in capsys.readouterr().out


def test_chosen_packages_override_the_bots_own_decision(
    cli: Cli, tools: Tools, capsys: pytest.CaptureFixture[str]
) -> None:
    tools.add_gh(open_prs=[{"number": i} for i in range(9)])
    cli.write_rules(
        hold={A: "broken"}, ignore={"globs": ["mingw-w64-*"]}, discovery={"providers": ["msys2_api", "nvchecker"]}
    )
    cli.state.parent.mkdir()
    cli.state.write_text(json.dumps({A: {"version": "1.0.1", "status": "failed"}}))
    cli.run("--packages", f"{A}, uv")
    assert cli.checkout.fork_branches() == {"auto/mingw-a-1.0.1"}
    assert cli.attempted == {A: "opened"}
    out = capsys.readouterr().out
    assert "| `uv` | `-` | `-` | `manual` | `not_in_repo` |" in out
    assert "broken" not in out


def test_chosen_packages_respect_an_explicit_cap(cli: Cli, capsys: pytest.CaptureFixture[str]) -> None:
    cli.write_rules(discovery={"providers": ["msys2_api", "nvchecker"]})
    cli.run("--packages", f"{A} {B}", "--max-prs", "1", "--dry-run")
    assert "Planned PRs: **1**" in capsys.readouterr().out
    cli.run("--packages", f"{A} {B}", "--dry-run")
    assert "Planned PRs: **2**" in capsys.readouterr().out


def test_partners_are_not_updated_on_their_own(cli: Cli, server: Server, capsys: pytest.CaptureFixture[str]) -> None:
    cli.rules.write_text(cli.rules.read_text() + f'\n[[constraints]]\npackage = "{B}"\nrequires = "{A}"\n')
    cli.run("--packages", B, "--dry-run")
    out = capsys.readouterr().out
    assert "Planned PRs: **0**" in out
    assert f"| `{B}` | `1.0.0` | `-` | `manual` | `no_update_found` |" in out

    outdated = {"repo_url": "https://github.com/up/repo", "version_upstream": "1.0.1"}
    server.json("/outofdate", [{"name": n, **outdated} for n in (A, B)])
    cli.run("--packages", B, "--dry-run")
    assert "`update a 1.0.1, b 1.0.1`" in capsys.readouterr().out


def test_crashed_plan_fails_the_run_after_the_summary(
    cli: Cli, tools: Tools, capsys: pytest.CaptureFixture[str]
) -> None:
    tools.add("gh", "print('[]') if sys.argv[2] == 'list' else sys.exit('api down')")
    with pytest.raises(SystemExit) as exc:
        cli.run()
    assert exc.value.code == 1
    assert "api down" in capsys.readouterr().out
