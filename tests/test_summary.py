from __future__ import annotations

from pathlib import Path

import pytest

from bot.models import PRPlan
from bot.summary import write_summary
from builders import make_candidate


def make_plan() -> PRPlan:
    rebuild = make_candidate("bar", is_rebuild=True, source="rebuild:foo")
    return PRPlan("group", "auto/x", "foo: update", [make_candidate("foo"), rebuild])


def test_dry_run_is_printed(capsys: pytest.CaptureFixture[str]) -> None:
    write_summary("mingw", True, 1, 4, [make_plan()], [], [], [])
    out = capsys.readouterr().out
    assert "## `mingw` update run (DRY RUN)" in out
    assert "Open PRs by me: **1** | Available slots: **4** | Planned PRs: **1**" in out
    assert "`foo` (1.0.0 -> 1.0.1, msys2_api), `bar` (rebuild (pkgrel+1), rebuild:foo)" in out


def test_opened_prs_and_failures_are_appended_to_the_step_summary(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "summary.md"
    path.write_text("before\n", encoding="utf-8")
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(path))
    plan = make_plan()
    write_summary("mingw", False, 0, 5, [plan], [(plan, "https://pr/1")], [], [("baz", "no luck")])
    text = path.read_text(encoding="utf-8")
    assert text.startswith("before\n## `mingw` update run\n")
    assert "- **foo: update** — https://pr/1" in text
    assert "Planned PRs\n" not in text
    assert "- `baz`: no luck" in text


def test_nothing_to_report(capsys: pytest.CaptureFixture[str]) -> None:
    write_summary("mingw", False, 5, 0, [], [], [], [])
    assert "###" not in capsys.readouterr().out


def test_skips_are_counted_by_reason_with_noise_last(capsys: pytest.CaptureFixture[str]) -> None:
    skipped = [
        make_candidate("a").skip("not_newer"),
        make_candidate("b").skip("hold:x|y"),
        make_candidate("c").skip("hold:z\nw"),
    ]
    write_summary("mingw", False, 0, 5, [], [], skipped, [])
    out = capsys.readouterr().out
    assert "| `hold` | 2 |\n| `not_newer` | 1 |" in out
    assert "`hold:x\\|y`" in out
    assert "`hold:z w`" in out
    assert out.index("| `b` |") < out.index("| `a` |")


def test_long_skip_tables_are_truncated(capsys: pytest.CaptureFixture[str]) -> None:
    skipped = [make_candidate(f"p{i}").skip("ignored") for i in range(200)]
    write_summary("mingw", False, 0, 5, [], [], skipped, [])
    assert "and 50 more skipped packages omitted" in capsys.readouterr().out
    write_summary("mingw", True, 0, 5, [], [], skipped, [])
    assert "omitted" not in capsys.readouterr().out
