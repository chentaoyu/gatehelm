"""在途派工的按对象监听（macOS kqueue 会话文件监听）与内存快照收敛状态。"""
import errno
import os
import select
import threading
import time
from dataclasses import dataclass
from pathlib import Path

from . import usage

O_EVTONLY = getattr(os, "O_EVTONLY", os.O_RDONLY)
VNODE_FLAGS = (
    getattr(select, "KQ_NOTE_WRITE", 0)
    | getattr(select, "KQ_NOTE_EXTEND", 0)
    | getattr(select, "KQ_NOTE_ATTRIB", 0)
    | getattr(select, "KQ_NOTE_DELETE", 0)
    | getattr(select, "KQ_NOTE_RENAME", 0)
    | getattr(select, "KQ_NOTE_REVOKE", 0)
    | getattr(select, "KQ_NOTE_LINK", 0)
)
VNODE_GONE_FLAGS = (
    getattr(select, "KQ_NOTE_DELETE", 0)
    | getattr(select, "KQ_NOTE_RENAME", 0)
    | getattr(select, "KQ_NOTE_REVOKE", 0)
)
MAX_WATCH_FDS = 256
USAGE_FILE_DEBOUNCE_S = 0.25
USAGE_DIR_DEBOUNCE_S = 0.15
FINISHING_FOLLOWUP_DELAYS = (1.0, 2.0, 4.0)

TERMINAL_PROBLEMS = frozenset({
    "已退出，没有交付",
    "在 Orca 里已停止或失败，没有交付",
    "已向 Orca 报告完成，但没有在平台交付",
    "启动后没有登记结果",
})


@dataclass
class Watch:
    """运行中派工的内存态与最近一次已落库快照。无变化时跳过 SQL 与会话文件读取。"""

    n: int
    next_at: float | None
    started_live: bool = False
    confirm_left: int | None = None
    unknown_streak: int = 0
    finishing_left: int = 0
    finishing_at: float | None = None
    usage_ready_at: float | None = None
    dir_dirty: bool = False
    parked: bool = False
    ref: str = ""
    tool: str = ""
    task: str = ""
    cwd: str = ""
    started_at: int = 0
    action: str = ""
    last_beat: int = 0
    problem: str | None = None
    tokens: int | None = None
    tokens_missing: str | None = None
    usage_data: dict | None = None
    last_seen: dict | None = None
    bound_files: tuple[Path, ...] = ()
    quiet_deadline_ms: int | None = None


@dataclass
class Settle:
    """已结束但尚未完成用量结算的派工：仅靠会话文件变更与单次静默到期驱动。"""

    n: int
    next_at: float
    error_left: int | None = None
    usage_ready_at: float | None = None
    dir_dirty: bool = False
    ref: str = ""
    tool: str = ""
    task: str = ""
    cwd: str = ""
    started_at: int = 0
    last_beat: int = 0
    active_at: int = 0
    tokens: int | None = None
    tokens_missing: str | None = None
    usage_data: dict | None = None
    bound_files: tuple[Path, ...] = ()


@dataclass
class _Node:
    fd: int
    path: str
    kind: str  # "file" | "dir"
    dispatches: set[int]


def is_parkable_problem(problem: str | None) -> bool:
    return bool(problem and problem in TERMINAL_PROBLEMS)


def is_waiting_human(seen: dict | None) -> bool:
    if not seen:
        return False
    return str(seen.get("waitingOnHuman")).lower() == "true" or isinstance(seen.get("waitingOnHuman"), dict)


def is_unknown_status(seen: dict | None, problem: str | None) -> bool:
    if is_parkable_problem(problem):
        return False
    if not seen:
        return True
    if seen.get("liveness") == "live":
        return False
    if is_waiting_human(seen):
        return False
    return True


def is_alert_parkable(problem: str | None) -> bool:
    """仅停在等待人工确认的提示上可停泊；仍 live 仅静默警告不等于确认退出，须保持定向探活。"""
    if not problem:
        return False
    return problem.startswith("停在等待人工确认")


class SessionWatcher:
    """基于 macOS kqueue(EVFILT_VNODE) 的按对象会话文件与目录监听器。

    无后台轮询线程，通过自唤醒管道复用 monitor 主循环的单一等待点。
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._closed = False
        self._kq = None
        self._wake_r: int | None = None
        self._wake_w: int | None = None
        self._by_fd: dict[int, _Node] = {}
        self._by_path: dict[str, _Node] = {}
        self._by_dispatch: dict[int, set[str]] = {}
        self._init_kqueue()

    def _init_kqueue(self) -> None:
        if not (hasattr(select, "kqueue") and hasattr(select, "KQ_FILTER_VNODE") and VNODE_FLAGS):
            return
        kq = None
        r_fd = w_fd = None
        try:
            kq = select.kqueue()
            r_fd, w_fd = os.pipe()
            os.set_blocking(r_fd, False)
            os.set_blocking(w_fd, False)
            ev = select.kevent(r_fd, filter=select.KQ_FILTER_READ, flags=select.KQ_EV_ADD | select.KQ_EV_CLEAR)
            kq.control([ev], 0, 0)
            self._kq, self._wake_r, self._wake_w = kq, r_fd, w_fd
        except OSError:
            for fd in (r_fd, w_fd):
                if fd is not None:
                    try:
                        os.close(fd)
                    except OSError:
                        pass
            if kq is not None:
                try:
                    kq.close()
                except OSError:
                    pass

    @property
    def enabled(self) -> bool:
        return self._kq is not None

    def wake(self) -> None:
        with self._lock:
            if self._closed or self._wake_w is None:
                return
            w_fd = self._wake_w
            try:
                os.write(w_fd, b"1")
            except OSError:
                pass

    def _drain_pipe(self) -> None:
        if self._wake_r is None:
            return
        while True:
            try:
                chunk = os.read(self._wake_r, 4096)
                if not chunk:
                    break
            except BlockingIOError:
                break
            except OSError:
                break

    def _close_node_locked(self, node: _Node) -> None:
        self._by_fd.pop(node.fd, None)
        self._by_path.pop(node.path, None)
        try:
            os.close(node.fd)
        except OSError:
            pass

    def _add_path_locked(self, n: int, path_str: str, kind: str) -> None:
        node = self._by_path.get(path_str)
        if node is not None:
            node.dispatches.add(n)
            if kind == "dir":
                node.kind = "dir"
            return
        if len(self._by_fd) >= MAX_WATCH_FDS or self._kq is None:
            return
        try:
            fd = os.open(path_str, O_EVTONLY)
        except OSError:
            return
        try:
            ev = select.kevent(
                fd,
                filter=select.KQ_FILTER_VNODE,
                flags=select.KQ_EV_ADD | select.KQ_EV_CLEAR,
                fflags=VNODE_FLAGS,
            )
            self._kq.control([ev], 0, 0)
        except OSError:
            try:
                os.close(fd)
            except OSError:
                pass
            return
        node = _Node(fd=fd, path=path_str, kind=kind, dispatches={n})
        self._by_fd[fd] = node
        self._by_path[path_str] = node

    def watch(self, n: int, files: list[Path], dirs: list[Path]) -> None:
        if self._kq is None:
            return
        desired: dict[str, str] = {}
        for p in files:
            desired[str(p)] = "file"
        for p in dirs:
            desired[str(p)] = "dir"
        with self._lock:
            if self._closed:
                return
            current = self._by_dispatch.get(n, set())
            for gone in current - set(desired):
                node = self._by_path.get(gone)
                if node is not None:
                    node.dispatches.discard(n)
                    if not node.dispatches:
                        self._close_node_locked(node)
            attached: set[str] = set()
            for path_str, kind in desired.items():
                self._add_path_locked(n, path_str, kind)
                if path_str in self._by_path:
                    attached.add(path_str)
            if attached:
                self._by_dispatch[n] = attached
            else:
                self._by_dispatch.pop(n, None)

    def unwatch(self, n: int) -> None:
        with self._lock:
            paths = self._by_dispatch.pop(n, None)
            if not paths:
                return
            for path_str in paths:
                node = self._by_path.get(path_str)
                if node is not None:
                    node.dispatches.discard(n)
                    if not node.dispatches:
                        self._close_node_locked(node)

    def watched_count(self) -> int:
        with self._lock:
            return len(self._by_fd)

    def wait(self, stop_event: threading.Event, timeout: float | None, pending_fn) -> tuple[set[int], set[int]]:
        """等待事件总线唤醒、会话文件变更或最早到期时间。返回 (文件变更派工集, 目录变更派工集)。"""
        if stop_event.is_set() or pending_fn():
            return set(), set()
        if self._kq is None:
            return set(), set()
        try:
            events = self._kq.control(None, 64, timeout)
        except InterruptedError:
            return set(), set()
        except OSError as e:
            if e.errno in (errno.EINTR, errno.EBADF):
                return set(), set()
            raise
        file_dirty: set[int] = set()
        dir_dirty: set[int] = set()
        with self._lock:
            if self._closed:
                return set(), set()
            for ev in events:
                if self._wake_r is not None and ev.ident == self._wake_r:
                    self._drain_pipe()
                    continue
                if ev.filter != select.KQ_FILTER_VNODE:
                    continue
                node = self._by_fd.get(ev.ident)
                if node is None:
                    continue
                gone = bool(ev.fflags & VNODE_GONE_FLAGS)
                if node.kind == "dir" or gone:
                    dir_dirty.update(node.dispatches)
                else:
                    file_dirty.update(node.dispatches)
                if gone:
                    for dn in list(node.dispatches):
                        if s := self._by_dispatch.get(dn):
                            s.discard(node.path)
                    self._close_node_locked(node)
        return file_dirty, dir_dirty

    def close(self) -> None:
        with self._lock:
            if self._closed:
                return
            self._closed = True
            for node in list(self._by_fd.values()):
                try:
                    os.close(node.fd)
                except OSError:
                    pass
            self._by_fd.clear()
            self._by_path.clear()
            self._by_dispatch.clear()
            for fd in (self._wake_r, self._wake_w):
                if fd is not None:
                    try:
                        os.close(fd)
                    except OSError:
                        pass
            self._wake_r = self._wake_w = None
            if self._kq is not None:
                try:
                    self._kq.close()
                except OSError:
                    pass
                self._kq = None


def populate_watch(watch: Watch, seen: dict | None, info: dict) -> None:
    watch.ref = info.get("ref") or watch.ref
    watch.tool = info.get("tool") or watch.tool
    watch.task = info.get("task") or watch.task
    watch.cwd = info.get("cwd") or watch.cwd
    watch.started_at = info.get("started_at") or watch.started_at
    if "action" in info:
        watch.action = info["action"]
    watch.last_beat = info.get("last_beat", watch.last_beat)
    watch.problem = info.get("problem")
    watch.tokens = info.get("tokens")
    watch.tokens_missing = info.get("tokens_missing")
    watch.usage_data = info.get("usage")
    watch.last_seen = seen
    if "bound_files" in info:
        watch.bound_files = tuple(info["bound_files"])


def populate_settle(st: Settle, info: dict) -> None:
    st.ref = info.get("ref") or st.ref
    st.tool = info.get("tool") or st.tool
    st.task = info.get("task") or st.task
    st.cwd = info.get("cwd") or st.cwd
    st.started_at = info.get("started_at") or st.started_at
    st.last_beat = info.get("last_beat", st.last_beat)
    st.active_at = info.get("active_at", st.active_at)
    st.tokens = info.get("tokens")
    st.tokens_missing = info.get("tokens_missing")
    st.usage_data = info.get("usage")
    if "bound_files" in info:
        st.bound_files = tuple(info["bound_files"])


def schedule_finishing(watch: Watch, mono: float) -> None:
    if watch.finishing_left > 0:
        idx = len(FINISHING_FOLLOWUP_DELAYS) - watch.finishing_left
        watch.finishing_left -= 1
        watch.finishing_at = mono + FINISHING_FOLLOWUP_DELAYS[max(0, min(idx, len(FINISHING_FOLLOWUP_DELAYS) - 1))]
    else:
        watch.finishing_at = None


def advance_unchanged_liveness(
    w: Watch,
    seen: dict | None,
    mono: float,
    *,
    every: int,
    quiet_min: int,
    unseen_min: int,
    confirm_lost_checks: int,
    unknown_backoff_max_mult: int,
) -> bool:
    """在轻量 worker-show 无变化时推进内存收敛态。返回 True 表示已终态收敛，应移除并停采。"""
    if is_parkable_problem(w.problem):
        if not w.started_live:
            return True
        if w.confirm_left is None:
            w.confirm_left = confirm_lost_checks
            w.next_at = mono + every
            return False
        w.confirm_left -= 1
        if w.confirm_left <= 0:
            return True
        w.next_at = mono + every
        return False
    if is_unknown_status(seen, w.problem):
        w.unknown_streak += 1
        if w.problem and w.unknown_streak >= confirm_lost_checks:
            w.parked = True
            w.next_at = None
            w.quiet_deadline_ms = None
            return False
        mult = min(unknown_backoff_max_mult, 2 ** max(0, w.unknown_streak - 2))
        w.next_at = mono + float(every) * mult
        w.quiet_deadline_ms = w.last_beat + unseen_min * 60_000 if (w.last_beat and not w.problem) else None
        return False
    if is_alert_parkable(w.problem):
        w.parked = True
        w.next_at = None
        w.quiet_deadline_ms = None
        return False
    w.unknown_streak = 0
    w.confirm_left = None
    w.next_at = mono + every
    w.quiet_deadline_ms = w.last_beat + quiet_min * 60_000 if (w.last_beat and not w.problem) else None
    return False


def mark_dirty_dispatches(
    file_dirty: set[int],
    dir_dirty: set[int],
    running: dict[int, Watch],
    settling: dict[int, Settle],
    mono: float,
) -> None:
    for dn in dir_dirty:
        if w := running.get(dn):
            w.dir_dirty = True
            ready = mono + USAGE_DIR_DEBOUNCE_S
            w.usage_ready_at = min(w.usage_ready_at, ready) if w.usage_ready_at is not None else ready
        elif st := settling.get(dn):
            st.dir_dirty = True
            ready = mono + USAGE_DIR_DEBOUNCE_S
            st.usage_ready_at = min(st.usage_ready_at, ready) if st.usage_ready_at is not None else ready
    for dn in file_dirty - dir_dirty:
        if w := running.get(dn):
            ready = mono + USAGE_FILE_DEBOUNCE_S
            w.usage_ready_at = min(w.usage_ready_at, ready) if w.usage_ready_at is not None else ready
        elif st := settling.get(dn):
            ready = mono + USAGE_FILE_DEBOUNCE_S
            st.usage_ready_at = min(st.usage_ready_at, ready) if st.usage_ready_at is not None else ready


def apply_dispatch_result(
    n: int,
    seen: dict | None,
    info: dict | None,
    running: dict[int, Watch],
    settling: dict[int, Settle],
    unregistered_deadlines: dict[int, int],
    *,
    started_live: bool,
    mono: float,
    now_ms: int,
    every: int,
    quiet_min: int,
    unseen_min: int,
    confirm_lost_checks: int,
    unknown_backoff_max_mult: int,
    watcher: SessionWatcher | None = None,
) -> None:
    if not info:
        running.pop(n, None)
        settling.pop(n, None)
        unregistered_deadlines.pop(n, None)
        if watcher is not None:
            watcher.unwatch(n)
        return
    if not info["ref"]:
        running.pop(n, None)
        settling.pop(n, None)
        if watcher is not None:
            watcher.unwatch(n)
        if (dl := info.get("unregistered_deadline")) is not None:
            unregistered_deadlines[n] = dl
        else:
            unregistered_deadlines.pop(n, None)
        return
    unregistered_deadlines.pop(n, None)
    if info["state"] != "running":
        running.pop(n, None)
        if info["settled"]:
            settling.pop(n, None)
            if watcher is not None:
                watcher.unwatch(n)
            return
        last_activity = max(info["last_beat"], info["active_at"])
        quiet_due = now_ms - last_activity > 600_000
        prev = settling.get(n)
        if info.get("usage_incomplete") and ((seen or {}).get("liveness") == "exited" or quiet_due):
            left = confirm_lost_checks if (prev is None or prev.error_left is None) else prev.error_left - 1
            if left <= 0:
                settling.pop(n, None)
                usage.forget(info["ref"])
                if watcher is not None:
                    watcher.unwatch(n)
                return
            st = prev or Settle(n=n, next_at=mono + every)
            st.next_at, st.error_left = mono + every, left
        else:
            # 交付后结算改由 kqueue 会话变更与单次 10 分钟静默到期驱动，取消 60 秒轮询。
            wait_s = max(1.0, (last_activity + 600_000 - now_ms) / 1000.0 + 0.5)
            st = prev or Settle(n=n, next_at=mono + wait_s)
            st.next_at, st.error_left = mono + wait_s, None
        populate_settle(st, info)
        settling[n] = st
        if watcher is not None:
            sync_watch_targets(watcher, n, st.tool, st.cwd, st.started_at, st.bound_files)
        return

    settling.pop(n, None)
    watch = running.get(n) or Watch(n=n, next_at=mono + every, started_live=started_live)
    populate_watch(watch, seen, info)
    schedule_finishing(watch, mono)
    if started_live or (seen and seen.get("liveness") == "live" and seen.get("state") == "running"):
        watch.started_live = True
    problem = info["problem"]
    if is_parkable_problem(problem):
        watch.unknown_streak, watch.parked, watch.quiet_deadline_ms = 0, False, None
        if not watch.started_live:
            running.pop(n, None)
            usage.forget(info["ref"])
            if watcher is not None:
                watcher.unwatch(n)
            return
        if watch.confirm_left is None:
            watch.confirm_left = confirm_lost_checks
        elif info["usage_changed"]:
            watch.confirm_left = max(watch.confirm_left, 2)
        else:
            watch.confirm_left -= 1
            if watch.confirm_left <= 0:
                running.pop(n, None)
                usage.forget(info["ref"])
                if watcher is not None:
                    watcher.unwatch(n)
                return
        watch.next_at = mono + every
    elif is_unknown_status(seen, problem):
        watch.confirm_left = None
        if info["usage_changed"]:
            watch.unknown_streak, watch.parked, watch.next_at = 0, False, mono + every
        else:
            watch.unknown_streak += 1
            if problem and watch.unknown_streak >= confirm_lost_checks:
                watch.parked, watch.next_at, watch.quiet_deadline_ms = True, None, None
            else:
                mult = min(unknown_backoff_max_mult, 2 ** max(0, watch.unknown_streak - 2))
                watch.parked, watch.next_at = False, mono + float(every) * mult
                watch.quiet_deadline_ms = watch.last_beat + unseen_min * 60_000 if (watch.last_beat and not problem) else None
    elif is_alert_parkable(problem):
        watch.confirm_left, watch.unknown_streak, watch.parked, watch.next_at, watch.quiet_deadline_ms = None, 0, True, None, None
    else:
        watch.confirm_left, watch.unknown_streak, watch.parked = None, 0, False
        watch.next_at = mono + every
        watch.quiet_deadline_ms = watch.last_beat + quiet_min * 60_000 if (watch.last_beat and not problem) else None
    running[n] = watch
    if watcher is not None:
        sync_watch_targets(watcher, n, watch.tool, watch.cwd, watch.started_at, watch.bound_files)


def merge_batch_dispatches(
    batch,
    running: dict[int, Watch],
    settling: dict[int, Settle],
    delayed: dict[int, tuple[bool, float]],
    unregistered_deadlines: dict[int, int],
    watcher: SessionWatcher,
    mono: float,
    *,
    quiet_min: int,
    unseen_min: int,
) -> dict[int, tuple[bool, bool]]:
    """合并单轮事件批次中的派工移除、快照同步、活动心跳、交付跟进与到期检查。"""
    for n in batch.removed_dispatches:
        running.pop(n, None)
        settling.pop(n, None)
        unregistered_deadlines.pop(n, None)
        delayed.pop(n, None)
        watcher.unwatch(n)
    unregistered_deadlines.update(batch.unregistered_deadlines)
    due_checks: dict[int, tuple[bool, bool]] = {}
    for n, (live, next_at, snap) in batch.watch_dispatches.items():
        unregistered_deadlines.pop(n, None)
        if snap and snap.get("state") == "running" and is_alert_parkable(snap.get("problem")):
            cur = running.get(n) or Watch(n=n, next_at=None, started_live=live)
            populate_watch(cur, snap.get("seen"), snap)
            cur.parked, cur.next_at, cur.quiet_deadline_ms = True, None, None
            running[n] = cur
            sync_watch_targets(watcher, n, cur.tool, cur.cwd, cur.started_at, cur.bound_files)
            continue
        if cur := running.get(n):
            cur.started_live |= live
            if snap:
                populate_watch(cur, snap.get("seen"), snap)
                sync_watch_targets(watcher, n, cur.tool, cur.cwd, cur.started_at, cur.bound_files)
            cur.parked = False
            if live or cur.unknown_streak == 0:
                if live:
                    cur.unknown_streak, cur.confirm_left = 0, None
                cur.next_at = min(cur.next_at, next_at) if cur.next_at is not None else next_at
            cur.quiet_deadline_ms = cur.last_beat + quiet_min * 60_000 if (cur.last_beat and not cur.problem) else None
        else:
            cur = Watch(n=n, next_at=next_at, started_live=live)
            if snap:
                populate_watch(cur, snap.get("seen"), snap)
                if cur.last_beat and not cur.problem:
                    cur.quiet_deadline_ms = cur.last_beat + quiet_min * 60_000
                sync_watch_targets(watcher, n, cur.tool, cur.cwd, cur.started_at, cur.bound_files)
            running[n] = cur
    for n, at_ms in batch.activity_dispatches.items():
        if cur := running.get(n):
            if at_ms > cur.last_beat:
                cur.last_beat = at_ms
            if cur.parked or cur.problem:
                cur.parked = False
                due_checks[n] = (cur.started_live, False)
            elif not is_parkable_problem(cur.problem):
                cur.quiet_deadline_ms = cur.last_beat + (unseen_min if is_unknown_status(cur.last_seen, cur.problem) else quiet_min) * 60_000
    for n in batch.finishing_dispatches:
        if cur := running.get(n):
            cur.finishing_left = len(FINISHING_FOLLOWUP_DELAYS)
    for n, (live, ready_at) in batch.check_dispatches.items():
        if ready_at <= mono:
            delayed.pop(n, None)
            prev_live, prev_settle = due_checks.get(n, (False, False))
            due_checks[n] = (prev_live or live, prev_settle)
        else:
            prev = delayed.get(n)
            delayed[n] = (live or (prev[0] if prev else False), min(ready_at, prev[1]) if prev else ready_at)
    return due_checks


def sync_watch_targets(
    watcher: SessionWatcher,
    n: int,
    tool: str,
    cwd: str,
    since: int,
    bound_files: tuple[Path, ...] | list[Path],
) -> None:
    if not watcher.enabled or not tool:
        return
    files, dirs = usage.watch_targets(tool, cwd, since, bound_files)
    watcher.watch(n, files, dirs)


def next_timeout(
    running: dict[int, Watch],
    settling: dict[int, Settle],
    delayed: dict[int, tuple[bool, float]],
    unregistered_deadlines: dict[int, int],
    leases: dict[str, int],
    health_rechecks: dict[tuple[str, str], float],
    now_ms: int,
) -> float | None:
    mono = time.monotonic()
    waits: list[float] = []
    for w in running.values():
        if w.next_at is not None:
            waits.append(w.next_at - mono)
        if w.usage_ready_at is not None:
            waits.append(w.usage_ready_at - mono)
        if w.finishing_at is not None:
            waits.append(w.finishing_at - mono)
        if w.quiet_deadline_ms is not None:
            waits.append((w.quiet_deadline_ms - now_ms) / 1000.0)
    for st in settling.values():
        waits.append(st.next_at - mono)
        if st.usage_ready_at is not None:
            waits.append(st.usage_ready_at - mono)
    for _, ready_at in delayed.values():
        waits.append(ready_at - mono)
    for dl in unregistered_deadlines.values():
        waits.append((dl - now_ms) / 1000.0)
    for exp in leases.values():
        waits.append((exp - now_ms) / 1000.0)
    for ready_at in health_rechecks.values():
        waits.append(ready_at - mono)
    if not waits:
        return None
    earliest = min(waits)
    return 0.0 if earliest <= 0 else max(0.05, earliest)
