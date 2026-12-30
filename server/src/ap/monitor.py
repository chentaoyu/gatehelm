"""后台核实：按事件、会话文件变更与单次到期驱动采集用量、轻量探活与按需刷新额度/模型。只读 Orca 和会话文件，从不启动、停止或重派 Worker。"""
import os
import subprocess
import threading
import time
import traceback
from pathlib import Path

from sqlalchemy import or_, select

from . import coordinator_usage, models, monitor_events, monitor_watch, monitor_watch_usage, routing, usage
from . import git as g
from .config import Refused
from .core import Actor, command, get, number, trusted_config
from .db import Dispatch, Lease, ModelCatalog, Project, Release, Task, bump, log, now, read, tx
from .deploy import probe
from .dispatch_decision import verify_running
from .monitor_watch import (
    TERMINAL_PROBLEMS as TERMINAL_PROBLEMS,
)
from .monitor_watch import (
    SessionWatcher,
    Settle,
    Watch,
    advance_unchanged_liveness,
    apply_dispatch_result,
    is_parkable_problem,
    is_unknown_status,
    mark_dirty_dispatches,
    merge_batch_dispatches,
)
from .workers import START_UNKNOWN, find, orca, pools

EVERY = int(os.environ.get("AP_CHECK_SECONDS", "60"))
QUIET = 20  # 分钟。超过这么久没有任何动静才提醒，正常的长命令不受影响
UNSEEN = 10  # 分钟。Orca 查不到状态时，超过这么久没有动静才提醒
CONFIRM_LOST_CHECKS = 4  # 运行中失联后有界确认轮次，兼顾短暂抖动恢复与收敛停采
UNKNOWN_BACKOFF_MAX_MULT = 8  # 查不到状态时定向重试的最大退避倍数
HEALTH_RECOVERY_MULTIPLIERS = (1, 2, 4, 8)  # 环境确认异常后按退避有界复查恢复，达上限即停止
QUOTA_FRESH_MS = 600_000
QUOTA_ERROR_COOLDOWN_MS = 3_000
MODEL_FRESH_MS = 21_600_000
MODEL_ERROR_COOLDOWN_MS = 3_000
USAGE_COALESCE_S = 2.0
_UNSET = object()

quota: dict = {"pools": [], "at": 0, "error": None}
_last_quota_phase: list[tuple[bool, bool]] = []
_last_quota_attempt_at = 0
_last_models_attempt_at = 0
health: dict[tuple[str, str], str] = {}
_misses: dict[tuple[str, str], int] = {}
_stop = threading.Event()
_check = threading.Lock()
_health_lock = threading.Lock()
_quota_flight = monitor_events.SingleFlight()
_models_flight = monitor_events.SingleFlight()
_usage_reconcile_lock = threading.Lock()
_usage_reconcile_at: dict[int, float] = {}
_Watch = Watch
_Settle = Settle


def _is_parkable_problem(problem: str | None) -> bool:
    return is_parkable_problem(problem)


def _is_unknown_status(seen: dict | None, problem: str | None) -> bool:
    return is_unknown_status(seen, problem)


def _resolve_problem(current: str | None, seen: dict | None, idle: int) -> str | None:
    """结合已有终态与最新核实结果计算提示。已确认退出项不因查不到历史状态撤销退出结论。"""
    judged = judge(seen, idle)
    if _is_parkable_problem(current) and _is_unknown_status(seen, judged):
        return current
    return judged


def _can_apply_usage(row_tokens: int | None, row_usage: dict | None, u: usage.Usage | None, incomplete: bool) -> bool:
    """读取存在不可读候选文件时仅允许无回退更新，避免用部分结果覆盖已有总数。"""
    if not u or not u.calls:
        return False
    if not incomplete:
        return True
    if row_tokens is None:
        return True
    if u.total < row_tokens:
        return False
    if isinstance(row_usage, dict):
        if u.input < (row_usage.get("input") or 0):
            return False
        if u.cached < (row_usage.get("cached") or 0):
            return False
        if u.output < (row_usage.get("output") or 0):
            return False
        if u.calls < (row_usage.get("calls") or 0):
            return False
        old_models = {m for m in (row_usage.get("models") or ()) if m}
        if not old_models.issubset(u.models):
            return False
    return True


def judge(seen: dict | None, idle: int) -> str | None:
    """根据 Orca 的状态和没有动静的分钟数，判断是否需要核实。查不到状态不等于已经退出。"""
    s = seen or {}
    if s.get("liveness") == "exited":
        return "已退出，没有交付"
    if s.get("state") in ("stopped", "failed"):
        return "在 Orca 里已停止或失败，没有交付"
    if s.get("state") == "succeeded":
        return "已向 Orca 报告完成，但没有在平台交付"
    if str(s.get("waitingOnHuman")).lower() == "true" or isinstance(s.get("waitingOnHuman"), dict):
        return "停在等待人工确认的提示上"
    if s.get("liveness") == "live":
        return f"还在运行，但超过 {QUIET} 分钟没有动静" if idle >= QUIET else None
    return f"查不到运行状态，且超过 {UNSEEN} 分钟没有动静" if idle >= UNSEEN else None


def look(ref: str) -> dict | None:
    """查询 Orca 里的状态，查不到时返回 None。"""
    try:
        code, r = orca("orchestration", "worker-show", "--dispatch", ref)
    except (OSError, subprocess.TimeoutExpired):
        return None
    if code or not isinstance(r, dict) or r.get("ok") is False or not isinstance(r.get("result"), dict):
        return None
    x = r["result"]
    if any(key in x and x[key] != ref for key in ("dispatchId", "dispatch_id")):
        return None
    return {"liveness": x["liveness"] if isinstance(x.get("liveness"), str) else find(x.get("liveness"), "verdict"), "state": x.get("state"),
            "waitingOnHuman": x.get("waitingOnHuman")}


def _check_detail(
    n: int,
    *,
    fresh: bool = False,
    pre_seen=_UNSET,
    bound_files: tuple[Path, ...] | list[Path] = (),
    rediscover: bool = True,
) -> tuple[dict | None, dict | None]:
    """核实一次派工并返回 (Orca 状态, 收敛与缓存快照)。无字段变化时不开启写事务、不重写同值数据。"""
    with _check:
        with read() as s:
            row = s.execute(select(
                Dispatch.ref, Dispatch.tool, Dispatch.task, Dispatch.started_at,
                Dispatch.state, Dispatch.action, Dispatch.last_beat, Dispatch.problem,
                Dispatch.settled, Dispatch.tokens, Dispatch.tokens_missing, Dispatch.usage,
                Dispatch.token_hash,
            ).where(Dispatch.n == n)).one_or_none()
        if not row:
            return None, None
        if not row.ref:
            dl = (
                unregistered_deadline(row.last_beat)
                if row.state == "running" and row.token_hash is not None and row.problem is None
                else None
            )
            return None, {"state": row.state, "ref": None, "unregistered_deadline": dl}
        ref, tool, task, since = row.ref, row.tool, row.task, row.started_at
        cwd = str(g.worktree(task))
        seen = look(ref) if pre_seen is _UNSET else pre_seen
        must_fresh = fresh or (row.state != "running" and not row.settled)
        try:
            u, usage_incomplete, found_files = usage.collect_targeted(
                tool, ref, cwd, since, bound_files=bound_files, rediscover=rediscover, fresh=must_fresh,
            )
        except Exception:
            traceback.print_exc()
            u, usage_incomplete, found_files = None, True, list(bound_files)
        checked_at = now()
        verify_needed = (row.state == "running" and row.action == START_UNKNOWN and seen
                         and seen.get("liveness") == "live" and seen.get("state") == "running")
        new_beat = max(row.last_beat, u.active_at) if (u and row.state == "running") else row.last_beat
        apply_usage = _can_apply_usage(row.tokens, row.usage, u, usage_incomplete)
        new_usage = {"input": u.input, "cached": u.cached, "output": u.output, "calls": u.calls, "models": u.models} if apply_usage else None
        new_problem = _resolve_problem(row.problem, seen, int((checked_at - new_beat) / 60000)) if row.state == "running" else None
        quiet = checked_at - max(new_beat, u.active_at if u else 0) > 600_000
        settle_now = (not usage_incomplete) and row.state != "running" and not row.settled and ((seen or {}).get("liveness") == "exited" or quiet)
        usage_diff = new_usage is not None and (u.total != row.tokens or row.tokens_missing is not None or new_usage != row.usage)
        will_change = bool(verify_needed or new_beat != row.last_beat or usage_diff or new_problem != row.problem or settle_now)
        usage_changed = bool((u and row.state == "running" and u.active_at > row.last_beat) or usage_diff)
        if will_change:
            with tx() as s:
                d = s.get(Dispatch, n)
                if not d or (d.ref, d.tool, d.task, d.started_at) != (ref, tool, task, since):
                    return None, None
                if (d.state == "running" and d.action == START_UNKNOWN and seen
                        and seen.get("liveness") == "live" and seen.get("state") == "running"):
                    verify_running(s.get(Task, d.task), d)
                if u:
                    if d.state == "running" and u.active_at > d.last_beat:
                        d.last_beat = u.active_at
                    if _can_apply_usage(d.tokens, d.usage, u, usage_incomplete):
                        tx_usage = {"input": u.input, "cached": u.cached, "output": u.output, "calls": u.calls, "models": u.models}
                        if d.tokens != u.total:
                            d.tokens = u.total
                        if d.tokens_missing is not None:
                            d.tokens_missing = None
                        if d.usage != tx_usage:
                            d.usage = tx_usage
                problem = _resolve_problem(d.problem, seen, int((now() - d.last_beat) / 60000)) if d.state == "running" else None
                if problem != d.problem:
                    if d.state == "running":
                        t = s.get(Task, d.task)
                        log(s, t.project, f"D-{n} {problem}，需要核实" if problem else f"D-{n} 恢复正常", task=t.id, category="Worker")
                    d.problem = problem
                quiet_now = now() - max(d.last_beat, u.active_at if u else 0) > 600_000
                if (not usage_incomplete) and d.state != "running" and not d.settled and ((seen or {}).get("liveness") == "exited" or quiet_now):
                    d.settled = True
                    if d.tokens is None:
                        miss = "会话里没有用量记录" if u else "没有找到会话记录"
                        if d.tokens_missing != miss:
                            d.tokens_missing = miss
                changed = s.is_modified(d)
                info = {
                    "state": d.state, "ref": ref, "tool": tool, "task": task, "cwd": cwd, "started_at": since,
                    "action": d.action, "problem": d.problem, "settled": d.settled, "last_beat": d.last_beat,
                    "active_at": u.active_at if u else 0, "tokens": d.tokens, "tokens_missing": d.tokens_missing,
                    "usage": d.usage, "usage_changed": usage_changed, "usage_incomplete": usage_incomplete,
                    "bound_files": tuple(found_files), "seen": seen,
                }
            if changed:
                bump()
        else:
            info = {
                "state": row.state, "ref": ref, "tool": tool, "task": task, "cwd": cwd, "started_at": since,
                "action": row.action, "problem": row.problem, "settled": row.settled, "last_beat": row.last_beat,
                "active_at": u.active_at if u else 0, "tokens": row.tokens, "tokens_missing": row.tokens_missing,
                "usage": row.usage, "usage_changed": usage_changed, "usage_incomplete": usage_incomplete,
                "bound_files": tuple(found_files), "seen": seen,
            }
        if info["settled"]:
            usage.forget(ref)
        return seen, info


def check(n: int) -> dict | None:
    """核实一次派工，返回 Orca 状态。读取在事务外进行，写入前重新确认派工没有变化。"""
    seen, info = _check_detail(n, fresh=True, rediscover=True)
    if info and info["ref"]:
        if info["state"] != "running" and info["settled"]:
            monitor_events.dispatch_settled(n)
        elif info["state"] == "running" and not _is_parkable_problem(info["problem"]):
            monitor_events.dispatch_watch(
                n,
                started_live=bool(seen and seen.get("liveness") == "live"),
                delay_s=EVERY,
                snapshot=info,
            )
    return seen


def unregistered_deadline(last_beat: int) -> int:
    """与 unregistered() 的严格超时条件对齐：last_beat < now() - UNSEEN * 60_000 首次成立的毫秒。"""
    return last_beat + UNSEEN * 60_000 + 1


def _mark_unregistered(ids: set[int] | None = None) -> set[int]:
    if ids is not None and not ids:
        return set()
    cutoff = now() - UNSEEN * 60_000
    q = select(Dispatch).where(
        Dispatch.state == "running",
        Dispatch.ref.is_(None),
        Dispatch.token_hash.is_not(None),
        Dispatch.problem.is_(None),
        Dispatch.last_beat < cutoff,
    )
    if ids is not None:
        q = q.where(Dispatch.n.in_(ids))
    with read() as s:
        if not s.scalar(q.limit(1)):
            return set()
    marked: set[int] = set()
    with tx() as s:
        for d in s.scalars(q):
            d.problem = "启动后没有登记结果"
            log(s, s.get(Task, d.task).project, f"D-{d.n} {d.problem}，需要核实", task=d.task, category="Worker")
            marked.add(d.n)
    return marked


def unregistered(ids: set[int] | None = None) -> None:
    """启动过程中断，没有登记结果的派工。可能已经启动，所以只提醒，不退回。"""
    _mark_unregistered(ids)


def _check_health_inner(
    projects: set[str] | None = None,
    *,
    keys: set[tuple[str, str]] | None = None,
    reset_recovery: bool = False,
) -> tuple[dict[tuple[str, str], float], set[tuple[str, str]]]:
    """按启动、配置确认、部署收敛、主动刷新或有界复查访问已配置的地址。返回 (待复查键及延迟秒数, 已收敛/移除的键集合)。"""
    if projects is not None and not projects:
        return {}, set()
    if keys is not None and not keys:
        return {}, set()
    target_projects = projects
    if keys is not None:
        key_projects = {p for p, _ in keys}
        target_projects = key_projects if target_projects is None else (target_projects & key_projects)
        if not target_projects:
            return {}, set()
    with _health_lock:
        found = {}
        with read() as s:
            q = select(Project).where(Project.config.is_not(None))
            if target_projects is not None:
                q = q.where(Project.id.in_(target_projects))
            for p in s.scalars(q):
                try:
                    envs = trusted_config(p).get("environments") or {}
                except Refused:
                    continue
                for name, e in envs.items():
                    key = (p.id, name)
                    if keys is not None and key not in keys:
                        continue
                    if (e.get("health") or {}).get("url"):
                        busy = s.scalar(select(Release.n).where(Release.project == p.id, Release.env == name, Release.status.in_(("部署中", "退回中"))))
                        found[key] = (e, bool(busy))
        recheck_delays: dict[tuple[str, str], float] = {}
        cleared_keys: set[tuple[str, str]] = set()
        for key, (e, busy) in found.items():
            if busy:
                cleared_keys.add(key)
                continue
            error = probe(e["health"])
            if error:
                if reset_recovery and _misses.get(key, 0) >= 2:
                    _misses[key] = 1
                _misses[key] = _misses.get(key, 0) + 1
                if _misses[key] < 2:
                    recheck_delays[key] = float(EVERY)
                    continue
                recovery_idx = _misses[key] - 2
                if recovery_idx < len(HEALTH_RECOVERY_MULTIPLIERS):
                    recheck_delays[key] = float(EVERY) * HEALTH_RECOVERY_MULTIPLIERS[recovery_idx]
                else:
                    cleared_keys.add(key)
                now_ = "异常"
            else:
                _misses[key] = 0
                cleared_keys.add(key)
                now_ = "正常"
            if health.get(key) == now_:
                continue
            before, health[key] = health.get(key), now_
            bump()
            if before or error:
                with tx() as s:
                    log(s, key[0], f"{e.get('name') or key[1]}环境{f'异常：{error}' if error else '恢复正常'}", category="系统")
        if keys is not None:
            for gone in keys - set(found):
                _misses.pop(gone, None)
                cleared_keys.add(gone)
                if gone in health:
                    del health[gone]
                    bump()
        else:
            scoped_misses = {k for k in _misses if projects is None or k[0] in projects}
            for gone in scoped_misses - set(found):
                del _misses[gone]
                cleared_keys.add(gone)
            scoped_health = {k for k in health if projects is None or k[0] in projects}
            for gone in scoped_health - set(found):
                del health[gone]
                cleared_keys.add(gone)
                bump()
        return recheck_delays, cleared_keys


def check_health(projects: set[str] | None = None) -> None:
    """按启动、配置确认、部署收敛或主动刷新访问已配置的地址。连续两次异常才记录，避免一次抖动就提醒。"""
    recheck_delays, cleared_keys = _check_health_inner(projects=projects)
    if recheck_delays or cleared_keys:
        monitor_events.health_recheck_updated(recheck_delays, cleared_keys)


def _run_health_check(
    health_rechecks: dict[tuple[str, str], float],
    *,
    projects: set[str] | None = None,
    keys: set[tuple[str, str]] | None = None,
    reset_recovery: bool = False,
) -> None:
    try:
        recheck_delays, cleared_keys = _check_health_inner(projects=projects, keys=keys, reset_recovery=reset_recovery)
    except Exception:
        traceback.print_exc()
        return
    mono = time.monotonic()
    for k in cleared_keys:
        health_rechecks.pop(k, None)
    if keys is not None:
        for k in keys:
            if k not in recheck_delays:
                health_rechecks.pop(k, None)
    elif projects is not None:
        for k in [k for k in health_rechecks if k[0] in projects and k not in recheck_delays]:
            health_rechecks.pop(k, None)
    else:
        for k in [k for k in health_rechecks if k not in recheck_delays]:
            health_rechecks.pop(k, None)
    for k, delay_s in recheck_delays.items():
        health_rechecks[k] = mono + delay_s


def _quota_phase(pools: list[dict], at: int) -> list[tuple[bool, bool]]:
    # 百分比未变也可能跨过临期或重置点，仍需让看板重新计算。
    return [(left == 0, left <= routing.EXPIRY_BOOST_HOURS)
            for pool in pools for window in pool["windows"]
            if (left := routing._resets_hours(window.get("resetsAt"), at)) is not None]


def _quota_is_fresh(data: dict, when: int) -> bool:
    if data.get("error") is not None or not data.get("at") or not data.get("pools"):
        return False
    if not 0 <= when - data["at"] < QUOTA_FRESH_MS:
        return False
    for pool in data["pools"]:
        for window in pool.get("windows") or []:
            if routing._resets_hours(window.get("resetsAt"), when) == 0:
                return False
    return True


def record_quota(found: list[dict], sampled_at: int, error: str | None = None) -> dict:
    global quota, _last_quota_phase, _last_quota_attempt_at
    if not found:
        error = error or "没有查到额度"
    previous = quota
    quota = {"pools": found or previous["pools"], "at": sampled_at if found else previous["at"], "error": error}
    _last_quota_attempt_at = sampled_at
    # 查询失败时保留最后成功时间，额度阶段仍随本次采样时间推进。
    previous_phase, _last_quota_phase = _last_quota_phase, _quota_phase(quota["pools"], sampled_at)
    if quota["pools"] != previous["pools"] or error != previous["error"] or _last_quota_phase != previous_phase:
        bump()
    return quota


def _do_refresh_quota() -> dict:
    try:
        found, error = pools(), None
    except (OSError, subprocess.TimeoutExpired):
        found, error = [], "Orca 没有响应"
    return record_quota(found, now(), error)


def refresh_quota() -> None:
    _quota_flight.run(_do_refresh_quota)


def ensure_quota(force: bool = False) -> dict:
    """按需获取额度快照，未过期直接复用，并发请求合并为一次查询。"""
    t = now()
    if not force:
        if _quota_is_fresh(quota, t):
            return quota
        if quota.get("error") is not None and 0 <= t - _last_quota_attempt_at < QUOTA_ERROR_COOLDOWN_MS:
            return quota
    return _quota_flight.run(_do_refresh_quota)


def _do_refresh_models() -> None:
    """同步只在目录内容变化时写库。仍向 Orca 实查，手动刷新沿用原路径。"""
    global _last_models_attempt_at
    _last_models_attempt_at = now()
    entries, error = models.fetch_orca_models()
    if error or not entries:
        error = error or "未发现可用模型"
        if error != models.meta["error"]:
            models.meta["error"] = error
            bump()
        return

    # 与 sync_entries 一样，只比较本次成功返回的 agent，不覆盖手动禁用标记。
    agents = {e["agent"] for e in entries}
    fields = ("agent", "model_id", "pool", "family", "label", "efforts", "is_small")
    with read() as s:
        rows = s.execute(select(*(getattr(ModelCatalog, k) for k in fields)).where(
            ModelCatalog.agent.in_(agents), ModelCatalog.available.is_(True)))
        current = {(r.agent, r.model_id): tuple(r) for r in rows}
    incoming = {(e["agent"], e["model_id"]): tuple(e.get(k) for k in fields) for e in entries}
    if incoming != current or len(incoming) != len(entries):
        models.sync_entries(entries)
        return
    recovered = models.meta["error"] is not None
    models.meta.update(at=now(), error=None)
    if recovered:
        bump()


def refresh_models() -> None:
    """周期同步只在目录内容变化时写库。仍向 Orca 实查，手动刷新沿用原路径。"""
    _models_flight.run(_do_refresh_models)


def ensure_models(force: bool = False) -> None:
    """按需同步模型目录，有效期内直接复用，并发请求合并为一次查询。"""
    from . import db

    if db._engine is None:
        return
    t = now()
    if not force:
        if models.meta["error"] is None and models.meta["at"] and 0 <= t - models.meta["at"] < MODEL_FRESH_MS:
            return
        if models.meta["error"] is not None and 0 <= t - _last_models_attempt_at < MODEL_ERROR_COOLDOWN_MS:
            return
    _models_flight.run(_do_refresh_models)


def _apply_dispatch_result(
    n: int,
    seen: dict | None,
    info: dict | None,
    running: dict[int, Watch],
    settling: dict[int, Settle],
    unregistered_deadlines: dict[int, int],
    *,
    started_live: bool,
    mono: float,
    watcher: SessionWatcher | None = None,
) -> None:
    apply_dispatch_result(
        n, seen, info, running, settling, unregistered_deadlines,
        started_live=started_live, mono=mono, now_ms=now(), every=EVERY,
        quiet_min=QUIET, unseen_min=UNSEEN, confirm_lost_checks=CONFIRM_LOST_CHECKS,
        unknown_backoff_max_mult=UNKNOWN_BACKOFF_MAX_MULT, watcher=watcher,
    )


def _check_one(
    n: int,
    running: dict[int, Watch],
    settling: dict[int, Settle],
    unregistered_deadlines: dict[int, int],
    *,
    started_live: bool,
    fallback_settling: bool = False,
    watcher: SessionWatcher | None = None,
    pre_seen=_UNSET,
    bound_files: tuple[Path, ...] | list[Path] = (),
    rediscover: bool = True,
    fresh: bool = False,
) -> None:
    """按派工隔离异常：单项失败只推迟该项到下一周期重试，避免空转或阻断其他项。"""
    try:
        seen, info = _check_detail(
            n, fresh=fresh, pre_seen=pre_seen, bound_files=bound_files, rediscover=rediscover,
        )
    except Exception:
        traceback.print_exc()
        next_at = time.monotonic() + EVERY
        if n in running:
            running[n].next_at = next_at
        elif n in settling:
            settling[n].next_at = next_at
        elif fallback_settling:
            settling[n] = Settle(n=n, next_at=next_at)
        else:
            running[n] = Watch(n=n, next_at=next_at, started_live=started_live)
        return
    _apply_dispatch_result(
        n, seen, info, running, settling, unregistered_deadlines,
        started_live=started_live, mono=time.monotonic(), watcher=watcher,
    )


def _probe_running_liveness(
    w: Watch,
    running: dict[int, Watch],
    settling: dict[int, Settle],
    unregistered_deadlines: dict[int, int],
    watcher: SessionWatcher | None,
) -> None:
    """对活跃未停泊派工执行纯轻量 Orca 探活：无变化时不读写库、不访问会话文件、不刷新额度。"""
    if not w.ref:
        _check_one(w.n, running, settling, unregistered_deadlines, started_live=w.started_live, watcher=watcher)
        return
    try:
        seen = look(w.ref)
    except Exception:
        traceback.print_exc()
        w.next_at = time.monotonic() + EVERY
        return
    mono = time.monotonic()
    idle = int((now() - w.last_beat) / 60000) if w.last_beat else 0
    new_problem = _resolve_problem(w.problem, seen, idle)
    verify_needed = bool(w.action == START_UNKNOWN and seen and seen.get("liveness") == "live" and seen.get("state") == "running")
    if not verify_needed and seen == w.last_seen and new_problem == w.problem:
        if advance_unchanged_liveness(
            w, seen, mono, every=EVERY, quiet_min=QUIET, unseen_min=UNSEEN,
            confirm_lost_checks=CONFIRM_LOST_CHECKS, unknown_backoff_max_mult=UNKNOWN_BACKOFF_MAX_MULT,
        ):
            running.pop(w.n, None)
            usage.forget(w.ref)
            if watcher is not None:
                watcher.unwatch(w.n)
        return
    _check_one(
        w.n, running, settling, unregistered_deadlines,
        started_live=w.started_live, watcher=watcher, pre_seen=seen,
        bound_files=w.bound_files, rediscover=not w.bound_files, fresh=_is_parkable_problem(new_problem),
    )


def _refresh_usage_only(
    w: Watch,
    running: dict[int, Watch],
    settling: dict[int, Settle],
    unregistered_deadlines: dict[int, int],
    watcher: SessionWatcher | None,
    *,
    rediscover: bool,
) -> None:
    if monitor_watch_usage.refresh_running_usage(
        w, watcher, rediscover=rediscover, check_lock=_check,
        can_apply_usage=_can_apply_usage, quiet_min=QUIET, unseen_min=UNSEEN,
    ):
        _check_one(
            w.n, running, settling, unregistered_deadlines,
            started_live=w.started_live, fallback_settling=not w.parked and w.problem is None,
            watcher=watcher, bound_files=w.bound_files,
            rediscover=rediscover or not w.bound_files, fresh=True,
        )


def _refresh_settling_usage(
    st: Settle,
    running: dict[int, Watch],
    settling: dict[int, Settle],
    unregistered_deadlines: dict[int, int],
    watcher: SessionWatcher | None,
    *,
    rediscover: bool,
) -> None:
    if monitor_watch_usage.refresh_settling_usage(
        st, watcher, rediscover=rediscover, check_lock=_check, can_apply_usage=_can_apply_usage,
    ):
        _check_one(
            st.n, running, settling, unregistered_deadlines,
            started_live=False, fallback_settling=True, watcher=watcher,
        )


def _check_due_leases(leases: dict[str, int], now_ms: int) -> None:
    due = [pid for pid, exp in leases.items() if exp <= now_ms]
    if not due:
        return
    expired_any = False
    with read() as s:
        rows = {r.project: r.expires_at for r in s.scalars(select(Lease).where(Lease.project.in_(due)))}
    for pid in due:
        exp = rows.get(pid)
        if exp and exp > now_ms:
            leases[pid] = exp
        else:
            leases.pop(pid, None)
            expired_any = True
    if expired_any:
        bump()


def _check_due_unregistered(deadlines: dict[int, int], now_ms: int) -> None:
    due = [n for n, dl in deadlines.items() if dl <= now_ms]
    if not due:
        return
    overdue: set[int] = set()
    with read() as s:
        rows = {
            r.n: (r.state, r.ref, r.token_hash, r.problem, r.last_beat)
            for r in s.execute(select(
                Dispatch.n, Dispatch.state, Dispatch.ref, Dispatch.token_hash, Dispatch.problem, Dispatch.last_beat
            ).where(Dispatch.n.in_(due)))
        }
    for n in due:
        row = rows.get(n)
        if not row or row[0] != "running" or row[1] is not None or row[2] is None or row[3] is not None:
            deadlines.pop(n, None)
            continue
        actual_deadline = unregistered_deadline(row[4])
        if actual_deadline > now_ms:
            deadlines[n] = actual_deadline
        else:
            overdue.add(n)
    if not overdue:
        return
    marked = _mark_unregistered(overdue)
    for n in marked:
        deadlines.pop(n, None)
    remaining = overdue - marked
    if remaining:
        with read() as s:
            still = {
                r.n: (r.state, r.ref, r.token_hash, r.problem, r.last_beat)
                for r in s.execute(select(
                    Dispatch.n, Dispatch.state, Dispatch.ref, Dispatch.token_hash, Dispatch.problem, Dispatch.last_beat
                ).where(Dispatch.n.in_(remaining)))
            }
        for n in remaining:
            row = still.get(n)
            if not row or row[0] != "running" or row[1] is not None or row[2] is None or row[3] is not None:
                deadlines.pop(n, None)
            else:
                deadlines[n] = unregistered_deadline(row[4])


def _next_timeout(
    running: dict[int, Watch],
    settling: dict[int, Settle],
    delayed: dict[int, tuple[bool, float]],
    unregistered_deadlines: dict[int, int],
    leases: dict[str, int],
    health_rechecks: dict[tuple[str, str], float],
) -> float | None:
    return monitor_watch.next_timeout(
        running, settling, delayed, unregistered_deadlines, leases, health_rechecks, now(),
    )


def _bootstrap(
    running: dict[int, Watch],
    settling: dict[int, Settle],
    unregistered_deadlines: dict[int, int],
    leases: dict[str, int],
    health_rechecks: dict[tuple[str, str], float],
    watcher: SessionWatcher | None = None,
) -> None:
    with read() as s:
        todo = s.execute(select(
            Dispatch.n, Dispatch.state, Dispatch.ref, Dispatch.token_hash,
            Dispatch.problem, Dispatch.last_beat, Dispatch.settled,
        ).where(or_(Dispatch.state == "running", Dispatch.ref.is_not(None) & Dispatch.settled.is_(False)))).all()
        leases.update(s.execute(select(Lease.project, Lease.expires_at).where(Lease.expires_at > now())).all())
    initial_checks: list[tuple[int, bool]] = []
    for n, state, ref, token_hash, problem, last_beat, settled in todo:
        if state == "running":
            if ref is None:
                if token_hash is not None and problem is None:
                    unregistered_deadlines[n] = unregistered_deadline(last_beat)
            elif not _is_parkable_problem(problem):
                initial_checks.append((n, False))
        elif ref is not None and not settled:
            initial_checks.append((n, True))
    try:
        _check_due_unregistered(unregistered_deadlines, now())
    except Exception:
        traceback.print_exc()
    for n, is_settling in initial_checks:
        if _stop.is_set():
            return
        _check_one(n, running, settling, unregistered_deadlines, started_live=False, fallback_settling=is_settling, watcher=watcher)
    if _stop.is_set():
        return
    _run_health_check(health_rechecks)
    if _stop.is_set():
        return
    if not quota["at"]:
        try:
            refresh_quota()
        except Exception:
            traceback.print_exc()
    if _stop.is_set():
        return
    if not models.meta["at"]:
        try:
            refresh_models()
        except Exception:
            traceback.print_exc()


def _loop():
    running: dict[int, Watch] = {}
    settling: dict[int, Settle] = {}
    delayed: dict[int, tuple[bool, float]] = {}
    unregistered_deadlines: dict[int, int] = {}
    leases: dict[str, int] = {}
    health_rechecks: dict[tuple[str, str], float] = {}
    watcher = SessionWatcher()
    if watcher.enabled:
        monitor_events.set_monitor_wake_hook(watcher.wake)
    try:
        try:
            _bootstrap(running, settling, unregistered_deadlines, leases, health_rechecks, watcher)
        except Exception:
            traceback.print_exc()

        while not _stop.is_set():
            had_loop_error = False
            try:
                batch = monitor_events.drain_monitor()
                mono = time.monotonic()
                due_checks = merge_batch_dispatches(
                    batch, running, settling, delayed, unregistered_deadlines, watcher, mono,
                    quiet_min=QUIET, unseen_min=UNSEEN,
                )
                if batch.tasks:
                    with read() as s:
                        rows = s.execute(select(Dispatch.n, Dispatch.state, Dispatch.problem).where(
                            Dispatch.task.in_(batch.tasks),
                            Dispatch.ref.is_not(None),
                            or_(Dispatch.state == "running", Dispatch.settled.is_(False)),
                        )).all()
                    for n, state, problem in rows:
                        if state != "running" or not _is_parkable_problem(problem):
                            prev_live, prev_settle = due_checks.get(n, (False, False))
                            due_checks[n] = (prev_live or (n in running and running[n].started_live), prev_settle or (state != "running"))
                for pid in batch.lease_removals:
                    leases.pop(pid, None)
                leases.update(batch.lease_updates)
                for k in batch.health_clears:
                    health_rechecks.pop(k, None)
                health_rechecks.update(batch.health_rechecks)
                if batch.health_all:
                    _run_health_check(health_rechecks, reset_recovery=True)
                elif batch.health_projects:
                    _run_health_check(health_rechecks, projects=batch.health_projects, reset_recovery=True)

                mono = time.monotonic()
                due_health = {k for k, ready_at in health_rechecks.items() if ready_at <= mono}
                if due_health:
                    for k in due_health:
                        health_rechecks.pop(k, None)
                    _run_health_check(health_rechecks, keys=due_health)
                for n in [k for k, (_, ready_at) in delayed.items() if ready_at <= mono]:
                    live, _ = delayed.pop(n)
                    prev_live, prev_settle = due_checks.get(n, (False, False))
                    due_checks[n] = (prev_live or live, prev_settle)

                now_ms = now()
                _check_due_leases(leases, now_ms)
                _check_due_unregistered(unregistered_deadlines, now_ms)

                for n, w in list(running.items()):
                    if w.finishing_at is not None and w.finishing_at <= mono:
                        w.finishing_at = None
                        prev_live, prev_settle = due_checks.get(n, (False, False))
                        due_checks[n] = (prev_live or w.started_live, prev_settle)
                    elif w.quiet_deadline_ms is not None and w.quiet_deadline_ms <= now_ms:
                        w.quiet_deadline_ms = None
                        prev_live, prev_settle = due_checks.get(n, (False, False))
                        due_checks[n] = (prev_live or w.started_live, prev_settle)
                for n, st in list(settling.items()):
                    if st.next_at <= mono:
                        prev_live, _ = due_checks.get(n, (False, False))
                        due_checks[n] = (prev_live, True)

                for n, (live, is_settling) in due_checks.items():
                    if _stop.is_set():
                        return
                    cur_w, cur_s = running.get(n), settling.get(n)
                    bound = cur_w.bound_files if cur_w else (cur_s.bound_files if cur_s else ())
                    _check_one(
                        n, running, settling, unregistered_deadlines,
                        started_live=live, fallback_settling=is_settling, watcher=watcher,
                        bound_files=bound, rediscover=True, fresh=is_settling,
                    )

                mono = time.monotonic()
                for w in list(running.values()):
                    if _stop.is_set():
                        return
                    if w.usage_ready_at is not None and w.usage_ready_at <= mono:
                        rediscover = w.dir_dirty or not w.bound_files
                        w.usage_ready_at, w.dir_dirty = None, False
                        _refresh_usage_only(w, running, settling, unregistered_deadlines, watcher, rediscover=rediscover)
                for st in list(settling.values()):
                    if _stop.is_set():
                        return
                    if st.usage_ready_at is not None and st.usage_ready_at <= mono:
                        rediscover = st.dir_dirty or not st.bound_files
                        st.usage_ready_at, st.dir_dirty = None, False
                        _refresh_settling_usage(st, running, settling, unregistered_deadlines, watcher, rediscover=rediscover)

                mono = time.monotonic()
                for w in list(running.values()):
                    if _stop.is_set():
                        return
                    if not w.parked and w.next_at is not None and w.next_at <= mono:
                        _probe_running_liveness(w, running, settling, unregistered_deadlines, watcher)
            except Exception:  # 核实失败不能影响平台本身，写入日志后等待下一次触发或到期
                had_loop_error = True
                traceback.print_exc()

            if _stop.is_set():
                return
            timeout = _next_timeout(running, settling, delayed, unregistered_deadlines, leases, health_rechecks)
            if had_loop_error and (timeout is None or timeout < EVERY):
                timeout = float(EVERY)
            if timeout is None or timeout > 0:
                if watcher.enabled:
                    file_dirty, dir_dirty = watcher.wait(_stop, timeout, monitor_events.monitor_pending)
                    if file_dirty or dir_dirty:
                        mark_dirty_dispatches(file_dirty, dir_dirty, running, settling, time.monotonic())
                else:
                    monitor_events.wait_monitor(_stop, timeout)
    finally:
        monitor_events.set_monitor_wake_hook(None)
        watcher.close()


def _coordinator_loop():
    try:
        coordinator_usage.refresh()
    except Exception:
        traceback.print_exc()
    while not _stop.is_set():
        monitor_events.wait_coordinator(_stop, timeout=None)
        if _stop.is_set():
            return
        while not _stop.is_set() and (monitor_events.consume_coordinator() or coordinator_usage.is_dirty()):
            try:
                coordinator_usage.refresh()
            except Exception:
                traceback.print_exc()
                break
            if coordinator_usage.last_error_at():
                break


def start():
    _stop.clear()
    threading.Thread(target=_loop, name="monitor", daemon=True).start()
    threading.Thread(target=_coordinator_loop, name="coordinator-usage", daemon=True).start()


def stop():
    _stop.set()
    monitor_events.notify_stop()


@command
def worker_info(actor: Actor, dispatch: str) -> dict:
    """现场核实一次并返回状态。"""
    n = number(dispatch, "D")
    with read() as s:
        get(s, Dispatch, n, "派工")
    seen = check(n)
    with read() as s:
        d = s.get(Dispatch, n)
        then = None
        if d.problem:
            then = (f"确认工作目录里没有要保留的改动后：ap worker {dispatch} --ended \"原因\"，再重新派工" if "没有交付" in d.problem
                    else "请用户在 Orca 里处理提示" if d.problem.startswith("停在") else "到 Orca 里看一眼，不要直接重派")
        return {"dispatch": dispatch, "task": d.task, "kind": d.kind, "state": d.state, "action": d.action, "problem": d.problem, "outcome": d.outcome,
                "orca": d.ref, "liveness": ((seen or {}).get("liveness") or "查不到") if d.ref else None,
                "idle_minutes": round((now() - d.last_beat) / 60000) if d.state == "running" else None,
                "tokens": d.tokens, "usage": d.usage, "no_tokens": d.tokens_missing, "next": then}


def _reconcile_usage(task: str | None) -> None:
    """按需核对尚未结算的派工用量，按派工隔离读取故障，短窗口内去重。"""
    with read() as s:
        q = select(Dispatch.n, Dispatch.state, Dispatch.problem, Dispatch.tokens).where(
            Dispatch.ref.is_not(None),
            Dispatch.settled.is_(False),
        )
        if task:
            q = q.where(Dispatch.task == task)
        rows = s.execute(q).all()
    candidates = [
        n for n, state, problem, tokens in rows
        if not (state == "running" and _is_parkable_problem(problem) and tokens is not None)
    ]
    for n in candidates:
        with _usage_reconcile_lock:
            mono = time.monotonic()
            last = _usage_reconcile_at.get(n)
            if last is not None and mono - last < USAGE_COALESCE_S:
                continue
            _usage_reconcile_at[n] = mono
        try:
            check(n)
        except Exception:
            traceback.print_exc()


@command
def usage_summary(actor: Actor, task: str | None = None) -> dict:
    """用量汇总。只统计平台实测到的数字，没有统计到的次数单独列出。"""
    if task:
        with read() as s:
            get(s, Task, task, "任务")
    _reconcile_usage(task)
    live_quota = ensure_quota()
    with read() as s:
        if task:
            get(s, Task, task, "任务")
        query = select(Dispatch.n, Dispatch.task, Dispatch.model, Dispatch.tokens, Dispatch.usage).order_by(Dispatch.n)
        ds = s.execute(query.where(Dispatch.task == task) if task else query).all()
        by: dict[str, dict] = {}
        for d in ds:
            if d.tokens is None:
                continue
            x = by.setdefault(d.model if task else d.task, {"dispatches": 0, "tokens": 0, "cached": 0})
            x["dispatches"] += 1
            x["tokens"] += d.tokens
            x["cached"] += (d.usage or {}).get("cached", 0)
        top = dict(sorted(by.items(), key=lambda kv: -kv[1]["tokens"])[:8])
        unknown = [f"D-{d.n}" for d in ds if d.tokens is None]
        evals = {e["pool"]: e for e in routing.evaluate_all(s, live_quota["pools"])}
        q_lines = []
        for p in live_quota["pools"]:
            e = evals.get(p["name"])
            floor = e["minRemainingPct"] if e else routing.DEFAULT_MIN_REMAINING
            wpol = e["windowPolicy"] if e else "all"
            for w in p["windows"]:
                ignored = wpol == "weekly_only" and w["name"] != "本周"
                blocked = (e and e["paused"]) or (not ignored and (100.0 - float(w["used"])) < floor)
                tag = "，已暂停" if (e and e["paused"]) else ("，不能派工" if blocked else "")
                q_lines.append(f"{p['name']} {w['name']}已用 {w['used']:g}%{tag}")
        return {"total": sum(x["tokens"] for x in by.values()), "by_model" if task else "by_task": top, "unknown": unknown[-10:], "unknown_count": len(unknown),
                "quota": q_lines, "quota_error": live_quota["error"]}


def ensure_stopped(n: int) -> None:
    """登记“未交付”前核实：还在运行时拒绝，避免两个 Worker 同时修改。"""
    seen = check(n) or {}
    if seen.get("liveness") == "live":
        raise Refused("Orca 显示这个 Worker 还在运行", next="先在 Orca 里停止它")
