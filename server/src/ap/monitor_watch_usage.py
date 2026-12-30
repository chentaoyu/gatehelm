"""由 kqueue 会话变更触发的定向用量更新，不调用 Orca，仅在真实变化时写库。"""
import time
import traceback

from . import usage
from .db import Dispatch, bump, now, tx
from .monitor_watch import SessionWatcher, Settle, Watch, is_parkable_problem, is_unknown_status, sync_watch_targets


def refresh_running_usage(
    w: Watch,
    watcher: SessionWatcher | None,
    *,
    rediscover: bool,
    check_lock,
    can_apply_usage,
    quiet_min: int,
    unseen_min: int,
) -> bool:
    """更新运行中派工的会话用量。返回 True 表示需退回完整核实（例如派工已在库里结束或处于停泊/告警态）。"""
    if not w.ref or not w.tool or w.parked or w.problem is not None:
        return True
    try:
        u, usage_incomplete, found_files = usage.collect_targeted(
            w.tool, w.ref, w.cwd, w.started_at,
            bound_files=w.bound_files, rediscover=rediscover or not w.bound_files, fresh=False,
        )
    except Exception:
        traceback.print_exc()
        return False
    new_bound = tuple(found_files)
    if new_bound != w.bound_files:
        w.bound_files = new_bound
        if watcher is not None:
            sync_watch_targets(watcher, w.n, w.tool, w.cwd, w.started_at, w.bound_files)
    if not u:
        return False
    new_beat = max(w.last_beat, u.active_at)
    apply_usage = can_apply_usage(w.tokens, w.usage_data, u, usage_incomplete)
    new_usage = {"input": u.input, "cached": u.cached, "output": u.output, "calls": u.calls, "models": u.models} if apply_usage else None
    usage_diff = new_usage is not None and (u.total != w.tokens or w.tokens_missing is not None or new_usage != w.usage_data)
    if new_beat == w.last_beat and not usage_diff:
        return False
    need_settle = changed = False
    with check_lock:
        with tx() as s:
            d = s.get(Dispatch, w.n)
            if not d or (d.ref, d.tool, d.task, d.started_at) != (w.ref, w.tool, w.task, w.started_at):
                return False
            if d.state != "running":
                need_settle = True
            else:
                if u.active_at > d.last_beat:
                    d.last_beat = u.active_at
                if can_apply_usage(d.tokens, d.usage, u, usage_incomplete):
                    tx_usage = {"input": u.input, "cached": u.cached, "output": u.output, "calls": u.calls, "models": u.models}
                    if d.tokens != u.total:
                        d.tokens = u.total
                    if d.tokens_missing is not None:
                        d.tokens_missing = None
                    if d.usage != tx_usage:
                        d.usage = tx_usage
                changed = s.is_modified(d)
                w.last_beat, w.tokens, w.tokens_missing, w.usage_data = d.last_beat, d.tokens, d.tokens_missing, d.usage
    if need_settle:
        return True
    if w.confirm_left is not None:
        w.confirm_left = max(w.confirm_left, 2)
    if w.unknown_streak > 0:
        w.unknown_streak = 0
    if not w.parked and not is_parkable_problem(w.problem):
        w.quiet_deadline_ms = w.last_beat + (unseen_min if is_unknown_status(w.last_seen, w.problem) else quiet_min) * 60_000
    if changed:
        bump()
    return False


def refresh_settling_usage(
    st: Settle,
    watcher: SessionWatcher | None,
    *,
    rediscover: bool,
    check_lock,
    can_apply_usage,
) -> bool:
    """结算期会话文件变更定向补采并顺延单次 10 分钟静默截止。返回 True 表示缺少快照需退回完整核实。"""
    if not st.ref or not st.tool:
        return True
    try:
        u, usage_incomplete, found_files = usage.collect_targeted(
            st.tool, st.ref, st.cwd, st.started_at,
            bound_files=st.bound_files, rediscover=rediscover or not st.bound_files, fresh=True,
        )
    except Exception:
        traceback.print_exc()
        return False
    new_bound = tuple(found_files)
    if new_bound != st.bound_files:
        st.bound_files = new_bound
        if watcher is not None:
            sync_watch_targets(watcher, st.n, st.tool, st.cwd, st.started_at, st.bound_files)
    if not u:
        return False
    apply_usage = can_apply_usage(st.tokens, st.usage_data, u, usage_incomplete)
    new_usage = {"input": u.input, "cached": u.cached, "output": u.output, "calls": u.calls, "models": u.models} if apply_usage else None
    usage_diff = new_usage is not None and (u.total != st.tokens or st.tokens_missing is not None or new_usage != st.usage_data)
    if u.active_at > st.active_at:
        st.active_at = u.active_at
        wait_s = max(1.0, (max(st.last_beat, st.active_at) + 600_000 - now()) / 1000.0 + 0.5)
        st.next_at = time.monotonic() + wait_s
    if not usage_diff:
        return False
    changed = False
    with check_lock:
        with tx() as s:
            d = s.get(Dispatch, st.n)
            if not d or d.settled or (d.ref, d.tool, d.task, d.started_at) != (st.ref, st.tool, st.task, st.started_at):
                return False
            if can_apply_usage(d.tokens, d.usage, u, usage_incomplete):
                tx_usage = {"input": u.input, "cached": u.cached, "output": u.output, "calls": u.calls, "models": u.models}
                if d.tokens != u.total:
                    d.tokens = u.total
                if d.tokens_missing is not None:
                    d.tokens_missing = None
                if d.usage != tx_usage:
                    d.usage = tx_usage
                changed = s.is_modified(d)
                st.tokens, st.tokens_missing, st.usage_data = d.tokens, d.tokens_missing, d.usage
    if changed:
        bump()
    return False
