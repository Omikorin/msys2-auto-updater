"""Loads repos/<repo>.toml together with its drop-in files from repos/<repo>.d/."""

from __future__ import annotations

import re
import tomllib
from pathlib import Path
from typing import Any

# sections every file may contain, and how they are merged
_TABLES = ("groups", "hold", "versions")  # merged by key, duplicates are errors
_LISTS = ("constraints", "rebuilds")  # concatenated in file name order
_MERGED = (*_TABLES, *_LISTS, "ignore")
# settings of the whole repository, only allowed in the base file
_BASE_ONLY = ("repo", "limits", "discovery", "handlers")


def _read(path: Path) -> dict[str, Any]:
    try:
        return tomllib.loads(path.read_text(encoding="utf-8"))
    except tomllib.TOMLDecodeError as exc:
        raise ValueError(f"{path}: {exc}") from exc


def _require(condition: bool, path: Path, message: str) -> None:
    if not condition:
        raise ValueError(f"{path}: {message}")


def _check_sections(path: Path, part: dict[str, Any]) -> None:
    for key, value in part.items():
        _require(key in _MERGED or key in _BASE_ONLY, path, f"unknown top-level key {key!r}")
        if key in _LISTS:
            is_list = isinstance(value, list) and all(isinstance(entry, dict) for entry in value)
            _require(is_list, path, f"[[{key}]] must be an array of tables")
        else:
            _require(isinstance(value, dict), path, f"[{key}] must be a table")

    for name, group in part.get("groups", {}).items():
        _require(isinstance(group, dict), path, f"[groups.{name}] must be a table")

    for rule in part.get("constraints", []):
        wait = rule.get("wait_for_repo", False)
        valid = isinstance(wait, bool) and (not wait or "not_ahead_of" in rule)
        _require(valid, path, "[[constraints]] wait_for_repo must be true or false and needs not_ahead_of")

    for name, rule in part.get("versions", {}).items():
        valid = isinstance(rule, dict) and all(
            (key == "series" and isinstance(value, str) and re.fullmatch(r"\d+(\.\d+)*", value))
            or (key == "even_minor" and isinstance(value, bool))
            for key, value in rule.items()
        )
        _require(valid, path, f'[versions] entry {name!r} supports only series = "1.2" and even_minor = true')

    ignore = part.get("ignore", {})
    unknown = sorted(ignore.keys() - {"globs"})
    _require(not unknown, path, f"unsupported [ignore] keys: {unknown}")
    _require(isinstance(ignore.get("globs", []), list), path, "[ignore].globs must be a list")


def load_repo_config(path: Path) -> dict[str, Any]:
    """Read a repository config and merge every <stem>.d/*.toml next to it into one dict.

    Raises ValueError for anything that would otherwise be silently ignored or
    overwritten: unknown sections, duplicate keys and global settings in a drop-in.
    """
    config: dict[str, Any] = {}
    origin: dict[tuple[str, str], str] = {}  # (section, key) -> file that defined it

    for source in (path, *sorted((path.parent / f"{path.stem}.d").glob("*.toml"))):
        part = _read(source)
        _check_sections(source, part)
        for section, value in part.items():
            if section in _BASE_ONLY:
                _require(source == path, source, f"[{section}] is global and must stay in {path.name}")
                config[section] = value
            elif section in _LISTS:
                config.setdefault(section, []).extend(value)
            elif section == "ignore":
                globs = config.setdefault("ignore", {}).setdefault("globs", [])
                globs.extend(g for g in dict.fromkeys(value.get("globs", [])) if g not in globs)
            else:
                target = config.setdefault(section, {})
                for key, entry in value.items():
                    first = origin.setdefault((section, key), source.name)
                    _require(key not in target, source, f"duplicate [{section}] entry {key!r} (already in {first})")
                    target[key] = entry
    return config
