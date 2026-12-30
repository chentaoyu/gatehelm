"""多策略只读影子评估：并行比较现行 pace-v1、按余量、按负载与预计完成时间。

铁律：
- 不触发新派工、不额外查询额度、不写库、不写盘、不输出原始理由载荷。
- 任何影子计算异常都被隔离，绝不改变原有真实推荐。
- 绝不按百分比直接比较不同供应商产能，绝不虚构未执行替代者的实测结果。
"""
from __future__ import annotations

import json
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from .core import CLOSED, dispatches
from .db import Dispatch, Task
from .quota_forecast import (
    DEFAULT_ASSUMPTIONS,
    POLICY_VERSION,
    DurationSample,
    analyze_pool_windows,
    analyze_snapshot_clock,
    check_scope,
    forecast_duration,
    is_supported_runtime,
    is_valid_number,
    load_db_duration_samples,
    merge_assumptions,
)
from .review_policy import GATEHELM, INDEPENDENT, MIGRATION, builder_families, builders, named
from .shadow_graph import analyze_dag, load_db_dag_nodes
from .shadow_strategies import (
    DISABLED_MODELS,
    DISQUALIFICATION_TEXT,
    ROLE_PREFERENCE,
    SMALL_MODELS,
    STRATEGY_TIEBREAKS,
    summarize_for_route,
)
from .shadow_strategies import divergence_reason as _divergence_reason


def should_attach(
    actor: Any,
    project: str,
    *,
    shadow: bool | None = None,
    allow_synthetic: bool = False,
) -> tuple[bool, str | None]:
    """决定 route 是否附加影子摘要：默认仅对 macOS 安装版 gatehelm 开启，可显式关闭或隔离合成验证。"""
    if shadow is False:
        return False, "shadow_disabled"
    if shadow is None:
        if project == GATEHELM and is_supported_runtime():
            ok, reason = check_scope(actor, project, allow_synthetic=False)
            return ok, reason
        return False, "shadow_default_off"
    return check_scope(actor, project, allow_synthetic=allow_synthetic)


def shadow_error_summary(policy_version: str = POLICY_VERSION) -> dict[str, Any]:
    """影子计算失败时的有界降级摘要，不暴露异常堆栈或原始理由。"""
    return {
        "enabled": True,
        "status": "error",
        "policyVersion": policy_version,
        "errorCode": "shadow_compute_failed",
        "message": "影子计算失败，已保留原推荐，不影响真实路由",
        "appliedToDecision": False,
        "sideEffects": {"writesPerformed": 0, "extraQuotaCalls": 0, "dispatchesTriggered": 0},
    }


def _cross_family_required(project: str, risk: str, review_policy: str | None, has_test_cases: bool) -> bool:
    if has_test_cases:
        return True
    if review_policy == MIGRATION:
        return True
    if review_policy == INDEPENDENT and project == GATEHELM:
        return False
    if review_policy:
        return True
    return risk == "high"


def _normalize_candidates(raw_candidates: list[dict[str, Any]], pref_key: str) -> list[dict[str, Any]]:
    """规范化并按 (pool, agent, model, effort) 排序，保证输入候选顺序交换不影响输出。"""
    order = {p: i for i, p in enumerate(ROLE_PREFERENCE.get(pref_key, ROLE_PREFERENCE["general"]))}
    normalized: list[dict[str, Any]] = []
    for raw in raw_candidates:
        if not isinstance(raw, dict) or not isinstance(raw.get("pool"), str) or not raw["pool"].strip():
            continue
        pool = raw["pool"].strip()
        agent = str(raw.get("agent") or ("antigravity" if pool.startswith("antigravity:") else pool)).strip().lower()
        model = str(raw.get("model") or "").strip()
        effort = str(raw.get("effort") or "").strip()
        fam = str(raw.get("family") or named(model) or "").strip().lower()
        normalized.append({
            **raw,
            "pool": pool,
            "agent": agent,
            "model": model,
            "effort": effort,
            "family": fam,
            "preference": int(raw["preference"]) if isinstance(raw.get("preference"), int) and not isinstance(raw.get("preference"), bool) else order.get(pool, 99),
        })
    normalized.sort(
        key=lambda c: (
            c["pool"],
            c["agent"],
            c["model"],
            c["effort"],
            json.dumps(c, ensure_ascii=False, sort_keys=True, separators=(",", ":"), default=str),
        )
    )
    return normalized


def evaluate_candidates(
    raw_candidates: list[dict[str, Any]],
    *,
    task_ctx: dict[str, Any],
    quota_ctx: dict[str, Any],
    samples: list[DurationSample],
    now_ms: int,
    dag_report: dict[str, Any] | None = None,
    assumptions: dict[str, float | int] | None = None,
    policy_version: str = POLICY_VERSION,
    actual_execution: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """在冻结候选和快照上确定性运行四套策略并输出完整可解释对照结果。"""
    cfg = merge_assumptions(assumptions)
    project = str(task_ctx.get("project") or GATEHELM)
    task_id = str(task_ctx.get("id") or "")
    review = bool(task_ctx.get("review", False))
    risk = str(task_ctx.get("risk") or "medium")
    role = str(task_ctx.get("role") or ("qa" if review else "general"))
    pref_key = "qa" if review else (role if role in ROLE_PREFERENCE else "general")
    kind = str(task_ctx.get("kind") or ("审查" if review else "实现"))
    review_policy = task_ctx.get("reviewPolicy")
    raw_has_tests = task_ctx.get("hasTestCases")
    has_test_cases: bool | None = None if raw_has_tests is None else bool(raw_has_tests)
    builder_fams = {str(f).strip().lower() for f in (task_ctx.get("builderFamilies") or []) if isinstance(f, str) and f.strip()}
    prev_family = str(task_ctx.get("previousFamily") or "").strip().lower()
    raw_rev_q = task_ctx.get("reviewQueueCount")
    review_queue_count: int | None = None if raw_rev_q is None else max(0, int(raw_rev_q))
    cross_family = _cross_family_required(project, risk, review_policy, bool(has_test_cases))

    candidates = _normalize_candidates(raw_candidates, pref_key)
    has_any_windows = any(bool(c.get("windows")) for c in candidates)
    snap_clock = analyze_snapshot_clock(
        source=quota_ctx.get("source"),
        at=quota_ctx.get("at"),
        now_ms=now_ms,
        error=quota_ctx.get("error") or (quota_ctx.get("status") if quota_ctx.get("status") in ("failed", "waived", "directory", "missing") else None),
        max_age_ms=int(quota_ctx.get("maxAgeMs") or 600_000),
        has_pools=has_any_windows,
    )

    # 统计同一物理/逻辑池在候选中的共享组复用次数
    pool_counts: dict[str, int] = {}
    group_counts: dict[str, int] = {}
    for c in candidates:
        pool_counts[c["pool"]] = pool_counts.get(c["pool"], 0) + 1
        grp = str(c.get("sharedGroup") or "").strip()
        if grp:
            group_counts[grp] = group_counts.get(grp, 0) + 1

    analyzed: list[dict[str, Any]] = []
    for c in candidates:
        grp = str(c.get("sharedGroup") or "").strip()
        is_shared = bool(c.get("sharedPool")) or pool_counts[c["pool"]] > 1 or (bool(grp) and group_counts.get(grp, 0) > 1) or None
        running = max(0, int(c.get("running") or 0))
        committed = max(running, int(c.get("committed") if c.get("committed") is not None else running))
        shared_active = int(c["sharedActiveCount"]) if isinstance(c.get("sharedActiveCount"), int) and not isinstance(c.get("sharedActiveCount"), bool) else committed

        q_info = analyze_pool_windows(
            pool=c["pool"],
            windows=c.get("windows"),
            min_remaining_pct=float(c.get("minRemainingPct", 1.0)),
            window_policy=str(c.get("windowPolicy") or "all"),
            paused=bool(c.get("paused", False)),
            now_ms=now_ms,
            snapshot_clock=snap_clock,
            running=running,
            committed=committed,
            shared_pool=is_shared,
            shared_active_count=shared_active,
            assumptions=cfg,
        )

        codes = list(q_info["disqualificationCodes"])
        model = c["model"]
        fam = c["family"]
        same_family = bool(review and fam and fam in builder_fams)

        if bool(c.get("modelDisabled")) or (model and model in DISABLED_MODELS):
            codes.append("model_disabled")
        if risk in ("medium", "high") and (bool(c.get("isSmallModel")) or (model and model in SMALL_MODELS)):
            codes.append("small_model_blocked")
        if bool(c.get("modelUnsupported")):
            codes.append("model_unsupported")
        if review_policy and not fam:
            codes.append("family_unknown")
        if same_family and cross_family:
            codes.append("same_family_disallowed")
        if c.get("eligible") is False and not codes:
            codes.append("policy_disqualified")

        codes = list(dict.fromkeys(codes))
        eligible = not codes

        # 负载指标（包含运行中、在途承诺、共享池争用、审查排队权重）
        pool_rev_queue = max(0, int(c.get("reviewQueue") or 0))
        shared_pen = float(cfg["sharedPoolPenalty"]) * q_info["sharedActiveCount"] if q_info["sharedPool"] else 0.0
        eff_load = round(q_info["committed"] + shared_pen + float(cfg["reviewQueueLoadWeight"]) * pool_rev_queue, 4)

        analyzed.append({
            **q_info,
            "agent": c["agent"],
            "model": model,
            "effort": c["effort"],
            "family": fam,
            "preference": c["preference"],
            "sameFamily": same_family,
            "eligible": eligible,
            "disqualificationCodes": codes,
            "disqualificationSummary": [DISQUALIFICATION_TEXT.get(code, code) for code in codes],
            "reviewQueue": pool_rev_queue,
            "sharedPoolPenalty": round(shared_pen, 4),
            "effectiveLoad": eff_load,
        })

    # 审查余量影响评估：实现派工选择候选 c 后，是否仍至少保留一个合格且高于审查安全线的审查池。
    reserve_buf = float(cfg["reviewReserveMinPct"])
    drain_per_task = float(cfg["committedDrainPctPerTask"])
    for c in analyzed:
        if review:
            rem_review_pools = sum(1 for other in analyzed if other["eligible"])
            c["remainingReviewPools"] = rem_review_pools
            c["preservesReviewHeadroom"] = True
            c["reviewReserveRisk"] = "ok" if rem_review_pools >= 2 else ("tight" if rem_review_pools == 1 else "exhausted")
            continue
        rem_review_pools = 0
        for other in analyzed:
            if not other["available"]:
                continue
            if any(code in ("model_disabled", "small_model_blocked", "model_unsupported", "family_unknown") for code in other["disqualificationCodes"]):
                continue
            if cross_family and (not other["family"] or other["family"] == c["family"]):
                continue
            eff_rem = other["effectiveHeadroomPct"]
            if eff_rem is None:
                continue
            projected_rem = eff_rem - (drain_per_task if other["pool"] == c["pool"] else 0.0)
            if projected_rem >= other["minRemainingPct"] + reserve_buf:
                rem_review_pools += 1
        c["remainingReviewPools"] = rem_review_pools
        c["preservesReviewHeadroom"] = rem_review_pools > 0
        c["reviewReserveRisk"] = "ok" if rem_review_pools >= 2 else ("tight" if rem_review_pools == 1 else "exhausted")

    # 工期预测、交接成本与预计完成时间（严格使用历史样本，无样本则未知不虚报）
    min_samples = int(cfg["minForecastSamples"])
    for c in analyzed:
        fc = forecast_duration(samples, pool=c["pool"], kind=kind, risk=risk, min_samples=min_samples)
        c["forecast"] = fc
        if review:
            handoff_ms = int(cfg["handoffReviewMs"]) if (not prev_family or c["family"] == prev_family) else int(cfg["handoffCrossFamilyMs"])
            handoff_reason = "review_handoff"
        elif kind == "返修" and prev_family:
            handoff_ms = int(cfg["handoffSameFamilyMs"]) if c["family"] == prev_family else int(cfg["handoffCrossFamilyMs"])
            handoff_reason = "rework_cross_family_handoff" if c["family"] != prev_family else "rework_same_family_handoff"
        else:
            handoff_ms = 0
            handoff_reason = "fresh_impl"

        if fc["predictedMs"] is None:
            c["eta"] = {
                "status": "unknown",
                "factClass": "unknown",
                "queueWaitMs": None,
                "execDurationMs": None,
                "handoffCostMs": handoff_ms,
                "handoffReason": handoff_reason,
                "reviewQueueWaitMs": None,
                "reviewQueueFactClass": "observed" if review else ("unknown" if review_queue_count is None or not c["preservesReviewHeadroom"] else "simulated"),
                "excludedUnknownComponents": ["execDurationMs"] + ([] if review or review_queue_count is not None else ["reviewQueueWaitMs"]),
                "estimatedFinishMs": None,
                "reviewBlocked": not review and not c["preservesReviewHeadroom"],
            }
        else:
            exec_ms = int(fc["predictedMs"])
            queue_ms = int(round(c["effectiveLoad"] * exec_ms))
            excluded_unknowns: list[str] = []
            if review:
                rev_q_ms: int | None = 0
                rev_q_fact = "observed"
                rev_blocked = False
            elif not c["preservesReviewHeadroom"]:
                rev_q_ms = None
                rev_q_fact = "unknown"
                rev_blocked = True
                excluded_unknowns.append("reviewQueueWaitMs")
            elif review_queue_count is None:
                rev_q_ms = None
                rev_q_fact = "unknown"
                rev_blocked = False
                excluded_unknowns.append("reviewQueueWaitMs")
            else:
                rev_q_ms = int(round(review_queue_count * int(cfg["reviewQueuePerWaitingMs"])))
                rev_q_fact = "simulated"
                rev_blocked = False
            total_ms = None if rev_blocked else (queue_ms + exec_ms + handoff_ms + (rev_q_ms or 0))
            c["eta"] = {
                "status": "review_blocked" if rev_blocked else ("degraded" if fc["degraded"] else "estimated"),
                "factClass": "unknown" if total_ms is None else "simulated",
                "queueWaitMs": queue_ms,
                "execDurationMs": exec_ms,
                "handoffCostMs": handoff_ms,
                "handoffReason": handoff_reason,
                "reviewQueueWaitMs": rev_q_ms,
                "reviewQueueFactClass": rev_q_fact,
                "excludedUnknownComponents": excluded_unknowns,
                "estimatedFinishMs": total_ms,
                "reviewBlocked": rev_blocked,
            }

    eligible_list = [c for c in analyzed if c["eligible"]]

    def _pick_view(c: dict[str, Any] | None) -> dict[str, Any] | None:
        if c is None:
            return None
        return {
            "pool": c["pool"],
            "agent": c["agent"],
            "model": c["model"],
            "effort": c["effort"],
            "family": c["family"],
        }

    def _sort_strategy(name: str) -> list[dict[str, Any]]:
        def _current_key(c: dict[str, Any]) -> tuple:
            return (
                1 if c["sameFamily"] else 0,
                0 if c["expiryBoost"] else 1,
                -(c["slackPct"] if c["slackPct"] is not None else -999.0),
                -(c["minRemaining"] if c["minRemaining"] is not None else -1.0),
                c["preference"],
                c["pool"],
                c["agent"],
                c["model"],
                c["effort"],
            )

        def _remaining_key(c: dict[str, Any]) -> tuple:
            return (
                1 if c["sameFamily"] else 0,
                0 if c["preservesReviewHeadroom"] else 1,
                1 if c["nearFloor"] else 0,
                0 if (c["expiryBoost"] and not c["expiryBoostConstrainedByShort"]) else 1,
                -(c["effectiveHeadroomPct"] if c["effectiveHeadroomPct"] is not None else -1.0),
                -(c["slackPct"] if c["slackPct"] is not None else -999.0),
                c["preference"],
                c["pool"],
                c["agent"],
                c["model"],
                c["effort"],
            )

        def _load_key(c: dict[str, Any]) -> tuple:
            return (
                1 if c["sameFamily"] else 0,
                0 if c["preservesReviewHeadroom"] else 1,
                1 if c["nearFloor"] else 0,
                c["effectiveLoad"],
                c["running"],
                0 if (c["expiryBoost"] and not c["expiryBoostConstrainedByShort"]) else 1,
                -(c["minRemaining"] if c["minRemaining"] is not None else -1.0),
                c["preference"],
                c["pool"],
                c["agent"],
                c["model"],
                c["effort"],
            )

        def _eta_key(c: dict[str, Any]) -> tuple:
            return (
                1 if c["sameFamily"] else 0,
                0 if c["preservesReviewHeadroom"] else 1,
                0 if c["eta"]["estimatedFinishMs"] is not None else 1,
                c["eta"]["estimatedFinishMs"] if c["eta"]["estimatedFinishMs"] is not None else 0,
                c["effectiveLoad"],
                0 if (c["expiryBoost"] and not c["expiryBoostConstrainedByShort"]) else 1,
                -(c["slackPct"] if c["slackPct"] is not None else -999.0),
                c["preference"],
                c["pool"],
                c["agent"],
                c["model"],
                c["effort"],
            )

        key_map = {"current": _current_key, "remaining": _remaining_key, "load": _load_key, "eta": _eta_key}
        return sorted(eligible_list, key=key_map[name])

    current_ranked = _sort_strategy("current")
    current_best = current_ranked[0] if current_ranked else None
    current_eta_ms = current_best["eta"]["estimatedFinishMs"] if current_best else None

    actual_pool: str | None = None
    actual_duration_ms: int | None = None
    if isinstance(actual_execution, dict) and actual_execution.get("outcome") != "未启动":
        apool = str(actual_execution.get("pool") or "").strip()
        adur = actual_execution.get("durationMs")
        if not is_valid_number(adur) and is_valid_number(actual_execution.get("startedAt")) and is_valid_number(actual_execution.get("finishedAt")):
            diff = int(actual_execution["finishedAt"]) - int(actual_execution["startedAt"])
            adur = diff if diff > 0 else None
        if apool and is_valid_number(adur) and float(adur) > 0:
            actual_pool = apool
            actual_duration_ms = int(round(float(adur)))

    strategies: dict[str, dict[str, Any]] = {}
    earlier_candidates: list[dict[str, Any]] = []

    for sname in ("current", "remaining", "load", "eta"):
        s_ver, tb_fields, tb_desc = STRATEGY_TIEBREAKS[sname]
        ranked = _sort_strategy(sname)
        best = ranked[0] if ranked else None
        diverges = bool(best and current_best and best["pool"] != current_best["pool"])
        best_eta = best["eta"]["estimatedFinishMs"] if best else None
        delta_ms: int | None = None
        earlier_claimed = False
        if best_eta is not None and current_eta_ms is not None:
            delta_ms = int(best_eta) - int(current_eta_ms)
            earlier_claimed = delta_ms < 0
        matches_actual = bool(
            best is not None and actual_pool is not None and actual_duration_ms is not None and best["pool"] == actual_pool
        )

        if best is None:
            explanation = "无合格候选：全部池不可用或未通过审查/模型资格校验"
            div_reason = None
        else:
            parts = [
                f"选 {best['pool']}（{best['agent']}/{best['model']}）",
                f"窗口余量 {best['minRemaining']}%（缓冲 {best['safetyBufferPct']}%）",
                f"有效负载 {best['effectiveLoad']}",
            ]
            if best["expiryBoost"]:
                parts.append("临期加速" + ("但短窗偏紧" if best["expiryBoostConstrainedByShort"] else ""))
            if best["sharedPool"]:
                parts.append(f"共享池在途 {best['sharedActiveCount']}")
            if best_eta is not None:
                parts.append(f"预计完成 {round(best_eta / 1000.0, 1)}s")
            else:
                parts.append("工期未知（按确定性规则降级，不虚报收益）")
            explanation = "，".join(parts)
            div_reason = _divergence_reason(sname, current_best, best) if diverges else None

        strategies[sname] = {
            "strategy": sname,
            "policyVersion": s_ver,
            "recommended": _pick_view(best),
            "divergesFromCurrent": diverges,
            "divergenceReason": div_reason,
            "estimatedFinishMs": best_eta,
            "deltaVsCurrentMs": delta_ms,
            "earlierCompletionClaimed": earlier_claimed,
            "alternativeOutcomeFactClass": "observed" if matches_actual else "unknown",
            "factClass": "simulated" if best is not None else "unknown",
            "tieBreakRule": {"fields": tb_fields, "description": tb_desc},
            "explanation": explanation,
            "ranking": [
                {
                    "rank": idx,
                    "pool": item["pool"],
                    "agent": item["agent"],
                    "model": item["model"],
                    "minRemaining": item["minRemaining"],
                    "effectiveHeadroomPct": item["effectiveHeadroomPct"],
                    "effectiveLoad": item["effectiveLoad"],
                    "slackPct": item["slackPct"],
                    "expiryBoost": item["expiryBoost"],
                    "nearFloor": item["nearFloor"],
                    "preservesReviewHeadroom": item["preservesReviewHeadroom"],
                    "estimatedFinishMs": item["eta"]["estimatedFinishMs"],
                }
                for idx, item in enumerate(ranked, 1)
            ],
        }

        if sname != "current" and earlier_claimed and delta_ms is not None:
            earlier_candidates.append({
                "task": task_id or None,
                "strategy": sname,
                "baselinePool": current_best["pool"] if current_best else None,
                "candidatePool": best["pool"] if best else None,
                "earlierByMs": abs(delta_ms),
                "factClass": "simulated",
                "sampleCount": best["forecast"]["sampleCount"] if best else 0,
                "degraded": best["forecast"]["degraded"] if best else True,
            })

    no_candidate_reason = None
    if not eligible_list:
        if review and any("same_family_disallowed" in c["disqualificationCodes"] for c in analyzed):
            no_candidate_reason = "无合格跨模型审查候选：可用池均与实现者同族，其余池不可用"
        elif not snap_clock["fresh"]:
            no_candidate_reason = f"额度快照不可用（{snap_clock['status']} / {snap_clock['clockBoundary']}）"
        else:
            no_candidate_reason = "全部候选池不可用（暂停、窗口过期、低于下限或模型受限）"

    # 按本次实际拥有的数据动态生成观测/模拟/未知/假设四类事实来源
    observed_items: list[str] = []
    if snap_clock["fresh"] and any(bool(c["windows"]) for c in analyzed):
        observed_items.append("quota_windows")
    if analyzed:
        observed_items.append("pool_policies")
    if any(isinstance(raw, dict) and ("running" in raw or "committed" in raw) for raw in raw_candidates):
        observed_items.append("running_dispatches")
    if samples:
        observed_items.append("historical_finished_durations")
    if not review and review_queue_count is not None:
        observed_items.append("review_queue_count")
    if actual_pool is not None and actual_duration_ms is not None:
        observed_items.append("actual_dispatch_execution")

    simulated_items: list[str] = []
    if eligible_list:
        simulated_items.append("strategy_rankings")
    if any(c["effectiveHeadroomPct"] is not None for c in analyzed):
        simulated_items.append("effective_headroom")
    if analyzed:
        simulated_items.append("effective_load")
    if any(c["eta"]["queueWaitMs"] is not None for c in analyzed):
        simulated_items.append("queue_wait_ms")
    if any(c["eta"]["estimatedFinishMs"] is not None for c in analyzed):
        simulated_items.append("estimated_finish_ms")
    if dag_report is not None and dag_report.get("activeTaskCount", 0) > 0:
        simulated_items.append("critical_path")

    unknown_items: list[str] = []
    if not snap_clock["fresh"]:
        unknown_items.append(f"quota_snapshot:{snap_clock['status']}")
    if not samples:
        unknown_items.append("historical_finished_durations")
    if not review and review_queue_count is None:
        unknown_items.append("review_queue_count")
    if has_test_cases is None and ((review_policy == INDEPENDENT and project == GATEHELM) or (not review_policy and risk != "high")):
        unknown_items.append("historical_test_cases")
    for c in analyzed:
        for u in c["unknownFields"]:
            unknown_items.append(f"{c['pool']}:{u}")
        if c["forecast"]["status"] == "unknown":
            unknown_items.append(f"{c['pool']}:duration_history")
        if c["eta"]["reviewBlocked"]:
            unknown_items.append(f"{c['pool']}:review_queue_blocked")
    if dag_report and dag_report["overallCriticalPath"]["unknownDurationTasks"]:
        for tid in dag_report["overallCriticalPath"]["unknownDurationTasks"]:
            unknown_items.append(f"task_duration:{tid}")
    if any(st["recommended"] is not None and st["alternativeOutcomeFactClass"] == "unknown" for st in strategies.values()):
        unknown_items.append("unexecuted_alternative_outcomes")

    return {
        "policyVersion": policy_version,
        "status": "ok" if eligible_list else "no_candidate",
        "noCandidateReason": no_candidate_reason,
        "evaluatedAt": now_ms,
        "inputOrderNormalized": True,
        "quotaSnapshot": snap_clock,
        "quotaAnalysis": {
            "crossProviderCapacityComparable": False,
            "capacityNote": "不按百分比直接比较不同供应商产能；余量百分比仅用于衡量各池自身短/周窗口枯竭风险、临期浪费风险与审查缓冲",
            "eligibleCount": len(eligible_list),
            "totalCandidates": len(analyzed),
            "candidates": analyzed,
        },
        "strategies": strategies,
        "earlierCompletionCandidates": earlier_candidates,
        "provenance": {
            "observed": observed_items,
            "simulated": simulated_items,
            "unknown": sorted(set(unknown_items)),
            "assumed": sorted(cfg.keys()),
        },
        "assumptions": cfg,
        "limitations": [
            "影子策略仅基于冻结快照与历史样本做离线确定性推演，不查询 AI，不改变真实路由或派工",
            "不按百分比等价换算不同供应商产能；未实际执行的替代池真实结果恒标为 unknown，不虚构替代者结果",
            "缺少历史工期样本或任务工期未知时自动降级，关键路径与预计完成时间不虚报加速收益",
        ],
        "sideEffects": {"writesPerformed": 0, "extraQuotaCalls": 0, "dispatchesTriggered": 0},
    }


def evaluate_route_shadow(
    s: Session,
    route_result: dict[str, Any],
    trace: dict[str, Any],
    *,
    task_id: str,
    review: bool,
    role: str,
    allow_synthetic: bool = False,
) -> dict[str, Any]:
    """在 route 的同一只读事务内计算有界影子摘要（不额外取额度，不写库）。"""
    del allow_synthetic
    t = s.get(Task, task_id)
    if t is None:
        return shadow_error_summary()
    now_ms = int(route_result["evaluatedAt"])
    ds = dispatches(s, task_id)
    rule = trace.get("reviewPolicy")
    fams = builders(ds)[0] if rule and review else builder_families(ds)
    prev_family = ds[-1].family if ds else ""

    # 只读查询各池当前运行中与未启动承诺负载，以及项目待审排队数
    committed_rows = dict(
        s.execute(select(Dispatch.pool, func.count()).where(Dispatch.state == "running", Dispatch.pool.is_not(None)).group_by(Dispatch.pool)).all()
    )
    review_queue_count = int(
        s.scalar(select(func.count()).select_from(Task).where(Task.project == t.project, Task.status == "review")) or 0
    )

    raw_candidates: list[dict[str, Any]] = []
    for e in route_result.get("pools") or []:
        pool = e["pool"]
        raw_candidates.append({
            "pool": pool,
            "agent": e.get("agent"),
            "model": e.get("model"),
            "effort": e.get("effort"),
            "family": e.get("family") or "",
            "paused": bool(e.get("paused", False)),
            "minRemainingPct": float(e.get("minRemainingPct", 1.0)),
            "windowPolicy": str(e.get("windowPolicy") or "all"),
            "windows": e.get("windows") or [],
            "running": int(e.get("running", 0)),
            "committed": int(committed_rows.get(pool, e.get("running", 0))),
            "preference": e.get("preference", 99),
            "eligible": bool(e.get("eligible", False)),
        })

    samples = load_db_duration_samples(s, t.project, cutoff_ms=now_ms)
    dag_nodes = load_db_dag_nodes(s, t.project, topic=None, now_ms=now_ms, samples=samples, assumptions=DEFAULT_ASSUMPTIONS)
    dag_report = analyze_dag(dag_nodes, now_ms=now_ms, assumptions=DEFAULT_ASSUMPTIONS) if dag_nodes else None

    task_ctx = {
        "id": t.id,
        "project": t.project,
        "risk": t.risk,
        "role": role,
        "review": review,
        "kind": "审查" if review else ("返修" if ds else "实现"),
        "reviewPolicy": rule,
        "hasTestCases": bool((t.delivery or {}).get("testCases")),
        "builderFamilies": sorted(fams),
        "previousFamily": prev_family,
        "reviewQueueCount": review_queue_count,
        "waitingSinceMs": t.updated_at if t.status not in (*CLOSED, "cancelled") else None,
    }
    evaluation = evaluate_candidates(
        raw_candidates,
        task_ctx=task_ctx,
        quota_ctx=route_result.get("quota") or {},
        samples=samples,
        now_ms=now_ms,
        dag_report=dag_report,
        assumptions=DEFAULT_ASSUMPTIONS,
        policy_version=POLICY_VERSION,
    )
    return summarize_for_route(evaluation, task_id=task_id, dag_report=dag_report)
