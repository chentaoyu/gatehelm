"""服务清单刷新的进程内事件总线与目标合并器。只在业务提交后或明确触发时唤醒，不轮询。"""
import threading
from dataclasses import dataclass, field


@dataclass(frozen=True)
class ServiceBatch:
    full: bool = False
    projects: frozenset[str] = field(default_factory=frozenset)
    envs: frozenset[tuple[str, str]] = field(default_factory=frozenset)
    health_all: bool = False
    health_projects: frozenset[str] = field(default_factory=frozenset)

    def empty(self) -> bool:
        return not (self.full or self.projects or self.envs or self.health_all or self.health_projects)

    def targets_by_project(self) -> dict[str, set[str] | None]:
        """按项目归并待刷新的环境集合；值为 None 表示刷新该项目全部环境。"""
        out: dict[str, set[str] | None] = {pid: None for pid in self.projects}
        for pid, env in self.envs:
            if pid not in out:
                out[pid] = {env}
            elif out[pid] is not None:
                out[pid].add(env)
        return out


_cond = threading.Condition()
_full = False
_projects: set[str] = set()
_envs: set[tuple[str, str]] = set()
_health_all = False
_health_projects: set[str] = set()


def _has_pending_locked() -> bool:
    return _full or bool(_projects) or bool(_envs) or _health_all or bool(_health_projects)


def _drain_locked() -> ServiceBatch:
    global _full, _health_all
    batch = ServiceBatch(
        full=_full,
        projects=frozenset(_projects),
        envs=frozenset(_envs),
        health_all=_health_all,
        health_projects=frozenset(_health_projects),
    )
    _full = False
    _projects.clear()
    _envs.clear()
    _health_all = False
    _health_projects.clear()
    return batch


def notify_all(*, health: bool = False) -> None:
    """触发一次全量刷新（用于启动初始化或未指定目标的兼容唤醒）。"""
    global _full, _health_all
    with _cond:
        _full = True
        _projects.clear()
        _envs.clear()
        if health:
            _health_all = True
            _health_projects.clear()
        _cond.notify_all()


def notify_project(project: str | None, *, health: bool = False) -> None:
    """定向通知单个项目刷新其全部环境；同一项目的连续更新自动合并。"""
    if not isinstance(project, str) or not project:
        return
    with _cond:
        if not _full:
            _projects.add(project)
            if _envs:
                _envs.difference_update({k for k in _envs if k[0] == project})
        if health and not _health_all:
            _health_projects.add(project)
        _cond.notify_all()


def notify_env(project: str | None, env: str | None = None, *, health: bool = False) -> None:
    """定向通知单个项目/环境刷新；未指定环境时退化为项目级刷新。"""
    if not isinstance(project, str) or not project:
        return
    if not isinstance(env, str) or not env:
        notify_project(project, health=health)
        return
    with _cond:
        if not _full and project not in _projects:
            _envs.add((project, env))
        if health and not _health_all:
            _health_projects.add(project)
        _cond.notify_all()


def has_pending() -> bool:
    with _cond:
        return _has_pending_locked()


def drain() -> ServiceBatch:
    with _cond:
        return _drain_locked()


def wait_and_drain(stop_event: threading.Event) -> ServiceBatch | None:
    """无限期等待事件或停机信号；有待处理事件时立即原子取出并返回。"""
    with _cond:
        while not stop_event.is_set() and not _has_pending_locked():
            _cond.wait()
        if stop_event.is_set():
            return None
        return _drain_locked()


def notify_stop() -> None:
    with _cond:
        _cond.notify_all()


def reset() -> None:
    global _full, _health_all
    with _cond:
        _full = False
        _projects.clear()
        _envs.clear()
        _health_all = False
        _health_projects.clear()
        _cond.notify_all()
