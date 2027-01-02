"""每次派工的可再生验证区。仅 Worker 主动查看任务或登记结果时核对。"""
import errno
import os
import stat
import time
from contextlib import contextmanager
from pathlib import Path

from .config import DATA, Refused

BUDGET_BYTES = 512 * 1024**2
SCAN_SECONDS = 2


def folder(n: int) -> Path:
    return DATA / "workers" / f"D-{n}"


@contextmanager
def _directory(name: str | Path, parent: int | None = None, *, create: bool = False):
    # 从 workers 起逐层打开，避免检查后目录被换成指向其他派工的链接。
    if create:
        try:
            os.mkdir(name, mode=0o700, dir_fd=parent)
        except FileExistsError:
            pass
    fd = os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=parent)
    try:
        yield fd
    finally:
        os.close(fd)


@contextmanager
def _scratch(n: int, *, create: bool = False):
    home = folder(n)
    with (_directory(home.parent, create=create) as workers,
          _directory(home.name, workers, create=create) as dispatch,
          _directory("scratch", dispatch, create=create) as scratch):
        yield scratch


def prepare(n: int) -> None:
    """随任务书一次性创建。重试时保留已有内容，不接受链接冒充验证区。"""
    try:
        with _scratch(n, create=True):
            pass
    except OSError as exc:
        raise Refused(f"D-{n} 无法准备验证临时目录 scratch，{_reason(exc)}") from exc


def _size(fd: int, deadline: float) -> int:
    total = 0
    with os.scandir(fd) as entries:
        for entry in entries:
            if time.monotonic() >= deadline:
                raise TimeoutError
            info = entry.stat(follow_symlinks=False)
            if stat.S_ISREG(info.st_mode):
                total += info.st_size
            elif stat.S_ISDIR(info.st_mode):
                with _directory(entry.name, fd) as child:
                    total += _size(child, deadline)
    return total


def _reason(exc: OSError | RecursionError) -> str:
    if isinstance(exc, RecursionError):
        return "目录层级过深"
    if isinstance(exc, TimeoutError):
        return "核对超时"
    if isinstance(exc, FileNotFoundError):
        return "目录或文件缺失"
    if isinstance(exc, PermissionError):
        return "没有权限读取目录或文件信息"
    if exc.errno in (errno.ELOOP, errno.ENOTDIR):
        return "路径包含符号链接或不是目录"
    return f"读取失败（{exc.strerror or exc.errno}）"


def receipt(actor) -> dict:
    """只认认证得到的当前派工。核对失败不把局部用量当成总量，也不影响交付。"""
    if actor.kind != "worker" or actor.dispatch is None:
        return {}
    item = {"dispatch": f"D-{actor.dispatch}", "budgetBytes": BUDGET_BYTES}
    try:
        deadline = time.monotonic() + SCAN_SECONDS
        with _scratch(actor.dispatch) as fd:
            used = _size(fd, deadline)
    except (OSError, RecursionError) as exc:
        return {"scratch": {**item, "usedBytes": None, "overBudget": None, "message": f"无法核实 scratch 用量，{_reason(exc)}"}}
    over = used > BUDGET_BYTES
    message = f"超过软预算 {used - BUDGET_BYTES} 字节，请先收缩可再生输出，保留正式材料" if over else "在软预算内"
    return {"scratch": {**item, "usedBytes": used, "overBudget": over, "message": message}}
