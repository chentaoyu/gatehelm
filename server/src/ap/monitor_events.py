"""后台监控与采集的事件总线与并发合并器。无业务状态写库，只做线程间唤醒与去重。"""
import threading
import time
from dataclasses import dataclass, field


class _Flight:
    __slots__ = ("done", "result", "error")

    def __init__(self) -> None:
        self.done = threading.Event()
        self.result = None
        self.error: BaseException | None = None


class SingleFlight:
    """合并同一时刻的并发刷新：首个调用者执行，其余等待同一次结果。"""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._active: _Flight | None = None

    def run(self, fn):
        with self._lock:
            flight = self._active
            if flight is None:
                flight = self._active = _Flight()
                leader = True
            else:
                leader = False
        if not leader:
            flight.done.wait()
            if flight.error is not None:
                raise flight.error
            return flight.result
        try:
            flight.result = fn()
            return flight.result
        except BaseException as exc:
            flight.error = exc
            raise
        finally:
            with self._lock:
                if self._active is flight:
                    self._active = None
            flight.done.set()


@dataclass
class MonitorBatch:
    check_dispatches: dict[int, tuple[bool, float]] = field(default_factory=dict)
    watch_dispatches: dict[int, tuple[bool, float]] = field(default_factory=dict)
    removed_dispatches: set[int] = field(default_factory=set)
    unregistered_deadlines: dict[int, int] = field(default_factory=dict)
    tasks: set[str] = field(default_factory=set)
    lease_updates: dict[str, int] = field(default_factory=dict)
    lease_removals: set[str] = field(default_factory=set)
    health_all: bool = False
    health_projects: set[str] = field(default_factory=set)
    health_rechecks: dict[tuple[str, str], float] = field(default_factory=dict)
    health_clears: set[tuple[str, str]] = field(default_factory=set)


_lock = threading.Lock()
_monitor_wake = threading.Event()
_coordinator_wake = threading.Event()

_check_dispatches: dict[int, tuple[bool, float]] = {}
_watch_dispatches: dict[int, tuple[bool, float]] = {}
_removed_dispatches: set[int] = set()
_unregistered_deadlines: dict[int, int] = {}
_tasks: set[str] = set()
_lease_updates: dict[str, int] = {}
_lease_removals: set[str] = set()
_health_all = False
_health_projects: set[str] = set()
_health_rechecks: dict[tuple[str, str], float] = {}
_health_clears: set[tuple[str, str]] = set()
_coordinator_dirty = False


def wake_monitor() -> None:
    _monitor_wake.set()


def wake_coordinator() -> None:
    _coordinator_wake.set()


def dispatch_prepared(n: int, deadline_ms: int) -> None:
    with _lock:
        _removed_dispatches.discard(n)
        _unregistered_deadlines[n] = deadline_ms
    _monitor_wake.set()


def dispatch_started(n: int, registered: bool, *, started_live: bool = True) -> None:
    with _lock:
        _removed_dispatches.discard(n)
        if registered:
            _unregistered_deadlines.pop(n, None)
            _watch_dispatches.pop(n, None)
            prev = _check_dispatches.get(n)
            live = started_live or (prev[0] if prev else False)
            _check_dispatches[n] = (live, 0.0)
    if registered:
        _monitor_wake.set()


def dispatch_failed(n: int) -> None:
    with _lock:
        _check_dispatches.pop(n, None)
        _watch_dispatches.pop(n, None)
        _unregistered_deadlines.pop(n, None)
        _removed_dispatches.add(n)
    _monitor_wake.set()


def dispatch_ended(n: int) -> None:
    with _lock:
        _removed_dispatches.discard(n)
        _unregistered_deadlines.pop(n, None)
        _watch_dispatches.pop(n, None)
        prev = _check_dispatches.get(n)
        _check_dispatches[n] = (prev[0] if prev else False, 0.0)
    _monitor_wake.set()


def dispatch_finishing(n: int, delay_s: float = 0.25) -> None:
    ready = time.monotonic() + max(0.0, delay_s)
    with _lock:
        _removed_dispatches.discard(n)
        prev = _check_dispatches.get(n)
        live = prev[0] if prev else True
        at = min(prev[1], ready) if prev else ready
        _check_dispatches[n] = (live, at)
    _monitor_wake.set()


def dispatch_watch(n: int, *, started_live: bool = True, delay_s: float = 0.0) -> None:
    """将已核实为活跃的派工纳入定向采样，不立即重复核实。"""
    next_at = time.monotonic() + max(0.0, delay_s)
    with _lock:
        _removed_dispatches.discard(n)
        _unregistered_deadlines.pop(n, None)
        if n not in _check_dispatches:
            prev = _watch_dispatches.get(n)
            live = started_live or (prev[0] if prev else False)
            _watch_dispatches[n] = (live, min(prev[1], next_at) if prev else next_at)
    _monitor_wake.set()


def dispatch_settled(n: int) -> None:
    with _lock:
        _check_dispatches.pop(n, None)
        _watch_dispatches.pop(n, None)
        _unregistered_deadlines.pop(n, None)
        _removed_dispatches.add(n)
    _monitor_wake.set()


def task_dispatches_changed(task: str | None) -> None:
    if not task:
        return
    with _lock:
        _tasks.add(task)
    _monitor_wake.set()


def lease_updated(project: str, expires_at_ms: int) -> None:
    if not project:
        return
    with _lock:
        _lease_removals.discard(project)
        _lease_updates[project] = expires_at_ms
    _monitor_wake.set()


def lease_released(project: str) -> None:
    if not project:
        return
    with _lock:
        _lease_updates.pop(project, None)
        _lease_removals.add(project)
    _monitor_wake.set()


def health_needed(project: str | None = None) -> None:
    global _health_all
    with _lock:
        if project:
            _health_projects.add(project)
        else:
            _health_all = True
    _monitor_wake.set()


def health_recheck_updated(delays: dict[tuple[str, str], float], clears: set[tuple[str, str]]) -> None:
    if not delays and not clears:
        return
    mono = time.monotonic()
    with _lock:
        for k in clears:
            _health_rechecks.pop(k, None)
            _health_clears.add(k)
        for k, delay_s in delays.items():
            _health_clears.discard(k)
            _health_rechecks[k] = mono + max(0.0, delay_s)
    _monitor_wake.set()


def coordinator_dirty() -> None:
    global _coordinator_dirty
    with _lock:
        _coordinator_dirty = True
    _coordinator_wake.set()


def on_command(name: str, args: dict) -> None:
    """复用 api.py 在主会话命令成功后的现有回调点，触发必要的定向唤醒。"""
    if not name:
        return
    if name in ("submit", "review"):
        task_dispatches_changed(args.get("task"))
    elif name in ("deploy", "rollback", "release_cancel", "topic_merge"):
        from . import services

        services.wake()
    elif name == "trust":
        from . import services

        services.wake()
        health_needed(args.get("project"))


def drain_monitor() -> MonitorBatch:
    global _health_all
    with _lock:
        batch = MonitorBatch(
            check_dispatches=dict(_check_dispatches),
            watch_dispatches=dict(_watch_dispatches),
            removed_dispatches=set(_removed_dispatches),
            unregistered_deadlines=dict(_unregistered_deadlines),
            tasks=set(_tasks),
            lease_updates=dict(_lease_updates),
            lease_removals=set(_lease_removals),
            health_all=_health_all,
            health_projects=set(_health_projects),
            health_rechecks=dict(_health_rechecks),
            health_clears=set(_health_clears),
        )
        _check_dispatches.clear()
        _watch_dispatches.clear()
        _removed_dispatches.clear()
        _unregistered_deadlines.clear()
        _tasks.clear()
        _lease_updates.clear()
        _lease_removals.clear()
        _health_all = False
        _health_projects.clear()
        _health_rechecks.clear()
        _health_clears.clear()
        _monitor_wake.clear()
        return batch


def consume_coordinator() -> bool:
    global _coordinator_dirty
    with _lock:
        dirty = _coordinator_dirty
        _coordinator_dirty = False
        _coordinator_wake.clear()
        return dirty


def wait_monitor(stop_event: threading.Event, timeout: float | None) -> bool:
    """等待唤醒或到期；若事件已待处理则立即返回。"""
    if stop_event.is_set() or _monitor_wake.is_set():
        return True
    return _monitor_wake.wait(timeout)


def wait_coordinator(stop_event: threading.Event, timeout: float | None = None) -> bool:
    if stop_event.is_set() or _coordinator_wake.is_set():
        return True
    return _coordinator_wake.wait(timeout)


def notify_stop() -> None:
    _monitor_wake.set()
    _coordinator_wake.set()


def reset() -> None:
    global _health_all, _coordinator_dirty
    with _lock:
        _check_dispatches.clear()
        _watch_dispatches.clear()
        _removed_dispatches.clear()
        _unregistered_deadlines.clear()
        _tasks.clear()
        _lease_updates.clear()
        _lease_removals.clear()
        _health_all = False
        _health_projects.clear()
        _health_rechecks.clear()
        _health_clears.clear()
        _coordinator_dirty = False
        _monitor_wake.clear()
        _coordinator_wake.clear()
