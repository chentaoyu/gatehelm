"""运行日志原生事件流：基于 OS 文件变更通知（kqueue / inotify）与状态事件推送，零空闲轮询。"""
import asyncio
import ctypes
import ctypes.util
import errno
import json
import logging
import os
import select
import sys
import threading
import time
from collections.abc import AsyncIterator
from dataclasses import dataclass
from pathlib import Path

from fastapi.responses import StreamingResponse
from sqlalchemy import select as sql_select

from . import pipeline, state_events
from .config import DATA, Refused
from .core import get, number
from .db import Run, Step, read

LOG_TAIL = 100_000
_COALESCE_S = 0.05
_TERMINAL_STEP_STATES = frozenset({"pass", "fail", "skipped"})
_logger = logging.getLogger(__name__)

# Linux inotify 常量（仅 Linux 路径使用）
_IN_MODIFY = 0x00000002
_IN_ATTRIB = 0x00000004
_IN_MOVED_FROM = 0x00000040
_IN_MOVED_TO = 0x00000080
_IN_CREATE = 0x00000100
_IN_DELETE = 0x00000200
_IN_DELETE_SELF = 0x00000400
_IN_MOVE_SELF = 0x00000800
_IN_NONBLOCK = 0x00000800
_IN_CLOEXEC = 0x00080000
_IN_DIR_MASK = _IN_CREATE | _IN_MOVED_TO | _IN_MOVED_FROM | _IN_DELETE | _IN_DELETE_SELF | _IN_MOVE_SELF
_IN_FILE_MASK = _IN_MODIFY | _IN_ATTRIB | _IN_DELETE_SELF | _IN_MOVE_SELF

_active_lock = threading.Lock()
_active_streams: set[tuple[asyncio.AbstractEventLoop, asyncio.Event]] = set()


class LogStreamParamError(ValueError):
    """日志流参数无效（映射为 HTTP 422）。"""


class LogStreamUnsupportedError(RuntimeError):
    """当前平台缺少原生文件变更通知能力（映射为 HTTP 501）。"""


@dataclass(frozen=True)
class RunLogState:
    run_n: int
    run_status: str
    step_i: int | None
    step_name: str
    step_state: str


def _linux_libc():
    if not sys.platform.startswith("linux"):
        return None
    name = ctypes.util.find_library("c") or "libc.so.6"
    try:
        libc = ctypes.CDLL(name, use_errno=True)
    except OSError:
        return None
    if not all(hasattr(libc, fn) for fn in ("inotify_init1", "inotify_add_watch", "inotify_rm_watch")):
        return None
    libc.inotify_init1.argtypes = [ctypes.c_int]
    libc.inotify_init1.restype = ctypes.c_int
    libc.inotify_add_watch.argtypes = [ctypes.c_int, ctypes.c_char_p, ctypes.c_uint32]
    libc.inotify_add_watch.restype = ctypes.c_int
    libc.inotify_rm_watch.argtypes = [ctypes.c_int, ctypes.c_int]
    libc.inotify_rm_watch.restype = ctypes.c_int
    return libc


def supports_native_watch() -> bool:
    """检查当前运行环境是否具备 OS 原生文件变更通知能力（kqueue 或 inotify）。"""
    if hasattr(select, "kqueue") and hasattr(select, "KQ_FILTER_VNODE"):
        try:
            kq = select.kqueue()
            kq.close()
            return True
        except OSError:
            return False
    libc = _linux_libc()
    if libc is not None:
        fd = libc.inotify_init1(_IN_NONBLOCK | _IN_CLOEXEC)
        if fd >= 0:
            os.close(fd)
            return True
    return False


def active_streams() -> int:
    """返回当前活跃的运行日志流订阅数，供状态核对与验证使用。"""
    with _active_lock:
        return len(_active_streams)


def close_all() -> None:
    """服务停机时唤醒所有活跃的运行日志流，确保监听立即释放。"""
    with _active_lock:
        items = list(_active_streams)
    for loop, ev in items:
        if not loop.is_closed():
            try:
                loop.call_soon_threadsafe(ev.set)
            except RuntimeError:
                pass


def parse_params(run_id: str, step: int | None) -> tuple[int, int | None]:
    """校验运行编号与可选步骤序号。"""
    try:
        n = number(run_id, "RUN")
    except Refused as exc:
        raise LogStreamParamError(exc.message) from exc
    if step is not None and step < 0:
        raise LogStreamParamError("参数不正确：step 不能为负数")
    return n, step


def read_run_log_state(run_n: int, step: int | None) -> RunLogState:
    """单次短只读事务查询运行与目标步骤状态。"""
    with read() as s:
        r = get(s, Run, run_n, "运行")
        q = sql_select(Step).where(Step.run == r.n)
        x = s.scalar(q.where(Step.state == "running") if step is None else q.where(Step.i == step))
        return RunLogState(
            run_n=r.n,
            run_status=r.status,
            step_i=x.i if x else None,
            step_name=x.name if x else "",
            step_state=x.state if x else "",
        )


def step_log_path(run_n: int, step_i: int | None) -> Path | None:
    if step_i is None:
        return None
    return pipeline.run_dir(run_n) / "out" / f"step-{step_i}.log"


def read_step_log(path: Path | None, step_name: str) -> dict:
    """与 /api/runs/{id}/log 共用的尾部读取与脱敏逻辑，保证首读与手动查询完全一致。"""
    if path is None:
        return {"step": step_name, "text": "", "bytes": 0}
    try:
        with path.open("rb") as f:
            size = f.seek(0, 2)
            f.seek(max(0, size - LOG_TAIL))
            data = f.read()
    except OSError:
        return {"step": step_name, "text": "", "bytes": 0}
    if size > LOG_TAIL:
        data = data.partition(b"\n")[2]  # 去掉不完整的第一行，避免密钥被截断后漏掉遮盖
    return {"step": step_name, "text": pipeline.redact(data.decode(errors="replace")), "bytes": size}


def is_terminal(state: RunLogState, explicit_step: int | None) -> bool:
    if state.run_status != "运行中":
        return True
    if explicit_step is not None and state.step_state in _TERMINAL_STEP_STATES:
        return True
    return False


def format_sse(event: str, payload: dict) -> str:
    return f"event: {event}\ndata: {json.dumps(payload, ensure_ascii=False)}\n\n"


def _existing_watch_targets(target: Path) -> list[Path]:
    """返回需要监听的现存路径：目标文件若存在则同时监听文件与父目录，否则监听最近的现存祖先目录。"""
    if target.is_file():
        return [target, target.parent]
    cur = target.parent
    while True:
        if cur.is_dir():
            return [cur]
        parent = cur.parent
        if parent == cur:
            return []
        cur = parent


class _KqueuePathWatcher:
    """macOS / BSD kqueue EVFILT_VNODE 原生文件监听，直接挂载到 asyncio 事件循环。"""

    def __init__(self, loop: asyncio.AbstractEventLoop, event: asyncio.Event):
        self._loop = loop
        self._event = event
        self._kq = select.kqueue()
        self._target: Path | None = None
        self._watched: dict[Path, tuple[int, tuple[int, int]]] = {}
        self._closed = False
        self._loop.add_reader(self._kq.fileno(), self._on_ready)

    def _on_ready(self) -> None:
        if self._closed:
            return
        try:
            events = self._kq.control(None, 32, 0)
        except OSError:
            return
        if events:
            self._event.set()

    def watch(self, target: Path | None) -> None:
        self._target = target
        self.sync()

    def sync(self) -> None:
        if self._closed:
            return
        desired: dict[Path, tuple[int, int]] = {}
        if self._target is not None:
            for p in _existing_watch_targets(self._target):
                try:
                    st = os.stat(p)
                except OSError:
                    continue
                desired[p] = (st.st_dev, st.st_ino)
            # 若目标尚不存在且父目录在 DATA 之上，兜底保证不会越界监听整个系统
            if not desired and DATA.is_dir():
                try:
                    st = os.stat(DATA)
                    desired[DATA] = (st.st_dev, st.st_ino)
                except OSError:
                    pass

        for p in list(self._watched):
            fd, ident = self._watched[p]
            if p not in desired or desired[p] != ident:
                self._watched.pop(p, None)
                try:
                    os.close(fd)  # 关闭 fd 时内核自动注销对应 kevent
                except OSError:
                    pass

        flags = select.KQ_EV_ADD | select.KQ_EV_CLEAR
        fflags = (
            select.KQ_NOTE_WRITE
            | select.KQ_NOTE_EXTEND
            | select.KQ_NOTE_DELETE
            | select.KQ_NOTE_RENAME
            | select.KQ_NOTE_ATTRIB
            | select.KQ_NOTE_REVOKE
        )
        open_flags = os.O_RDONLY | getattr(os, "O_CLOEXEC", 0)
        for p, ident in desired.items():
            if p in self._watched:
                continue
            try:
                fd = os.open(p, open_flags)
            except OSError:
                continue
            try:
                ev = select.kevent(fd, filter=select.KQ_FILTER_VNODE, flags=flags, fflags=fflags)
                self._kq.control([ev], 0, 0)
            except OSError:
                os.close(fd)
                continue
            self._watched[p] = (fd, ident)

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        try:
            self._loop.remove_reader(self._kq.fileno())
        except Exception:
            pass
        for fd, _ in self._watched.values():
            try:
                os.close(fd)
            except OSError:
                pass
        self._watched.clear()
        try:
            self._kq.close()
        except OSError:
            pass


class _InotifyPathWatcher:
    """Linux inotify 原生文件监听，直接挂载到 asyncio 事件循环。"""

    def __init__(self, loop: asyncio.AbstractEventLoop, event: asyncio.Event, libc):
        self._loop = loop
        self._event = event
        self._libc = libc
        self._fd = libc.inotify_init1(_IN_NONBLOCK | _IN_CLOEXEC)
        if self._fd < 0:
            code = ctypes.get_errno()
            raise LogStreamUnsupportedError(f"无法初始化 inotify：{os.strerror(code)}")
        self._target: Path | None = None
        self._watched: dict[Path, tuple[int, tuple[int, int]]] = {}
        self._closed = False
        self._loop.add_reader(self._fd, self._on_ready)

    def _on_ready(self) -> None:
        if self._closed:
            return
        drained = False
        while True:
            try:
                chunk = os.read(self._fd, 4096)
            except BlockingIOError:
                break
            except OSError as exc:
                if exc.errno in (errno.EAGAIN, errno.EWOULDBLOCK):
                    break
                break
            if not chunk:
                break
            drained = True
        if drained:
            self._event.set()

    def watch(self, target: Path | None) -> None:
        self._target = target
        self.sync()

    def sync(self) -> None:
        if self._closed:
            return
        desired: dict[Path, tuple[int, int]] = {}
        if self._target is not None:
            for p in _existing_watch_targets(self._target):
                try:
                    st = os.stat(p)
                except OSError:
                    continue
                desired[p] = (st.st_dev, st.st_ino)

        for p in list(self._watched):
            wd, ident = self._watched[p]
            if p not in desired or desired[p] != ident:
                self._watched.pop(p, None)
                self._libc.inotify_rm_watch(self._fd, wd)

        for p, ident in desired.items():
            if p in self._watched:
                continue
            mask = _IN_FILE_MASK if p == self._target else _IN_DIR_MASK
            wd = self._libc.inotify_add_watch(self._fd, os.fsencode(p), mask)
            if wd >= 0:
                self._watched[p] = (wd, ident)

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        try:
            self._loop.remove_reader(self._fd)
        except Exception:
            pass
        for wd, _ in self._watched.values():
            self._libc.inotify_rm_watch(self._fd, wd)
        self._watched.clear()
        try:
            os.close(self._fd)
        except OSError:
            pass


def _create_watcher(loop: asyncio.AbstractEventLoop, event: asyncio.Event):
    if not supports_native_watch():
        raise LogStreamUnsupportedError("当前运行环境缺少原生文件变更监听能力，暂不支持运行日志流式推送")
    if hasattr(select, "kqueue") and hasattr(select, "KQ_FILTER_VNODE"):
        return _KqueuePathWatcher(loop, event)
    libc = _linux_libc()
    if libc is not None:
        return _InotifyPathWatcher(loop, event, libc)
    raise LogStreamUnsupportedError("当前运行环境缺少原生文件变更监听能力，暂不支持运行日志流式推送")


async def stream_run_log(run_n: int, step: int | None) -> AsyncIterator[str]:
    """订阅运行步骤日志的原生文件变更与状态事件。空闲期零查库、零读文件、零周期心跳。"""
    loop = asyncio.get_running_loop()
    file_event = asyncio.Event()
    shutdown_event = asyncio.Event()
    entry = (loop, shutdown_event)
    watcher = _create_watcher(loop, file_event)
    with _active_lock:
        _active_streams.add(entry)
    state_task: asyncio.Task | None = None
    file_task: asyncio.Task | None = None
    shutdown_task: asyncio.Task | None = None
    try:
        # 先捕获事件代次，再读数据库，避免订阅窗口漏通知
        snap = state_events.snapshot()
        seen_state_rev, seen_update_rev = snap.state_rev, snap.update_rev
        cur = await asyncio.to_thread(read_run_log_state, run_n, step)
        path = step_log_path(run_n, cur.step_i)
        watcher.watch(path)

        last_payload = await asyncio.to_thread(read_step_log, path, cur.step_name)
        yield format_sse("snapshot", last_payload)
        last_emit = time.monotonic()

        if is_terminal(cur, step):
            yield format_sse("done", {**last_payload, "status": cur.run_status, "stepState": cur.step_state})
            return

        state_task = asyncio.create_task(state_events.wait_after(seen_state_rev, seen_update_rev))
        shutdown_task = asyncio.create_task(shutdown_event.wait())
        file_task = asyncio.create_task(file_event.wait())

        while True:
            done, _ = await asyncio.wait(
                {state_task, file_task, shutdown_task},
                return_when=asyncio.FIRST_COMPLETED,
            )

            if shutdown_task in done:
                return

            if state_task in done:
                next_snap = state_task.result()
                state_changed = next_snap.state_rev != seen_state_rev
                seen_state_rev, seen_update_rev = next_snap.state_rev, next_snap.update_rev
                state_task = asyncio.create_task(state_events.wait_after(seen_state_rev, seen_update_rev))
                if state_changed:
                    cur = await asyncio.to_thread(read_run_log_state, run_n, step)
                    path = step_log_path(run_n, cur.step_i)
                    watcher.watch(path)
                    payload = await asyncio.to_thread(read_step_log, path, cur.step_name)
                    if payload != last_payload:
                        last_payload = payload
                        yield format_sse("log", payload)
                        last_emit = time.monotonic()
                    if is_terminal(cur, step):
                        yield format_sse("done", {**last_payload, "status": cur.run_status, "stepState": cur.step_state})
                        return

            if file_task in done:
                file_event.clear()
                # 高频突发输出时仅做极短合并，静止后不启动任何定时器
                since = time.monotonic() - last_emit
                if since < _COALESCE_S:
                    delay_task = asyncio.create_task(asyncio.sleep(_COALESCE_S - since))
                    try:
                        woke, _ = await asyncio.wait(
                            {delay_task, state_task, shutdown_task},
                            return_when=asyncio.FIRST_COMPLETED,
                        )
                    finally:
                        if not delay_task.done():
                            delay_task.cancel()
                    if shutdown_task in woke:
                        return
                    file_event.clear()
                watcher.sync()
                payload = await asyncio.to_thread(read_step_log, path, cur.step_name)
                if payload != last_payload:
                    last_payload = payload
                    yield format_sse("log", payload)
                    last_emit = time.monotonic()
                file_task = asyncio.create_task(file_event.wait())
    except Refused as exc:
        yield format_sse("error", {"error": exc.message})
    except asyncio.CancelledError:
        raise
    except Exception:
        _logger.exception("流式推送运行日志 RUN-%s 时发生异常", run_n)
        yield format_sse("error", {"error": "实时日志流发生内部错误"})
    finally:
        for task in (state_task, file_task, shutdown_task):
            if task is not None and not task.done():
                task.cancel()
                try:
                    await task
                except BaseException:
                    pass
        watcher.close()
        with _active_lock:
            _active_streams.discard(entry)


def prepare_and_stream(run_id: str, step: int | None) -> StreamingResponse:
    """校验参数、运行存在性与原生监听能力后返回 SSE 响应。"""
    run_n, parsed_step = parse_params(run_id, step)
    if not supports_native_watch():
        raise LogStreamUnsupportedError("当前运行环境缺少原生文件变更监听能力，暂不支持运行日志流式推送")
    # 预先核对运行是否存在，确保无效运行直接返回 404 JSON
    read_run_log_state(run_n, parsed_step)
    return StreamingResponse(
        stream_run_log(run_n, parsed_step),
        media_type="text/event-stream; charset=utf-8",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )
