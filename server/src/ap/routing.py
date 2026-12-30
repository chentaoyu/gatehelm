"""多池治理与智能路由：默认四池全开、统一 1% 剩余下限，支持暂停池、分窗策略与异构审查选池。"""
from datetime import UTC, datetime
from typing import Literal

from pydantic import StrictInt
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from . import dispatch_quota
from .config import Refused
from .core import Actor, command, dispatches, get
from .db import Dispatch, PoolPolicy, Project, Task, bump, log, now, read, tx
from .dispatch_quota import Snapshot, snapshot
from .review_policy import Who, advice, builder_families, builders, named, objections, rule_for

POOLS = ("claude", "codex", "antigravity:gemini", "antigravity:claude/gpt")
DEFAULT_MIN_REMAINING = 1.0  # 默认剩余下限 1%（已用 > 99% 停派）
WINDOW_POLICIES = ("all", "weekly_only")
EXPIRY_BOOST_HOURS = 48.0
EXPIRY_BOOST_MIN_REMAINING = 15.0
WEEK_HOURS = 168.0

DISABLED_MODELS = frozenset({"claude-fable-5-2"})
SMALL_MODELS = frozenset({"gemini-4-hydrogen", "claude-haiku-5-5", "gpt-6-luna"})

# 每个池在不同档位（lead / sub）下的离线兜底默认模型（在线优先从动态模型库 model_catalog 选取）
CATALOG: dict[str, dict[str, tuple[str, str, str]]] = {
    "claude": {
        "lead": ("claude", "claude-opus-5-6", "high"),
        "sub": ("claude", "claude-sonnet-5-6", "medium"),
    },
    "codex": {
        "lead": ("codex", "gpt-6.3-astra", "high"),
        "sub": ("codex", "gpt-6.2-sol", "medium"),
    },
    "antigravity:gemini": {
        "lead": ("antigravity", "gemini-4-neon", "high"),
        "sub": ("antigravity", "gemini-helium", "medium"),
    },
    "antigravity:claude/gpt": {
        "lead": ("antigravity", "claude-opus-5-5", "high"),
        "sub": ("antigravity", "claude-sonnet-5-5", "medium"),
    },
}

ROLE_PREFERENCE: dict[str, tuple[str, ...]] = {
    "general": ("codex", "antigravity:gemini", "antigravity:claude/gpt", "claude"),
    "backend": ("antigravity:gemini", "codex", "antigravity:claude/gpt", "claude"),
    "frontend": ("antigravity:claude/gpt", "claude", "codex", "antigravity:gemini"),
    "jobs": ("codex", "antigravity:gemini", "antigravity:claude/gpt", "claude"),
    "algo": ("antigravity:gemini", "antigravity:claude/gpt", "claude", "codex"),
    "qa": ("codex", "antigravity:gemini", "antigravity:claude/gpt", "claude"),
}


def pool_of(agent: str, model: str = "") -> str:
    """将 agent + model 映射到平台逻辑额度池。"""
    from .workers import model_family

    a = agent.lower()
    if a != "antigravity":
        return a
    return "antigravity:gemini" if (named(model) or model_family(a, model)) == "gemini" else "antigravity:claude/gpt"


def validate_model_guard(model: str | None, risk: str, s: Session | None = None) -> None:
    if not model:
        return
    m = model.strip()
    from . import models as mod_cat

    if (mod_cat.is_disabled(s, m) if s is not None else (m in DISABLED_MODELS)):
        raise Refused(f"模型 {m} 已禁用")
    if risk in ("medium", "high") and (mod_cat.is_small_model(s, m) if s is not None else (m in SMALL_MODELS)):
        raise Refused(f"中、高风险任务不能使用轻量小模型 {m}", next="改用标准或主力模型")


def policies(s: Session) -> dict[str, dict]:
    """读取全部默认池的有效策略（默认全开、下限 1%、校验全部窗口）。"""
    rows = {r.pool: r for r in s.scalars(select(PoolPolicy))}
    out = {}
    for name in POOLS:
        r = rows.get(name)
        out[name] = {
            "pool": name,
            "paused": bool(r.paused) if r else False,
            "pauseReason": r.pause_reason if r else None,
            "minRemainingPct": float(r.min_remaining_pct) if r else DEFAULT_MIN_REMAINING,
            "windowPolicy": r.window_policy if r else "all",
            "updatedAt": r.updated_at if r else 0,
        }
    return out


def _resets_hours(resets_at, now_ms: int) -> float | None:
    if isinstance(resets_at, (int, float)) and resets_at > 0:
        ms = resets_at * 1000 if resets_at < 10**12 else resets_at
        return max(0.0, (ms - now_ms) / 3_600_000)
    if isinstance(resets_at, str) and resets_at:
        try:
            dt = datetime.fromisoformat(resets_at.replace("Z", "+00:00"))
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=UTC)
            return max(0.0, (dt.timestamp() * 1000 - now_ms) / 3_600_000)
        except ValueError:
            return None
    return None


def evaluate_pool(name: str, policy: dict, quota_windows: list[dict] | None, now_ms: int | None = None) -> dict:
    """评估单个额度池是否可派工，计算剩余百分比、松弛度与临期加速标记。"""
    t = now() if now_ms is None else now_ms
    floor = float(policy["minRemainingPct"])
    wpol = policy["windowPolicy"]
    wins = list(quota_windows or [])
    checked = [w for w in wins if w.get("name") == "本周"] if wpol == "weekly_only" else wins
    if wpol == "weekly_only" and not checked:
        checked = wins
    weekly = next((w for w in wins if w.get("name") == "本周"), None)
    max_used = max((float(w["used"]) for w in checked), default=None)
    min_rem = None if max_used is None else round(max(0.0, 100.0 - max_used), 2)
    weekly_rem = None if weekly is None else round(max(0.0, 100.0 - float(weekly["used"])), 2)
    left_h = _resets_hours(weekly.get("resetsAt"), t) if weekly else None
    slack = None
    expiry_boost = False
    if weekly is not None and left_h is not None:
        elapsed_pct = max(0.0, min(100.0, (WEEK_HOURS - left_h) / WEEK_HOURS * 100.0))
        slack = round(elapsed_pct - float(weekly["used"]), 2)
        expiry_boost = left_h <= EXPIRY_BOOST_HOURS and (weekly_rem or 0.0) >= EXPIRY_BOOST_MIN_REMAINING

    available, reason = True, None
    if policy["paused"]:
        available = False
        reason = f"{name} 已暂停" + (f"（{policy['pauseReason']}）" if policy.get("pauseReason") else "")
    elif not checked:
        available = False
        reason = f"查不到 {name} 的额度"
    elif any(_resets_hours(w.get("resetsAt"), t) == 0 for w in checked):
        available = False
        reason = f"{name} 的额度窗口已过期，请刷新"
    elif min_rem is not None and min_rem < floor:
        available = False
        reason = f"{name} 的额度已用 {max_used:g}%（剩余 {min_rem:g}% < 下限 {floor:g}%）"

    return {
        **policy,
        "available": available,
        "reason": reason,
        "maxUsedPct": max_used,
        "minRemaining": min_rem,
        "weeklyRemaining": weekly_rem,
        "weeklyLeftHours": None if left_h is None else round(left_h, 2),
        "slackPct": slack,
        "expiryBoost": expiry_boost,
        "windows": wins,
    }


def evaluate_all(s: Session, quota_pools: list[dict], now_ms: int | None = None) -> list[dict]:
    by_pool = {p["name"]: p.get("windows", []) for p in quota_pools}
    pols = policies(s)
    return [evaluate_pool(name, pols[name], by_pool.get(name), now_ms) for name in POOLS]


def check_quota(s: Session, agent: str, model: str, quota_pools: list[dict], now_ms: int | None = None) -> tuple[str, list[str]] | None:
    """供派工前硬校验使用。返回 (拒绝原因, 可用池列表) 或 None。"""
    return quota_failure(pool_of(agent, model), evaluate_all(s, quota_pools, now_ms))


def quota_failure(target, evaluations):
    evals = {e["pool"]: e for e in evaluations}
    info = evals.get(target)
    if info is None:
        return f"未知额度池 {target}", [f"{e['pool']} 已用 {e['maxUsedPct']:g}%" for e in evals.values() if e["available"]]
    if info["available"]:
        return None
    left = [f"{e['pool']} 已用 {e['maxUsedPct']:g}%" for e in evals.values() if e["available"] and e["maxUsedPct"] is not None]
    return info["reason"] or f"{target} 不可用", left


def require_model(s, agent, model, pool, risk):
    from .models import supports_override

    if agent.lower() not in ("codex", "claude", "antigravity") or pool not in POOLS or pool_of(agent, model) != pool:
        raise Refused("执行器和最终模型对应的额度池不一致或未知")
    if model in ("", "默认", "未提供"):
        return
    validate_model_guard(model, risk, s)
    if not supports_override(s, pool, model, named(model)):
        raise Refused("此池不提供指定模型，请检查 ap models list")


def recommend(s: Session, task_id: str, *, review: bool = False, role: str = "general",
              quota_pools: list[dict] | None = None, now_ms: int | None = None, override: str | None = None,
              quota: Snapshot | None = None, trace: dict | None = None) -> dict:
    """按原有顺序推荐。即使全部剔除也保留候选和策略，负载只用于解释。"""
    from . import models as mod_cat
    from .workers import model_family

    t = get(s, Task, task_id, "任务")
    ds = dispatches(s, task_id)
    tier = "lead" if (review or t.risk in ("medium", "high")) else "sub"
    pref_key = "qa" if review else (role if role in ROLE_PREFERENCE else "general")
    order = {p: i for i, p in enumerate(ROLE_PREFERENCE[pref_key])}
    when = now() if now_ms is None else now_ms
    quota = quota or snapshot(quota_pools or [], when)
    if trace is None:
        trace = {}
    trace.update(policy="pace-v1", evaluatedAt=when, quota=quota.describe(when),
                 risk=t.risk, role=pref_key, tier=tier, candidates=[], recommendation=None)
    rule = rule_for(s.get(Project, t.project), t)
    families = builders(ds)[0] if rule and review else builder_families(ds)
    evals = quota.evaluate(s, when)
    trace.update(reviewPolicy=rule, candidates=evals)
    load = dict(s.execute(select(Dispatch.pool, func.count()).where(
        Dispatch.state == "running", Dispatch.pool.in_(POOLS)).group_by(Dispatch.pool)).all())
    eligible = []
    for e in evals:
        pool = e["pool"]
        agent, model, effort, source = mod_cat.resolve_tier(s, pool, tier)
        if override:
            model, source = override, "override"
        fam = named(model) if rule else named(model) or model_family(agent, model)
        same_family = bool(review and fam in families)
        e.update(agent=agent, model=model, effort=effort, family=fam, modelSource=source, running=load.get(pool, 0),
                 preference=order[pool], sameFamily=same_family, eligible=False)
        if not e["available"]:
            continue
        why = objections(rule, t, ds, Who(agent, model, fam)) if review else []
        if rule and not fam:
            why.append("家族未知，请用 --model 写明完整模型名")
        try:
            require_model(s, agent, model, pool, t.risk)
        except Refused as exc:
            why.append(exc.message)
        if why:
            e["reason"] = f"{model} 不合格：{'；'.join(why)}"
            if same_family:
                e["reason"] += "（同族）"
            continue
        e["eligible"] = True
        eligible.append((e, agent, model, effort, fam, same_family))

    if not eligible:
        reasons = [f"{e['pool']}：{e['reason']}" for e in evals]
        if rule and review:
            raise Refused("没有合格的跨模型审查者", [*reasons, f"适用规则：{rule}"],
                          f"{advice(task_id, ds)}。额度不足或已暂停的池，等额度重置或用 ap pool resume 恢复后重试")
        if rule:
            reasons.append(f"适用规则：{rule}")
        raise Refused("没有可用的额度池或异构候选", reasons, "调整池策略（ap pool list）或换用其他模型")

    eligible.sort(key=lambda item: (
        1 if item[5] else 0,
        0 if item[0]["expiryBoost"] else 1,
        -(item[0]["slackPct"] if item[0]["slackPct"] is not None else -999.0),
        -(item[0]["minRemaining"] if item[0]["minRemaining"] is not None else -1.0),
        order.get(item[0]["pool"], 99),
    ))
    for rank, item in enumerate(eligible, 1):
        item[0]["rank"] = rank
    best_e, agent, model, effort, fam, same_family = eligible[0]
    why = (f"临期优先（剩 {best_e['weeklyLeftHours']}h，余 {best_e['weeklyRemaining']}%）" if best_e["expiryBoost"]
           else f"pace 均衡（余 {best_e['minRemaining']}%，松弛 {best_e['slackPct']}%）" if best_e["slackPct"] is not None
           else f"余量优先（剩余 {best_e['minRemaining']}%）")
    if review and families:
        why += f" · 同族兜底（{fam}）" if same_family else f" · 异构避开 {','.join(sorted(families))}"
    if rule:
        why += f" · {rule}"
    trace["recommendation"] = dict(agent=agent, model=model, family=fam, effort=effort, pool=best_e["pool"], reason=why)
    return {
        "task": task_id,
        "review": review,
        "role": pref_key,
        "tier": tier,
        "agent": agent,
        "model": model,
        "effort": effort,
        "family": fam,
        "pool": best_e["pool"],
        "reason": why,
        "pools": evals, "quota": trace["quota"], "policy": trace["policy"], "evaluatedAt": when,
    }


def _check_pool_name(pool: str) -> None:
    if pool not in POOLS:
        raise Refused(f"未知额度池 {pool}，可选：{'、'.join(POOLS)}")


@command
def pool_list(actor: Actor, quota_pools: list[dict] | None = None) -> dict:
    """查看全部额度池策略与实时余量。"""
    quota = snapshot(quota_pools, cache=True)
    when = now()
    with read() as s:
        return {"pools": quota.evaluate(s, when), "quotaAt": quota.at, "quota": quota.describe(when),
                "quotaError": None if quota.status(when) == "fresh" else quota.status(when)}


@command
def check_quota_cmd(actor: Actor, agent: str, model: str = "", task: str | None = None, quota_pools: list[dict] | None = None,
                    quota_at: int | None = None, quota_failed: bool = False) -> dict:
    """派工前按数据库池策略校验额度、暂停状态与模型守卫。"""
    quota = snapshot(quota_pools, quota_at, quota_failed, cache=True)
    with read() as s:
        pool = pool_of(agent, model)
        require_model(s, agent, model, pool, get(s, Task, task, "任务").risk if task else "low")
        when = now()
        bad = quota_failure(pool, quota.evaluate(s, when))
        if bad:
            return {"ok": False, "error": bad[0], "available": bad[1], "quota": quota.describe(when)}
        return {"ok": True, "pool": pool, "quota": quota.describe(when)}


@command
def pool_pause(actor: Actor, pool: str, reason: str = "") -> dict:
    """暂停指定额度池，立即阻止后续自动和手动派工。"""
    from .report import _clean

    _check_pool_name(pool)
    clean_reason = _clean(reason).strip()[:200] or None
    with tx() as s:
        row = s.get(PoolPolicy, pool) or PoolPolicy(pool=pool, min_remaining_pct=DEFAULT_MIN_REMAINING, window_policy="all")
        row.paused = True
        row.pause_reason = clean_reason
        row.updated_at = now()
        s.add(row)
        log(s, "_platform", f"暂停额度池 {pool}" + (f"：{clean_reason}" if clean_reason else ""), source=actor.source, actor=actor.label)
    bump()
    return {"pool": pool, "paused": True, "reason": clean_reason}


@command
def pool_resume(actor: Actor, pool: str) -> dict:
    """恢复指定额度池。"""
    _check_pool_name(pool)
    with tx() as s:
        row = s.get(PoolPolicy, pool) or PoolPolicy(pool=pool, min_remaining_pct=DEFAULT_MIN_REMAINING, window_policy="all")
        row.paused = False
        row.pause_reason = None
        row.updated_at = now()
        s.add(row)
        log(s, "_platform", f"恢复额度池 {pool}", source=actor.source, actor=actor.label)
    bump()
    return {"pool": pool, "paused": False}


@command
def pool_config(actor: Actor, pool: str, min_remaining_pct: float | None = None,
                window_policy: Literal["all", "weekly_only"] | None = None) -> dict:
    """配置单池剩余下限（0–90%）与校验窗口策略（all / weekly_only）。"""
    _check_pool_name(pool)
    if min_remaining_pct is not None and not (0.0 <= min_remaining_pct <= 90.0):
        raise Refused("min_remaining_pct 须在 0 到 90 之间")
    if window_policy is not None and window_policy not in WINDOW_POLICIES:
        raise Refused(f"window_policy 须为 {' 或 '.join(WINDOW_POLICIES)}")
    if min_remaining_pct is None and window_policy is None:
        raise Refused("请至少提供 --min-remaining 或 --window-policy 之一")
    with tx() as s:
        row = s.get(PoolPolicy, pool) or PoolPolicy(pool=pool, min_remaining_pct=DEFAULT_MIN_REMAINING, window_policy="all")
        if min_remaining_pct is not None:
            row.min_remaining_pct = float(min_remaining_pct)
        if window_policy is not None:
            row.window_policy = window_policy
        row.updated_at = now()
        s.add(row)
        eff_min, eff_win = row.min_remaining_pct, row.window_policy
        log(s, "_platform", f"更新额度池 {pool}：下限 {eff_min:g}% · 窗口 {eff_win}", source=actor.source, actor=actor.label)
    bump()
    return {"pool": pool, "minRemainingPct": eff_min, "windowPolicy": eff_win}


@command
def route(actor: Actor, task: str = "", review: bool = False, role: str = "general", quota_pools: list[dict] | None = None,
          model: str | None = None, quota_at: int | None = None, quota_failed: bool = False,
          shadow: bool | None = None, replay: bool = False, project: str | None = None,
          dispatch: str | None = None, topic: str | None = None, policy_version: str | None = None,
          snapshot: dict | None = None, allow_synthetic: bool = False, limit: StrictInt = 20) -> dict:
    """只读试算最佳模型与额度池；支持附加有界影子摘要及主会话只读离线回放。"""
    if replay:
        from . import replay as replay_mod

        return replay_mod.run_replay(
            actor,
            project=project,
            task=task or None,
            dispatch=dispatch,
            topic=topic,
            policy_version=policy_version,
            snapshot=snapshot,
            allow_synthetic=allow_synthetic,
            limit=limit,
        )
    if any(x is not None for x in (project, dispatch, topic, policy_version, snapshot)):
        raise Refused("project、dispatch、topic、policy_version、snapshot 仅用于 replay=true 离线回放")
    if not task or not task.strip():
        raise Refused("请提供任务编号 task，或设 replay=true 进入离线回放")
    quota = dispatch_quota.snapshot(quota_pools, quota_at, quota_failed, cache=True)
    with read() as s:
        trace: dict = {}
        result = recommend(s, task, review=review, role=role, quota=quota, override=model, trace=trace)
        t = s.get(Task, task)
        if t is None:
            return result
        from . import shadow as shadow_mod
        from .quota_forecast import POLICY_VERSION

        attach, skip_reason = shadow_mod.should_attach(actor, t.project, shadow=shadow, allow_synthetic=allow_synthetic)
        if attach:
            try:
                result["shadow"] = shadow_mod.evaluate_route_shadow(
                    s,
                    result,
                    trace,
                    task_id=task,
                    review=review,
                    role=role,
                    allow_synthetic=allow_synthetic,
                )
            except Exception:
                result["shadow"] = shadow_mod.shadow_error_summary(POLICY_VERSION)
        elif shadow is True:
            result["shadow"] = {
                "enabled": False,
                "status": "skipped",
                "policyVersion": POLICY_VERSION,
                "reason": skip_reason,
                "appliedToDecision": False,
                "sideEffects": {"writesPerformed": 0, "extraQuotaCalls": 0, "dispatchesTriggered": 0},
            }
        return result
