"""单服务进程共享的步骤槽。排他部署的决定与进程标记一起用于重启恢复。"""
import logging
import threading
import time
from collections import defaultdict
from contextlib import contextmanager
from dataclasses import asdict, dataclass

from sqlalchemy import select, update
from sqlalchemy.exc import SQLAlchemyError

from . import queue_watch, resource_budget
from . import step_admission_process as groups
from .db import Run, Step, bump, now, read, tx
from .host_budget import INTERVAL, Sample, sampler
from .resource_budget import AGE_MS, Budget, budget, category, docker_required, supported

_changed = threading.Condition()
Key = tuple[int, int]
RECOVERY_INTERVAL = 1.0
RECOVERY_CONFIRM_DELAYS = (0.25, 0.5)
SETTLING = "旧部署进程组已退出，等待结算"
STOP_FAILED = "清理旧部署进程组失败，等待进程退出或人工处理"
PROBE_FAILED = "无法确认旧部署进程组，已停查待核实（可通过取消、配置变化或重启恢复）"
WATCH_FAILED = "无法监听旧部署进程退出，已停查待核实（可通过取消、配置变化或重启恢复）"
STOP_WATCH_FAILED = "清理旧部署进程组失败且无法监听退出，已停查待核实（可通过取消、配置变化或重启恢复）"
SETTLE_FAILED = "旧部署进程组已退出但结算失败，已停查待核实（可通过取消、配置变化或重启恢复）"
_logger = logging.getLogger(__name__)
_HOST_RECHECK_REASONS = frozenset({"内存压力", "磁盘余量", "交换增长", "CPU 负载", "等待压力回落", "Docker 不可用", "Docker 状态不明"})


@dataclass(frozen=True)
class Request:
    key: Key
    project: str
    kind: str
    docker: bool
    trial: bool
    since: int
    release: bool
    previous_reason: str
    replay: str | None
    inherited: bool

    @property
    def lane(self):
        return "light" if self.kind == "light" else "heavy"


@dataclass
class _Recovered:
    process: str
    exclusive: bool
    cleanup: bool = False
    status: str = groups.UNKNOWN
    probe_failures: int = 0
    stop_failures: int = 0
    watch_failures: int = 0
    stop_retry_at: float = 0.0
    watch_retry_at: float = 0.0
    stop_exhausted: bool = False
    parked: bool = False


_waiting: dict[Key, Request] = {}
_active: dict[Key, Request] = {}
_exclusive: set[Key] = set()
_recovered: dict[Key, _Recovered] = {}
_watcher: threading.Thread | None = None
_proc_watcher: queue_watch.ProcWatcher | None = None
_next_probe = 0.0
_turns = defaultdict(dict)
_turn = 0
_wake_gen = 0
_recovery_gen = 0
_stopped_runs: set[int] = set()
_stopping = False


def _rearm_recovered_locked(keys: set[Key] | None = None) -> None:
    for k, rec in _recovered.items():
        if keys is None or k in keys:
            rec.probe_failures = 0
            rec.stop_failures = 0
            rec.watch_failures = 0
            rec.stop_retry_at = 0.0
            rec.watch_retry_at = 0.0
            rec.stop_exhausted = False
            rec.parked = False


def _watch_failed_status(rec: _Recovered) -> str:
    return STOP_WATCH_FAILED if rec.stop_exhausted else WATCH_FAILED


def _record_watch_failure_locked(key: Key, rec: _Recovered, now_mono: float) -> tuple[bool, float | None]:
    """独立累计监听失败计数；超过三次上限即停查待核实，否则安排本次退避。"""
    rec.watch_failures += 1
    if rec.watch_failures > len(RECOVERY_CONFIRM_DELAYS):
        rec.parked = True
        rec.watch_retry_at = 0.0
        new_status = _watch_failed_status(rec)
        changed = rec.status != new_status
        rec.status = new_status
        _logger.warning("RUN-%s 步骤 %s 无法监听旧部署进程退出，已停止周期复查并保留待核实状态", *key)
        return changed, None
    delay = RECOVERY_CONFIRM_DELAYS[rec.watch_failures - 1]
    retry_at = now_mono + delay
    rec.watch_retry_at = retry_at
    if rec.stop_retry_at > now_mono and rec.stop_retry_at < retry_at:
        rec.stop_retry_at = retry_at
    return False, delay


def _wake_watcher_locked() -> queue_watch.ProcWatcher | None:
    global _recovery_gen, _next_probe
    _recovery_gen += 1
    _next_probe = 0.0
    _changed.notify_all()
    return _proc_watcher


def _recovered_recheck(rec: _Recovered) -> str:
    if rec.parked:
        return rec.status
    if rec.stop_exhausted:
        return f"{rec.status}（进程退出或人工唤醒后恢复）"
    return f"{rec.status}（进程退出事件唤醒）"


class _Stopping(BaseException):
    """DBOS 只将 Exception 记为失败，停机时把未完成步骤留待恢复。"""


def _held(record: dict) -> bool:
    return record.get("exclusive", record.get("mode") == "enforce" and record.get("state") == "admitted") is True


def _settle_process(key: Key, mark: str) -> bool:
    # 进程标记可能已被下一次尝试替换。只清理匹配的标记，保留步骤状态和准入审计。
    n, i = key
    try:
        with tx() as s:
            s.execute(update(Step).where(Step.run == n, Step.i == i, Step.process == mark).values(process=None))
    except SQLAlchemyError:
        _logger.warning("RUN-%s 步骤 %s 的部署进程标记结算失败，将重试", n, i)
        return False
    bump()
    return True


def _watch_recovered() -> None:
    global _watcher, _next_probe, _proc_watcher
    pw = queue_watch.ProcWatcher()
    with _changed:
        _proc_watcher = pw if pw.enabled else None
    watch_pids: set[int] = set()
    pid_owners: dict[int, set[Key]] = {}
    use_proc_wait = False
    wait_timeout: float | None = None
    seen_gen = -1
    try:
        # 优先使用 kqueue(EVFILT_PROC, NOTE_EXIT) 按存活成员 PID 监听退出；异常确认采用明确上限，耗尽后停查待核实并靠对象事件恢复。
        while True:
            wait_result = queue_watch.WatchResult(False)
            if use_proc_wait and pw.enabled and watch_pids:
                wait_result = pw.wait_pids(watch_pids, wait_timeout)
            esrch_by_key: dict[Key, set[int]] = {}
            with _changed:
                now_mono = time.monotonic()
                if wait_result.waited:
                    failed_pids = wait_result.unobservable | wait_result.missing
                    if wait_result.attached:
                        for key in {k for pid in wait_result.attached for k in pid_owners.get(pid, ())}:
                            rec = _recovered.get(key)
                            if rec is None or rec.parked:
                                continue
                            key_pids = {pid for pid, owners in pid_owners.items() if key in owners}
                            if key_pids and key_pids.issubset(wait_result.attached) and not (key_pids & failed_pids):
                                rec.watch_failures = 0
                                rec.watch_retry_at = 0.0
                    if wait_result.unobservable:
                        affected = {k for pid in wait_result.unobservable for k in pid_owners.get(pid, ())}
                        changed = False
                        for key in affected:
                            rec = _recovered.get(key)
                            if rec is None or rec.parked:
                                continue
                            status_changed, _ = _record_watch_failure_locked(key, rec, now_mono)
                            changed = changed or status_changed
                        if changed:
                            _changed.notify_all()
                    if wait_result.missing:
                        for pid in wait_result.missing:
                            for key in pid_owners.get(pid, ()):
                                esrch_by_key.setdefault(key, set()).add(pid)
                    if wait_result.unobservable and not wait_result.missing and _recovery_gen == seen_gen and not _stopping:
                        remaining_pids = {
                            pid for pid, owners in pid_owners.items()
                            if any((r := _recovered.get(k)) is not None and not r.parked and r.watch_retry_at <= now_mono for k in owners)
                        }
                        remaining_delays = [
                            delay for r in _recovered.values() if not r.parked
                            for ts in (r.watch_retry_at, r.stop_retry_at)
                            if (delay := ts - now_mono) > 0
                        ]
                        if remaining_pids:
                            watch_pids = remaining_pids
                            pid_owners = {
                                pid: {k for k in pid_owners[pid]
                                      if (r := _recovered.get(k)) is not None and not r.parked and r.watch_retry_at <= now_mono}
                                for pid in remaining_pids
                            }
                            wait_timeout = (min(remaining_delays) + 0.002) if remaining_delays else None
                            use_proc_wait = True
                            continue
                        use_proc_wait = False
                        watch_pids = set()
                        pid_owners = {}
                        wait_timeout = None
                        if remaining_delays:
                            _next_probe = now_mono + min(remaining_delays)
                        elif all(r.parked for r in _recovered.values()):
                            _next_probe = 0.0
                if not use_proc_wait:
                    if all(rec.parked for rec in _recovered.values()):
                        while not _stopping and _recovered and _recovery_gen == seen_gen and all(rec.parked for rec in _recovered.values()):
                            _changed.wait()
                    else:
                        while not _stopping and _recovered and _recovery_gen == seen_gen and (delay := _next_probe - time.monotonic()) > 0:
                            _changed.wait(delay)
                if _stopping or not _recovered:
                    _watcher = None
                    return
                seen_gen = _recovery_gen
                snapshot = [(k, rec) for k, rec in _recovered.items() if not rec.parked]
                if not snapshot:
                    use_proc_wait = False
                    watch_pids = set()
                    pid_owners = {}
                    wait_timeout = None
                    continue
            table = groups.Groups()
            found = [(key, rec, *table.status(rec.process)) for key, rec in snapshot]
            with _changed:
                now_mono = time.monotonic()
                found = [item for item in found if _recovered.get(item[0]) is item[1]]
                # 串行发布可能先重放前置步骤；清理旧组后才让本次发布继续。
                release_replay = {req.key[0]: req.key[1] for req in _waiting.values() if req.release}
                # 每轮最多核对并清理一位存活组长。进程读取和信号均在调度锁之外。
                target = next(((k, rec, leader) for k, rec, _, leader in found
                               if leader and not rec.stop_exhausted and rec.stop_retry_at <= now_mono
                               and (rec.exclusive or budget().mode == "enforce")
                               and (rec.cleanup or k in _waiting or release_replay.get(k[0], k[1]) < k[1])),
                              None) if not _stopping else None
            stopped = groups.stop(target[2]) if target and (target[1].exclusive or budget().mode == "enforce") else False
            # SQLite 提交可能等待写锁。完成持久结算后才在调度锁内释放对应占用。
            settled = {key for key, rec, status, _ in found
                       if status == groups.DONE and (not rec.exclusive or _settle_process(key, rec.process))}
            entry_pids: dict[Key, list[int]] = {}
            for key, rec, status, _ in found:
                if key in settled or status not in (groups.LIVE, groups.ORPHANED):
                    continue
                pid_text, _, _ = rec.process.strip().partition(" ")
                if pid_text.isdigit():
                    members = [p.pid for p in table.members.get(int(pid_text), ()) if not p.state.startswith("Z")]
                    if members:
                        entry_pids[key] = members
            with _changed:
                now_mono = time.monotonic()
                changed = False
                retry_delays: list[float] = []
                next_pids: set[int] = set()
                next_owners: dict[int, set[Key]] = defaultdict(set)
                for key, rec, status, _ in found:
                    # 只结算对应的快照，不用旧发现释放重放后登记的新组。
                    if _recovered.get(key) is not rec:
                        continue
                    if key in settled:
                        del _recovered[key]
                        changed = True
                        continue
                    if status == groups.DONE:
                        rec.probe_failures += 1
                        if rec.probe_failures > len(RECOVERY_CONFIRM_DELAYS):
                            rec.parked = True
                            new_status = SETTLE_FAILED
                            _logger.warning("RUN-%s 步骤 %s 旧部署进程组已退出但结算持续失败，已停查待核实", *key)
                        else:
                            new_status = SETTLING
                            retry_delays.append(RECOVERY_CONFIRM_DELAYS[rec.probe_failures - 1])
                        if rec.status != new_status:
                            rec.status = new_status
                            changed = True
                        continue
                    if status not in (groups.LIVE, groups.ORPHANED) or key not in entry_pids:
                        rec.probe_failures += 1
                        if rec.probe_failures > len(RECOVERY_CONFIRM_DELAYS):
                            rec.parked = True
                            new_status = PROBE_FAILED
                            _logger.warning("RUN-%s 步骤 %s 持续无法确认旧部署进程组，已停止周期复查并保留待核实状态", *key)
                        else:
                            new_status = groups.UNKNOWN
                            retry_delays.append(RECOVERY_CONFIRM_DELAYS[rec.probe_failures - 1])
                        if rec.status != new_status:
                            rec.status = new_status
                            changed = True
                        continue
                    # 存活复查成功仅清零进程查询失败计数，绝不清零独立的监听失败计数。
                    rec.probe_failures = 0
                    stop_failed = bool(target and target[0] == key and target[1] is rec and not stopped)
                    if stop_failed:
                        rec.stop_failures += 1
                        if rec.stop_failures > len(RECOVERY_CONFIRM_DELAYS):
                            rec.stop_exhausted = True
                            rec.stop_retry_at = 0.0
                            new_status = STOP_FAILED
                            _logger.warning("RUN-%s 步骤 %s 清理旧部署进程组持续失败，停止重试并等待进程退出或人工处理", *key)
                        else:
                            stop_delay = RECOVERY_CONFIRM_DELAYS[rec.stop_failures - 1]
                            rec.stop_retry_at = now_mono + stop_delay
                            retry_delays.append(stop_delay)
                            new_status = groups.UNKNOWN
                            # 身份或权限校验失败时让其他等待清理的组先得到机会。
                            _recovered[key] = _recovered.pop(key)
                    else:
                        if rec.stop_exhausted:
                            new_status = STOP_FAILED
                        elif rec.stop_failures > 0 and rec.stop_retry_at > now_mono:
                            new_status = groups.UNKNOWN
                        else:
                            new_status = status
                        if rec.stop_retry_at > now_mono:
                            retry_delays.append(rec.stop_retry_at - now_mono)
                    live_pids = set(entry_pids[key])
                    if esrch_by_key.get(key, set()) & live_pids:
                        # 挂载报 ESRCH 但复查仍存活，按独立监听失败累计并退避。
                        status_changed, watch_delay = _record_watch_failure_locked(key, rec, now_mono)
                        if rec.parked:
                            changed = changed or status_changed
                            continue
                        if watch_delay is not None:
                            retry_delays.append(watch_delay)
                    elif not pw.enabled:
                        if rec.watch_retry_at > now_mono:
                            retry_delays.append(rec.watch_retry_at - now_mono)
                        else:
                            status_changed, watch_delay = _record_watch_failure_locked(key, rec, now_mono)
                            if rec.parked:
                                changed = changed or status_changed
                                continue
                            if watch_delay is not None:
                                retry_delays.append(watch_delay)
                    elif rec.watch_retry_at > now_mono:
                        retry_delays.append(rec.watch_retry_at - now_mono)
                    else:
                        for pid in entry_pids[key]:
                            next_pids.add(pid)
                            next_owners[pid].add(key)
                    if rec.status != new_status:
                        rec.status = new_status
                        changed = True
                if changed:
                    _changed.notify_all()
                if _stopping or not _recovered:
                    use_proc_wait = False
                    watch_pids = set()
                    pid_owners = {}
                    wait_timeout = None
                elif _recovery_gen != seen_gen:
                    # 核对期间出现新的等待、清理或唤醒请求，立即重跑一轮不进入等待。
                    use_proc_wait = False
                    watch_pids = set()
                    pid_owners = {}
                    wait_timeout = None
                    _next_probe = 0.0
                elif retry_delays:
                    delay = min(retry_delays)
                    if next_pids and pw.enabled:
                        use_proc_wait = True
                        watch_pids = next_pids
                        pid_owners = dict(next_owners)
                        wait_timeout = delay + 0.002
                    else:
                        use_proc_wait = False
                        watch_pids = set()
                        pid_owners = {}
                        wait_timeout = None
                        _next_probe = now_mono + delay
                elif next_pids and pw.enabled:
                    use_proc_wait = True
                    watch_pids = next_pids
                    pid_owners = dict(next_owners)
                    wait_timeout = None
                else:
                    use_proc_wait = False
                    watch_pids = set()
                    pid_owners = {}
                    wait_timeout = None
                    _next_probe = 0.0
    finally:
        with _changed:
            if _proc_watcher is pw:
                _proc_watcher = None
            _watcher = None
        pw.close()


def _start_watcher() -> None:
    global _watcher
    if _recovered and _watcher is None and not _stopping:
        _watcher = threading.Thread(target=_watch_recovered, name="admission-recover", daemon=True)
        _watcher.start()


def recover() -> set[Key]:
    """在 DBOS 接单前恢复持久责任，进程状态由合并采样保守确认。"""
    if not supported():
        return set()
    # 仅显式强制时为旧版无准入记录的在途部署预留恢复槽。
    enforcing = budget().mode == "enforce"
    found = {}
    with read() as s:
        rows = s.execute(
            select(Run, Step).join(Step, Step.run == Run.n).where(
                Run.project == resource_budget.PROJECT, Step.process.is_not(None),
            )
        )
        for run, step in rows:
            if category(step.spec, run.phase) != "deploy":
                continue
            root = s.get(Step, (run.n, 0))
            entry = root.spec.get("admission", {}).get(str(step.i), {}) if root else {}
            running = run.status == "运行中" and step.state == "running"
            exclusive = _held(entry)
            if exclusive or (running and enforcing):
                found[(run.n, step.i)] = _Recovered(step.process, exclusive, cleanup=not running)
    pw = None
    with _changed:
        for key, rec in found.items():
            if key not in _active:
                _recovered.setdefault(key, rec)
        if _recovered:
            _rearm_recovered_locked()
            _start_watcher()
            pw = _wake_watcher_locked()
        else:
            _changed.notify_all()
    if pw is not None:
        pw.wake()
    return set(found)


def set_stopping(value: bool):
    global _stopping, _next_probe
    with _changed:
        _stopping = value
        watcher = _watcher if value else None
        pw = _proc_watcher
        if value:
            _recovered.clear()
        else:
            _next_probe = 0.0
            _stopped_runs.clear()
        _changed.notify_all()
    if pw is not None:
        pw.wake()
    if watcher is not None:
        watcher.join()


def exclusive(n: int, i: int) -> bool:
    # 由拥有这个步骤槽的线程调用，该线程负责登记和释放。
    return (n, i) in _exclusive


def protected(n: int, i: int, *, cleanup: bool = False) -> bool:
    key = n, i
    pw = None
    with _changed:
        rec = _recovered.get(key)
        if rec and (rec.exclusive or budget().mode == "enforce"):
            if cleanup:
                rec.cleanup = True
                _rearm_recovered_locked({key})
                _start_watcher()
                pw = _wake_watcher_locked()
            ok = True
        else:
            ok = key in _exclusive
    if pw is not None:
        pw.wake()
    return ok


def drain(n: int, i: int, pid: int, mark: str) -> None:
    key = n, i
    if groups.empty(pid) and _settle_process(key, mark):
        return
    with _changed:
        hold = _Recovered(mark, True)
        if not _stopping:
            _recovered[key] = hold
            _start_watcher()
            if pw := _wake_watcher_locked():
                pw.wake()
            _changed.wait_for(lambda: _stopping or _recovered.get(key) is not hold)
        if _stopping:
            raise _Stopping


def wake(project: str | None = None):
    global _wake_gen
    if project is not None and not resource_budget.participates(project):
        return
    with _changed:
        _wake_gen += 1
        if _recovered:
            _rearm_recovered_locked()
            _start_watcher()
            pw = _wake_watcher_locked()
        else:
            pw = _proc_watcher
            _changed.notify_all()
    if pw is not None:
        pw.wake()


def _reason(req: Request, cfg: Budget, sample: Sample, at: int) -> str:
    """先筛出本通道可运行的候选，再在同优先级项目间轮转。排他步骤须先排空重型槽。"""
    lane = req.lane
    used = [x for x in _active.values() if x.lane == lane]
    recovering = lane == "heavy" and any(k != req.key for k in _recovered)
    limit = cfg.light if lane == "light" else cfg.heavy
    if sample.pressure != "正常":
        limit = 1
    if recovering or (lane == "heavy" and any(x.kind == "deploy" for x in used)):
        return "部署排他"

    def blocked(x):
        # 部署、退回不能在变更现网后因采样失败卡住；仍须单独占用整个重型通道。
        if lane == "light" or (x.release and x.kind == "deploy"):
            return ""
        if sample.pressure not in ("正常", "未知"):
            return sample.pressure
        if x.docker and sample.docker is False and not x.release:
            return "Docker 不可用"
        return ""

    if reason := blocked(req):
        return reason

    def rank(x):
        aged = at - x.since >= AGE_MS
        priority = 0 if x.release and x.kind == "deploy" else 1 if aged else 2 + int(x.trial)
        return priority, _turns[lane].get(x.project, 0), x.since, x.key

    first = min((x for x in _waiting.values() if x.lane == lane and not blocked(x)), key=rank)
    if first.kind == "deploy" and used:
        return "等待排他"
    if len(used) >= limit:
        return "重型槽已满" if lane == "heavy" else "轻型槽已满"
    if lane == "heavy" and used and sample.docker is not True and (req.docker or any(x.docker for x in used)):
        return "Docker 状态不明"
    return "" if first == req else "优先级与项目轮转"


def _save(s, key: Key, record: dict):
    # 不能改动 run 步骤的定义，发布门禁会逐字段比对。并行组在同一个写锁内合并。
    n, i = key
    root = s.get(Step, (n, 0))
    root.spec = root.spec | {"admission": root.spec.get("admission", {}) | {str(i): record}}


def _pending(req: Request, decision: dict) -> bool:
    with tx() as s:
        if s.get(Run, req.key[0]).status != "运行中":
            return False
        _save(s, req.key, decision)
    bump()
    return True


def _request(n: int, i: int, recovered: _Recovered | None) -> Request | None:
    with read() as s:
        run, step = s.get(Run, n), s.get(Step, (n, i))
        if run.status != "运行中" or step.state == "skipped" or (not run.release and step.state in ("pass", "fail")):
            return None
        record = s.get(Step, (n, 0)).spec.get("admission", {}).get(str(i), {})
        resuming = record.get("state") == "waiting"
        since = record["since"] if resuming else now()
        kind = category(step.spec, run.phase)
        replay = step.process if kind == "deploy" and step.state == "running" else None
        inherited = kind == "deploy" and step.state == "running" and (_held(record) or bool(recovered and recovered.exclusive))
        return Request((n, i), run.project, kind, kind == "docker" or docker_required(step.spec),
                       run.trial, since, run.release is not None, record["reason"] if resuming else "",
                       replay, inherited)


def _needs_host_recheck(reason: str, sample: Sample, capacity_tightened: bool = False) -> bool:
    """仅实际因主机资源压力、Docker 不可用或采样非正常收紧容量阻断时按全局采样周期复查；正常容量已满、普通排队与排他只靠事件唤醒。"""
    if not reason:
        return False
    if capacity_tightened:
        return True
    return reason == sample.pressure or reason in _HOST_RECHECK_REASONS


def _host_recheck_delay() -> float:
    remaining = sampler._next - time.monotonic()
    return max(0.05, remaining) if remaining > 0 else float(INTERVAL)


def _recheck(reason: str, sample: Sample, capacity_tightened: bool = False) -> str:
    if reason == sample.pressure:
        return f"连续两次低压，每 {INTERVAL} 秒复查"
    if reason in ("Docker 不可用", "Docker 状态不明"):
        return f"Docker 恢复，每 {INTERVAL} 秒复查"
    if capacity_tightened:
        return f"采样恢复后放行，每 {INTERVAL} 秒复查"
    return "槽位释放、取消或配置变化时唤醒"


def _acquire(req: Request, replay_checked: bool) -> dict | None:
    global _turn
    last = req.previous_reason
    last_recheck = ""
    seen_wake_gen = _wake_gen
    rechecking_host = False
    while True:
        cfg = budget()
        background = (cfg.mode == "shadow" or req.lane == "light") and not rechecking_host
        sample = Sample() if cfg.mode == "off" else sampler.sample(background=background)
        pw_to_wake = None
        with _changed:
            # 采样期间可能已取消或切换模式。不持有平台写锁等槽，也不持有调度锁探测主机。
            if _stopping:
                raise _Stopping
            if cfg != budget():
                continue
            at = now()
            if req.replay and not replay_checked and (req.inherited or cfg.mode == "enforce"):
                _recovered.setdefault(req.key, _Recovered(req.replay, req.inherited))
                _rearm_recovered_locked({req.key})
                _start_watcher()
                pw_to_wake = _wake_watcher_locked()
                replay_checked = True
            own = _recovered.get(req.key)
            if own and not own.exclusive and cfg.mode != "enforce":
                own = None
            recovery = None
            if req.lane == "heavy":
                recovery = next((rec for k, rec in _recovered.items() if k != req.key and rec.exclusive), None)
            turn = min((x.key for x in _waiting.values() if x.inherited and x.key not in _recovered),
                       default=req.key) if req.lane == "heavy" else req.key
            if own:
                reason, wait = "等待旧部署进程组", True
            elif req.lane == "heavy" and (recovery or _exclusive or turn != req.key):
                reason, wait = "部署排他", True
            elif req.inherited:
                wait = any(x.lane == "heavy" for x in _active.values())
                reason = "等待排他" if wait else ""
            else:
                reason = "" if cfg.mode == "off" else _reason(req, cfg, sample, at)
                wait = bool(reason and cfg.mode == "enforce")
            active_used = {k for k, x in _active.items() if x.lane == req.lane}
            used = set(active_used)
            if req.lane == "heavy":
                used.update(k for k in _recovered if k != req.key)
            configured = getattr(cfg, req.lane)
            capacity_tightened = (
                cfg.mode == "enforce"
                and sample.pressure != "正常"
                and len(active_used) < configured
                and reason in ("重型槽已满", "轻型槽已满")
            )
            hold = req.inherited or (not wait and req.kind == "deploy" and cfg.mode == "enforce")
            recheck = _recheck(reason, sample, capacity_tightened) if reason else "已放行"
            if reason == "部署排他" and cfg.mode != "off" and recovery is None:
                recovery = next(iter(_recovered.values()), None)
            if probed := own or recovery:
                recheck = _recovered_recheck(probed)
            decision = {"mode": cfg.mode, "category": req.kind, "state": "waiting" if wait else "admitted",
                        "since": req.since, "wait_ms": max(0, at - req.since), "reason": reason or last or "可运行",
                        "recheck": recheck, "before": asdict(sample), "exclusive": hold,
                        "capacity": configured, "used": len(used)}
            if not wait:
                _waiting.pop(req.key)
                _active[req.key] = req
                if hold:
                    _exclusive.add(req.key)
                if replay_checked and (req.inherited or cfg.mode == "enforce"):
                    decision["group_checked"] = True
                if cfg.mode != "enforce" and (rec := _recovered.get(req.key)) and not rec.exclusive:
                    del _recovered[req.key]  # 此次重放将沿用旧执行器的清理路径
                if cfg.mode == "enforce":
                    _turn += 1
                    _turns[req.lane][req.project] = _turn
                _changed.notify_all()
                return decision if cfg.mode != "off" or last or hold else {}
            if pw_to_wake is not None:
                pw_to_wake.wake()
                pw_to_wake = None
            host_recheck = cfg.mode == "enforce" and _needs_host_recheck(reason, sample, capacity_tightened)
            if reason == last and recheck == last_recheck:
                need_status_check = _wake_gen != seen_wake_gen or req.key[0] in _stopped_runs
                seen_wake_gen = _wake_gen
                if not need_status_check:
                    # 仅 enforce 下因主机压力、Docker 不可用或采样收紧容量阻断时对齐全局采样周期；正常容量已满与排他只等事件唤醒。
                    rechecking_host = host_recheck
                    timeout = _host_recheck_delay() if host_recheck else None
                    _changed.wait(timeout)
                    continue
        if pw_to_wake is not None:
            pw_to_wake.wake()
        if reason == last and recheck == last_recheck:
            # 收到外部唤醒或停机标记后在调度锁外复核 Run 状态，避免锁嵌套。
            with read() as s:
                if s.get(Run, req.key[0]).status != "运行中":
                    return None
            with _changed:
                if _stopping:
                    raise _Stopping
                if _wake_gen == seen_wake_gen:
                    rechecking_host = host_recheck
                    timeout = _host_recheck_delay() if host_recheck else None
                    _changed.wait(timeout)
            continue
        # 等待记录写入不能占住调度锁。写完重新判定，避免错过释放或取消唤醒。
        if not _pending(req, decision):
            return None
        last, last_recheck = reason, recheck
        seen_wake_gen = _wake_gen
        rechecking_host = False


@contextmanager
def slot(n: int, i: int):
    if not supported():
        yield {}
        return
    # 在争用调度锁、读取策略、分类和采样之前分流。其他项目直接走原执行入口。
    with read() as s:
        project = s.get(Run, n).project
    if not resource_budget.participates(project):
        yield {}
        return
    key = n, i
    pw = None
    with _changed:
        _changed.wait_for(lambda: _stopping or (key not in _waiting and key not in _active))
        if _stopping:
            raise _Stopping
        rec = _recovered.get(key)
        req = _request(n, i, rec)
        if req:
            _waiting[key] = req
            # 同步骤重放或同发布前置步骤重放出现等待时，立即唤醒旧组监听执行清理。
            affected = {k for k in _recovered if k == key or (req.release and k[0] == key[0] and key[1] < k[1])}
            if affected:
                _rearm_recovered_locked(affected)
                _start_watcher()
                pw = _wake_watcher_locked()
    if pw is not None:
        pw.wake()
    if req is None:
        yield None
        return
    try:
        yield _acquire(req, rec is not None)
    finally:
        with _changed:
            _waiting.pop(key, None)
            _active.pop(key, None)
            _exclusive.discard(key)
            _changed.notify_all()


def record(s, n: int, i: int, decision: dict) -> None:
    if decision:
        _save(s, (n, i), decision)


def completed(decision: dict):
    if decision and decision["mode"] != "off" and (cfg := budget()).mode != "off":
        background = decision["mode"] == "shadow" or cfg.mode == "shadow" or decision.get("category") == "light"
        decision["after"] = asdict(sampler.sample(background=background))


def stopped(run: Run, steps: list[Step]) -> None:
    """取消或异常终止与等待记录同事务结算，避免终态还显示在排队。"""
    global _wake_gen
    if not resource_budget.participates(run.project):
        return
    at = run.finished_at
    root = next((x for x in steps if x.i == 0), None)
    records = root.spec.get("admission", {}) if root else {}
    changed = {i: d | {"state": "stopped", "wait_ms": max(0, at - d["since"]), "recheck": "已结束"}
               for i, d in records.items() if d["state"] == "waiting"}
    if changed:
        root.spec = root.spec | {"admission": records | changed}
    with _changed:
        if len(_stopped_runs) >= 256:
            _stopped_runs.clear()
        _stopped_runs.add(run.n)
        _wake_gen += 1
        _changed.notify_all()


def summary(r: Run, steps: list[Step], queue: dict | None = None) -> dict:
    """优先展示正在等槽的步骤；结束后展示等待最长的非辅助步骤。"""
    if not resource_budget.participates(r.project):
        return {}
    records = steps[0].spec.get("admission") if steps else None
    if not records:
        if queue and (cfg := budget()).mode != "off":
            return {"resource": {"mode": cfg.mode, "category": category(steps[0].spec, r.phase), "index": 0,
                                 "state": "waiting", "wait_ms": max(0, now() - queue["since"]),
                                 "reason": "等待流水线名额", "recheck": "名额释放或调度唤醒"}}
        return {}

    def rank(x):
        d = records[str(x.i)]
        return (d["state"] in ("waiting", "stopped"), x.state == "running", x.state == "fail",
                x.spec["do"] not in ("checkout", "collect"), d["wait_ms"], x.i)

    x = max((x for x in steps if str(x.i) in records), key=rank)
    d = records[str(x.i)]
    item = {k: d[k] for k in ("mode", "category", "state", "reason", "wait_ms", "recheck")}
    item["index"] = x.i
    if x.state == "running" and (rec := _recovered.get((r.n, x.i))):
        item["recheck"] = _recovered_recheck(rec)
    if item["state"] == "waiting":
        item["wait_ms"] = max(0, (r.finished_at or now()) - d["since"])
        if r.status != "运行中":
            item.update(state="stopped", recheck="已结束")
    out = {"resource": item}
    if item["state"] == "waiting":
        out["step"] = f"等资源（{x.name[:30]}）"
    return out
