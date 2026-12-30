"""额度窗口预测、时钟边界诊断、工期样本回归与误差统计（只读，不额外查询额度）。"""
from __future__ import annotations

import math
import os
import sys
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from .config import APP_NAME, DATA, install_mode
from .db import Dispatch, Task
from .dispatch_quota import MAX_AGE_MS

POLICY_VERSION = "shadow-v1"
GATEHELM_PROJECT = "gatehelm"
MIN_FORECAST_SAMPLES = 3
EXPIRY_BOOST_HOURS = 48.0
EXPIRY_BOOST_MIN_REMAINING = 15.0
WEEK_HOURS = 168.0
SHARED_POOLS = frozenset({"antigravity:claude/gpt"})

DEFAULT_ASSUMPTIONS: dict[str, float | int] = {
    "nearFloorMarginPct": 5.0,
    "shortWindowTightPct": 15.0,
    "reviewReserveMinPct": 5.0,
    "committedDrainPctPerTask": 8.0,
    "sharedPoolPenalty": 0.5,
    "reviewQueueLoadWeight": 0.5,
    "handoffCrossFamilyMs": 120_000,
    "handoffReviewMs": 60_000,
    "handoffSameFamilyMs": 30_000,
    "reviewQueuePerWaitingMs": 180_000,
    "agingHalfLifeHours": 12.0,
    "agingMaxBoost": 1.0,
    "minForecastSamples": MIN_FORECAST_SAMPLES,
}


def _default_installed_home() -> Path:
    if sys.platform == "darwin":
        return Path.home() / "Library" / "Application Support" / APP_NAME
    return Path(os.environ.get("XDG_DATA_HOME") or Path.home() / ".local" / "share") / "gatehelm"


def is_supported_runtime() -> bool:
    """仅 macOS 安装版默认启用生产影子/回放能力。"""
    return sys.platform == "darwin" and install_mode() == "installed"


def is_isolated_home() -> bool:
    """判断是否运行在独立隔离的数据目录（与真实本机安装目录隔离）。"""
    try:
        return DATA.parent.resolve() != _default_installed_home().resolve()
    except OSError:
        return False


def check_scope(actor: Any, project: str | None, *, allow_synthetic: bool = False) -> tuple[bool, str | None]:
    """核对身份与项目边界：只对 gatehelm 生效，隔离环境允许合成项目等价验证。"""
    if actor is None or getattr(actor, "kind", None) != "agent":
        return False, "只有主会话能访问影子与离线回放，未经授权的身份不扩大读取范围"
    if not project or not isinstance(project, str):
        return False, "缺少有效项目编号"
    if project == GATEHELM_PROJECT:
        if is_supported_runtime() or is_isolated_home():
            return True, None
        return False, "仅闸舵 macOS 安装版默认启用，非安装环境请使用隔离验证目录"
    if allow_synthetic and is_isolated_home():
        return True, None
    if allow_synthetic:
        return False, "真实安装环境禁止对非 gatehelm 项目启用合成验证，不扩大读取范围"
    return False, "仅对 gatehelm 生效；隔离合成项目验证须在隔离环境显式开启 allow_synthetic"


def merge_assumptions(overrides: dict[str, Any] | None = None) -> dict[str, float | int]:
    """合并显式模拟假设参数，严格校验数值范围与类型。"""
    merged = dict(DEFAULT_ASSUMPTIONS)
    if not overrides:
        return merged
    for key, raw in overrides.items():
        if key not in DEFAULT_ASSUMPTIONS:
            continue
        if isinstance(raw, bool) or not isinstance(raw, (int, float)) or not math.isfinite(raw) or raw < 0:
            continue
        if key == "minForecastSamples":
            merged[key] = max(1, min(100, int(raw)))
        else:
            merged[key] = int(raw) if isinstance(DEFAULT_ASSUMPTIONS[key], int) else float(raw)
    return merged


def is_valid_number(value: Any) -> bool:
    return not isinstance(value, bool) and isinstance(value, (int, float)) and math.isfinite(value)


def parse_resets_ms(resets_at: Any) -> int | None:
    """将 resetsAt 统一解析为 UTC 毫秒时间戳，无法解析时返回 None（未知）。"""
    if is_valid_number(resets_at) and resets_at > 0:
        ms = resets_at * 1000.0 if resets_at < 10**12 else float(resets_at)
        return int(round(ms))
    if isinstance(resets_at, str) and resets_at.strip():
        try:
            dt = datetime.fromisoformat(resets_at.strip().replace("Z", "+00:00"))
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=UTC)
            return int(round(dt.timestamp() * 1000.0))
        except ValueError:
            return None
    return None


def analyze_snapshot_clock(
    *,
    source: str | None,
    at: Any,
    now_ms: int,
    error: str | None = None,
    max_age_ms: int = MAX_AGE_MS,
    has_pools: bool = True,
) -> dict[str, Any]:
    """检查额度快照的时效与时钟边界（含精确边界 age == max_age_ms 与未来时钟偏移）。"""
    effective_max = max_age_ms if is_valid_number(max_age_ms) and max_age_ms > 0 else MAX_AGE_MS
    if error:
        return {
            "source": source or "unknown",
            "at": at if isinstance(at, int) and not isinstance(at, bool) else None,
            "nowMs": now_ms,
            "ageMs": None,
            "maxAgeMs": int(effective_max),
            "status": str(error),
            "clockBoundary": "explicit_error",
            "fresh": False,
            "factClass": "observed" if error in ("waived", "directory", "failed") else "unknown",
        }
    if isinstance(at, bool) or not isinstance(at, int) or at <= 0:
        return {
            "source": source or "unknown",
            "at": None,
            "nowMs": now_ms,
            "ageMs": None,
            "maxAgeMs": int(effective_max),
            "status": "stale",
            "clockBoundary": "missing_timestamp",
            "fresh": False,
            "factClass": "unknown",
        }
    age_ms = now_ms - at
    if age_ms < 0:
        status, boundary, fresh = "stale", "clock_skew_future", False
    elif age_ms > effective_max:
        status, boundary, fresh = "stale", "age_exceeded", False
    else:
        boundary = "exact_max_age" if age_ms == effective_max else ("exact_zero_age" if age_ms == 0 else "within_window")
        status = "fresh" if has_pools else "missing"
        fresh = has_pools
    return {
        "source": source or "unknown",
        "at": at,
        "nowMs": now_ms,
        "ageMs": age_ms,
        "maxAgeMs": int(effective_max),
        "status": status,
        "clockBoundary": boundary,
        "fresh": fresh,
        "factClass": "observed" if fresh else ("unknown" if status == "missing" else "observed"),
    }


def analyze_pool_windows(
    *,
    pool: str,
    windows: list[dict[str, Any]] | None,
    min_remaining_pct: float,
    window_policy: str,
    paused: bool,
    now_ms: int,
    snapshot_clock: dict[str, Any],
    running: int = 0,
    committed: int = 0,
    shared_pool: bool | None = None,
    shared_active_count: int | None = None,
    assumptions: dict[str, float | int] | None = None,
) -> dict[str, Any]:
    """评估单池的短/周窗口余量、过期、临期、共享池争用与缓冲安全度。

    注意：余量百分比仅用于衡量该池自身窗口的枯竭风险与节奏松弛，绝不用于跨供应商绝对产能比较。
    """
    cfg = merge_assumptions(assumptions)
    floor = float(min_remaining_pct)
    wpol = window_policy if window_policy in ("all", "weekly_only") else "all"
    raw_wins = list(windows or [])

    parsed_wins: list[dict[str, Any]] = []
    for w in raw_wins:
        if not isinstance(w, dict):
            continue
        used = w.get("used")
        if not is_valid_number(used) or not (0.0 <= float(used) <= 100.0):
            continue
        used_f = float(used)
        rem_f = round(max(0.0, 100.0 - used_f), 2)
        resets_ms = parse_resets_ms(w.get("resetsAt"))
        if resets_ms is not None:
            left_ms = resets_ms - now_ms
            expired = left_ms <= 0
            left_h = round(max(0.0, left_ms / 3_600_000.0), 4)
            boundary = "exact_reset_boundary" if left_ms == 0 else ("expired_past" if left_ms < 0 else "active")
        else:
            left_ms, expired, left_h, boundary = None, False, None, "reset_unknown"
        name = str(w.get("name") or "其他")
        parsed_wins.append({
            "name": name,
            "used": used_f,
            "remaining": rem_f,
            "resetsAtMs": resets_ms,
            "leftHours": left_h,
            "expired": expired,
            "clockBoundary": boundary,
        })

    checked = [w for w in parsed_wins if w["name"] == "本周"] if wpol == "weekly_only" else parsed_wins
    if wpol == "weekly_only" and not checked:
        checked = parsed_wins

    short_win = next((w for w in parsed_wins if w["name"] == "5 小时"), None)
    weekly_win = next((w for w in parsed_wins if w["name"] == "本周"), None)

    max_used = max((w["used"] for w in checked), default=None)
    min_rem = None if max_used is None else round(max(0.0, 100.0 - max_used), 2)
    short_rem = short_win["remaining"] if short_win else None
    weekly_rem = weekly_win["remaining"] if weekly_win else None
    weekly_left_h = weekly_win["leftHours"] if weekly_win else None
    weekly_expired = bool(weekly_win and weekly_win["expired"])

    slack: float | None = None
    expiry_boost = False
    if weekly_win is not None and weekly_left_h is not None:
        elapsed_pct = max(0.0, min(100.0, (WEEK_HOURS - weekly_left_h) / WEEK_HOURS * 100.0))
        slack = round(elapsed_pct - weekly_win["used"], 2)
        expiry_boost = (
            not weekly_expired
            and weekly_left_h <= EXPIRY_BOOST_HOURS
            and (weekly_rem or 0.0) >= EXPIRY_BOOST_MIN_REMAINING
        )

    any_checked_expired = any(w["expired"] for w in checked)
    short_constrained = bool(
        short_rem is not None
        and (short_rem < float(cfg["shortWindowTightPct"]) or (weekly_rem is not None and short_rem + 5.0 < weekly_rem))
    )
    safety_buffer = None if min_rem is None else round(min_rem - floor, 2)
    near_floor = bool(safety_buffer is not None and safety_buffer < float(cfg["nearFloorMarginPct"]))

    is_shared = bool(shared_pool) if shared_pool is not None else (pool in SHARED_POOLS)
    active_committed = max(int(running), int(committed))
    shared_count = int(shared_active_count) if shared_active_count is not None else active_committed
    committed_drain_pct = round(active_committed * float(cfg["committedDrainPctPerTask"]), 2)
    if is_shared and shared_count > 0:
        committed_drain_pct = round(committed_drain_pct + shared_count * float(cfg["committedDrainPctPerTask"]) * 0.5, 2)
    effective_headroom = None if min_rem is None else round(max(0.0, min_rem - committed_drain_pct), 2)

    codes: list[str] = []
    if paused:
        codes.append("pool_paused")
    if not snapshot_clock["fresh"]:
        status = snapshot_clock["status"]
        if status == "stale" and snapshot_clock["clockBoundary"] == "clock_skew_future":
            codes.append("snapshot_clock_skew")
        elif status == "stale":
            codes.append("snapshot_stale")
        elif status == "failed":
            codes.append("quota_failed")
        elif status == "waived":
            codes.append("quota_waived")
        elif status == "directory":
            codes.append("directory_mode")
        else:
            codes.append("quota_missing")
    if not checked:
        if "quota_missing" not in codes and snapshot_clock["fresh"]:
            codes.append("quota_missing")
    if any_checked_expired:
        codes.append("window_expired")
    if min_rem is not None and min_rem < floor:
        codes.append("below_floor")

    available = not codes
    unknown_fields: list[str] = []
    if not checked:
        unknown_fields.append("quota_windows")
    if weekly_win is not None and weekly_win["resetsAtMs"] is None:
        unknown_fields.append("weekly_resets_at")
    if short_win is not None and short_win["resetsAtMs"] is None:
        unknown_fields.append("short_resets_at")

    return {
        "pool": pool,
        "paused": bool(paused),
        "minRemainingPct": floor,
        "windowPolicy": wpol,
        "available": available,
        "disqualificationCodes": codes,
        "maxUsedPct": max_used,
        "minRemaining": min_rem,
        "shortRemaining": short_rem,
        "weeklyRemaining": weekly_rem,
        "weeklyLeftHours": None if weekly_left_h is None else round(weekly_left_h, 2),
        "slackPct": slack,
        "expiryBoost": expiry_boost,
        "expiryBoostConstrainedByShort": bool(expiry_boost and short_constrained),
        "shortWindowConstrained": short_constrained,
        "safetyBufferPct": safety_buffer,
        "nearFloor": near_floor,
        "sharedPool": is_shared,
        "sharedActiveCount": shared_count if is_shared else 0,
        "running": int(running),
        "committed": active_committed,
        "committedDrainPct": committed_drain_pct,
        "effectiveHeadroomPct": effective_headroom,
        "windowExpired": any_checked_expired,
        "windows": parsed_wins,
        "unknownFields": unknown_fields,
        "factClass": "unknown" if not checked else "observed",
    }


@dataclass(frozen=True)
class DurationSample:
    pool: str
    kind: str
    risk: str
    duration_ms: int
    started_at: int | None
    finished_at: int | None


def load_db_duration_samples(s: Session, project: str, *, cutoff_ms: int | None = None) -> list[DurationSample]:
    """只读读取项目已完成派工的实测耗时样本，严格按 finished_at <= cutoff_ms 防止未来泄露。"""
    stmt = (
        select(Dispatch.pool, Dispatch.kind, Task.risk, Dispatch.started_at, Dispatch.finished_at, Dispatch.outcome)
        .join(Task, Dispatch.task == Task.id)
        .where(Task.project == project, Dispatch.state == "finished", Dispatch.finished_at.is_not(None))
        .order_by(Dispatch.started_at, Dispatch.n)
    )
    samples: list[DurationSample] = []
    for pool, kind, risk, started_at, finished_at, outcome in s.execute(stmt):
        if outcome == "未启动" or not pool or started_at is None or finished_at is None:
            continue
        if cutoff_ms is not None and finished_at > cutoff_ms:
            continue
        dur = int(finished_at) - int(started_at)
        if dur <= 0:
            continue
        samples.append(DurationSample(str(pool), str(kind), str(risk), dur, int(started_at), int(finished_at)))
    return samples


def parse_snapshot_samples(raw_history: list[dict[str, Any]] | None, *, cutoff_ms: int | None = None) -> list[DurationSample]:
    """从冻结快照的 history 字段解析实测工期样本，支持严格因果截断与无时间样本顺序无关处理。"""
    samples: list[DurationSample] = []
    for row in raw_history or []:
        if not isinstance(row, dict):
            continue
        if row.get("outcome") == "未启动":
            continue
        pool = str(row.get("pool") or "").strip()
        kind = str(row.get("kind") or "实现").strip()
        risk = str(row.get("risk") or "medium").strip()
        if not pool:
            continue
        started = row.get("startedAt")
        finished = row.get("finishedAt")
        dur = row.get("durationMs")
        has_start = is_valid_number(started)
        has_end = is_valid_number(finished)
        has_dur = is_valid_number(dur) and float(dur) > 0

        start_ms: int | None
        end_ms: int | None
        if has_start and has_end:
            start_ms, end_ms = int(started), int(finished)
            if end_ms <= start_ms:
                continue
            dur_ms = int(round(float(dur))) if has_dur else (end_ms - start_ms)
        elif has_start and has_dur:
            start_ms = int(started)
            dur_ms = int(round(float(dur)))
            end_ms = start_ms + dur_ms
        elif has_end and has_dur:
            end_ms = int(finished)
            dur_ms = int(round(float(dur)))
            start_ms = end_ms - dur_ms
        elif has_dur:
            dur_ms = int(round(float(dur)))
            start_ms = None
            end_ms = None
        else:
            continue

        if cutoff_ms is not None and end_ms is not None:
            if end_ms > cutoff_ms or (start_ms is not None and start_ms > cutoff_ms):
                continue
        samples.append(DurationSample(pool, kind, risk, dur_ms, start_ms, end_ms))
    samples.sort(
        key=lambda x: (
            0 if x.started_at is not None else 1,
            x.started_at or 0,
            x.finished_at or 0,
            x.pool,
            x.kind,
            x.risk,
            x.duration_ms,
        )
    )
    return samples


def _percentile(ordered: list[int], q: float) -> int:
    if not ordered:
        return 0
    if len(ordered) == 1:
        return ordered[0]
    pos = (len(ordered) - 1) * q
    lo = int(math.floor(pos))
    hi = int(math.ceil(pos))
    if lo == hi:
        return ordered[lo]
    return int(round(ordered[lo] + (ordered[hi] - ordered[lo]) * (pos - lo)))


def _walk_forward_error(chronological: list[int]) -> dict[str, Any]:
    """基于时间顺序的前向滚动误差（样本量 >= 2），避免样本内过拟合。"""
    if len(chronological) < 2:
        return {"maeMs": None, "mape": None, "biasMs": None, "evaluatedPairs": 0}
    abs_errors: list[float] = []
    rel_errors: list[float] = []
    signed_errors: list[float] = []
    for i in range(1, len(chronological)):
        prefix = sorted(chronological[:i])
        pred = _percentile(prefix, 0.5)
        actual = chronological[i]
        err = pred - actual
        abs_err = abs(err)
        abs_errors.append(abs_err)
        signed_errors.append(err)
        if actual > 0:
            rel_errors.append(abs_err / actual)
    return {
        "maeMs": int(round(sum(abs_errors) / len(abs_errors))),
        "mape": round(sum(rel_errors) / len(rel_errors), 4) if rel_errors else None,
        "biasMs": int(round(sum(signed_errors) / len(signed_errors))),
        "evaluatedPairs": len(abs_errors),
    }


def forecast_duration(
    samples: list[DurationSample],
    *,
    pool: str,
    kind: str,
    risk: str,
    min_samples: int = MIN_FORECAST_SAMPLES,
) -> dict[str, Any]:
    """按确定性降级阶梯估算执行工期，输出样本量、误差和降级依据。"""
    ladder: list[tuple[str, str | None, list[DurationSample]]] = [
        ("pool_kind_risk", None, [x for x in samples if x.pool == pool and x.kind == kind and x.risk == risk]),
        (
            "pool_kind",
            f"同池同类型同风险样本不足（<{min_samples}），降级至同池同类型",
            [x for x in samples if x.pool == pool and x.kind == kind],
        ),
        (
            "kind_risk",
            f"同池样本不足（<{min_samples}），降级至跨池同类型同风险（仅作工期参考，不代表跨供应商产能等价）",
            [x for x in samples if x.kind == kind and x.risk == risk],
        ),
        (
            "kind_only",
            f"同类型同风险样本不足（<{min_samples}），降级至同类型全量样本",
            [x for x in samples if x.kind == kind],
        ),
    ]

    chosen_bucket: str | None = None
    chosen_reason: str | None = None
    chosen_rows: list[DurationSample] = []
    degraded = False

    for bucket, reason, rows in ladder:
        if len(rows) >= min_samples:
            chosen_bucket = bucket
            chosen_reason = reason
            chosen_rows = rows
            degraded = bucket != "pool_kind_risk"
            break

    if not chosen_rows:
        # 全部阶梯均未达到最小样本量时，退回最细可用桶并标记低样本降级；若完全无样本则标为未知。
        for bucket, _, rows in ladder:
            if rows:
                chosen_bucket = bucket
                chosen_rows = rows
                degraded = True
                chosen_reason = f"样本量仅 {len(rows)}（低于阈值 {min_samples}），工期预测降级为低置信度中位数"
                break

    if not chosen_rows:
        return {
            "status": "unknown",
            "factClass": "unknown",
            "bucket": None,
            "sampleCount": 0,
            "minSamples": min_samples,
            "predictedMs": None,
            "p50Ms": None,
            "p95Ms": None,
            "error": {"maeMs": None, "mape": None, "biasMs": None, "evaluatedPairs": 0},
            "degraded": True,
            "degradeReason": "缺少历史已完成样本，工期标为未知，降级为确定性规则排序，不虚报加速收益",
        }

    timed_rows = [x for x in chosen_rows if x.started_at is not None and x.finished_at is not None]
    chronological = [
        x.duration_ms
        for x in sorted(
            timed_rows,
            key=lambda r: (r.started_at, r.finished_at, r.duration_ms, r.pool, r.kind, r.risk),
        )
    ]
    ordered = sorted(x.duration_ms for x in chosen_rows)
    p50 = _percentile(ordered, 0.5)
    p95 = _percentile(ordered, 0.95)
    err = _walk_forward_error(chronological)
    untimed_count = len(chosen_rows) - len(timed_rows)
    if untimed_count > 0:
        err["untimedExcluded"] = untimed_count
        if len(timed_rows) < 2:
            err["reason"] = "缺少时间戳的历史样本不参与按时间顺序计算的前向滚动误差"
    return {
        "status": "degraded" if degraded else "calibrated",
        "factClass": "simulated",
        "bucket": chosen_bucket,
        "sampleCount": len(ordered),
        "timedSampleCount": len(timed_rows),
        "minSamples": min_samples,
        "predictedMs": p50,
        "p50Ms": p50,
        "p95Ms": p95,
        "error": err,
        "degraded": degraded,
        "degradeReason": chosen_reason,
    }


def actual_vs_predicted_error(predicted_ms: int | None, actual_ms: int | None) -> dict[str, Any]:
    """核对单次历史派工的实测工期与预测误差。"""
    if actual_ms is None or actual_ms <= 0:
        return {
            "actualDurationMs": None,
            "predictedDurationMs": predicted_ms,
            "absoluteErrorMs": None,
            "signedErrorMs": None,
            "relativeError": None,
            "factClass": "unknown",
        }
    if predicted_ms is None:
        return {
            "actualDurationMs": int(actual_ms),
            "predictedDurationMs": None,
            "absoluteErrorMs": None,
            "signedErrorMs": None,
            "relativeError": None,
            "factClass": "unknown",
        }
    signed = int(predicted_ms) - int(actual_ms)
    abs_err = abs(signed)
    return {
        "actualDurationMs": int(actual_ms),
        "predictedDurationMs": int(predicted_ms),
        "absoluteErrorMs": abs_err,
        "signedErrorMs": signed,
        "relativeError": round(abs_err / actual_ms, 4),
        "factClass": "observed",
    }
