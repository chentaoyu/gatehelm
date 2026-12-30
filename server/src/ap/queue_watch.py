"""验证队列与旧部署进程组恢复的事件驱动状态器与 kqueue(EVFILT_PROC) 进程退出监听。"""
import os
import select
import threading
from collections import Counter
from dataclasses import dataclass, field

DRAIN_RECONCILE_S = 0.15
MAX_RECONCILE_ATTEMPTS = 20


def parse_run_id(wf_id: str | None) -> int | None:
    if not wf_id or not wf_id.startswith("RUN-"):
        return None
    suffix = wf_id[4:]
    return int(suffix) if suffix.isdigit() else None


def has_admittable_pending(rows, starting: set[int], total_limit: int, project_limits: dict[str, int], default_project: int) -> bool:
    """仅用内存中的活动行与名额上限判断是否确有可立即放行的排队运行。"""
    used = Counter(r.project for r, state in rows if state != "pending" or r.n in starting)
    if used.total() >= total_limit:
        return False
    starting_projects = {r.project for r, _ in rows if r.n in starting}
    for r, state in rows:
        if state != "pending" or r.n in starting:
            continue
        if r.project in starting_projects:
            continue
        if used[r.project] < project_limits.get(r.project, default_project):
            return True
    return False


@dataclass
class QueueWatchState:
    """验证调度器的增量核对状态：稳态下避免无变更的每秒查库与 DBOS.list_workflows。"""

    boot_reconcile: bool = True
    pending_reconcile: set[int] = field(default_factory=set)
    terminal_signaled: set[int] = field(default_factory=set)
    reconcile_attempts: dict[int, int] = field(default_factory=dict)
    verified_active: set[int] = field(default_factory=set)
    awaiting_signal: set[int] = field(default_factory=set)
    unverified_stalled: set[int] = field(default_factory=set)

    def reset(self, *, boot: bool = True) -> None:
        self.boot_reconcile = boot
        self.pending_reconcile.clear()
        self.terminal_signaled.clear()
        self.reconcile_attempts.clear()
        self.verified_active.clear()
        self.awaiting_signal.clear()
        self.unverified_stalled.clear()

    def clear_idle(self) -> None:
        self.boot_reconcile = False
        self.pending_reconcile.clear()
        self.terminal_signaled.clear()
        self.reconcile_attempts.clear()
        self.verified_active.clear()
        self.awaiting_signal.clear()
        self.unverified_stalled.clear()

    def mark_boot_reconcile(self) -> None:
        self.boot_reconcile = True
        self.unverified_stalled.clear()

    def clear_stalled(self) -> None:
        if self.unverified_stalled:
            self.unverified_stalled.clear()

    def record_exited(self, wf_ids: set[str]) -> None:
        for wf_id in wf_ids:
            if (n := parse_run_id(wf_id)) is not None:
                self.pending_reconcile.add(n)
                self.reconcile_attempts.setdefault(n, 0)
                self.verified_active.discard(n)
                self.awaiting_signal.discard(n)
                self.unverified_stalled.discard(n)

    def record_terminal(self, wf_ids: set[str]) -> None:
        for wf_id in wf_ids:
            if (n := parse_run_id(wf_id)) is not None:
                self.terminal_signaled.add(n)
                self.pending_reconcile.discard(n)
                self.reconcile_attempts.pop(n, None)
                self.verified_active.discard(n)
                self.awaiting_signal.discard(n)
                self.unverified_stalled.discard(n)

    def prune(self, rows, starting: set[int]) -> None:
        active_ids = {r.n for r, _ in rows}
        starting.intersection_update(active_ids)
        for r, state in rows:
            if state != "pending":
                starting.discard(r.n)
        self.pending_reconcile.intersection_update(active_ids)
        self.terminal_signaled.intersection_update(active_ids)
        self.verified_active.intersection_update(active_ids)
        self.awaiting_signal.intersection_update(active_ids)
        self.unverified_stalled.intersection_update(active_ids)
        for n in list(self.reconcile_attempts):
            if n not in self.pending_reconcile:
                self.reconcile_attempts.pop(n, None)

    def needs_reconcile(
        self,
        rows,
        starting: set[int],
        active_wf_ids: frozenset[str],
        total_limit: int,
        project_limits: dict[str, int],
        default_project: int,
    ) -> bool:
        if self.boot_reconcile or self.terminal_signaled or self.pending_reconcile:
            return True
        if has_admittable_pending(rows, starting, total_limit, project_limits, default_project):
            return True
        for r, state in rows:
            if state != "pending" and f"RUN-{r.n}" not in active_wf_ids:
                if r.n not in self.awaiting_signal and r.n not in self.unverified_stalled:
                    return True
        return False

    def mark_reconciled(
        self,
        rows,
        ended: dict[int, str],
        active_wf_ids: frozenset[str],
        *,
        terminal_hook_active: bool = False,
    ) -> None:
        self.boot_reconcile = False
        self.terminal_signaled.clear()
        for n in ended:
            self.pending_reconcile.discard(n)
            self.reconcile_attempts.pop(n, None)
            self.verified_active.discard(n)
            self.awaiting_signal.discard(n)
            self.unverified_stalled.discard(n)
        for r, state in rows:
            if r.n in ended:
                continue
            wf_id = f"RUN-{r.n}"
            if wf_id in active_wf_ids:
                self.pending_reconcile.discard(r.n)
                self.reconcile_attempts.pop(r.n, None)
                self.awaiting_signal.discard(r.n)
                self.unverified_stalled.discard(r.n)
                self.verified_active.add(r.n)
            elif state != "pending":
                # 终态提交前绝不把未进 scope 或已离 scope 的未结算 Run 记为 verified_active。
                self.verified_active.discard(r.n)
                if terminal_hook_active:
                    self.pending_reconcile.discard(r.n)
                    self.reconcile_attempts.pop(r.n, None)
                    self.unverified_stalled.discard(r.n)
                    self.awaiting_signal.add(r.n)
                else:
                    self.awaiting_signal.discard(r.n)
                    if r.n not in self.unverified_stalled:
                        self.pending_reconcile.add(r.n)
                        self.reconcile_attempts.setdefault(r.n, 0)

    def next_wait(self) -> tuple[float | None, set[int]]:
        """稳态或已挂接 DBOS 终态信号时返回 None；无终态钩子时仅做有界短确认，耗尽后保留待核实态并停查。"""
        if not self.pending_reconcile:
            return None, set()
        still_waiting = False
        newly_stalled: set[int] = set()
        for n in list(self.pending_reconcile):
            attempts = self.reconcile_attempts.get(n, 0) + 1
            if attempts > MAX_RECONCILE_ATTEMPTS:
                self.pending_reconcile.discard(n)
                self.reconcile_attempts.pop(n, None)
                self.unverified_stalled.add(n)
                newly_stalled.add(n)
            else:
                self.reconcile_attempts[n] = attempts
                still_waiting = True
        return (DRAIN_RECONCILE_S if still_waiting else None), newly_stalled


@dataclass(frozen=True)
class WatchResult:
    waited: bool
    attached: frozenset[int] = frozenset()
    unobservable: frozenset[int] = frozenset()
    missing: frozenset[int] = frozenset()


class ProcWatcher:
    """基于 macOS kqueue(EVFILT_PROC, NOTE_EXIT) 的进程退出等待器，替代固定间隔 ps 轮询。"""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._closed = False
        self._pending_wake = False
        self._kq = None
        self._wake_r: int | None = None
        self._wake_w: int | None = None
        self._init_kqueue()

    def _init_kqueue(self) -> None:
        if not (hasattr(select, "kqueue") and hasattr(select, "KQ_FILTER_PROC") and hasattr(select, "KQ_NOTE_EXIT")):
            return
        kq = None
        r_fd = w_fd = None
        try:
            kq = select.kqueue()
            r_fd, w_fd = os.pipe()
            os.set_blocking(r_fd, False)
            os.set_blocking(w_fd, False)
            # 水平触发读事件：管道有未读字节即立刻唤醒，配合 _pending_wake 杜绝唤醒丢失。
            ev = select.kevent(r_fd, filter=select.KQ_FILTER_READ, flags=select.KQ_EV_ADD)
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
            if not self._pending_wake:
                self._pending_wake = True
                try:
                    os.write(self._wake_w, b"1")
                except OSError:
                    pass

    def _drain_pipe(self) -> None:
        if self._wake_r is None:
            return
        while True:
            try:
                if not os.read(self._wake_r, 4096):
                    break
            except BlockingIOError:
                break
            except OSError:
                break

    def _detach_locked(self, pids: list[int]) -> None:
        if self._closed or self._kq is None:
            return
        for pid in pids:
            try:
                self._kq.control([select.kevent(pid, filter=select.KQ_FILTER_PROC, flags=select.KQ_EV_DELETE)], 0, 0)
            except OSError:
                pass

    def wait_pids(self, pids: set[int], timeout: float | None = None) -> WatchResult:
        """监听一组 PID 退出事件。区分成功挂载、系统拒绝监听(unobservable)与注册时报不存在(missing)。"""
        if self._kq is None or not pids:
            return WatchResult(False)
        attached: list[int] = []
        unobservable: set[int] = set()
        missing: set[int] = set()
        with self._lock:
            if self._closed or self._kq is None:
                return WatchResult(False)
            if self._pending_wake:
                self._pending_wake = False
                self._drain_pipe()
                return WatchResult(True)
            for pid in pids:
                try:
                    ev = select.kevent(
                        pid,
                        filter=select.KQ_FILTER_PROC,
                        flags=select.KQ_EV_ADD | select.KQ_EV_ONESHOT,
                        fflags=select.KQ_NOTE_EXIT,
                    )
                    self._kq.control([ev], 0, 0)
                    attached.append(pid)
                except ProcessLookupError:
                    missing.add(pid)
                except OSError:
                    unobservable.add(pid)
            if missing or unobservable:
                self._detach_locked(attached)
                return WatchResult(
                    True,
                    attached=frozenset(attached),
                    unobservable=frozenset(unobservable),
                    missing=frozenset(missing),
                )
            kq = self._kq
        wait_error = False
        try:
            events = kq.control(None, 32, timeout)
        except InterruptedError:
            events = []
        except OSError:
            events = []
            wait_error = True
        with self._lock:
            closed = self._closed or self._kq is None
            if not closed:
                if self._pending_wake or any(self._wake_r is not None and ev.ident == self._wake_r for ev in events):
                    self._pending_wake = False
                    self._drain_pipe()
                self._detach_locked(attached)
        if wait_error and not closed:
            return WatchResult(True, unobservable=frozenset(attached))
        return WatchResult(True, attached=frozenset(attached))

    def close(self) -> None:
        with self._lock:
            if self._closed:
                return
            self._closed = True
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
