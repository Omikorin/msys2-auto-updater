"""Update handlers. Importing this package registers every built-in handler."""

from bot.handlers import (
    git_snapshot,
    github_submodule,
    rebuild,
    shared_tarball,
    standard,
)

__all__ = [
    "git_snapshot",
    "github_submodule",
    "rebuild",
    "shared_tarball",
    "standard",
]
