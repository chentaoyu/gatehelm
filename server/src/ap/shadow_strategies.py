"""影子策略常量、并列规则、分歧说明与 route 有界摘要裁剪（只读无副作用）。"""
from __future__ import annotations

from typing import Any

from .dispatch_redaction import _clean

DISABLED_MODELS = frozenset({"claude-fable-5-2"})
SMALL_MODELS = frozenset({"gemini-4-hydrogen", "claude-haiku-5-5", "gpt-6-luna"})

ROLE_PREFERENCE: dict[str, tuple[str, ...]] = {
    "general": ("codex", "antigravity:gemini", "antigravity:claude/gpt", "claude"),
    "backend": ("antigravity:gemini", "codex", "antigravity:claude/gpt", "claude"),
    "frontend": ("antigravity:claude/gpt", "claude", "codex", "antigravity:gemini"),
    "jobs": ("codex", "antigravity:gemini", "antigravity:claude/gpt", "claude"),
    "algo": ("antigravity:gemini", "antigravity:claude/gpt", "claude", "codex"),
    "qa": ("codex", "antigravity:gemini", "antigravity:claude/gpt", "claude"),
}

DISQUALIFICATION_TEXT: dict[str, str] = {
    "pool_paused": "额度池已暂停",
    "snapshot_stale": "额度快照已过期",
    "snapshot_clock_skew": "额度快照时间戳晚于当前评估时钟",
    "quota_failed": "额度查询失败",
    "quota_waived": "已跳过额度查询",
    "directory_mode": "仅建目录未查额度",
    "quota_missing": "缺少额度窗口数据",
    "window_expired": "额度窗口已到重置边界并过期",
    "below_floor": "剩余额度低于配置下限",
    "model_disabled": "模型已禁用",
    "small_model_blocked": "中高风险任务禁用轻量小模型",
    "model_unsupported": "该池不支持指定模型",
    "family_unknown": "模型家族未知",
    "same_family_disallowed": "审查者与实现者同族且当前规则要求跨家族审查",
    "policy_disqualified": "未通过策略资格校验",
}

STRATEGY_TIEBREAKS: dict[str, tuple[str, list[str], str]] = {
    "current": (
        "pace-v1",
        ["sameFamily(asc)", "expiryBoost(desc)", "slackPct(desc)", "minRemaining(desc)", "rolePreference(asc)", "pool(asc)"],
        "先非同族，再临期加速，再按周松弛度降序、最低窗口余量降序、角色偏好与池名字典序决胜",
    ),
    "remaining": (
        "shadow-remaining-v1",
        [
            "sameFamily(asc)",
            "preservesReviewHeadroom(desc)",
            "nearFloor(asc)",
            "unconstrainedExpiryBoost(desc)",
            "effectiveHeadroomPct(desc)",
            "slackPct(desc)",
            "rolePreference(asc)",
            "pool(asc)",
        ],
        "先保审查余量与避开贴近下限（如 2%），再消费未受短窗卡住的临期额度，按扣除在途承诺后的池内有效余量、周松弛度、角色偏好与池名决胜",
    ),
    "load": (
        "shadow-load-v1",
        [
            "sameFamily(asc)",
            "preservesReviewHeadroom(desc)",
            "nearFloor(asc)",
            "effectiveLoad(asc)",
            "running(asc)",
            "unconstrainedExpiryBoost(desc)",
            "minRemaining(desc)",
            "rolePreference(asc)",
            "pool(asc)",
        ],
        "先保审查余量与避开贴近下限，再按综合在途负载（含共享池与审查排队权重）升序、运行数升序、临期与余量、角色偏好与池名决胜",
    ),
    "eta": (
        "shadow-eta-v1",
        [
            "sameFamily(asc)",
            "preservesReviewHeadroom(desc)",
            "etaKnown(desc)",
            "estimatedFinishMs(asc)",
            "effectiveLoad(asc)",
            "unconstrainedExpiryBoost(desc)",
            "slackPct(desc)",
            "rolePreference(asc)",
            "pool(asc)",
        ],
        "先保审查余量，工期已知时按预计总完成时间（排队+执行+交接+审查排队）升序；工期未知时自动降级为负载、临期、松弛度与角色偏好",
    ),
}


def divergence_reason(strategy: str, base: dict[str, Any] | None, pick: dict[str, Any] | None) -> str:
    if base is None or pick is None:
        return "候选集合变化"
    reasons: list[str] = []
    if base["nearFloor"] and not pick["nearFloor"]:
        reasons.append(f"避开贴近下限的 {base['pool']}（余 {base['minRemaining']}%）")
    if not base["preservesReviewHeadroom"] and pick["preservesReviewHeadroom"]:
        reasons.append(f"保住审查余量（选 {pick['pool']} 后仍余 {pick['remainingReviewPools']} 个审查池）")
    if strategy == "remaining" and (pick["effectiveHeadroomPct"] or 0) > (base["effectiveHeadroomPct"] or 0):
        reasons.append(f"{pick['pool']} 池内扣除在途后的有效缓冲更高（{pick['effectiveHeadroomPct']}% vs {base['effectiveHeadroomPct']}%）")
    if strategy == "load" and pick["effectiveLoad"] < base["effectiveLoad"]:
        reasons.append(f"{pick['pool']} 综合负载更低（{pick['effectiveLoad']} vs {base['effectiveLoad']}）")
    if strategy == "eta" and pick["eta"]["estimatedFinishMs"] is not None and base["eta"]["estimatedFinishMs"] is not None:
        if pick["eta"]["estimatedFinishMs"] < base["eta"]["estimatedFinishMs"]:
            saved_s = round((base["eta"]["estimatedFinishMs"] - pick["eta"]["estimatedFinishMs"]) / 1000.0, 1)
            reasons.append(f"预计提前 {saved_s}s 完成")
    if not reasons:
        reasons.append(f"按 {strategy} 策略与并列规则更偏好 {pick['pool']}")
    return "；".join(reasons)


def summarize_for_route(
    evaluation: dict[str, Any],
    *,
    task_id: str,
    dag_report: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """裁剪为 route 返回的紧凑有界影子摘要，严控字段长度与列表数量并脱敏。"""
    strats_out: dict[str, dict[str, Any]] = {}
    for key in ("current", "remaining", "load", "eta"):
        st = evaluation["strategies"][key]
        rec = st["recommended"]
        strats_out[key] = {
            "policyVersion": st["policyVersion"],
            "pool": rec["pool"] if rec else None,
            "agent": rec["agent"] if rec else None,
            "model": rec["model"] if rec else None,
            "divergesFromCurrent": st["divergesFromCurrent"],
            "divergenceReason": _clean(st["divergenceReason"])[:160] if st["divergenceReason"] else None,
            "estimatedFinishMs": st["estimatedFinishMs"],
            "deltaVsCurrentMs": st["deltaVsCurrentMs"],
            "earlierCompletionClaimed": st["earlierCompletionClaimed"],
            "factClass": st["factClass"],
            "tieBreak": st["tieBreakRule"]["fields"],
            "summary": _clean(st["explanation"])[:160],
        }

    cands = evaluation["quotaAnalysis"]["candidates"]
    cur_pool = (evaluation["strategies"]["current"]["recommended"] or {}).get("pool")
    cur_cand = next((c for c in cands if c["pool"] == cur_pool), cands[0] if cands else None)
    fc = cur_cand["forecast"] if cur_cand else None
    forecast_summary = {
        "status": fc["status"] if fc else "unknown",
        "sampleCount": fc["sampleCount"] if fc else 0,
        "predictedMs": fc["predictedMs"] if fc else None,
        "maeMs": fc["error"]["maeMs"] if fc else None,
        "mape": fc["error"]["mape"] if fc else None,
        "degraded": fc["degraded"] if fc else True,
        "degradeReason": _clean(fc["degradeReason"])[:160] if (fc and fc.get("degradeReason")) else None,
    }

    task_impact: dict[str, Any] | None = None
    if dag_report and task_id in dag_report.get("tasks", {}):
        tr = dag_report["tasks"][task_id]
        task_impact = {
            "directDepReleaseCount": tr["directDepReleaseCount"],
            "actionableUnlockCount": tr["actionableUnlockCount"],
            "dedupDownstreamCount": tr["dedupDownstreamCount"],
            "criticalPathStatus": tr["criticalPathStatus"],
            "criticalPathMs": tr["criticalPathMs"],
            "knownLowerBoundMs": tr["knownLowerBoundMs"],
            "unknownDurationCount": len(tr["unknownDurationTasks"]),
            "earlyCompletionClaimed": tr["earlyCompletionClaimed"],
            "priorityScore": tr["priority"]["totalPriorityScore"],
        }

    return {
        "enabled": True,
        "status": evaluation["status"],
        "policyVersion": evaluation["policyVersion"],
        "appliedToDecision": False,
        "evaluatedAt": evaluation["evaluatedAt"],
        "crossProviderCapacityComparable": False,
        "strategies": strats_out,
        "forecast": forecast_summary,
        "taskImpact": task_impact,
        "earlierCompletionCount": len(evaluation["earlierCompletionCandidates"]),
        "sideEffects": evaluation["sideEffects"],
    }
