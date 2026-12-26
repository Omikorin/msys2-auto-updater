from __future__ import annotations

import re

import pytest

from bot.versions import VersionRule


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
