"""合入事务内登记两阶段计划。服务启动、合入提交和最近到期时各唤醒一次。"""
import logging
import threading

from sqlalchemy import event, func, select

from . import db, storage_cleanup
from .db import Task
from .storage_cleanup_fs import DAY

KEY = "storageCleanupV1"
_wake = threading.Event()
_stop = threading.Event()
_thread = None
_logger = logging.getLogger(__name__)


def enqueue(s, item, tasks):
    # 与派工、返修审计分键保存，不改原有记录。不从历史 Integration 自动生成计划。
    for t in tasks:
        if t.project != item.project or t.id not in item.tasks:
            continue
        try:
            if t.approval is not None and not isinstance(t.approval, dict):
                db.log(s, item.project, "审计记录格式异常，跳过自动回收", task=t.id)
                continue
            plan = {"integration": item.n, "mergedAt": item.merged_at, "commit": t.delivery["commit"], "phase": "immediate"}
            t.approval = {**(t.approval or {}), KEY: plan}
        except Exception as exc:
            db.log(s, item.project, f"自动回收计划登记失败：{type(exc).__name__}", task=t.id)
    try:
        event.listen(s, "after_commit", lambda _: _wake.set(), once=True)
    except Exception:
        _logger.exception("自动回收唤醒登记失败，未完成计划将在下次启动恢复")


def _pending():
    with db.read() as s:
        pending = func.json_extract(Task.approval, f"$.{KEY}.phase").in_(("immediate", "scratch"))
        return list(s.execute(select(Task.project, Task.id, Task.approval[KEY]).where(pending)))


def _run(project, task, plan):
    phase = plan["phase"]
    result = storage_cleanup.process(project, task, phase=phase, plan=plan)
    with db.tx(bounded=True) as s:
        t = s.get(Task, task)
        if not t or (t.approval or {}).get(KEY) != plan:
            return
        label = "即时回收" if phase == "immediate" else "到期回收"
        db.log(s, project, f"{label}：{storage_cleanup.summary(result)}", task=task)
        next_phase = "scratch" if phase == "immediate" else "finished"
        t.approval = {**t.approval, KEY: {**plan, "phase": next_phase}}


def _drain():
    deadline = None
    for project, task, plan in _pending():
        if _stop.is_set():
            break
        try:
            due = plan["mergedAt"] + DAY
            if plan["phase"] == "immediate":
                _run(project, task, plan)
            if due <= db.now():
                _run(project, task, {**plan, "phase": "scratch"})
            else:
                deadline = due if deadline is None else min(deadline, due)
        except Exception:
            _logger.exception("%s 回收计划执行或结算失败", task)
    return deadline


def _serve():
    while not _stop.is_set():
        _wake.clear()
        try:
            deadline = _drain()
        except Exception:
            _logger.exception("读取回收计划失败")
            deadline = None
        if _stop.is_set():
            break
        _wake.wait(None if deadline is None else max(0, deadline - db.now()) / 1000)


def start():
    global _thread
    _stop.clear()
    _thread = threading.Thread(target=_serve, name="storage-cleanup", daemon=True)
    _thread.start()


def stop():
    _stop.set()
    _wake.set()
    if _thread:
        _thread.join(timeout=3)
