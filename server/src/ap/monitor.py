"""后台核实：采集用量、检查 Worker 是否还在、刷新额度。只读 Orca 和会话文件，从不启动、停止或重派 Worker。"""
import os
import subprocess
import threading
import time
import traceback

from sqlalchemy import or_, select

from . import coordinator_usage, models, routing, usage
from . import git as g
from .config import Refused
from .core import Actor, command, get, number, trusted_config
from .db import Dispatch, Lease, ModelCatalog, Project, Release, Task, bump, log, now, read, tx
from .deploy import probe
from .dispatch_decision import verify_running
from .workers import START_UNKNOWN, find, orca, pools

EVERY = int(os.environ.get("AP_CHECK_SECONDS", "60"))
QUIET = 20  # 分钟。超过这么久没有任何动静才提醒，正常的长命令不受影响
UNSEEN = 10  # 分钟。Orca 查不到状态时，超过这么久没有动静才提醒
quota: dict = {"pools": [], "at": 0, "error": None}
_last_quota_phase: list[tuple[bool, bool]] = []
health: dict[tuple[str, str], str] = {}
_misses: dict[tuple[str, str], int] = {}
_stop = threading.Event()
_check = threading.Lock()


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


def check(n: int) -> dict | None:
    """核实一次派工，返回 Orca 状态。读取在事务外进行，写入前重新确认派工没有变化。"""
    with _check:
        with read() as s:
            ref, tool, task, since = s.execute(select(Dispatch.ref, Dispatch.tool, Dispatch.task, Dispatch.started_at)
                                                .where(Dispatch.n == n)).one()
        if not ref:
            return None
        seen = look(ref)
        u = usage.collect(tool, ref, str(g.worktree(task)), since)
        with tx() as s:
            d = s.get(Dispatch, n)
            if not d or (d.ref, d.tool, d.task, d.started_at) != (ref, tool, task, since):
                return None
            if (d.state == "running" and d.action == START_UNKNOWN and seen
                    and seen.get("liveness") == "live" and seen.get("state") == "running"):
                verify_running(s.get(Task, d.task), d)
            if u:
                if d.state == "running":
                    d.last_beat = max(d.last_beat, u.active_at)
                if u.calls:
                    d.tokens, d.tokens_missing = u.total, None
                    d.usage = {"input": u.input, "cached": u.cached, "output": u.output, "calls": u.calls, "models": u.models}
            problem = judge(seen, int((now() - d.last_beat) / 60000)) if d.state == "running" else None
            if problem != d.problem:
                if d.state == "running":
                    t = s.get(Task, d.task)
                    log(s, t.project, f"D-{n} {problem}，需要核实" if problem else f"D-{n} 恢复正常", task=t.id, category="Worker")
                d.problem = problem
            # 交付后 Worker 还会写完最后的报告，确认退出或 10 分钟不再变化后才停止采集
            quiet = now() - max(d.last_beat, u.active_at if u else 0) > 600_000
            if d.state != "running" and ((seen or {}).get("liveness") == "exited" or quiet):
                d.settled = True
                if d.tokens is None:
                    d.tokens_missing = "会话里没有用量记录" if u else "没有找到会话记录"
            changed = s.is_modified(d)
        # 用量拆分或实际模型变化时总数可能相同。提交完成后才通知，避免看板先读到旧值。
        if changed:
            bump()
        return seen


def unregistered() -> None:
    """启动过程中断，没有登记结果的派工。可能已经启动，所以只提醒，不退回。"""
    with tx() as s:
        for d in s.scalars(select(Dispatch).where(Dispatch.state == "running", Dispatch.ref.is_(None), Dispatch.token_hash.is_not(None),
                                                  Dispatch.problem.is_(None), Dispatch.last_beat < now() - UNSEEN * 60_000)):
            d.problem = "启动后没有登记结果"
            log(s, s.get(Task, d.task).project, f"D-{d.n} {d.problem}，需要核实", task=d.task, category="Worker")


def check_health() -> None:
    """定时访问已配置的地址。连续两次异常才记录，避免一次抖动就提醒。"""
    found = {}
    with read() as s:
        for p in s.scalars(select(Project).where(Project.config.is_not(None))):
            try:
                envs = trusted_config(p).get("environments") or {}
            except Refused:
                continue
            for name, e in envs.items():
                if (e.get("health") or {}).get("url"):
                    busy = s.scalar(select(Release.n).where(Release.project == p.id, Release.env == name, Release.status.in_(("部署中", "退回中"))))
                    found[(p.id, name)] = (e, bool(busy))
    for key, (e, busy) in found.items():
        if busy:
            continue
        error = probe(e["health"])
        _misses[key] = _misses.get(key, 0) + 1 if error else 0
        if error and _misses[key] < 2:
            continue
        now_ = "异常" if error else "正常"
        if health.get(key) == now_:
            continue
        before, health[key] = health.get(key), now_
        bump()
        if before or error:
            with tx() as s:
                log(s, key[0], f"{e.get('name') or key[1]}环境{f'异常：{error}' if error else '恢复正常'}", category="系统")
    for gone in set(_misses) - set(found):
        del _misses[gone]
    for gone in set(health) - set(found):
        del health[gone]
        bump()


def _quota_phase(pools: list[dict], at: int) -> list[tuple[bool, bool]]:
    # 百分比未变也可能跨过临期或重置点，仍需让看板重新计算。
    return [(left == 0, left <= routing.EXPIRY_BOOST_HOURS)
            for pool in pools for window in pool["windows"]
            if (left := routing._resets_hours(window.get("resetsAt"), at)) is not None]


def refresh_quota() -> None:
    global quota, _last_quota_phase
    try:
        found, error = pools(), None
    except (OSError, subprocess.TimeoutExpired):
        found, error = [], "Orca 没有响应"
    if not found:
        error = error or "没有查到额度"
    previous = quota
    sampled_at = now()
    quota = {"pools": found or previous["pools"], "at": sampled_at if found else previous["at"], "error": error}
    # 查询失败时保留最后成功时间，额度阶段仍随本次采样时间推进。
    previous_phase, _last_quota_phase = _last_quota_phase, _quota_phase(quota["pools"], sampled_at)
    if quota["pools"] != previous["pools"] or error != previous["error"] or _last_quota_phase != previous_phase:
        bump()


def refresh_models() -> None:
    """周期同步只在目录内容变化时写库。仍向 Orca 实查，手动刷新沿用原路径。"""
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


def _loop():
    tried = 0.0
    tried_models = 0.0
    active_leases = None
    while not _stop.is_set():
        try:
            with read() as s:
                todo = s.execute(select(Dispatch.n, Dispatch.state, Dispatch.ref.is_not(None)).where(
                    or_(Dispatch.state == "running", Dispatch.ref.is_not(None) & Dispatch.settled.is_(False)))).all()
                leases = dict(s.execute(select(Lease.project, Lease.expires_at).where(Lease.expires_at > now())).all())
            # 续租和自然失效不一定有事件，不能依赖无变化的额度采样捎带刷新。
            if active_leases is not None and leases != active_leases:
                bump()
            active_leases = leases
            for n, _, registered in todo:
                if _stop.is_set():
                    return
                if registered:
                    check(n)
            if any(not registered for _, _, registered in todo):
                unregistered()
            check_health()
            if time.monotonic() - tried > (600 if any(state == "running" and registered for _, state, registered in todo) else 1800) or not tried:
                tried = time.monotonic()
                refresh_quota()
            if time.monotonic() - tried_models > 21600 or not tried_models:
                tried_models = time.monotonic()
                refresh_models()
        except Exception:  # 核实失败不能影响平台本身，写入日志后下一轮再试
            traceback.print_exc()
        _stop.wait(EVERY)


def _coordinator_loop():
    while not _stop.is_set():
        try:
            coordinator_usage.refresh()
        except Exception:
            traceback.print_exc()
        _stop.wait(EVERY)


def start():
    threading.Thread(target=_loop, name="monitor", daemon=True).start()
    threading.Thread(target=_coordinator_loop, name="coordinator-usage", daemon=True).start()


def stop():
    _stop.set()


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


@command
def usage_summary(actor: Actor, task: str | None = None) -> dict:
    """用量汇总。只统计平台实测到的数字，没有统计到的次数单独列出。"""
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
        evals = {e["pool"]: e for e in routing.evaluate_all(s, quota["pools"])}
        q_lines = []
        for p in quota["pools"]:
            e = evals.get(p["name"])
            floor = e["minRemainingPct"] if e else routing.DEFAULT_MIN_REMAINING
            wpol = e["windowPolicy"] if e else "all"
            for w in p["windows"]:
                ignored = wpol == "weekly_only" and w["name"] != "本周"
                blocked = (e and e["paused"]) or (not ignored and (100.0 - float(w["used"])) < floor)
                tag = "，已暂停" if (e and e["paused"]) else ("，不能派工" if blocked else "")
                q_lines.append(f"{p['name']} {w['name']}已用 {w['used']:g}%{tag}")
        return {"total": sum(x["tokens"] for x in by.values()), "by_model" if task else "by_task": top, "unknown": unknown[-10:], "unknown_count": len(unknown),
                "quota": q_lines, "quota_error": quota["error"]}


def ensure_stopped(n: int) -> None:
    """登记“未交付”前核实：还在运行时拒绝，避免两个 Worker 同时修改。"""
    seen = check(n) or {}
    if seen.get("liveness") == "live":
        raise Refused("Orca 显示这个 Worker 还在运行", next="先在 Orca 里停止它")
