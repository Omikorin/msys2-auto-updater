from __future__ import annotations

import re

import pytest
from packaging.version import InvalidVersion

from bot.versions import VersionRule, parse_version


@pytest.mark.parametrize(
    ("rule", "allowed", "rejected"),
    [
        (
            VersionRule(series="1.3"),
            ["1.3", "1.3.11", "v1.3.1", "release-1.3.11", "fltk_1_3_2"],
            ["1.4.0", "release-1.30", "1.1.3", "11.3", "1.3rc1", "1"],
        ),
        (VersionRule(even_minor=True), ["4.24.2", "v4.0", "4.110.1"], ["4.25.0", "4.24.2-beta", "v4"]),
        (VersionRule(series="4", even_minor=True), ["4.24.2"], ["4.25.1", "3.24.1"]),
        (VersionRule(series="4.25", even_minor=True), ["4.25.1"], ["4.24.1"]),
    ],
)
def test_tag_regex(rule: VersionRule, allowed: list[str], rejected: list[str]) -> None:
    regex = re.compile(rule.tag_regex())
    assert [t for t in [*allowed, *rejected] if regex.fullmatch(t)] == allowed


def test_parse_version_orders_forms_that_are_not_pep_440() -> None:
    assert parse_version("2.0.1") < parse_version("2.0.1_7") < parse_version("2.0.1_10") < parse_version("2.0.2")
    assert parse_version("r9.a0918e8") < parse_version("r10.a0918e9")
    assert parse_version("1.2") < parse_version("1.2.r3.ga0918e8") < parse_version("1.2.1")
    with pytest.raises(InvalidVersion):
        parse_version("nightly")
