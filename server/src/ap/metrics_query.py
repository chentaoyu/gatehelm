"""计分所需的最小投影。看板已加载全部任务，不再重复读取两张表。"""
from itertools import batched
from typing import NamedTuple

from sqlalchemy import select
from sqlalchemy.orm import Session

from .core import CLOSED
from .db import Dispatch, Task


class TaskMetrics(NamedTuple):
    id: str
    project: str
    risk: str
    updated_at: int
    status: str
    criteria: list
    verified: dict | None
    delivery: dict | None
    exempt: str | None


class DispatchMetrics(NamedTuple):
    n: int
    task: str
    kind: str
    tool: str
    model: str
    family: str
    pool: str | None
    started_at: int
    finished_at: int | None
    state: str
    outcome: str | None
    tokens: int | None
    usage: dict | None


_DISPATCH_COLUMNS = tuple(getattr(Dispatch, key) for key in DispatchMetrics._fields)

# 限制每条 SQL 的绑定参数数量，兼容 SQLite 的较低上限。
BATCH_SIZE = 500


def query(s: Session, project: str | None, cutoff: int):
    tasks = select(*(getattr(Task, key) for key in TaskMetrics._fields))
    dispatches = select(*_DISPATCH_COLUMNS)
    if project:
        tasks = tasks.where(Task.project == project)
    if cutoff > 0:
        # 任务更新时间与派工开始时间独立。入选任务的历史首派和跨窗审查仍须参与判定。
        recent = select(Dispatch.n).where(Dispatch.task == Task.id, Dispatch.started_at >= cutoff).exists()
        closed = Task.status.in_(CLOSED) & (Task.updated_at >= cutoff)
        tasks = tasks.where(closed | recent)
    if project or cutoff > 0:
        dispatches = dispatches.where(Dispatch.task.in_(tasks.with_only_columns(Task.id)))
    return s.execute(tasks).all(), s.execute(dispatches.order_by(Dispatch.n)).all()


def review_records(s: Session, task_ids: list[str]) -> dict[str, tuple[Task, list[Dispatch]]]:
    """只补查采用独立审查规则的已验收任务，保留完整的记录和派工类型。"""
    records: dict[str, tuple[Task, list[Dispatch]]] = {}
    for ids in batched(task_ids, BATCH_SIZE):
        stmt = select(Task, Dispatch).outerjoin(Dispatch, Dispatch.task == Task.id).where(Task.id.in_(ids))
        for task, dispatch in s.execute(stmt):
            _, own = records.setdefault(task.id, (task, []))
            if dispatch is not None:
                own.append(dispatch)
    return records


def dashboard(s: Session, views: list[dict]):
    # 看板用 lost 表示异常提示。补查时从同一行读取整份计分投影，避免混用结束前后的数据。
    lost = [int(d["id"][2:]) for t in views for d in t["dispatches"] if d["state"] == "lost"]
    refreshed: dict[int, DispatchMetrics] = {}
    for ids in batched(lost, BATCH_SIZE):
        rows = s.execute(select(*_DISPATCH_COLUMNS).where(Dispatch.n.in_(ids)))
        refreshed.update((row.n, DispatchMetrics(*row)) for row in rows)

    tasks, dispatches = [], []
    for t in views:
        tasks.append(TaskMetrics(t["id"], t["project"], t["risk"], t["updatedAt"], t["status"], t["criteria"],
                                 t.get("verified"), t.get("delivery"), t.get("reviewExempt")))
        for d in t["dispatches"]:
            n = int(d["id"][2:])
            if d["state"] == "lost":
                if n in refreshed:
                    dispatches.append(refreshed[n])
                continue  # 看板读取之后派工可能已不在库中
            dispatches.append(DispatchMetrics(
                n, t["id"], d["kind"], d["tool"], d["model"], d["family"], d.get("pool"),
                d["startedAt"], d.get("finishedAt"), d["state"], d.get("outcome"), d.get("tokens"), d.get("usage"),
            ))
    dispatches.sort(key=lambda d: d.n)
    return tasks, dispatches
