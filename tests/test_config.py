from __future__ import annotations

from collections import Counter
from pathlib import Path

import pytest

from bot.config import load_repo_config

REPOS = Path(__file__).parent.parent / "repos"


def load(tmp_path: Path, base: str, **dropins: str) -> dict[str, object]:
    (tmp_path / "mingw.toml").write_text(base, encoding="utf-8")
    (tmp_path / "mingw.d").mkdir(exist_ok=True)
    for name, text in dropins.items():
        (tmp_path / "mingw.d" / f"{name}.toml").write_text(text, encoding="utf-8")
    return load_repo_config(tmp_path / "mingw.toml")


def test_base_file_alone(tmp_path: Path) -> None:
    (tmp_path / "msys2.toml").write_text("[repo]\nname = 'msys2'\n[hold]\na = 'x'\n", encoding="utf-8")
    assert load_repo_config(tmp_path / "msys2.toml") == {"repo": {"name": "msys2"}, "hold": {"a": "x"}}


def test_sections_are_merged_in_file_name_order(tmp_path: Path) -> None:
    config = load(
        tmp_path,
        "[limits]\nbatch_size = 1\n[ignore]\nglobs = ['a', 'b']\n[hold]\nx = '1'\n[[rebuilds]]\npackage = 'base'\n",
        c="[versions]\nx = { series = '1.3', even_minor = false }\n",
        b="[groups.b]\nmembers = ['b']\n[[constraints]]\npackage = 'b'\n[[rebuilds]]\npackage = 'b'\n",
        a="[groups.a]\nmembers = ['a']\n[[constraints]]\npackage = 'a'\n"
        "[ignore]\nglobs = ['b', 'c', 'c']\n[hold]\ny = '2'\n",
    )
    assert config == {
        "limits": {"batch_size": 1},
        "ignore": {"globs": ["a", "b", "c"]},
        "hold": {"x": "1", "y": "2"},
        "versions": {"x": {"series": "1.3", "even_minor": False}},
        "groups": {"a": {"members": ["a"]}, "b": {"members": ["b"]}},
        "constraints": [{"package": "a"}, {"package": "b"}],
        "rebuilds": [{"package": "base"}, {"package": "b"}],
    }


def test_disabled_dropins_are_not_loaded(tmp_path: Path) -> None:
    (tmp_path / "mingw.d").mkdir()
    (tmp_path / "mingw.d" / "qt5.toml.disabled").write_text("broken", encoding="utf-8")
    assert load(tmp_path, "") == {}


@pytest.mark.parametrize(
    ("dropin", "message"),
    [
        ("[hold]\nx = '2'", r"a\.toml: duplicate \[hold\] entry 'x' \(already in mingw\.toml\)"),
        ("[groups.g]\n", r"duplicate \[groups\] entry 'g'"),
        ("[limits]\nbatch_size = 2", r"\[limits\] is global and must stay in mingw\.toml"),
        ("[repo]\n", r"\[repo\] is global"),
        ("[[constraint]]\npackage = 'x'", "unknown top-level key 'constraint'"),
        ("[group.foo]\n", "unknown top-level key 'group'"),
        ("constraints = 1", r"\[\[constraints\]\] must be an array of tables"),
        ("rebuilds = ['x']", r"\[\[rebuilds\]\] must be an array of tables"),
        ("hold = 'x'", r"\[hold\] must be a table"),
        ("[groups]\nfoo = 1", r"\[groups\.foo\] must be a table"),
        ("[[constraints]]\npackage = 'x'\nwait_for_repo = true", "wait_for_repo must be true or false and needs"),
        ("[[constraints]]\nnot_ahead_of = 'x'\nwait_for_repo = 'yes'", "wait_for_repo must be true or false"),
        ("[versions]\nx = '1'", r"\[versions\] entry 'x' supports only"),
        ("[versions]\nx = { serie = '1' }", r"\[versions\] entry 'x' supports only"),
        ("[versions]\nx = { series = 1.3 }", r"\[versions\] entry 'x' supports only"),
        ("[versions]\nx = { series = '1.x' }", r"\[versions\] entry 'x' supports only"),
        ("[versions]\nx = { even_minor = 1 }", r"\[versions\] entry 'x' supports only"),
        ("[ignore]\nglob = []", r"unsupported \[ignore\] keys: \['glob'\]"),
        ("[ignore]\nglobs = 'x'", r"\[ignore\]\.globs must be a list"),
        ("not toml", r"a\.toml: "),
    ],
)
def test_mistakes_are_errors(tmp_path: Path, dropin: str, message: str) -> None:
    with pytest.raises(ValueError, match=message):
        load(tmp_path, "[hold]\nx = '1'\n[groups.g]\nmembers = []\n", a=dropin)


def test_the_base_file_is_checked_too(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="unknown top-level key 'group'"):
        load(tmp_path, "[group.foo]\n")


@pytest.mark.parametrize("path", sorted(REPOS.glob("m*.toml")), ids=lambda p: p.stem)
def test_shipped_configs_are_consistent(path: Path) -> None:
    config = load_repo_config(path)
    members = Counter(m for group in config["groups"].values() for m in group["members"])
    assert [m for m, count in members.items() if count > 1] == []
    assert config["repo"]["name"] == path.stem
    assert config["repo"]["pacman_dbs"]
