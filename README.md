# MSYS2 Auto Updater

[![License](https://img.shields.io/github/license/Omikorin/msys2-auto-updater)](https://github.com/Omikorin/msys2-auto-updater/blob/main/LICENSE)
[![Python](https://img.shields.io/badge/python-3.14%2B-blue)](https://github.com/Omikorin/msys2-auto-updater/blob/main/pyproject.toml)
[![CI](https://github.com/Omikorin/msys2-auto-updater/actions/workflows/ci.yml/badge.svg?branch=main)](https://github.com/Omikorin/msys2-auto-updater/actions/workflows/ci.yml)

Automated PKGBUILD update bot for MSYS2 and MINGW packages.

It discovers upstream updates across `MINGW-packages` and `MSYS2-packages`, filters out unsafe or noisy bumps, groups coupled packages and rebuild dependents together, updates checksums, and opens pull requests with a detailed GitHub Actions summary.

> [!NOTE]
> Requires **Python 3.14+** and external packaging tools (`git`, `bash`, `updpkgsums`, and `nvchecker`) to run updates. In root CI containers, `updpkgsums` drops privileges to the `builder` user via `runuser`.

## Overview

Each run goes through five steps:

1. **Discovery (`bot/discovery/`)**

   Looks for new versions via the MSYS2 API (`msys2_api`), `nvchecker` (`nvchecker_gen`, with `repos/nvchecker-overrides.toml`), tracked git branches (`git_snapshot`), and the HEAD of projects without releases (`git_revision`, for versions like `1.2.r74.ga0918e8`). For git snapshots, it checks `git ls-remote` first and only makes a bare clone once per `(repo_url, branch)` when HEAD has moved.

2. **Filtering (`bot/filters.py`)**

   Skips packages that are ignored, on hold, already tried at that version, or already have an open PR. It also checks patch counts, skips prereleases and major bumps (unless allowed), and leaves unconfigured commit-pinned or dynamic `pkgver()` packages alone. Configured `git_snapshot` groups and tag-pinned git sources are allowed through.

3. **Planning (`bot/planner.py`)**

   Checks `[[constraints]]` (`not_ahead_of` and `requires`), Python dependency pairs from `bot/python_compat.py`, and `[[rebuilds]]` rules for packages that need a rebuild after a library update. It then puts updates into `lockstep` PRs (all updated together or none), `soft` groups (grouped when two or more update at the same time), other required groups, or regular batches.

4. **Updating and opening PRs (`bot/handlers/`, `bot/executor.py`, `bot/github_ops.py`)**

   Runs the matching handler, which also edits the variable behind a computed `pkgver` (`${_pkgver//-/}`, `${_basever}.${_patchlevel}`) and writes hyphens as underscores when the `PKGBUILD` turns them back with `${pkgver//_/-}`. It then checks `PKGBUILD` syntax with `bash -n`, updates checksums with `updpkgsums` (reusing them across siblings with the same source), inspects downloaded Python sdist metadata, cleans up leftover files with `git clean -ffdx .`, and opens the pull requests.

5. **State and summary (`state/`, `bot/summary.py`)**

   Saves attempted versions to `state/*-attempted.json` so failing updates aren't retried every run, and writes a GitHub Actions summary with planned PRs, skip counts by reason, and a collapsible table of skipped packages.

### Handlers

| Handler | Purpose |
| --- | --- |
| `standard` | Bumps `pkgver`, resets `pkgrel=1`, runs `updpkgsums`, verifies a checksum changed, and checks Python sdist `pyproject.toml` metadata |
| `shared_tarball` | Updates packages that share the same upstream tarball without redundant checksum downloads |
| `git_snapshot` | Computes `<tag>.r<count>.g<short>` from `git describe --long`, rewrites `pkgver`, `pkgrel=1`, and `_commit`, runs `updpkgsums` once on `primary`, and propagates the git source `sha256sum` to siblings |
| `git_revision` | Moves a package with a version like `r74.ga0918e8` to the newest upstream commit |
| `github_submodule` | Keeps pinned GitHub submodule commits in sync alongside upstream version bumps |
| `rebuild` | Bumps `pkgrel` for reverse dependencies triggered by `[[rebuilds]]` rules (e.g. DLL SOVERSION bumps) |

## Repository layout

```text
.
├── bot/
│   ├── discovery/      # msys2_api, nvchecker_gen, git_revision, git_snapshot
│   ├── handlers/       # standard, shared_tarball, git_snapshot, git_revision, github_submodule, rebuild
│   ├── config.py       # Loads and merges repos/*.toml
│   ├── executor.py     # Applies PR plans and runs handlers
│   ├── filters.py      # Ignore, hold, version, patch, and VCS guards
│   ├── github_ops.py   # GitHub PR/branch integration
│   ├── http.py         # HTTP helpers
│   ├── main.py         # CLI entrypoint
│   ├── models.py       # Shared dataclasses
│   ├── pkgbuild.py     # PKGBUILD parsing helpers
│   ├── planner.py      # Constraints, rebuilds, grouping, and batching
│   ├── published.py    # Published versions from the pacman databases
│   ├── python_compat.py# Python dependency/sdist compatibility checks
│   ├── selection.py    # Packages chosen with --packages
│   ├── summary.py      # GitHub Actions step summary output
│   └── versions.py     # Version rules
├── repos/
│   ├── mingw.toml      # Global settings and small groups for MINGW-packages
│   ├── mingw.d/        # Drop-in files, one per package stack (Qt, KF6, GTK, ...)
│   ├── msys2.toml      # Rules and groups for MSYS2-packages
│   └── nvchecker-overrides.toml
├── state/
│   ├── mingw-attempted.json
│   └── msys2-attempted.json
└── tests/              # pytest suite with its builders and local stand-ins
```

## Configuration

Settings for each repo are in `repos/mingw.toml` and `repos/msys2.toml`. Rules for a larger stack of packages can be moved to a drop-in file in `repos/<repo>.d/*.toml`, see [Drop-in files](#drop-in-files).

- **`[ignore]` and `[hold]`**

  Skip packages matching `globs = [...]`, or pause a specific package for a while with a reason.

- **`[versions]`**

  Limits which upstream versions a package may follow: `series = "1.3"` allows only `1.3.x`, `even_minor = true` skips unstable GNOME-style releases like `4.25.x`. The newest allowed version is looked up with `nvchecker`, so patch releases are still found when a newer series exists.

- **`[limits]`**

  Sets `batch_size`, `batch_prefixes`, `max_patches_standalone`, `max_patches_batch`, `allow_git_tag_pkgver`, `allow_zero_minor_bump`, `allow_major_globs`, and `git_min_days`.

  Packages with a version like `1.2.r74.ga0918e8` ignore release tags. They are updated to upstream HEAD once it is `git_min_days` (default 30) newer than the pinned commit, and only if the bot can reproduce their current version from that commit. Release updates get PR slots before them.

- **`[groups.<name>]`**

  Groups related packages together. A `soft` group only bundles them when two or more have updates at the same time. A `lockstep` group updates all of them to the same version together (or skips the whole group) and can also set `handler`, `primary`, `propagate_version`, and `max_patches`.

- **`[[constraints]]`**

  Stops a package from going ahead of another package's `PKGBUILD` version (`not_ahead_of`), or requires a partner package to update with it (`requires`) when the bump matches `when`.

  With `wait_for_repo = true` (default `false`), `not_ahead_of` also waits until that `PKGBUILD` version is published in every pacman database listed in `[repo].pacman_dbs`. Use it to update a stack in waves, where each wave has to be built against the previous one. Waiting packages are skipped as `waiting_for_repo:<package>(<published version>)`, or `(unavailable)` if a database cannot be read or does not contain the package. The databases are downloaded at most once per run.

- **`[[rebuilds]]`**

  Adds a `pkgrel` rebuild for packages that depend on a library whenever that library updates.

### Drop-in files

Every `repos/<repo>.d/*.toml` is merged into `repos/<repo>.toml` before anything else runs, so rules can refer to packages from any other file. Rename a file to e.g. `qt5.toml.disabled` to leave it out.

| Section | Behavior |
| --- | --- |
| `[groups.*]`, `[hold]`, `[versions]` | Merged; the same group or package in two files is an error |
| `[[constraints]]`, `[[rebuilds]]` | Concatenated in file name order |
| `[ignore].globs` | Appended without duplicates |
| `[repo]`, `[limits]`, `[discovery]`, `[handlers]` | Only allowed in the base file |
| Anything else | Error, to catch typos like `[[constraint]]` |

### Examples

```toml
# Soft group: updated together when both change, or alone otherwise
[groups.gftl]
mode = "soft"
members = [
  "mingw-w64-gftl",
  "mingw-w64-gftl-shared",
]

# Lockstep git snapshot: follows master once it is at least 30 commits ahead
[groups.msys2-w32api]
mode = "lockstep"
handler = "git_snapshot"
primary = "msys2-w32api-headers"
propagate_version = true
repo_url = "[https://git.code.sf.net/p/mingw-w64/mingw-w64](https://git.code.sf.net/p/mingw-w64/mingw-w64)"
branch = "master"
min_commits = 30
commit_var = "_commit"
max_patches = 15
members = [
  "msys2-w32api-headers",
  "msys2-w32api-runtime",
]

# Keep cross-clang from going past MSYS2's llvm version
[[constraints]]
packages = [
  "mingw-w64-cross-compiler-rt",
  "mingw-w64-cross-clang",
]
not_ahead_of = "llvm"

# Update kconfig only after extra-cmake-modules has been merged, built and published
[[constraints]]
packages = ["mingw-w64-kconfig"]
not_ahead_of = "mingw-w64-extra-cmake-modules"
wait_for_repo = true

# Stay on 1.3.x, and skip unstable odd minor releases of GTK
[versions]
"mingw-w64-fltk1.3" = { series = "1.3" }
"mingw-w64-gtk4" = { even_minor = true }

# Rebuild nng whenever wolfSSL updates
[[rebuilds]]
package = "mingw-w64-wolfssl"
when = "any"
rebuild = ["mingw-w64-nng"]
reason = "wolfSSL bumps libwolfssl-<N>.dll SOVERSION even on patch releases"
```

## Usage

After installing the package (or via `uv run`), inspect the available options with:

```bash
msys2-auto-updater --help
```

To update specific packages instead of letting the bot decide, list them separated by commas or spaces. The same list can be used for both repos: names a repo does not have are reported as `not_in_repo`.

```bash
msys2-auto-updater --repo ../MINGW-packages --rules repos/mingw.toml --state state/mingw-attempted.json \
  --packages mingw-w64-qownnotes,mingw-w64-pixi,mingw-w64-uv,uv,python-setuptools
```

Listed packages are updated even if they are on hold, ignored, already attempted, have many patches, or cross a major version, and the PR cap does not apply unless `--max-prs` or `--new-prs` is given. Lockstep members and packages from `requires` are added when they have to be updated together. Open PRs, prereleases, `[versions]`, `[[constraints]]` and Python compatibility are still checked.

In CI, runs are triggered via GitHub Actions (including manual `dry_run` dispatch to preview planned PRs and skipped packages without modifying branches or opening PRs, and a `packages` input for the list above).

## Development

### Requirements

- Python 3.14+
- uv
- prek

### Setup pre-commit hooks

If you do not have prek, it is available via MSYS2 pacboy:

```shell
pacboy -S prek
```

You can install hooks to automatically run the validation checks:

```shell
prek install
```

### Install dependencies

This will install project's dependencies

```bash
uv sync
```

### Basic workflow

```bash
# Run pre-commit checks for changed files
prek

# Run all pre-commit checks
prek --all-files

# Run format
uv run ruff format --check .

# Run lint
uv run ruff check .

# Run typecheck
uv run ty check

# Run tests
uv run pytest
```

The tests run the real code against temporary git repositories and a local HTTP server; only `gh`, `nvchecker` and `updpkgsums` are replaced by small scripts. Line and branch coverage has to stay at 100%.

### Building

Build both sdist and wheel package:

```bash
uv run build
```

The output will be in the `dist/` directory.

## License

This project is licensed under the terms of the [ISC License](https://github.com/Omikorin/msys2-auto-updater/blob/main/LICENSE).

---

<p align="center">Made with 🩵 by Michał Korczak</p>

---
