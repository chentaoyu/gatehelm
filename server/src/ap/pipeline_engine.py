"""流水线 DBOS 引擎按需生命周期：无在途或待恢复工作时不常驻轮询本机 SQLite。"""
import logging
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
_INTERNAL_QUEUE = "_dbos_internal_queue"
_LISTENED_QUEUES = frozenset({None, READY, RELEASE, _INTERNAL_QUEUE})
# 工作完成后保留短暂窗口，避免连续接单时反复启停；超时无新工作即销毁 DBOS。
IDLE_GRACE_S = 1.0
_DRAIN_POLL_S = 0.1
_MAX_DRAIN_CHECKS = 5
_INFLIGHT_STATUSES = ["PENDING", "ENQUEUED", "DELAYED"]
_TERMINAL_STATUSES = frozenset({"SUCCESS", "ERROR", "CANCELLED", "MAX_RECOVERY_ATTEMPTS_EXCEEDED"})
_logger = logging.getLogger(__name__)

_cond = threading.Condition()
_state = "stopped"  # stopped | starting | running | stopping
_ops = 0
_in_workflow = 0
_activity_seq = 0
_idle_since: float | None = None
_service_stopped = False
_need_idle_wake = False
_active_workflows: set[str] = set()
_exited_workflows: set[str] = set()
_terminal_workflows: set[str] = set()
_terminal_hook_active = False
_launch_reconcile = False
_drain_checks = 0
_drain_parked = False


def _current_workflow_id() -> str | None:
    try:
        wf_id = DBOS.workflow_id
        return wf_id if isinstance(wf_id, str) and wf_id else None
    except Exception:
        return None


def active_workflows() -> frozenset[str]:
    with _cond:
        return frozenset(_active_workflows)


def has_terminal_hook() -> bool:
    with _cond:
        return _terminal_hook_active


def consume_launch_reconcile() -> bool:
    global _launch_reconcile
    with _cond:
        flag = _launch_reconcile
        _launch_reconcile = False
        return flag


def drain_exited_workflows() -> set[str]:
    with _cond:
        if not _exited_workflows:
            return set()
        out = set(_exited_workflows)
        _exited_workflows.clear()
        return out


def drain_terminal_workflows() -> set[str]:
    with _cond:
        if not _terminal_workflows:
            return set()
        out = set(_terminal_workflows)
        _terminal_workflows.clear()
        return out


def _record_terminal(wf_ids) -> None:
    global _activity_seq, _drain_checks, _drain_parked
    names = [w for w in (wf_ids or ()) if isinstance(w, str) and w]
    if not names:
        return
    with _cond:
        _terminal_workflows.update(names)
        _activity_seq += 1
        _drain_checks = 0
        _drain_parked = False
        stopping = _service_stopped
        _cond.notify_all()
    if not stopping:
        from . import queue_limits
        queue_limits.wake()


def _install_terminal_hooks(inst) -> bool:
    """在本次启动的 DBOS sys_db 实例上挂接终态落库后置信号，覆盖写入延迟与未进 scope 的终止。"""
    sys_db = getattr(inst, "_sys_db", None)
    if sys_db is None:
        return False
    if getattr(sys_db, "_ap_terminal_hooked", False):
        return True
    required = ("update_workflow_outcome", "dead_letter_workflows", "cancel_workflows", "cancel_timed_out_workflows")
    if not all(callable(getattr(sys_db, m, None)) for m in required):
        return False

    orig_outcome = sys_db.update_workflow_outcome
    orig_dead_letter = sys_db.dead_letter_workflows
    orig_cancel = sys_db.cancel_workflows
    orig_timeout = sys_db.cancel_timed_out_workflows

    def wrapped_outcome(*args, **kwargs):
        res = orig_outcome(*args, **kwargs)
        wf_id = args[0] if args else kwargs.get("workflow_id")
        status = args[1] if len(args) > 1 else kwargs.get("status")
        if wf_id and (status is None or status in _TERMINAL_STATUSES):
            _record_terminal([wf_id])
        return res

    def wrapped_dead_letter(*args, **kwargs):
        res = orig_dead_letter(*args, **kwargs)
        wf_ids = args[0] if args else kwargs.get("workflow_ids")
        _record_terminal(wf_ids)
        return res

    def wrapped_cancel(*args, **kwargs):
        res = orig_cancel(*args, **kwargs)
        wf_ids = args[0] if args else kwargs.get("workflow_ids")
        _record_terminal(wf_ids)
        return res

    def wrapped_timeout(*args, **kwargs):
        cancelled = orig_timeout(*args, **kwargs)
        if cancelled:
            _record_terminal(cancelled)
        return cancelled

    sys_db.update_workflow_outcome = wrapped_outcome
    sys_db.dead_letter_workflows = wrapped_dead_letter
    sys_db.cancel_workflows = wrapped_cancel
    sys_db.cancel_timed_out_workflows = wrapped_timeout
    sys_db._ap_terminal_hooked = True
    return True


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
                "SELECT 1 FROM workflow_status WHERE status IN ('PENDING', 'ENQUEUED', 'DELAYED') "
                "AND (queue_name IS NULL OR queue_name IN (?, ?, ?)) LIMIT 1",
                (READY, RELEASE, _INTERNAL_QUEUE),
            ).fetchone()
            return row is not None
    except sqlite3.OperationalError as e:
        if "no such table" in str(e).lower():
            return False
        # 只读打开因 WAL/恢复受限时保守交由 DBOS 启动处理。
        return True


def _inflight_workflows() -> list:
    rows = DBOS.list_workflows(status=_INFLIGHT_STATUSES, load_input=False, load_output=False)
    return [w for w in rows if getattr(w, "queue_name", None) in _LISTENED_QUEUES]


def _has_inflight_workflows() -> bool:
    return bool(_inflight_workflows())


def _launch_dbos() -> None:
    global _terminal_hook_active, _launch_reconcile
    try:
        inst = DBOS(config={
            "name": "agent-platform",
            "system_database_url": f"sqlite:///{DATA / 'pipeline.sqlite'}",
            "log_level": "WARNING",
            # 固定版本号，平台升级后仍能续跑升级前中断的流水线。改变步骤顺序或参数时必须加一
            "application_version": "1",
            "executor_id": "local",
        })
        DBOS.listen_queues([READY, RELEASE])
        DBOS.launch()
        hooked = _install_terminal_hooks(inst)
        with _cond:
            _terminal_hook_active = hooked
            _launch_reconcile = True
        DBOS.register_queue(READY, polling_interval_sec=0.5)
        DBOS.register_queue(RELEASE, worker_concurrency=1, polling_interval_sec=0.5)  # 部署逐个执行
    except BaseException:
        with _cond:
            _terminal_hook_active = False
            _launch_reconcile = False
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
    global _state, _ops, _activity_seq, _idle_since, _drain_checks, _drain_parked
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
            _drain_checks = 0
            _drain_parked = False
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
            _drain_checks = 0
            _drain_parked = False
            _cond.notify_all()
    try:
        yield
    finally:
        wake_scheduler = False
        with _cond:
            _ops -= 1
            _activity_seq += 1
            if _ops == 0:
                if _in_workflow == 0 and _need_idle_wake:
                    wake_scheduler = True
                _cond.notify_all()
        if wake_scheduler:
            from . import queue_limits
            queue_limits.wake()


def start() -> None:
    """服务启动入口：仅存在在途或待恢复工作时立刻启动 DBOS，否则保持停机按需唤醒。"""
    global _service_stopped, _idle_since, _need_idle_wake, _terminal_hook_active, _launch_reconcile, _drain_checks, _drain_parked
    with _cond:
        _service_stopped = False
        _idle_since = None
        _need_idle_wake = False
        _terminal_hook_active = False
        _launch_reconcile = False
        _drain_checks = 0
        _drain_parked = False
        _active_workflows.clear()
        _exited_workflows.clear()
        _terminal_workflows.clear()
    if _has_active_runs() or _has_pending_dbos_rows():
        with use():
            pass


def shutdown() -> None:
    """服务停机入口：阻止新启动并销毁运行中的 DBOS。"""
    global _service_stopped, _state, _idle_since, _need_idle_wake, _terminal_hook_active, _launch_reconcile, _drain_checks, _drain_parked
    with _cond:
        _service_stopped = True
        while _state in ("starting", "stopping") or (_state == "running" and _ops > 0):
            _cond.wait()
        if _state != "running":
            _need_idle_wake = False
            _terminal_hook_active = False
            _launch_reconcile = False
            _drain_checks = 0
            _drain_parked = False
            _active_workflows.clear()
            _exited_workflows.clear()
            _terminal_workflows.clear()
            return
        _state = "stopping"
    try:
        DBOS.destroy()
    finally:
        with _cond:
            _state = "stopped"
            _idle_since = None
            _need_idle_wake = False
            _terminal_hook_active = False
            _launch_reconcile = False
            _drain_checks = 0
            _drain_parked = False
            _active_workflows.clear()
            _exited_workflows.clear()
            _terminal_workflows.clear()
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
    global _ops, _activity_seq, _drain_checks, _drain_parked
    with _cond:
        while _state in ("starting", "stopping"):
            _cond.wait()
        if _state != "running":
            return
        _ops += 1
        _activity_seq += 1
        _drain_checks = 0
        _drain_parked = False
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
    """标记 DBOS 工作流主体在途，防止取消或刚结算业务库时引擎被提前销毁，并通知调度器精确退出事件。"""
    global _in_workflow, _activity_seq, _idle_since, _need_idle_wake, _drain_checks, _drain_parked
    wf_id = _current_workflow_id()
    with _cond:
        _in_workflow += 1
        _activity_seq += 1
        _idle_since = None
        _drain_checks = 0
        _drain_parked = False
        if wf_id:
            _active_workflows.add(wf_id)
            _exited_workflows.discard(wf_id)
    try:
        yield
    finally:
        with _cond:
            _in_workflow -= 1
            _activity_seq += 1
            _need_idle_wake = False
            _drain_checks = 0
            _drain_parked = False
            if wf_id:
                _active_workflows.discard(wf_id)
                _exited_workflows.add(wf_id)
            _cond.notify_all()
        from . import queue_limits
        queue_limits.wake()


def poll_idle() -> float | None:
    """空闲检查与引擎回收。返回下次调度器复查间隔；返回 None 表示引擎已停或由对象事件唤醒。"""
    global _state, _ops, _idle_since, _need_idle_wake, _drain_checks, _drain_parked
    with _cond:
        if _state == "stopped":
            _need_idle_wake = False
            _drain_checks = 0
            _drain_parked = False
            return None
        if _state != "running" or _ops > 0 or _in_workflow > 0:
            _idle_since = None
            _need_idle_wake = True
            return None
        _ops += 1
        seen_seq = _activity_seq
    try:
        active_runs = _has_active_runs()
        inflight = [] if active_runs else _inflight_workflows()
    finally:
        with _cond:
            _ops -= 1
            if _ops == 0:
                _cond.notify_all()
    if active_runs:
        # 仍有在途发布或业务运行：由 workflow_scope 退出、终态信号或取消唤醒，不周期轮询。
        with _cond:
            _idle_since = None
            _drain_checks = 0
            _drain_parked = False
            _need_idle_wake = True
        return None
    if inflight:
        with _cond:
            _idle_since = None
            _need_idle_wake = True
            _drain_checks += 1
            if _drain_checks <= _MAX_DRAIN_CHECKS:
                return _DRAIN_POLL_S
            if not _drain_parked:
                _drain_parked = True
                stuck = [getattr(w, "workflow_id", "?") for w in inflight[:5]]
                _logger.warning("DBOS 仍有未收尾监听队列工作流 %s，已停止空闲短复查并等待终态信号或唤醒恢复", stuck)
        return None
    now_mono = time.monotonic()
    with _cond:
        _drain_checks = 0
        _drain_parked = False
        if _state != "running":
            _need_idle_wake = _state != "stopped"
            return None
        if _activity_seq != seen_seq or _ops > 0 or _in_workflow > 0:
            _idle_since = None
            _need_idle_wake = True
            return None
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
            _need_idle_wake = True
            _cond.notify_all()
            return None
    try:
        DBOS.destroy()
    finally:
        with _cond:
            _state = "stopped"
            _idle_since = None
            _need_idle_wake = False
            _terminal_hook_active = False
            _launch_reconcile = False
            _drain_checks = 0
            _drain_parked = False
            _cond.notify_all()
    return None
