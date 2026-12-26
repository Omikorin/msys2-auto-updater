from __future__ import annotations

import os
import re
import subprocess
from pathlib import Path

from bot.handlers.base import register_group
from bot.models import PRPlan, UpdateResult
from bot.pkgbuild import _extract_array

_PKGVER_RE = re.compile(r"^(pkgver=)(['\"]?)([^'\"\s#]+)(\2)(.*)$", re.MULTILINE)
_PKGREL_RE = re.compile(r"^(pkgrel=)(['\"]?)(\d+)(\2)(.*)$", re.MULTILINE)
_SUM_ARRAY_RE = re.compile(r"(^\s*sha256sums=\()(.*?)(\))", re.MULTILINE | re.DOTALL)
_HEX64_RE = re.compile(r"^[0-9a-fA-F]{64}$")


def _find_git_source_index(sources: list[str], commit_var: str) -> int | None:
    var_pat = re.compile(
        rf"\$(?:{re.escape(commit_var)}\b|\{{{re.escape(commit_var)}\b)"
    )
    for idx, raw in enumerate(sources):
        url = raw.split("::", 1)[-1]
        if url.startswith("git+") and var_pat.search(url):
            return idx
    for idx, raw in enumerate(sources):
        if raw.split("::", 1)[-1].startswith("git+"):
            return idx
    return None


def _get_git_sha256(text: str, commit_var: str) -> str | None:
    sources = _extract_array(text, "source")
    sums = _extract_array(text, "sha256sums")
    idx = _find_git_source_index(sources, commit_var)
    if idx is None or idx >= len(sums):
        return None
    return sums[idx]


def _rewrite_vars(
    text: str, new_ver: str, commit_var: str, new_commit: str
) -> tuple[str | None, str]:
    if not _PKGVER_RE.search(text):
        return None, "could not locate pkgver= assignment"
    commit_re = re.compile(
        rf"^({re.escape(commit_var)}=)(['\"]?)([0-9a-fA-F]{{7,40}})(\2)(.*)$",
        re.MULTILINE,
    )
    if not commit_re.search(text):
        return None, f"could not locate {commit_var}=<sha> assignment"

    out = _PKGVER_RE.sub(rf"\g<1>\g<2>{new_ver}\g<4>\g<5>", text, count=1)
    out = _PKGREL_RE.sub(r"\g<1>\g<2>1\g<4>\g<5>", out, count=1)
    out = commit_re.sub(rf"\g<1>\g<2>{new_commit}\g<4>\g<5>", out, count=1)
    return out, ""


def _replace_sha256_in_array(text: str, old_sum: str, new_sum: str) -> str | None:
    m = _SUM_ARRAY_RE.search(text)
    if not m or m.group(2).count(old_sum) != 1:
        return None
    updated_body = m.group(2).replace(old_sum, new_sum, 1)
    return text[: m.start(2)] + updated_body + text[m.end(2) :]


def _run_updpkgsums(pkg_dir: Path, env: dict[str, str]) -> UpdateResult:
    try:
        proc = subprocess.run(
            ["updpkgsums"],
            cwd=pkg_dir,
            env=env,
            check=False,
            capture_output=True,
            text=True,
            timeout=600,
        )
    finally:
        # -ff is required so bare git clones left by updpkgsums are removed
        subprocess.run(
            ["git", "clean", "-ffdx", "."],
            cwd=pkg_dir,
            check=False,
            capture_output=True,
        )

    if proc.returncode != 0:
        err = (proc.stderr or proc.stdout).strip()[-400:]
        return UpdateResult(False, f"updpkgsums failed: {err}")
    return UpdateResult(True, "updpkgsums ok")


def _check_syntax(pb: Path) -> str | None:
    syn = subprocess.run(
        ["bash", "-n", str(pb)], check=False, capture_output=True, text=True
    )
    if syn.returncode != 0:
        return f"bash -n failed: {syn.stderr.strip()}"
    return None


class GitSnapshotHandler:
    name = "git_snapshot"

    def apply_plan(
        self,
        repo_path: Path,
        plan: PRPlan,
        extra_env: dict[str, str],
    ) -> dict[str, UpdateResult]:
        if not plan.items:
            return {}

        commit_var = str(plan.handler_cfg.get("commit_var", "_commit"))
        new_commit = next(
            (str(c.meta["commit"]) for c in plan.items if c.meta.get("commit")),
            "",
        )
        if not new_commit:
            return {
                c.pkg_dir: UpdateResult(
                    False, "missing target commit SHA in candidate metadata"
                )
                for c in plan.items
            }

        # Keep primary first so it computes the git archive checksum once
        primary_dir = plan.primary or plan.items[0].pkg_dir
        primary_item = next(
            (c for c in plan.items if c.pkg_dir == primary_dir), plan.items[0]
        )
        siblings = [c for c in plan.items if c.pkg_dir != primary_item.pkg_dir]
        plan.items = [primary_item, *siblings]

        env = {**os.environ, **extra_env}
        results: dict[str, UpdateResult] = {}

        # 1. Update primary and run updpkgsums once
        p_dir = repo_path / primary_item.pkg_dir
        p_pb = p_dir / "PKGBUILD"
        p_old_text = p_pb.read_text(encoding="utf-8")
        p_old_sum = _get_git_sha256(p_old_text, commit_var)

        p_new_text, err = _rewrite_vars(
            p_old_text, primary_item.new_ver, commit_var, new_commit
        )
        if p_new_text is None:
            results[primary_item.pkg_dir] = UpdateResult(False, err)
            return results
        p_pb.write_text(p_new_text, encoding="utf-8")

        upd_res = _run_updpkgsums(p_dir, env)
        if not upd_res.ok:
            results[primary_item.pkg_dir] = upd_res
            return results

        p_final_text = p_pb.read_text(encoding="utf-8")
        p_new_sum = _get_git_sha256(p_final_text, commit_var)
        if p_old_sum and p_old_sum != "SKIP" and p_new_sum == p_old_sum:
            results[primary_item.pkg_dir] = UpdateResult(
                False, "updpkgsums succeeded but git source sha256sum did not change"
            )
            return results

        syn_err = _check_syntax(p_pb)
        if syn_err:
            results[primary_item.pkg_dir] = UpdateResult(False, syn_err)
            return results

        results[primary_item.pkg_dir] = UpdateResult(
            True, f"updated to {primary_item.new_ver} ({new_commit[:10]})"
        )

        # 2. Propagate version, commit, and git source sha256sum to siblings
        can_copy_sum = bool(
            p_old_sum
            and p_new_sum
            and _HEX64_RE.match(p_old_sum)
            and _HEX64_RE.match(p_new_sum)
        )

        for sib in siblings:
            s_dir = repo_path / sib.pkg_dir
            s_pb = s_dir / "PKGBUILD"
            s_old_text = s_pb.read_text(encoding="utf-8")
            s_old_sum = _get_git_sha256(s_old_text, commit_var)

            s_new_text, s_err = _rewrite_vars(
                s_old_text, sib.new_ver, commit_var, new_commit
            )
            if s_new_text is None:
                results[sib.pkg_dir] = UpdateResult(False, s_err)
                return results

            if s_old_sum == "SKIP":
                s_pb.write_text(s_new_text, encoding="utf-8")
                note = "shared commit (SKIP checksum)"
            elif can_copy_sum and s_old_sum == p_old_sum:
                replaced = _replace_sha256_in_array(s_new_text, p_old_sum, p_new_sum)
                if replaced is not None:
                    s_pb.write_text(replaced, encoding="utf-8")
                    note = "reused git source sha256sum"
                else:
                    s_pb.write_text(s_new_text, encoding="utf-8")
                    fb = _run_updpkgsums(s_dir, env)
                    if not fb.ok:
                        results[sib.pkg_dir] = fb
                        return results
                    note = "updpkgsums fallback ok"
            else:
                s_pb.write_text(s_new_text, encoding="utf-8")
                fb = _run_updpkgsums(s_dir, env)
                if not fb.ok:
                    results[sib.pkg_dir] = fb
                    return results
                note = "updpkgsums fallback ok"

            s_syn_err = _check_syntax(s_pb)
            if s_syn_err:
                results[sib.pkg_dir] = UpdateResult(False, s_syn_err)
                return results

            results[sib.pkg_dir] = UpdateResult(
                True, f"updated to {sib.new_ver} ({new_commit[:10]}; {note})"
            )

        return results


register_group(GitSnapshotHandler())
