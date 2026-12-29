"""单服务进程共享的步骤槽。排他部署的决定与进程标记一起用于重启恢复。"""
import logging
import threading
import time
from collections import defaultdict
from contextlib import contextmanager
from dataclasses import asdict, dataclass

from sqlalchemy import select, update
from sqlalchemy.exc import SQLAlchemyError

from . import resource_budget
from . import step_admission_process as groups
from .db import Run, Step, bump, now, read, tx
from .host_budget import INTERVAL, Sample, sampler
from .resource_budget import AGE_MS, Budget, budget, category, docker_required, supported

_changed = threading.Condition()
Key = tuple[int, int]
RECOVERY_INTERVAL = 1.0
SETTLING = "旧部署进程组已退出，等待结算"
_logger = logging.getLogger(__name__)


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


_waiting: dict[Key, Request] = {}
_active: dict[Key, Request] = {}
_exclusive: set[Key] = set()
_recovered: dict[Key, _Recovered] = {}
_watcher: threading.Thread | None = None
_next_probe = 0.0
_turns = defaultdict(dict)
_turn = 0
_stopping = False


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
    global _watcher, _next_probe
    # 只在有待确认的组时读一次进程表，共享所有结果。调度唤醒不推进采样时钟。
    while True:
        with _changed:
            while not _stopping and _recovered and (delay := _next_probe - time.monotonic()) > 0:
                _changed.wait(delay)
            if _stopping or not _recovered:
                _watcher = None
                return
            snapshot = list(_recovered.items())
        table = groups.Groups()
        found = [(key, rec, *table.status(rec.process)) for key, rec in snapshot]
        with _changed:
            found = [item for item in found if _recovered.get(item[0]) is item[1]]
            # 串行发布可能先重放前置步骤；清理旧组后才让本次发布继续。
            release_replay = {req.key[0]: req.key[1] for req in _waiting.values() if req.release}
            # 每轮最多核对并清理一位存活组长。进程读取和信号均在调度锁之外。
            target = next(((k, rec, leader) for k, rec, _, leader in found
                           if leader and (rec.exclusive or budget().mode == "enforce")
                           and (rec.cleanup or k in _waiting or release_replay.get(k[0], k[1]) < k[1])),
                          None) if not _stopping else None
        stopped = groups.stop(target[2]) if target and (target[1].exclusive or budget().mode == "enforce") else False
        # SQLite 提交可能等待写锁。完成持久结算后才在调度锁内释放对应占用。
        settled = {key for key, rec, status, _ in found
                   if status == groups.DONE and (not rec.exclusive or _settle_process(key, rec.process))}
        with _changed:
            _next_probe = time.monotonic() + RECOVERY_INTERVAL
            changed = False
            for key, rec, status, _ in found:
                # 只结算对应的快照，不用旧发现释放重放后登记的新组。
                if _recovered.get(key) is not rec:
                    continue
                if key in settled:
                    del _recovered[key]
                    changed = True
                else:
                    status = SETTLING if status == groups.DONE else status
                    if rec.status != status:
                        rec.status = status
                        changed = True
            if target and not stopped and _recovered.get(target[0]) is target[1]:
                target[1].status = groups.UNKNOWN
                # 身份或权限校验失败时让其他等待清理的组先得到机会。
                _recovered[target[0]] = _recovered.pop(target[0])
                changed = True
            if changed:
                _changed.notify_all()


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
    with _changed:
        for key, rec in found.items():
            if key not in _active:
                _recovered.setdefault(key, rec)
        _start_watcher()
        _changed.notify_all()
    return set(found)


def set_stopping(value: bool):
    global _stopping, _next_probe
    with _changed:
        _stopping = value
        watcher = _watcher if value else None
        if value:
            _recovered.clear()
        else:
            _next_probe = 0.0
        _changed.notify_all()
    if watcher is not None:
        watcher.join()


def exclusive(n: int, i: int) -> bool:
    # 由拥有这个步骤槽的线程调用，该线程负责登记和释放。
    return (n, i) in _exclusive


def protected(n: int, i: int, *, cleanup: bool = False) -> bool:
    key = n, i
    # 取消事务可能持有数据库写锁，按当前对象登记清理请求。
    rec = _recovered.get(key)
    if rec and (rec.exclusive or budget().mode == "enforce"):
        if cleanup:
            rec.cleanup = True
        return True
    return key in _exclusive


def drain(n: int, i: int, pid: int, mark: str) -> None:
    key = n, i
    if groups.empty(pid) and _settle_process(key, mark):
        return
    with _changed:
        hold = _Recovered(mark, True)
        if not _stopping:
            _recovered[key] = hold
            _start_watcher()
            _changed.wait_for(lambda: _stopping or _recovered.get(key) is not hold)
        if _stopping:
            raise _Stopping


def wake(project: str | None = None):
    if project is not None and not resource_budget.participates(project):
        return
    with _changed:
        _changed.notify_all()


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


def _recheck(reason: str, sample: Sample) -> str:
    if reason == sample.pressure:
        return f"连续两次低压，每 {INTERVAL} 秒复查"
    if reason == "Docker 不可用":
        return f"Docker 恢复，每 {INTERVAL} 秒复查"
    return f"释放或配置变化，最长 {INTERVAL} 秒"


def _acquire(req: Request, replay_checked: bool) -> dict | None:
    global _turn
    last = req.previous_reason
    last_recheck = ""
    while True:
        cfg = budget()
        sample = Sample() if cfg.mode == "off" else sampler.sample(background=cfg.mode == "shadow" or req.lane == "light")
        with _changed:
            # 采样期间可能已取消或切换模式。不持有平台写锁等槽，也不持有调度锁探测主机。
            if _stopping:
                raise _Stopping
            if cfg != budget():
                continue
            at = now()
            if req.replay and not replay_checked and (req.inherited or cfg.mode == "enforce"):
                _recovered.setdefault(req.key, _Recovered(req.replay, req.inherited))
                _start_watcher()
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
            used = {k for k, x in _active.items() if x.lane == req.lane}
            if req.lane == "heavy":
                used.update(k for k in _recovered if k != req.key)
            hold = req.inherited or (not wait and req.kind == "deploy" and cfg.mode == "enforce")
            recheck = _recheck(reason, sample) if reason else "已放行"
            if reason == "部署排他" and cfg.mode != "off" and recovery is None:
                recovery = next(iter(_recovered.values()), None)
            if probed := own or recovery:
                recheck = f"{probed.status}（每 {RECOVERY_INTERVAL:g} 秒复查）"
            decision = {"mode": cfg.mode, "category": req.kind, "state": "waiting" if wait else "admitted",
                        "since": req.since, "wait_ms": max(0, at - req.since), "reason": reason or last or "可运行",
                        "recheck": recheck, "before": asdict(sample), "exclusive": hold,
                        "capacity": getattr(cfg, req.lane), "used": len(used)}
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
            if reason == last and recheck == last_recheck:
                with read() as s:
                    if s.get(Run, req.key[0]).status != "运行中":
                        return None
                _changed.wait(INTERVAL)
                continue
        # 等待记录写入不能占住调度锁。写完重新判定，避免错过释放或取消唤醒。
        if not _pending(req, decision):
            return None
        last, last_recheck = reason, recheck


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
    with _changed:
        _changed.wait_for(lambda: _stopping or (key not in _waiting and key not in _active))
        if _stopping:
            raise _Stopping
        rec = _recovered.get(key)
        req = _request(n, i, rec)
        if req:
            _waiting[key] = req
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
    if not resource_budget.participates(run.project):
        return
    at = run.finished_at
    root = next((x for x in steps if x.i == 0), None)
    records = root.spec.get("admission", {}) if root else {}
    changed = {i: d | {"state": "stopped", "wait_ms": max(0, at - d["since"]), "recheck": "已结束"}
               for i, d in records.items() if d["state"] == "waiting"}
    if changed:
        root.spec = root.spec | {"admission": records | changed}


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
        item["recheck"] = f"{rec.status}（每 {RECOVERY_INTERVAL:g} 秒复查）"
    if item["state"] == "waiting":
        item["wait_ms"] = max(0, (r.finished_at or now()) - d["since"])
        if r.status != "运行中":
            item.update(state="stopped", recheck="已结束")
    out = {"resource": item}
    if item["state"] == "waiting":
        out["step"] = f"等资源（{x.name[:30]}）"
    return out
