from __future__ import annotations

from pathlib import Path
from typing import Any, Protocol

from bot.models import PkgInfo, PRPlan, UpdateResult


class UpdateHandler(Protocol):
    name: str

    def apply(
        self,
        pkg_dir: Path,
        old_ver: str,
        new_ver: str,
        extra_env: dict[str, str],
        pkgs: dict[str, PkgInfo] | None = None,
        dir_prefix: str = "",
        config: dict[str, Any] | None = None,
    ) -> UpdateResult: ...


class GroupHandler(Protocol):
    name: str

    def apply_plan(
        self,
        repo_path: Path,
        plan: PRPlan,
        extra_env: dict[str, str],
    ) -> dict[str, UpdateResult]: ...


_REGISTRY: dict[str, UpdateHandler] = {}
_GROUP_REGISTRY: dict[str, GroupHandler] = {}


def register(handler: UpdateHandler) -> UpdateHandler:
    _REGISTRY[handler.name] = handler
    return handler


def register_group(handler: GroupHandler) -> GroupHandler:
    _GROUP_REGISTRY[handler.name] = handler
    return handler


def get_handler(name: str) -> UpdateHandler:
    if name not in _REGISTRY:
        raise KeyError(f"Unknown handler '{name}'. Registered: {sorted(_REGISTRY)}")
    return _REGISTRY[name]


def get_group_handler(name: str) -> GroupHandler:
    if name not in _GROUP_REGISTRY:
        raise KeyError(
            f"Unknown group handler '{name}'. Registered: {sorted(_GROUP_REGISTRY)}"
        )
    return _GROUP_REGISTRY[name]
