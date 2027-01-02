"""只从平台根目录向下打开已知路径。预览和执行使用同一份识别规则。"""
import os
import re
import shutil
import stat
import subprocess
from collections.abc import Callable
from contextlib import contextmanager
from pathlib import Path

from . import git as g
from .config import DATA, REPOS, Refused
from .deploy_gates import ancestor

DAY = 24 * 60 * 60 * 1000
LEGACY = {"audit", "verify", "replay"}
FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
CACHES = {
    ".venv": "venv", "node_modules": "dependencies", "target": "cargo",
    "__pycache__": "bytecode", ".pytest_cache": "pytest", ".ruff_cache": "ruff",
    ".mypy_cache": "mypy",
}


@contextmanager
def directory(path: Path):
    """AP_HOME 是信任根。中间目录也不能是链接，不能跨到挂载的其他卷。"""
    fd = os.open(DATA.parent, FLAGS)
    try:
        device = os.fstat(fd).st_dev
        for part in path.relative_to(DATA.parent).parts:
            if part == "..":
                raise Refused("目录越界")
            child = os.open(part, FLAGS, dir_fd=fd)
            os.close(fd)
            fd = child
            if os.fstat(fd).st_dev != device:
                raise Refused("目录跨卷")
        yield fd
    finally:
        os.close(fd)


def _stat(fd, name):
    info = os.stat(name, dir_fd=fd, follow_symlinks=False)
    if info.st_dev != os.fstat(fd).st_dev:
        raise Refused("目录跨卷")
    return info


def _children(fd):
    with os.scandir(fd) as entries:
        for e in entries:
            yield e.name, _stat(fd, e.name)


def _size(fd, info, name, parents=()):
    if name.lower() == ".git" or not (stat.S_ISDIR(info.st_mode) or stat.S_ISREG(info.st_mode) or stat.S_ISLNK(info.st_mode)):
        raise Refused("包含特殊文件或嵌套仓库")
    if stat.S_ISLNK(info.st_mode) and parents and parents[0] in {"target", "node_modules"}:
        # 包内依赖也可能是链接。仅允许开头的 .. 回退到缓存根以内，不解析或打开链接。
        target = Path(os.readlink(name, dir_fd=fd))
        parts = target.parts
        up = parts.count("..")
        if target.is_absolute() or up >= len(parents) or ".." in parts[up:]:
            raise Refused("缓存包含外部或异常链接")
    if not stat.S_ISDIR(info.st_mode):
        return info.st_size
    child = os.open(name, FLAGS, dir_fd=fd)
    try:
        return sum(_size(child, entry, key, (*parents, name)) for key, entry in _children(child))
    finally:
        os.close(child)


def _cache(path):
    """仅认可工具生成的目录结构。普通 target、同名文件、用户自建目录不能按缓存删除。"""
    with directory(path) as fd:
        entries = dict(_children(fd))
        names = set(entries)
        files = {k for k, v in entries.items() if stat.S_ISREG(v.st_mode)}
        dirs = {k for k, v in entries.items() if stat.S_ISDIR(v.st_mode)}
        match path.name:
            case ".venv":
                return "pyvenv.cfg" in files and names <= {
                    "pyvenv.cfg", "bin", "lib", "lib64", "include", "share", "etc", ".gitignore", "CACHEDIR.TAG", ".lock"
                }
            case "node_modules":
                metadata = {".package-lock.json", ".modules.yaml", ".pnpm-workspace-state-v1.json"}
                pnpm = ".modules.yaml" in files and ".pnpm" in dirs
                if ".pnpm" in dirs:
                    with directory(path / ".pnpm") as store:
                        if not pnpm or not all(
                            (n == "lock.yaml" and stat.S_ISREG(v.st_mode))
                            or (stat.S_ISDIR(v.st_mode) and (n == "node_modules" or "@" in n))
                            for n, v in _children(store)
                        ):
                            return False
                packages = names - (files & metadata) - (dirs & {".bin", ".pnpm", ".vite", ".vite-temp", ".cache"})
                return (bool(files & metadata or packages)
                        and all(_package(path, fd, n, entries[n], pnpm) for n in packages))
            case "target":
                if not files & {"CACHEDIR.TAG", ".rustc_info.json"}:
                    return False
                return _cargo(path, entries)
            case "__pycache__":
                return names == files and all(n.endswith(".pyc") for n in files)
            case ".pytest_cache":
                return "CACHEDIR.TAG" in files and names <= {"CACHEDIR.TAG", ".gitignore", "README.md", "v"}
            case ".ruff_cache" | ".mypy_cache":
                return "CACHEDIR.TAG" in files and names <= dirs | {"CACHEDIR.TAG", ".gitignore", "missing_stubs"}
    return False


def _package(root, fd, name, info, pnpm, scope=None):
    path = root / (scope or "") / name
    try:
        if name.startswith("."):
            return False
        if name.startswith("@") and not scope and stat.S_ISDIR(info.st_mode):
            with directory(path) as child:
                return all(_package(root, child, n, entry, pnpm, name) for n, entry in _children(child))
        if pnpm and stat.S_ISLNK(info.st_mode):
            # 只认 pnpm 直接依赖的相对路径。作用域包从 @scope 退一级，不能再越界。
            parts = Path(os.readlink(name, dir_fd=fd)).parts
            prefix = ("..", ".pnpm") if scope else (".pnpm",)
            suffix = ("node_modules", scope, name) if scope else ("node_modules", name)
            if (len(parts) != len(prefix) + 1 + len(suffix) or parts[:len(prefix)] != prefix
                    or parts[-len(suffix):] != suffix or parts[len(prefix)].startswith(".")):
                return False
            # 从可信根逐段 O_NOFOLLOW 核对真实包目录，拒绝断链及中间链接。
            path = root.joinpath(".pnpm", parts[len(prefix)], *suffix)
        elif not stat.S_ISDIR(info.st_mode):
            return False
        with directory(path) as fd:
            return stat.S_ISREG(_stat(fd, "package.json").st_mode)
    except (FileNotFoundError, NotADirectoryError):
        return False


def _cargo(path, entries, *, triple=False):
    metadata = {"CACHEDIR.TAG", ".rustc_info.json", ".rustdoc_fingerprint.json"}
    if triple and not entries.keys() & {"debug", "release"}:
        return False
    for name, info in entries.items():
        if name in metadata and stat.S_ISREG(info.st_mode):
            continue
        if not stat.S_ISDIR(info.st_mode):
            return False
        if name in {"debug", "release"}:
            if triple and not _cargo_profile(path / name):
                return False
            continue
        if name in {"tmp", "doc"}:
            continue
        # --target 只多一层目标目录，不能把任意子树当编译产物。
        if triple or not re.fullmatch(r"[a-z0-9_]+(?:-[a-z0-9_.]+){2,4}", name):
            return False
        with directory(path / name) as child:
            if not _cargo(path / name, dict(_children(child)), triple=True):
                return False
    return True


def _cargo_profile(path):
    dirs = {"build", "deps", "examples", "incremental", ".fingerprint", "bundle", "native"}
    locks = {".cargo-lock", ".cargo-build-lock", ".cargo-artifact-lock"}
    with directory(path) as fd:
        entries = dict(_children(fd))
        for name, info in entries.items():
            if stat.S_ISDIR(info.st_mode) and (name in dirs or name.endswith(".dSYM")):
                continue
            if stat.S_ISREG(info.st_mode) and (
                name in locks or name.endswith((".d", ".rlib", ".rmeta", ".a", ".so", ".dylib", ".dll", ".pdb", ".exe"))
                or (info.st_mode & 0o111 and f"{name}.d" in entries)
            ):
                continue
            return False
    return True


def _git(root, *args):
    p = subprocess.run(
        ["git", "--no-optional-locks", "-c", "core.hooksPath=/dev/null", "-c", "core.fsmonitor=false",
         "-C", str(root), *args], capture_output=True, timeout=30,
    )
    if p.returncode:
        raise Refused(f"git {args[0]} 失败（退出码 {p.returncode}）")
    return p.stdout


def verify_merge(project, commit, merged):
    if not re.fullmatch(r"[a-z0-9][a-z0-9-]*", project) or not all(
        re.fullmatch(r"[0-9a-f]{40}(?:[0-9a-f]{24})?", sha or "") for sha in (commit, merged)
    ):
        raise Refused("项目或提交编号无效")
    repo = REPOS / project
    with directory(repo / ".git"):
        if not ancestor(repo, commit, merged):
            raise Refused("合入提交未包含本次交付")


def _line(path):
    with directory(path.parent) as parent:
        if not stat.S_ISREG(_stat(parent, path.name).st_mode):
            raise Refused("Git 元数据不是普通文件")
        fd = os.open(path.name, os.O_NOFOLLOW | os.O_RDONLY, dir_fd=parent)
        with os.fdopen(fd, "rb") as f:
            return f.read(8192).decode().removesuffix("\n")


def _tracked(repo, root, commit):
    # 先核对双向登记，再在工作树内调用 Git。拒绝其他副本、游离或移动过的分支。
    admin = repo / ".git/worktrees" / root.name
    if (_line(root / ".git") != f"gitdir: {admin}" or _line(admin / "gitdir") != str(root / ".git")
            or _line(admin / "commondir") != "../.." or _line(admin / "HEAD") != f"ref: refs/heads/ap/{root.name}"):
        raise Refused("工作树未在平台副本登记或任务分支不符")
    with directory(admin) as fd:
        if not stat.S_ISREG(_stat(fd, "index").st_mode):
            raise Refused("工作树索引不是普通文件")
        if set(os.listdir(fd)) & {"locked", "index.lock", "MERGE_HEAD", "rebase-merge", "rebase-apply", "CHERRY_PICK_HEAD"}:
            raise Refused("工作树被锁定或 Git 操作尚未结束")
    if _git(root, "rev-parse", "HEAD").strip().decode() != commit:
        raise Refused("工作树 HEAD 与交付提交不符")
    if _git(root, "status", "--porcelain", "--ignore-submodules=none", "--untracked-files=no"):
        raise Refused("工作树有未提交改动")
    tracked = set()
    for record in _git(root, "ls-files", "-v", "-z").split(b"\0"):
        if record:
            if not record.startswith(b"H "):
                raise Refused("索引包含隐藏改动或特殊状态")
            tracked.add(Path(record[2:].decode()))
    return tracked


def _item(path, kind, size=0, reason=None):
    return {"path": str(path.relative_to(DATA)), "type": kind, "bytes": size, "reason": reason}


def _remove(path, info):
    with directory(path.parent) as parent:
        current = _stat(parent, path.name)
        if not os.path.samestat(info, current) or current.st_ctime_ns != info.st_ctime_ns:
            raise Refused("检查后文件发生变化")
        if stat.S_ISDIR(info.st_mode):
            if not shutil.rmtree.avoids_symlink_attacks or not _cache(path):
                raise Refused("缓存目录已变化或系统不支持安全移除")
            shutil.rmtree(path.name, dir_fd=parent)
        elif stat.S_ISREG(info.st_mode):
            os.unlink(path.name, dir_fd=parent)
        else:
            raise Refused("跳过链接或特殊文件")


def reason(exc):
    if isinstance(exc, Refused):
        return exc.message
    if isinstance(exc, (NotADirectoryError, IsADirectoryError)):
        return "链接或目录类型异常"
    if isinstance(exc, OSError):
        return f"{type(exc).__name__} ({exc.errno})"
    return type(exc).__name__


def worktree(project, task, commit, guard: Callable | None, blocked=None):
    root, repo = g.worktree(task), g.repo(project)
    tree = _item(root, "worktree", reason=blocked)
    caches = []
    unknown = []

    def inspect(path):
        with directory(path) as fd:
            for name, info in _children(fd):
                p = path / name
                rel = p.relative_to(root)
                if rel in tracked or rel == Path(".git"):
                    tree["bytes"] += info.st_size
                elif stat.S_ISDIR(info.st_mode) and rel in parents:
                    inspect(p)
                elif stat.S_ISDIR(info.st_mode) and name in CACHES and _cache(p):
                    caches.append((p, info, _item(p, CACHES[name], _size(fd, info, name))))
                elif stat.S_ISDIR(info.st_mode) and name != ".git":
                    inspect(p)
                else:
                    tree["bytes"] += info.st_size
                    if not unknown:
                        unknown.append(str(rel))

    try:
        with directory(root) as fd:
            tracked = set()
            if not blocked:
                try:
                    tracked = _tracked(repo, root, commit)
                except Exception as exc:
                    tree["reason"] = reason(exc)
            parents = {parent for f in tracked for parent in f.parents}
            inspect(root)
            if unknown and not tree["reason"]:
                tree["reason"] = f"工作树包含未知文件或链接：{unknown[0]}"
            if guard and not tree["reason"]:
                for p, info, item in caches:
                    guard()
                    _remove(p, info)
                    item["removed"] = True
                # Git 默认可能直接清掉忽略文件。缓存移走后再按文件系统核对一次。
                tree["bytes"] = 0
                guard()
                if tracked != _tracked(repo, root, commit):
                    raise Refused("复核时工作树索引已变化")
                count = len(caches)
                inspect(root)
                if unknown or len(caches) != count:
                    raise Refused("工作树复核时出现新文件")
                with directory(root) as check:
                    if not os.path.samestat(os.fstat(check), os.fstat(fd)):
                        raise Refused("工作树已被替换")
                    _git(repo, "worktree", "remove", str(root))
                tree["removed"] = True
    except FileNotFoundError:
        tree["reason"] = "工作树或 Git 登记不存在"
    except Exception as exc:
        tree["reason"] = reason(exc)
    for _, _, entry in caches:
        if not entry.get("removed"):
            entry["reason"] = tree["reason"]
    return [tree, *(entry for _, _, entry in caches)]


def _temporary(path, kind, entries, phase):
    lower = path.name.lower()
    if lower.startswith(("proof", "summary", "evidence", "review", "report", "result", "manifest")):
        return False
    if lower.endswith((".tmp", ".temp", ".part", ".pyc")):
        return True
    marked = lower.startswith(("tmp-", "tmp_", "intermediate-", "intermediate_", "cache-", "cache_"))
    if lower.endswith(".jsonl"):
        # 文件名和上级目录都可能标明持久材料。硬链接也不作为对照文件。
        if entries[path.name].st_nlink != 1 or re.search(
            r"(?:^|[/._\s-])(?:proof|summary|evidence|review|report|result|manifest|log|script|证据|日志|摘要)",
            path.as_posix(), re.I,
        ):
            return False
        match = re.fullmatch(r"(.+)-(old|new)((?:\.value)?\.jsonl)", path.name)
        if kind == "scratch":
            return marked or bool(match)
        if phase not in {"preview", "manual"} or not match:
            return False
        # 历史对照只认同一快照内前缀、后缀完全一致的普通文件，移除第一份后仍能识别第二份。
        prefix, side, suffix = match.groups()
        other = "new" if side == "old" else "old"
        peer = entries.get(f"{prefix}-{other}{suffix}")
        return peer is not None and stat.S_ISREG(peer.st_mode) and peer.st_nlink == 1
    if kind == "legacy" and not marked:
        return False
    if lower.endswith(".bin") and not marked and not lower.startswith(("data.", "part-", "sample.", "chunk-")):
        return False
    return lower.endswith((".parquet", ".arrow", ".feather", ".npy", ".npz", ".duckdb", ".sqlite", ".sqlite3", ".bin"))


def worker(n, guard, blocked, waiting, phase):
    root = DATA / "workers" / f"D-{n}"
    rows = []

    def visit(path, kind=None):
        kept = _item(path, "retained", reason="保留证据、脚本、链接和未知文件")
        with directory(path) as fd:
            # 先取目录快照，避免边遍历边删除漏项。派工根下只进入明确列出的目录。
            entries = dict(_children(fd))
            if kind and ".git" in entries:
                rows.append(_item(path, "retained", reason="保留嵌套仓库"))
                return
            for name, info in entries.items():
                p = path / name
                try:
                    if kind is None and (name == "scratch" or name in LEGACY):
                        visit(p, "scratch" if name == "scratch" else "legacy")
                        continue
                    if name in CACHES:
                        if phase == "scratch":
                            continue
                        if not stat.S_ISDIR(info.st_mode) or not _cache(p):
                            raise Refused("链接或未识别的缓存")
                        row = _item(p, CACHES[name], _size(fd, info, name), blocked)
                    elif kind is None:
                        continue
                    elif stat.S_ISDIR(info.st_mode):
                        if name.lower().startswith((".git", "proof", "evidence", "report", "script", "review", "result")):
                            rows.append(_item(p, "retained", reason="保留材料目录"))
                        else:
                            visit(p, kind)
                        continue
                    elif stat.S_ISREG(info.st_mode) and _temporary(p.relative_to(root), kind, entries, phase):
                        if phase == "immediate":
                            continue
                        row = _item(p, kind, info.st_size, blocked or waiting)
                    else:
                        kept["bytes"] += info.st_size
                        continue
                except Exception as exc:
                    rows.append(_item(p, "skipped", reason=reason(exc)))
                    continue
                rows.append(row)
                if guard and not row["reason"]:
                    try:
                        guard()
                        _remove(p, info)
                        row["removed"] = True
                    except Exception as exc:
                        row["reason"] = reason(exc)
        if kept["bytes"]:
            rows.append(kept)

    try:
        visit(root)
    except FileNotFoundError:
        return []
    except Exception as exc:
        rows.append(_item(root, "skipped", reason=reason(exc)))
    return rows
