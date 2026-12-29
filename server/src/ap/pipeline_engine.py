"""流水线 DBOS 引擎按需生命周期：无在途或待恢复工作时不常驻轮询本机 SQLite。"""
import sqlite3
import threading
import time
from contextlib import closing, contextmanager

from dbos import DBOS, SetWorkflowID
from sqlalchemy import select

from .config import DATA
from .db import Run, read

READY = "verify-ready"
RELEASE = "release"
# 工作完成后保留短暂窗口，避免连续接单时反复启停；超时无新工作即销毁 DBOS。
IDLE_GRACE_S = 1.0
_BUSY_POLL_S = 1.0
_DRAIN_POLL_S = 0.1
_INFLIGHT_STATUSES = ["PENDING", "ENQUEUED", "DELAYED"]

_cond = threading.Condition()
_state = "stopped"  # stopped | starting | running | stopping
_ops = 0
_in_workflow = 0
_activity_seq = 0
_idle_since: float | None = None
_service_stopped = False


def _has_active_runs() -> bool:
    with read() as s:
        return s.scalar(select(Run.n).where(Run.status == "运行中").limit(1)) is not None


def _has_pending_dbos_rows() -> bool:
    path = DATA / "pipeline.sqlite"
    if not path.is_file():
        return False
    try:
        with closing(sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=10)) as conn:
            row = conn.execute(
                "SELECT 1 FROM workflow_status WHERE status IN ('PENDING', 'ENQUEUED', 'DELAYED') LIMIT 1"
            ).fetchone()
            return row is not None
    except sqlite3.OperationalError as e:
        if "no such table" in str(e).lower():
            return False
        # 只读打开因 WAL/恢复受限时保守交由 DBOS 启动处理。
        return True


def _has_inflight_workflows() -> bool:
    return bool(DBOS.list_workflows(status=_INFLIGHT_STATUSES, limit=1, load_input=False, load_output=False))


def _launch_dbos() -> None:
    try:
        DBOS(config={
            "name": "agent-platform",
            "system_database_url": f"sqlite:///{DATA / 'pipeline.sqlite'}",
            "log_level": "WARNING",
            # 固定版本号，平台升级后仍能续跑升级前中断的流水线。改变步骤顺序或参数时必须加一
            "application_version": "1",
            "executor_id": "local",
        })
        DBOS.listen_queues([READY, RELEASE])
        DBOS.launch()
        DBOS.register_queue(READY, polling_interval_sec=0.5)
        DBOS.register_queue(RELEASE, worker_concurrency=1, polling_interval_sec=0.5)  # 部署逐个执行
    except BaseException:
        try:
            DBOS.destroy()
        except Exception:
            pass
        raise


def is_running() -> bool:
    with _cond:
        return _state == "running"


@contextmanager
def use():
    """确保 DBOS 引擎已启动并在调用期间不被空闲回收。支持同线程重入。"""
    global _state, _ops, _activity_seq, _idle_since
    with _cond:
        while _state in ("starting", "stopping"):
            _cond.wait()
        if _service_stopped:
            raise RuntimeError("流水线引擎已停止")
        if _state == "stopped":
            _state = "starting"
            need_start = True
        else:
            _ops += 1
            _activity_seq += 1
            _idle_since = None
            need_start = False
    if need_start:
        try:
            _launch_dbos()
        except BaseException:
            with _cond:
                _state = "stopped"
                _cond.notify_all()
            raise
        with _cond:
            _state = "running"
            _ops += 1
            _activity_seq += 1
            _idle_since = None
            _cond.notify_all()
    try:
        yield
    finally:
        with _cond:
            _ops -= 1
            _activity_seq += 1
            if _ops == 0:
                _cond.notify_all()


def start() -> None:
    """服务启动入口：仅存在在途或待恢复工作时立刻启动 DBOS，否则保持停机按需唤醒。"""
    global _service_stopped, _idle_since
    with _cond:
        _service_stopped = False
        _idle_since = None
    if _has_active_runs() or _has_pending_dbos_rows():
        with use():
            pass


def shutdown() -> None:
    """服务停机入口：阻止新启动并销毁运行中的 DBOS。"""
    global _service_stopped, _state, _idle_since
    with _cond:
        _service_stopped = True
        while _state in ("starting", "stopping") or (_state == "running" and _ops > 0):
            _cond.wait()
        if _state != "running":
            return
        _state = "stopping"
    try:
        DBOS.destroy()
    finally:
        with _cond:
            _state = "stopped"
            _idle_since = None
            _cond.notify_all()


def enqueue_release(n: int, fn, roles: list[str]) -> None:
    """按需启动引擎，将发布工作流排入串行队列并通知调度器跟踪空闲回收。"""
    with use():
        with SetWorkflowID(f"RUN-{n}"):
            DBOS.enqueue_workflow(RELEASE, fn, n, roles)
        DBOS.wake_queue(RELEASE)
    from . import queue_limits
    queue_limits.wake()


def cancel_workflow(workflow_id: str) -> None:
    """仅在引擎运行中时向 DBOS 转发取消；空闲停机时无需拉起引擎。"""
    global _ops, _activity_seq
    with _cond:
        while _state in ("starting", "stopping"):
            _cond.wait()
        if _state != "running":
            return
        _ops += 1
        _activity_seq += 1
    try:
        DBOS.cancel_workflow(workflow_id)
    finally:
        with _cond:
            _ops -= 1
            _activity_seq += 1
            if _ops == 0:
                _cond.notify_all()


@contextmanager
def workflow_scope():
    """标记 DBOS 工作流主体在途，防止取消或刚结算业务库时引擎被提前销毁。"""
    global _in_workflow, _activity_seq, _idle_since
    with _cond:
        _in_workflow += 1
        _activity_seq += 1
        _idle_since = None
    try:
        yield
    finally:
        with _cond:
            _in_workflow -= 1
            _activity_seq += 1
            _cond.notify_all()
        from . import queue_limits
        queue_limits.wake()


def poll_idle() -> float | None:
    """空闲检查与引擎回收。返回下次调度器复查间隔；返回 None 表示引擎已停，可无限期等待唤醒。"""
    global _state, _ops, _idle_since
    with _cond:
        if _state == "stopped":
            return None
        if _state != "running" or _ops > 0 or _in_workflow > 0:
            _idle_since = None
            return _BUSY_POLL_S
        _ops += 1
        seen_seq = _activity_seq
    try:
        active_runs = _has_active_runs()
        inflight = False if active_runs else _has_inflight_workflows()
    finally:
        with _cond:
            _ops -= 1
            if _ops == 0:
                _cond.notify_all()
    if active_runs:
        with _cond:
            _idle_since = None
        return _BUSY_POLL_S
    if inflight:
        with _cond:
            _idle_since = None
        return _DRAIN_POLL_S
    now_mono = time.monotonic()
    with _cond:
        if _state != "running":
            return None if _state == "stopped" else _BUSY_POLL_S
        if _activity_seq != seen_seq or _ops > 0 or _in_workflow > 0:
            _idle_since = None
            return _DRAIN_POLL_S
        if _idle_since is None:
            _idle_since = now_mono
            return IDLE_GRACE_S
        remaining = IDLE_GRACE_S - (now_mono - _idle_since)
        if remaining > 0:
            return remaining
        _state = "stopping"
    try:
        still_busy = _has_active_runs() or _has_inflight_workflows()
    except BaseException:
        with _cond:
            _state = "running"
            _idle_since = None
            _cond.notify_all()
        raise
    with _cond:
        if still_busy or _in_workflow > 0:
            _state = "running"
            _idle_since = None
            _cond.notify_all()
            return _DRAIN_POLL_S
    try:
        DBOS.destroy()
    finally:
        with _cond:
            _state = "stopped"
            _idle_since = None
            _cond.notify_all()
    return None
