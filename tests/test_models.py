from __future__ import annotations

import pytest

from bot.models import short_name
from builders import make_candidate, make_pkg


def test_short_name_drops_only_the_mingw_prefix() -> None:
    assert short_name("mingw-w64-foo") == "foo"
    assert short_name("foo") == "foo"


@pytest.mark.parametrize(
    ("refs", "expected"),
    [
        (["purl: pkg:pypi/PyYAML@6.0"], "PyYAML"),
        (["archlinux: foo", "purl: pkg:pypi/foo"], "foo"),
        (["purl: pkg:cargo/foo"], None),
        ([], None),
    ],
)
def test_pypi_name_comes_from_the_purl(refs: list[str], expected: str | None) -> None:
    assert make_pkg("foo", msys2_references=refs).pypi_name == expected


def test_skip_keeps_the_candidate_details() -> None:
    item = make_candidate("foo", "2.0").skip("hold:why")
    assert (item.pkg_dir, item.old_ver, item.new_ver, item.source, item.reason) == (
        "foo",
        "1.0.0",
        "2.0",
        "msys2_api",
        "hold:why",
    )
