"""单服务验证调度。Run 和第 0 步是持久队列，获得名额后才交给 DBOS 执行。"""
import logging
import os
import signal
import subprocess
import threading
import time
from collections import Counter
from typing import Annotated

from dbos import DBOS, SetWorkflowID
from pydantic import BaseModel, Field, ValidationError
from sqlalchemy import select

from . import pipeline_engine, queue_watch, resource_budget, step_admission
from .config import DATA, Refused
from .core import Actor, command, get
from .db import Project, Run, Step, bump, now, read, tx
from .resource_budget import AGE_MS, Budget, category

READY = pipeline_engine.READY
DEFAULT_PROJECT = 2
_PATH = DATA / "queue-limits.json"
_changed = threading.Event()
_explicit_wake = threading.Event()
_stopping = threading.Event()
_thread: threading.Thread | None = None
# 仅覆盖从 DBOS 接单到第 0 步落库的窗口。重启时从工作流所属队列恢复。
_starting: set[int] = set()
_last_turn: dict[str, int] = {}
_watch = queue_watch.QueueWatchState()


Limit = Annotated[int, Field(ge=1, le=8, strict=True)]


class Limits(BaseModel):
    total: Limit = 4
    projects: dict[str, Limit] = Field(default_factory=dict)


def limits(*, repair: bool = False) -> Limits:
    try:
        return Limits.model_validate_json(_PATH.read_bytes(), strict=True)
    except FileNotFoundError:
        return Limits()
    except (ValidationError, OSError) as e:
        if repair and isinstance(e, ValidationError):
            return Limits()
        raise Refused(f"无法读取验证并发配置，请检查 {_PATH}") from e


def _active(s):
    return s.execute(select(Run, Step.state).join(Step, Step.run == Run.n).where(
        Run.status == "运行中", Run.release.is_(None), Step.i == 0,
    ).order_by(Run.trial, Run.n)).all()


def _waiting(rows, s, policy):
    # 先列已获名额、即将开始的运行，再按正式/集成优先，同级按入队序号。
    reserved = _starting.copy()
    pending = sorted((r for r, state in rows if state == "pending"), key=lambda r: r.n not in reserved)
    if policy.mode != "enforce":
        return pending
    # 只在参与方原有的位置间交换，保留已获名额与其他项目的位置，也不读取其他项目的计划。
    eligible = {r.n: r for r in pending if r.n not in reserved and resource_budget.participates(r.project)}
    if len(eligible) < 2:
        return pending
    plans = s.execute(select(Step.run, Step.spec).where(Step.run.in_(list(eligible)), Step.i > 0))
    heavy = {n for n, spec in plans if category(spec, None) != "light"}
    turns = _last_turn.copy()
    at = now()

    def rank(r):
        aged = at - r.started_at >= AGE_MS
        return (0 if aged else 1 + int(r.trial), not aged and r.n in heavy, turns.get(r.project, 0), r.n)

    ordered = iter(sorted(eligible.values(), key=rank))
    return [next(ordered) if r.n in eligible else r for r in pending]


def _positions(rows, s, policy) -> dict[int, dict]:
    counts = Counter()
    result = {}
    for r in _waiting(rows, s, policy):
        counts[r.project] += 1
        result[r.n] = {"position": counts[r.project], "since": r.started_at}
    return result


def positions(s) -> dict[int, dict]:
    return _positions(_active(s), s, resource_budget.budget())


@command
def queue_status(actor: Actor) -> dict:
    with read() as s:
        cfg, rows = limits(), _active(s)
        projects = {p: cfg.projects.get(p, DEFAULT_PROJECT) for p in s.scalars(select(Project.id).order_by(Project.id))}
        policy = resource_budget.budget()
        waiting = _positions(rows, s, policy)
        items = {r.n: {"run": f"RUN-{r.n}", "project": r.project, "task": r.task,
                       "kind": "试跑" if r.trial else r.phase or "正式"} for r, _ in rows}
        return {"total": cfg.total, "default": DEFAULT_PROJECT, "projects": projects, "budget": policy.model_dump(),
                "执行中": [item for n, item in items.items() if n not in waiting],
                "排队中": [items[n] | q for n, q in waiting.items()]}


@command
def queue_config(actor: Actor, total: Limit | None = None, project: str | None = None,
                 limit: Limit | None = None, budget: Budget | None = None) -> dict:
    if actor.kind != "agent":
        raise Refused("仅主会话可设置验证并发")
    if budget is not None:
        if any(x is not None for x in (total, project, limit)):
            raise Refused("步骤资源策略与流水线并发上限请分开设置")
        with tx():
            resource_budget.configure(budget)
            _last_turn.clear()
        step_admission.wake()
        wake()
        bump()
        return queue_status(actor)
    if (project is None) != (limit is None) or (total is None and limit is None):
        raise Refused("请指定 --total 或同时指定 --project 和 --limit")
    with tx() as s:
        cfg = limits(repair=True)
        if total is not None:
            cfg.total = total
        if project is not None and limit is not None:
            get(s, Project, project, "项目")
            cfg.projects[project] = limit
        tmp = _PATH.with_suffix(".tmp")
        tmp.write_text(cfg.model_dump_json() + "\n")
        tmp.replace(_PATH)
    wake()
    bump()
    return queue_status(actor)


def wake() -> None:
    _explicit_wake.set()
    _changed.set()


def _matches_git(command: str, expected: str) -> bool:
    executable, _, args = command.partition(" ")
    return executable.rsplit("/", 1)[-1] == "git" and "git " + args == expected


def _wait_exit(pid: int, started: str) -> None:
    for _ in range(100):
        state = subprocess.run(["ps", "-o", "stat=,lstart=", "-p", str(pid)],
                               capture_output=True, text=True).stdout.split()
        if not state or state[0].startswith("Z") or state[1:] != started.split():
            return
        time.sleep(0.02)
    raise Refused(f"检出进程 {pid} 仍未退出")


def _legacy_checkout(expected: str) -> None:
    """旧版未登记 PID，也没有独立进程组。只处理命令完全匹配的 Git 及其子进程。"""
    from .pipeline import born

    processes = subprocess.run(["ps", "-Aww", "-o", "pid=,ppid=,lstart=,command="],
                               check=True, capture_output=True, text=True, errors="replace")
    children = {}
    roots = []
    for line in processes.stdout.splitlines():
        parts = line.split(None, 7)
        if len(parts) != 8 or not parts[0].isdigit() or not parts[1].isdigit():
            continue
        pid, parent = map(int, parts[:2])
        started = " ".join(parts[2:7])
        children.setdefault(parent, []).append((pid, started))
        if _matches_git(parts[7], expected):
            roots.append((pid, started))

    def stop(pid, started):
        if " ".join(born(pid).split()) != started:
            return
        for child in children.get(pid, []):
            stop(*child)
        try:
            if " ".join(born(pid).split()) == started:
                os.kill(pid, signal.SIGKILL)
        except ProcessLookupError:
            pass

    for root in roots:
        stop(*root)
        _wait_exit(*root)


def _stop_checkout(r: Run, mark: str | None) -> None:
    """只结束本次检出的独立会话。即使 PID 被复用，也不能误杀其他命令。"""
    from .pipeline import born, checkout_command

    expected = " ".join(checkout_command(r))
    if not mark:
        _legacy_checkout(expected)
        return
    pid_text, _, started = mark.partition(" ")
    if not pid_text.isdigit() or not started:
        return
    pid = int(pid_text)
    cmd = subprocess.run(["ps", "-ww", "-o", "command=", "-p", pid_text],
                         text=True, capture_output=True).stdout.strip()
    if not _matches_git(cmd, expected) or born(pid) != started:
        return
    try:
        if os.getpgid(pid) != pid:
            return
        os.killpg(pid, signal.SIGKILL)
    except ProcessLookupError:
        return
    _wait_exit(pid, started)


def recover_checkouts() -> None:
    """在 DBOS 启动恢复之前处理上次的检出，以及终态落库后尚未删除的运行目录。"""
    from .pipeline import clean_run, run_dir

    with read() as s:
        for rd in (DATA / "runs").glob("RUN-*"):
            suffix = rd.name[4:]
            if not suffix.isdigit() or rd.is_symlink() or rd != run_dir(int(suffix)):
                continue
            r = s.get(Run, int(suffix))
            if not r or r.release:
                continue
            step = s.get(Step, (r.n, 0))
            if not step or step.spec.get("do") != "checkout":
                continue
            if step.state == "running" or (step.state == "skipped" and step.attempts):
                _stop_checkout(r, step.process)
            if r.status != "运行中":
                try:
                    clean_run(r.n, r.project)
                except (OSError, Refused, subprocess.TimeoutExpired):
                    logging.exception("清理 RUN-%s 残留失败，下次启动重试", r.n)


def _admit(s, n: int, status) -> None:
    from .pipeline import verify

    key = f"RUN-{n}"
    if status is None:
        kinds = [x.spec["do"] for x in s.scalars(select(Step).where(Step.run == n).order_by(Step.i))]
        with SetWorkflowID(key):
            DBOS.enqueue_workflow(READY, verify, n, kinds)
    elif status.queue_name == "verify":
        # 旧队列没有消费者。沿用原工作流及步骤日志，只有调度器能将它移入执行队列。
        DBOS.resume_workflow(key, queue_name=READY)
    DBOS.wake_queue(READY)


def _fill(s, rows, workflows) -> None:
    used = Counter(r.project for r, state in rows if state != "pending" or r.n in _starting)
    starting = {r.project for r, _ in rows if r.n in _starting}
    cfg = limits()
    policy = resource_budget.budget()
    for r in _waiting(rows, s, policy):
        if used.total() >= cfg.total:
            break
        # 同项目先等前一项的第 0 步落库，避免同批工作流被并行线程逆序启动。
        if r.project in starting or used[r.project] >= cfg.projects.get(r.project, DEFAULT_PROJECT):
            continue
        _admit(s, r.n, workflows.get(f"RUN-{r.n}"))
        if policy.mode == "enforce" and resource_budget.participates(r.project):
            _last_turn[r.project] = max(_last_turn.values(), default=0) + 1
        _starting.add(r.n)
        starting.add(r.project)
        used[r.project] += 1


def _schedule() -> float | None:
    from .pipeline import _finish

    if _explicit_wake.is_set():
        _explicit_wake.clear()
        _watch.clear_stalled()
    if pipeline_engine.consume_launch_reconcile():
        _watch.mark_boot_reconcile()
    _watch.record_exited(pipeline_engine.drain_exited_workflows())
    _watch.record_terminal(pipeline_engine.drain_terminal_workflows())
    with read() as s:
        rows = _active(s)
    if not rows:
        _starting.clear()
        _watch.clear_idle()
        return pipeline_engine.poll_idle()
    _watch.prune(rows, _starting)
    active_wfs = pipeline_engine.active_workflows()
    cfg = limits()
    if not _watch.needs_reconcile(rows, _starting, active_wfs, cfg.total, cfg.projects, DEFAULT_PROJECT):
        return None
    # 在平台写锁外确保引擎已启动，避免 DBOS 初始化阻塞其他事务。
    with pipeline_engine.use():
        # 若刚刚由本次 use() 首次启动引擎，顺带消耗启动核对标记。
        pipeline_engine.consume_launch_reconcile()
        # 与新增、取消、步骤落库和配置更新共用平台写锁。名额按运行计，跨步骤保留。
        with tx() as s:
            rows = _active(s)
            if not rows:
                _starting.clear()
                _watch.clear_idle()
                return 0.0
            ids = [f"RUN-{r.n}" for r, _ in rows]
            workflows = {w.workflow_id: w for w in DBOS.list_workflows(
                workflow_ids=ids, load_input=False, load_output=False,
            )}
            # 未入队、恢复中、挂起等均不能当作失败。仅处理 DBOS 明确终止而业务库未结算的运行。
            ended = {}
            reserved = set()
            for r, state in rows:
                wf = workflows.get(f"RUN-{r.n}")
                if wf and wf.status in ("ERROR", "CANCELLED", "MAX_RECOVERY_ATTEMPTS_EXCEEDED", "SUCCESS"):
                    ended[r.n] = wf.status
                elif state != "pending":
                    if not wf or wf.queue_name == "verify":
                        _admit(s, r.n, wf)
                elif wf and wf.queue_name == READY:
                    reserved.add(r.n)
            _starting.clear()
            _starting.update(reserved)
            _watch.mark_reconciled(
                rows, ended, pipeline_engine.active_workflows(),
                terminal_hook_active=pipeline_engine.has_terminal_hook(),
            )
            if not ended:
                _fill(s, rows, workflows)
                wait_s, stalled = _watch.next_wait()
                if stalled:
                    logging.warning(
                        "验证运行 %s 未收到 DBOS 终态信号且短确认已达上限，保留待核实状态并停止周期复查（取消、事件或重启可恢复）",
                        sorted(stalled),
                    )
                return wait_s
    # 结算可能清理 Git 工作目录，不持写锁等待。结算完成后重新计算名额。
    for n, status in ended.items():
        _finish(n, False, status)
    wake()
    return 0.0


def _dispatch() -> None:
    wait: float | None = None
    while True:
        # 稳态与排队期间无限期等待事件唤醒；仅在工作流异常离开或引擎等待空闲回收时按需短复查。
        _changed.wait(timeout=wait)
        _changed.clear()
        if _stopping.is_set():
            return
        try:
            wait = _schedule()
        except Exception:
            logging.exception("验证调度失败，保留排队记录并重试")
            _stopping.wait(2)
            wake()
            wait = 1.0


def start() -> None:
    global _thread
    _starting.clear()
    _watch.reset(boot=True)
    _stopping.clear()
    _explicit_wake.clear()
    _changed.clear()
    _thread = threading.Thread(target=_dispatch, name="verify-scheduler", daemon=True)
    _thread.start()
    wake()


def stop() -> None:
    _stopping.set()
    wake()
    if _thread:
        _thread.join()
