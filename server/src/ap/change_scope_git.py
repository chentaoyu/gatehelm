"""验证范围 v2 的只读 Git 复核与路径 NUL 流读取。

复用 ap.git.changed_between，仅执行只读 Git 命令并禁用仓库 Hook 与路径转义。
禁止推测活动分支，禁止接受分支名、标签、HEAD 或短提交号。
"""
from __future__ import annotations

import re
import subprocess
from pathlib import Path
from typing import Any

from . import git as g
from .change_scope_diagnostics import diagnostic_text
from .change_scope_targets import ScopeArgumentError, ScopePolicyError
from .config import Refused

SHA_RE = re.compile(r"^[0-9a-f]{40}(?:[0-9a-f]{24})?$")


def check_full_sha(value: Any, label: str) -> str:
    if not isinstance(value, str) or not SHA_RE.fullmatch(value):
        raise ScopeArgumentError(
            "invalid_commit_sha",
            f"{label}须为完整的 40/64 位小写十六进制提交 SHA，禁止分支名、标签、HEAD 或短号",
            details={"label": label},
        )
    return value


def git_raw(root: Path, *args: str) -> bytes:
    """只读执行 Git 命令，强制关闭仓库 Hook 与路径转义。"""
    cmd = ["git", "-c", "core.hooksPath=/dev/null", "-c", "core.quotePath=false", "-C", str(root), *args]
    try:
        proc = subprocess.run(cmd, capture_output=True, check=False, timeout=300)
    except (OSError, subprocess.SubprocessError) as exc:
        raise ScopePolicyError("git_error", f"无法执行只读 Git 命令：{diagnostic_text(str(exc))}") from exc
    if proc.returncode != 0:
        err = proc.stderr.decode("utf-8", errors="replace").strip()[-300:]
        raise ScopePolicyError("git_error", f"Git 校验失败（git {args[0]}）：{err}")
    return proc.stdout


def git_verify_commit(root: Path, sha: str, label: str) -> None:
    out = git_raw(root, "rev-parse", "--verify", f"{sha}^{{commit}}").decode("utf-8", errors="strict").strip()
    if out != sha:
        raise ScopePolicyError("invalid_commit_object", f"{label} {sha} 不是仓库中有效的完整提交对象")


def git_changed_files(project: str, base: str, commit: str, repo_path: Path | str | None) -> list[str]:
    """读取两个固定提交之间的完整变更路径；无 repo_path 时直接复用 git.changed_between。"""
    check_full_sha(base, "验证基线 base")
    check_full_sha(commit, "候选提交 commit")
    if repo_path is None:
        try:
            changed = g.changed_between(project, base, commit)
        except Refused as exc:
            raise ScopePolicyError(
                "git_diff_failed",
                diagnostic_text(exc.message),
                missing=[diagnostic_text(value) for value in exc.missing],
                next=diagnostic_text(exc.next) if exc.next else None,
            ) from exc
        return sorted(changed)

    root = Path(repo_path)
    if not root.exists():
        raise ScopePolicyError("git_error", f"指定的 Git 仓库路径不存在：{diagnostic_text(str(root))}")
    git_verify_commit(root, base, "验证基线 base")
    git_verify_commit(root, commit, "候选提交 commit")
    merge_base = git_raw(root, "merge-base", base, commit).decode("utf-8", errors="strict").strip()
    if merge_base != base:
        raise ScopePolicyError(
            "non_ancestor_base",
            "验证基线不是候选提交的祖先，禁止计算差异范围",
            details={"base": base, "commit": commit, "mergeBase": merge_base},
        )
    raw = git_raw(
        root, "diff", "--no-ext-diff", "--no-renames", "--ignore-submodules=none", "--name-only", "-z", base, commit, "--"
    )
    try:
        names = {part.decode("utf-8") for part in raw.split(b"\0") if part}
    except UnicodeDecodeError as exc:
        raise ScopePolicyError("invalid_utf8_path", f"Git NUL 流包含非 UTF-8 路径：{diagnostic_text(str(exc))}") from exc
    return sorted(names)


def git_full_tree(project: str, commit: str, repo_path: Path | str | None) -> list[str]:
    """首次发布无基线且显式声明 full_tree 策略时，按 Git NUL 流枚举候选提交整树。"""
    check_full_sha(commit, "候选提交 commit")
    root = Path(repo_path) if repo_path is not None else g.repo(project)
    if not root.exists():
        raise ScopePolicyError("git_error", f"指定的 Git 仓库路径不存在：{diagnostic_text(str(root))}")
    git_verify_commit(root, commit, "候选提交 commit")
    raw = git_raw(root, "ls-tree", "-r", "-z", "--name-only", commit, "--")
    try:
        names = {part.decode("utf-8") for part in raw.split(b"\0") if part}
    except UnicodeDecodeError as exc:
        raise ScopePolicyError("invalid_utf8_path", f"Git ls-tree NUL 流包含非 UTF-8 路径：{diagnostic_text(str(exc))}") from exc
    return sorted(names)


def verify_checkout_head(checkout_dir: Path | str, expected_commit: str) -> None:
    """核对检出目录的当前 HEAD 与清单 commit 完全一致，否则拒绝执行。"""
    root = Path(checkout_dir)
    if not root.exists():
        raise ScopePolicyError("head_mismatch", f"检出目录不存在：{diagnostic_text(str(root))}")
    try:
        actual = git_raw(root, "rev-parse", "--verify", "HEAD^{commit}").decode("utf-8", errors="strict").strip()
    except ScopePolicyError as exc:
        raise ScopePolicyError("head_mismatch", f"无法读取检出目录 HEAD：{exc.message}") from exc
    if actual != expected_commit:
        raise ScopePolicyError(
            "head_mismatch",
            f"检出目录 HEAD（{actual}）与清单候选提交（{expected_commit}）不符",
            details={"expectedCommit": expected_commit, "actualHead": actual},
        )
