"""存量预览与指定任务回收。自动计划也走相同的执行前核对。"""
import re
import threading
from dataclasses import dataclass

from pydantic import StrictBool
from sqlalchemy import func, select

from . import db, lease
from . import storage_cleanup_fs as fs
from .config import Refused
from .core import CLOSED, Actor, command, get, require_manager
from .db import Dispatch, Integration, Project, Run, Task

# 仅串行化回收，不在扫描目录或调用 Git 时占用平台写锁。
_cleanup_lock = threading.Lock()


@dataclass(frozen=True)
class Snapshot:
    project: str
    task: str
    commit: str
    integration: int | None
    merged: str | None
    merged_at: int | None
    workers: tuple[int, ...]
    blocked: str | None


def _snapshot(s, project, task):
    from .integration import ACTIVE_INT, LANDED

    t = get(s, Task, task, "任务")
    if t.project != project or not re.fullmatch(r"[\w-]+-[0-9]+", task):
        raise Refused("任务编号或所属项目不符")
    delivery = t.delivery or {}
    dispatches = s.execute(select(Dispatch.n, Dispatch.state).where(Dispatch.task == task).order_by(Dispatch.n)).all()
    members = func.json_each(Integration.tasks).table_valued("value")
    includes = select(members.c.value).where(members.c.value == task).exists()
    match = select(Integration).where(Integration.project == project, includes)
    # “主线已包含”只记录发现时间，不能用于推算回收期限。
    item = s.scalar(match.where(
        Integration.status == LANDED, Integration.merged_at > 0, Integration.base_commit != Integration.commit,
    ).order_by(Integration.merged_at.desc(), Integration.n.desc()).limit(1))
    blocked = None
    if t.status not in CLOSED:
        blocked = f"任务状态为 {t.status}，未关闭"
    elif not item or delivery.get("merged") is not True:
        blocked = "未合入或缺少真实合入时间"
    elif delivery.get("branch", f"ap/{task}") != f"ap/{task}":
        blocked = "任务分支与交付记录不一致"
    elif any(state != "finished" for _, state in dispatches):
        blocked = "有在途派工"
    elif s.scalar(select(Run.n).where(Run.task == task, Run.status == "运行中")):
        blocked = "有在途测试"
    elif s.scalar(match.where(Integration.status.in_(ACTIVE_INT))):
        blocked = "有在途集成"
    return Snapshot(project, task, delivery.get("commit"), item and item.n, item and item.commit,
                    item and item.merged_at, tuple(n for n, _ in dispatches), blocked)


def _check(s, snapshot, actor):
    if actor:
        lease.check_writer(s, actor, snapshot.project, renew=False)
    current = _snapshot(s, snapshot.project, snapshot.task)
    if current.blocked or current != snapshot:
        raise Refused(current.blocked or "回收前任务或合入信息已变化")


def _process(project, task, actor, phase, plan):
    with db.read() as s:
        state = _snapshot(s, project, task)
    blocked = state.blocked
    if plan and (plan["integration"], plan["mergedAt"], plan["commit"]) != (
        state.integration, state.merged_at, state.commit
    ):
        blocked = "合入记录与计划不符"
    if not blocked:
        try:
            fs.verify_merge(project, state.commit, state.merged)
        except Exception as exc:
            blocked = fs.reason(exc)
    if blocked and plan:
        return {"task": task, "reason": blocked, "estimatedBytes": 0, "removedBytes": 0, "paths": []}
    due = state.merged_at + fs.DAY if state.merged_at else None
    waiting = "合入未满 24 小时" if not due or db.now() < due else None

    def recheck():
        with db.read() as s:
            _check(s, state, actor)

    guard = recheck if not blocked and phase != "preview" else None
    rows = []
    if phase != "scratch":
        rows = fs.worktree(project, task, state.commit, guard, blocked)
        if rows[0].get("removed"):
            with db.tx(bounded=True) as s:
                _check(s, state, actor)
                t = s.get(Task, task)
                if t.status == "done":
                    t.status, t.updated_at = "archived", db.now()
                    db.log(s, project, "已归档干净工作树，任务分支与提交保留", task=task)
    for n in state.workers:
        rows.extend(fs.worker(n, guard, blocked, waiting, phase))
    return {"task": task, "mergedAt": state.merged_at, "scratchDueAt": due, "reason": blocked,
            "estimatedBytes": sum(r["bytes"] for r in rows if not r["reason"]),
            "removedBytes": sum(r["bytes"] for r in rows if r.get("removed")), "paths": rows}


def summary(result):
    reasons = [result["reason"]] if result["reason"] else []
    for row in result["paths"]:
        if row["reason"] and row["type"] != "retained":
            reasons.append(f'{row["path"]} {row["reason"]}')
    return f"回收约 {result['removedBytes']} 字节" + ("，跳过 " + "、".join(reasons) if reasons else "")


def process(project, task, *, actor=None, phase, plan=None):
    with _cleanup_lock:
        try:
            return _process(project, task, actor, phase, plan)
        except Exception as exc:
            return {"task": task, "reason": fs.reason(exc), "estimatedBytes": 0, "removedBytes": 0, "paths": []}


@command
def cleanup(actor: Actor, project: str, tasks: list[str] | None = None, confirm: StrictBool = False) -> dict:
    require_manager(actor)
    with db.read() as s:
        get(s, Project, project, "项目")
        if confirm:
            lease.check_writer(s, actor, project, renew=False)
            if not tasks:
                raise Refused("执行回收必须明确指定 --task 任务编号并加 --confirm")
        query = select(Task.id).where(Task.project == project)
        ids = list(s.scalars((query.where(Task.id.in_(tasks)) if tasks else query).order_by(Task.id)))
        if tasks and set(ids) != set(tasks):
            raise Refused("所选任务不存在或不属于该项目")
    if confirm:
        with db.tx(bounded=True) as s:
            lease.check_writer(s, actor, project)
    results = []
    for task in ids:
        result = process(project, task, actor=actor, phase="manual" if confirm else "preview")
        results.append(result)
        if confirm:
            with db.tx(bounded=True) as s:
                db.log(s, project, f"指定任务回收：{summary(result)}", task=task, actor=actor.label, source=actor.source)
    return {"project": project, "preview": not confirm, "tasks": results,
            "estimatedBytes": sum(r["estimatedBytes"] for r in results),
            "removedBytes": sum(r["removedBytes"] for r in results)}
