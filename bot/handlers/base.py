from __future__ import annotations

from pathlib import Path
from typing import Protocol

from bot.models import UpdateResult


class UpdateHandler(Protocol):
    name: str

    def apply(
        self,
        pkg_dir: Path,
        old_ver: str,
        new_ver: str,
        extra_env: dict[str, str],
    ) -> UpdateResult: ...


_REGISTRY: dict[str, UpdateHandler] = {}


def register(handler: UpdateHandler) -> UpdateHandler:
    _REGISTRY[handler.name] = handler
    return handler


def get_handler(name: str) -> UpdateHandler:
    if name not in _REGISTRY:
        raise KeyError(f"Unknown handler '{name}'. Registered: {sorted(_REGISTRY)}")
    return _REGISTRY[name]
