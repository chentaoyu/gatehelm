"""只读读取并脱敏 GH-77 dispatchAuditV1 记录，绝不输出原始理由载荷或写库。"""
from __future__ import annotations

from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from .db import Dispatch, Task
from .dispatch_decision import entries as raw_audit_entries
from .quota_forecast import is_valid_number

# 明确禁止外泄的原始自由文本理由键，只转换为脱敏布尔标记或结构化状态。
REDACTED_RAW_KEYS = frozenset({"manualReason", "legacyReason", "quotaWaived", "pauseReason", "route_reason", "rejection"})


def _safe_windows(windows: Any) -> list[dict[str, Any]]:
    if not isinstance(windows, list):
        return []
    out: list[dict[str, Any]] = []
    for w in windows[:16]:
        if not isinstance(w, dict):
            continue
        used = w.get("used")
        if not is_valid_number(used) or not (0.0 <= float(used) <= 100.0):
            continue
        out.append({
            "name": str(w.get("name") or "其他")[:24],
            "used": float(used),
            "remaining": round(100.0 - float(used), 2),
            "resetsAt": w.get("resetsAt"),
        })
    return out


def _safe_candidate(c: Any) -> dict[str, Any] | None:
    if not isinstance(c, dict) or not isinstance(c.get("pool"), str):
        return None
    return {
        "pool": c["pool"],
        "agent": c.get("agent"),
        "model": c.get("model"),
        "effort": c.get("effort"),
        "family": c.get("family") or "",
        "modelSource": c.get("modelSource"),
        "paused": bool(c.get("paused", False)),
        "hasPauseReason": bool(c.get("pauseReason")),
        "minRemainingPct": float(c.get("minRemainingPct", 1.0)) if is_valid_number(c.get("minRemainingPct")) else 1.0,
        "windowPolicy": str(c.get("windowPolicy") or "all"),
        "available": bool(c.get("available", False)),
        "eligible": bool(c.get("eligible", False)),
        "sameFamily": bool(c.get("sameFamily", False)),
        "running": int(c["running"]) if is_valid_number(c.get("running")) else 0,
        "preference": int(c["preference"]) if is_valid_number(c.get("preference")) else 99,
        "rank": int(c["rank"]) if is_valid_number(c.get("rank")) else None,
        "windows": _safe_windows(c.get("windows")),
    }


def _safe_pick(pick: Any) -> dict[str, Any] | None:
    if not isinstance(pick, dict):
        return None
    return {
        "agent": pick.get("agent"),
        "model": pick.get("model"),
        "family": pick.get("family"),
        "effort": pick.get("effort"),
        "pool": pick.get("pool"),
    }


def load_sanitized_audit(task: Task, dispatch: Dispatch) -> dict[str, Any] | None:
    """读取单次派工的 GH-77 脱敏快照。缺少历史实际快照时返回 None，绝不补造。"""
    records = raw_audit_entries(task)
    key = f"D-{dispatch.n}"
    rec = records.get(key)
    if not isinstance(rec, dict):
        return None
    quota = rec.get("quota")
    raw_candidates = rec.get("candidates")
    if not isinstance(quota, dict) or not isinstance(raw_candidates, list) or not raw_candidates:
        return None
    candidates = [item for item in (_safe_candidate(c) for c in raw_candidates) if item is not None]
    if not candidates:
        return None

    verdict = records.get(f"{key}:verdict")
    launch = records.get(f"{key}:launchVerification") or records.get(f"{key}:launch")
    actual_duration_ms = (
        int(dispatch.finished_at) - int(dispatch.started_at)
        if dispatch.finished_at is not None and dispatch.started_at is not None and dispatch.finished_at > dispatch.started_at
        else None
    )

    return {
        "dispatch": key,
        "task": task.id,
        "project": task.project,
        "auditSource": "dispatchAuditV1",
        "mode": str(rec.get("mode") or "unknown"),
        "kind": str(rec.get("kind") or dispatch.kind),
        "policy": str(rec.get("policy") or "pace-v1"),
        "evaluatedAt": int(rec["evaluatedAt"]) if is_valid_number(rec.get("evaluatedAt")) else int(dispatch.started_at),
        "risk": str(rec.get("risk") or task.risk),
        "role": str(rec.get("role") or dispatch.role or "general"),
        "tier": str(rec.get("tier") or ("lead" if dispatch.kind == "审查" or task.risk in ("medium", "high") else "sub")),
        "reviewPolicy": rec.get("reviewPolicy"),
        "hasTestCases": bool(rec["hasTestCases"]) if isinstance(rec.get("hasTestCases"), bool) else None,
        "reviewQueueCount": (
            int(rec["reviewQueueCount"])
            if is_valid_number(rec.get("reviewQueueCount")) and int(rec["reviewQueueCount"]) >= 0
            else None
        ),
        "previousDispatch": rec.get("previousDispatch"),
        "retryOf": rec.get("retryOf"),
        "hasManualReason": bool(rec.get("manualReason")),
        "hasQuotaWaived": bool(rec.get("quotaWaived")),
        "hasLegacyReason": bool(rec.get("legacyReason")),
        "quota": {
            "source": str(quota.get("source") or "unknown"),
            "at": quota.get("at") if isinstance(quota.get("at"), int) and not isinstance(quota.get("at"), bool) else None,
            "status": str(quota.get("status") or "unknown"),
            "maxAgeMs": int(quota["maxAgeMs"]) if is_valid_number(quota.get("maxAgeMs")) else 600_000,
        },
        "candidates": candidates,
        "recordedRecommendation": _safe_pick(rec.get("recommendation")),
        "beforeOverride": _safe_pick(rec.get("beforeOverride")),
        "recordedSelected": _safe_pick(rec.get("selected")),
        "actualExecution": {
            "state": dispatch.state,
            "outcome": dispatch.outcome,
            "pool": dispatch.pool,
            "tool": dispatch.tool,
            "model": dispatch.model,
            "family": dispatch.family,
            "startedAt": dispatch.started_at,
            "finishedAt": dispatch.finished_at,
            "durationMs": actual_duration_ms,
            "tokens": dispatch.tokens,
            "launchResult": launch.get("result") if isinstance(launch, dict) else None,
            "verdict": verdict if isinstance(verdict, str) else None,
        },
    }


def historical_committed_load(s: Session, evaluated_at: int, *, exclude_dispatch_n: int | None = None) -> dict[str, int]:
    """根据已记录派工的起止时间重建 evaluatedAt 时刻各池的在途承诺负载（只读）。"""
    stmt = select(Dispatch.n, Dispatch.pool, Dispatch.started_at, Dispatch.finished_at, Dispatch.outcome).where(
        Dispatch.started_at <= evaluated_at,
        Dispatch.pool.is_not(None),
    )
    counts: dict[str, int] = {}
    for n, pool, _started, finished_at, outcome in s.execute(stmt):
        if exclude_dispatch_n is not None and n == exclude_dispatch_n:
            continue
        if outcome == "未启动" or not pool:
            continue
        if finished_at is None or finished_at > evaluated_at:
            counts[pool] = counts.get(pool, 0) + 1
    return counts
