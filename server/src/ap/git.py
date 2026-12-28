"""Git 操作。只读取用户的原仓库，改动全部发生在平台自己的副本里。"""
import re
import subprocess
from pathlib import Path

from .config import DATA, PROJECTS, REPOS, Refused, digest


def git(cwd: Path | str, *args: str) -> str:
    # 关掉仓库自带的 Hook，平台的 Git 操作不执行项目脚本
    p = subprocess.run(["git", "-c", "core.hooksPath=/dev/null", "-c", "core.quotePath=false", "-C", str(cwd), *args],
                       capture_output=True, text=True, timeout=300)
    if p.returncode:
        raise Refused(f"Git 操作失败：git {args[0]}：{p.stderr.strip()[-300:]}")
    return p.stdout.strip()


def repo(project: str) -> Path:
    return REPOS / project


def worktree(task: str) -> Path:
    return DATA / "worktrees" / task


def clone(source: Path, project: str) -> None:
    REPOS.mkdir(exist_ok=True)
    git(REPOS, "clone", "--quiet", "--no-hardlinks", str(source), project)
    # 副本不能推送，避免 Agent 误推到原仓库
    git(repo(project), "remote", "set-url", "--push", "origin", "push-disabled")


def hash_dir(root: Path) -> str | None:
    if not root.is_dir():
        return None
    files = sorted(p for p in root.rglob("*") if p.is_file() and "__pycache__" not in p.parts and p.name != ".DS_Store")
    lines = [f"{digest(p.read_bytes())} {p.relative_to(root)}" for p in files]
    return digest("\n".join(lines).encode()) if lines else None


def tests_hash(project: str, cfg: dict, commit: str) -> str | None:
    """测试文件的内容摘要。没有测试文件时返回 None。"""
    if cfg["tests"] == "platform":
        return hash_dir(PROJECTS / project / "tests")
    lines = git(repo(project), "ls-tree", "-r", "--format=%(objectname) %(path)", commit).splitlines()
    keep = set(git(repo(project), "diff", "--name-only", "4b825dc642cb6eb9a060e54bf8d69288fbee4904", commit, "--",
                   *[f":(glob){p}" for p in cfg["test_files"]]).splitlines())
    lines = [x for x in lines if x.split(" ", 1)[1] in keep]
    return digest("\n".join(lines).encode()) if lines else None


def changed(wt: Path, base: str, *globs: str) -> set[str]:
    spec = ["--", *[f":(glob){g}" for g in globs]] if globs else []
    return set(git(wt, "diff", "--no-renames", "--name-only", base, "HEAD", *spec).splitlines())


def changed_between(project: str, base: str | None, commit: str) -> set[str]:
    """只比较已固定的两个提交。分支名、短号、非祖先等一律不能当作无改动。"""
    root = repo(project)
    for label, sha in (("基线", base), ("候选", commit)):
        if not sha or not re.fullmatch(r"[0-9a-f]{40}(?:[0-9a-f]{24})?", sha):
            raise Refused(f"验证{label}缺少完整提交 SHA，无法确定改动范围")
    try:
        if git(root, "rev-parse", "--verify", f"{commit}^{{commit}}") != commit:
            raise Refused("候选不是完整的提交 SHA")
        if git(root, "merge-base", base, commit) != base:
            raise Refused("验证基线不是候选提交的祖先")
        # -z 保留空白、换行和非 ASCII 路径，不能经过 git() 的 strip 和通用换行转换。
        result = subprocess.run(
            ["git", "-c", "core.hooksPath=/dev/null", "-C", str(root), "diff", "--no-ext-diff",
             "--no-renames", "--ignore-submodules=none", "--name-only", "-z", base, commit, "--"],
            capture_output=True, check=True, timeout=300,
        )
        return {name.decode("utf-8") for name in result.stdout.split(b"\0") if name}
    except (Refused, OSError, subprocess.SubprocessError, UnicodeError) as e:
        raise Refused("无法核实验证基线与候选提交的改动范围", [str(e)]) from e
