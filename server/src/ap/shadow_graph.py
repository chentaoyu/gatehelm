"""任务依赖图关键路径、解锁统计与优先级/老化计算（只读，不修改任务或派工状态）。"""
from __future__ import annotations

import math
from collections import deque
from dataclasses import dataclass, field
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from .core import CLOSED, RANK
from .db import Dispatch, Task
from .quota_forecast import (
    DurationSample,
    forecast_duration,
    is_valid_number,
    merge_assumptions,
)

UNKNOWN_REASON_TEXT: dict[str, str] = {
    "missing_exec_duration": "缺少执行工期预测或历史样本",
    "missing_review_duration": "缺少审查工期预测或历史样本",
    "exec_overrun_exceeds_forecast": "执行已运行时间达到或超过预测工期且仍未结束，剩余执行工期未知",
    "review_overrun_exceeds_forecast": "审查已运行时间达到或超过预测工期且仍未结束，剩余审查工期未知",
}


@dataclass(frozen=True)
class TaskNode:
    id: str
    status: str
    risk: str = "medium"
    topic: str | None = None
    depends_on: tuple[str, ...] = ()
    remaining_exec_ms: int | None = None
    exec_fact_class: str = "unknown"
    needs_review: bool = True
    review_duration_ms: int | None = None
    review_fact_class: str = "unknown"
    review_queue_ms: int = 0
    handoff_cost_ms: int = 0
    waiting_since_ms: int | None = None
    priority: float = 1.0
    project_priority: float = 1.0
    extra_unknown_reasons: tuple[str, ...] = field(default_factory=tuple)


def compute_task_priority(
    node: TaskNode,
    *,
    now_ms: int,
    assumptions: dict[str, float | int] | None = None,
) -> dict[str, Any]:
    """确定性计算任务优先级与等待老化加成，区分实测等待与假设权重。"""
    cfg = merge_assumptions(assumptions)
    risk_weight = {0: 1.0, 1: 1.25, 2: 1.5}.get(RANK.get(node.risk, 1), 1.25)
    waiting_age_ms: int | None = None
    aging_boost = 0.0
    aging_fact = "unknown"
    if node.waiting_since_ms is not None and node.status in ("ready", "review", "blocked", "clarify"):
        waiting_age_ms = max(0, int(now_ms) - int(node.waiting_since_ms))
        half_life_ms = max(1.0, float(cfg["agingHalfLifeHours"]) * 3_600_000.0)
        max_boost = float(cfg["agingMaxBoost"])
        aging_boost = round(max_boost * (1.0 - math.exp(-math.log(2.0) * waiting_age_ms / half_life_ms)), 4)
        aging_fact = "simulated"
    base_score = round(float(node.project_priority) * float(node.priority) * risk_weight, 4)
    total_score = round(base_score + aging_boost, 4)
    return {
        "projectPriority": float(node.project_priority),
        "taskPriority": float(node.priority),
        "riskWeight": risk_weight,
        "waitingAgeMs": waiting_age_ms,
        "agingBoost": aging_boost,
        "totalPriorityScore": total_score,
        "factClass": aging_fact if waiting_age_ms is not None else "assumed",
    }


def _task_remaining_breakdown(node: TaskNode) -> dict[str, Any]:
    """分解单任务剩余工期（执行 + 审查 + 审查排队 + 交接）；缺工期严格标为未知。"""
    if node.status in CLOSED:
        return {
            "status": "completed",
            "factClass": "observed",
            "totalRemainingMs": 0,
            "execRemainingMs": 0,
            "reviewDurationMs": 0,
            "reviewQueueMs": 0,
            "handoffCostMs": 0,
            "unknownReasons": [],
            "unknownReasonDetails": [],
        }
    if node.status == "cancelled":
        return {
            "status": "cancelled",
            "factClass": "observed",
            "totalRemainingMs": 0,
            "execRemainingMs": 0,
            "reviewDurationMs": 0,
            "reviewQueueMs": 0,
            "handoffCostMs": 0,
            "unknownReasons": [],
            "unknownReasonDetails": [],
        }

    unknowns = list(node.extra_unknown_reasons)
    exec_ms = node.remaining_exec_ms
    if node.status in ("review", "accept"):
        exec_ms = 0
    elif exec_ms is None and "exec_overrun_exceeds_forecast" not in unknowns:
        unknowns.append("missing_exec_duration")

    rev_ms = 0
    rev_queue_ms = 0
    handoff_ms = int(node.handoff_cost_ms)
    if node.needs_review and node.status != "accept":
        rev_queue_ms = int(node.review_queue_ms)
        if node.review_duration_ms is None:
            if "review_overrun_exceeds_forecast" not in unknowns:
                unknowns.append("missing_review_duration")
        else:
            rev_ms = int(node.review_duration_ms)

    if unknowns or exec_ms is None:
        sorted_unknowns = sorted(set(unknowns))
        return {
            "status": "unknown",
            "factClass": "unknown",
            "totalRemainingMs": None,
            "execRemainingMs": exec_ms,
            "reviewDurationMs": node.review_duration_ms if node.needs_review and node.status != "accept" else 0,
            "reviewQueueMs": rev_queue_ms,
            "handoffCostMs": handoff_ms,
            "unknownReasons": sorted_unknowns,
            "unknownReasonDetails": [UNKNOWN_REASON_TEXT.get(r, r) for r in sorted_unknowns],
        }

    total = int(exec_ms) + int(rev_ms) + int(rev_queue_ms) + int(handoff_ms)
    return {
        "status": "known",
        "factClass": "simulated",
        "totalRemainingMs": total,
        "execRemainingMs": int(exec_ms),
        "reviewDurationMs": int(rev_ms),
        "reviewQueueMs": int(rev_queue_ms),
        "handoffCostMs": int(handoff_ms),
        "unknownReasons": [],
        "unknownReasonDetails": [],
    }


def _detect_cycle(active_ids: list[str], forward: dict[str, list[str]]) -> list[str]:
    """Kahn 拓扑排序检测有向环，返回处于环上的节点列表（按字典序）。"""
    indeg = dict.fromkeys(active_ids, 0)
    for u in active_ids:
        for v in forward.get(u, ()):
            if v in indeg:
                indeg[v] += 1
    q = deque(sorted(u for u, d in indeg.items() if d == 0))
    visited = 0
    while q:
        u = q.popleft()
        visited += 1
        for v in forward.get(u, ()):
            if v in indeg:
                indeg[v] -= 1
                if indeg[v] == 0:
                    q.append(v)
    if visited == len(active_ids):
        return []
    return sorted(u for u, d in indeg.items() if d > 0)


def analyze_dag(
    nodes: list[TaskNode],
    *,
    now_ms: int,
    assumptions: dict[str, float | int] | None = None,
    filter_topic: str | None = None,
) -> dict[str, Any]:
    """核算任务依赖图的关键路径、直接解除数、实际可开工数与去重下游数。

    始终在完整依赖图（按项目或跨主题闭包）上核算依赖与关键路径；filter_topic 仅用于筛选展示。
    """
    cfg = merge_assumptions(assumptions)
    ordered_nodes = sorted(nodes, key=lambda n: n.id)
    by_id = {n.id: n for n in ordered_nodes}
    active_ids = [n.id for n in ordered_nodes if n.status not in (*CLOSED, "cancelled")]
    active_set = set(active_ids)

    forward: dict[str, list[str]] = {n.id: [] for n in ordered_nodes}
    backward_active: dict[str, list[str]] = {n.id: [] for n in ordered_nodes}
    missing_deps: dict[str, list[str]] = {}
    cancelled_deps: dict[str, list[str]] = {}

    for n in ordered_nodes:
        seen_dep: set[str] = set()
        for dep in n.depends_on:
            if dep in seen_dep:
                continue
            seen_dep.add(dep)
            if dep not in by_id:
                missing_deps.setdefault(n.id, []).append(dep)
                continue
            if by_id[dep].status == "cancelled":
                cancelled_deps.setdefault(n.id, []).append(dep)
                continue
            if n.id in active_set:
                forward[dep].append(n.id)
                if dep in active_set:
                    backward_active[n.id].append(dep)
    for k in forward:
        forward[k].sort()
    for k in backward_active:
        backward_active[k].sort()

    if filter_topic is not None:
        display_nodes = [n for n in ordered_nodes if n.topic == filter_topic]
        display_ids = {n.id for n in display_nodes}
        display_active_ids = [n.id for n in display_nodes if n.id in active_set]

        ancestors_active: set[str] = set(display_active_ids)
        q = deque(display_active_ids)
        while q:
            cur = q.popleft()
            for dep in backward_active.get(cur, ()):
                if dep not in ancestors_active:
                    ancestors_active.add(dep)
                    q.append(dep)

        descendants_active: set[str] = set(display_active_ids)
        q = deque(display_active_ids)
        while q:
            cur = q.popleft()
            for nxt in forward.get(cur, ()):
                if nxt in active_set and nxt not in descendants_active:
                    descendants_active.add(nxt)
                    q.append(nxt)

        relevant_active = ancestors_active | descendants_active

        static_up: set[str] = set(display_ids)
        q = deque(display_ids)
        while q:
            cur = q.popleft()
            for dep in by_id[cur].depends_on:
                if dep in by_id and dep not in static_up:
                    static_up.add(dep)
                    q.append(dep)
        static_down: set[str] = set(display_ids)
        q = deque(display_ids)
        while q:
            cur = q.popleft()
            for nxt in forward.get(cur, ()):
                if nxt not in static_down:
                    static_down.add(nxt)
                    q.append(nxt)
        static_blockers: set[str] = set()
        for tid in static_down:
            for dep in by_id[tid].depends_on:
                if dep in by_id:
                    static_blockers.add(dep)
        related_ids = static_up | static_down | static_blockers
        included_cross_topic = sorted(nid for nid in related_ids if by_id[nid].topic != filter_topic)
        cycle_nodes = _detect_cycle(sorted(relevant_active), forward)
    else:
        display_nodes = ordered_nodes
        display_active_ids = active_ids
        ancestors_active = set(active_ids)
        descendants_active = set(active_ids)
        relevant_active = set(active_ids)
        included_cross_topic = []
        cycle_nodes = _detect_cycle(active_ids, forward)

    has_cycle = bool(cycle_nodes)

    breakdowns = {n.id: _task_remaining_breakdown(n) for n in ordered_nodes}
    priorities = {n.id: compute_task_priority(n, now_ms=now_ms, assumptions=cfg) for n in ordered_nodes}

    # 计算每个节点的去重下游与原始边命中次数（用于验证菱形/多重依赖去重）。
    dedup_downstream: dict[str, list[str]] = {}
    raw_edge_hits: dict[str, int] = {}
    for n in ordered_nodes:
        if n.status == "cancelled":
            dedup_downstream[n.id] = []
            raw_edge_hits[n.id] = 0
            continue
        visited: set[str] = set()
        hits = 0
        stack = list(forward[n.id])
        while stack:
            cur = stack.pop()
            hits += 1
            if cur in visited:
                continue
            visited.add(cur)
            stack.extend(forward.get(cur, ()))
        dedup_downstream[n.id] = sorted(visited)
        raw_edge_hits[n.id] = hits

    def _self_known_ms(uid: str) -> int:
        bd = breakdowns[uid]
        self_ms = bd["totalRemainingMs"]
        if self_ms is not None:
            return int(self_ms)
        return (
            int(bd["execRemainingMs"] or 0)
            + int(bd["reviewDurationMs"] or 0)
            + int(bd["reviewQueueMs"] or 0)
            + int(bd["handoffCostMs"] or 0)
        )

    # 计算关键路径：若自该节点出发的可达子图中存在任何未知工期节点，则总工期标为未知，仅给出已知下界。
    cp_memo: dict[str, tuple[int | None, list[str], int, list[str], list[str]]] = {}

    def solve_cp(uid: str) -> tuple[int | None, list[str], int, list[str], list[str]]:
        if uid in cp_memo:
            return cp_memo[uid]
        bd = breakdowns[uid]
        self_ms = bd["totalRemainingMs"]
        self_known = _self_known_ms(uid)
        unknowns: set[str] = {uid} if bd["status"] == "unknown" else set()
        children = [v for v in forward.get(uid, ()) if v in active_set]
        if not children:
            exact = None if unknowns else self_known
            res = (exact, [uid] if exact is not None else [], self_known, [uid], sorted(unknowns))
            cp_memo[uid] = res
            return res

        best_lb = -1
        best_lb_path: list[str] = [uid]
        best_exact: int | None = -1
        best_exact_path: list[str] = [uid]

        for v in children:
            c_exact, c_epath, c_lb, c_lbpath, c_unk = solve_cp(v)
            unknowns.update(c_unk)
            cand_lb = self_known + c_lb
            if cand_lb > best_lb or (cand_lb == best_lb and [uid, *c_lbpath] < best_lb_path):
                best_lb = cand_lb
                best_lb_path = [uid, *c_lbpath]
            if c_exact is not None and self_ms is not None and not unknowns:
                cand_ex = int(self_ms) + c_exact
                if best_exact is not None and (cand_ex > best_exact or (cand_ex == best_exact and [uid, *c_epath] < best_exact_path)):
                    best_exact = cand_ex
                    best_exact_path = [uid, *c_epath]

        if unknowns or self_ms is None or best_exact is None or best_exact < 0:
            res = (None, [], best_lb, best_lb_path, sorted(unknowns))
        else:
            res = (best_exact, best_exact_path, best_lb, best_lb_path, [])
        cp_memo[uid] = res
        return res

    up_memo: dict[str, tuple[int, list[str]]] = {}

    def solve_up(uid: str) -> tuple[int, list[str]]:
        if uid in up_memo:
            return up_memo[uid]
        self_k = _self_known_ms(uid)
        parents = [p for p in backward_active.get(uid, ()) if p in ancestors_active]
        if not parents:
            res = (self_k, [uid])
            up_memo[uid] = res
            return res
        best_lb = -1
        best_path: list[str] = [uid]
        for p in parents:
            p_lb, p_path = solve_up(p)
            cand_lb = p_lb + self_k
            cand_path = [*p_path, uid]
            if cand_lb > best_lb or (cand_lb == best_lb and cand_path < best_path):
                best_lb = cand_lb
                best_path = cand_path
        res = (best_lb, best_path)
        up_memo[uid] = res
        return res

    display_reports: dict[str, dict[str, Any]] = {}
    for n in display_nodes:
        bd = breakdowns[n.id]
        direct = list(forward[n.id])
        actionable: list[str] = []
        partially: list[dict[str, Any]] = []
        for dep_target in direct:
            child = by_id[dep_target]
            other_blockers = sorted(
                d
                for d in child.depends_on
                if d != n.id and (d not in by_id or by_id[d].status not in CLOSED)
            )
            if not other_blockers and not missing_deps.get(dep_target) and not cancelled_deps.get(dep_target):
                actionable.append(dep_target)
            else:
                partially.append({"task": dep_target, "remainingBlockers": other_blockers})

        if has_cycle and n.id in cycle_nodes:
            cp_status, cp_ms, cp_nodes, lb_ms, lb_nodes, unk_tasks = "cycle", None, [], 0, [], []
        elif n.status in CLOSED:
            cp_status, cp_ms, cp_nodes, lb_ms, lb_nodes, unk_tasks = "completed", 0, [], 0, [], []
        elif n.status == "cancelled":
            cp_status, cp_ms, cp_nodes, lb_ms, lb_nodes, unk_tasks = "cancelled", 0, [], 0, [], []
        elif has_cycle:
            cp_status, cp_ms, cp_nodes, lb_ms, lb_nodes, unk_tasks = "cycle", None, [], 0, [], []
        else:
            cp_ms, cp_nodes, lb_ms, lb_nodes, unk_tasks = solve_cp(n.id)
            cp_status = "known" if cp_ms is not None else "unknown"

        display_reports[n.id] = {
            "task": n.id,
            "topic": n.topic,
            "status": n.status,
            "risk": n.risk,
            "dependsOn": list(n.depends_on),
            "remaining": bd,
            "priority": priorities[n.id],
            "directDependents": direct,
            "directDepReleaseCount": len(direct),
            "actionableUnlocks": actionable,
            "actionableUnlockCount": len(actionable),
            "partiallyUnblocked": partially,
            "dedupDownstream": dedup_downstream[n.id],
            "dedupDownstreamCount": len(dedup_downstream[n.id]),
            "rawDownstreamEdgeHits": raw_edge_hits[n.id],
            "criticalPathStatus": cp_status,
            "criticalPathMs": cp_ms,
            "criticalPathNodes": cp_nodes,
            "knownLowerBoundMs": lb_ms,
            "knownLowerBoundNodes": lb_nodes,
            "unknownDurationTasks": unk_tasks,
            "earlyCompletionClaimed": False if cp_status != "known" else None,
            "missingDependencies": sorted(missing_deps.get(n.id, [])),
            "cancelledDependencies": sorted(cancelled_deps.get(n.id, [])),
        }

    display_unknown = sorted(uid for uid in relevant_active if breakdowns[uid]["status"] == "unknown")

    # 汇总全局/主题关键路径：计入本主题活跃任务的全部未完成上游与下游，排除无关任务
    if has_cycle:
        overall = {
            "status": "cycle",
            "totalRemainingMs": None,
            "nodes": [],
            "knownLowerBoundMs": 0,
            "knownLowerBoundNodes": [],
            "unknownDurationTasks": display_unknown,
            "cycleNodes": cycle_nodes,
            "earlyCompletionClaimed": False,
            "note": "任务依赖图存在环，无法计算关键路径",
        }
    elif not display_active_ids:
        overall = {
            "status": "empty",
            "totalRemainingMs": 0,
            "nodes": [],
            "knownLowerBoundMs": 0,
            "knownLowerBoundNodes": [],
            "unknownDurationTasks": [],
            "cycleNodes": [],
            "earlyCompletionClaimed": False,
            "note": "无未完成任务",
        }
    else:
        best_lb = -1
        best_lb_nodes: list[str] = []
        for uid in display_active_ids:
            rep = display_reports[uid]
            u_lb, u_path = solve_up(uid)
            d_lb = int(rep["knownLowerBoundMs"])
            d_path = rep["knownLowerBoundNodes"]
            cand_lb = u_lb + d_lb - _self_known_ms(uid)
            cand_nodes = [*u_path[:-1], *d_path] if d_path else u_path
            if cand_lb > best_lb or (cand_lb == best_lb and cand_nodes < best_lb_nodes):
                best_lb = cand_lb
                best_lb_nodes = cand_nodes
        if display_unknown:
            overall = {
                "status": "unknown",
                "totalRemainingMs": None,
                "nodes": [],
                "knownLowerBoundMs": best_lb,
                "knownLowerBoundNodes": best_lb_nodes,
                "unknownDurationTasks": display_unknown,
                "cycleNodes": [],
                "earlyCompletionClaimed": False,
                "note": "存在未知工期任务，关键路径总工期标为未知，不虚报提前完成收益",
            }
        else:
            overall = {
                "status": "known",
                "totalRemainingMs": best_lb,
                "nodes": best_lb_nodes,
                "knownLowerBoundMs": best_lb,
                "knownLowerBoundNodes": best_lb_nodes,
                "unknownDurationTasks": [],
                "cycleNodes": [],
                "earlyCompletionClaimed": None,
                "note": "全部活跃任务工期已知，关键路径按剩余执行+审查+排队+交接工期核算",
            }

    return {
        "graphScope": "project_closure" if filter_topic is not None else "project",
        "displayTopic": filter_topic,
        "totalGraphTaskCount": len(ordered_nodes),
        "includedCrossTopicTasks": included_cross_topic,
        "taskCount": len(display_nodes),
        "activeTaskCount": len(display_active_ids),
        "completedTaskCount": sum(1 for n in display_nodes if n.status in CLOSED),
        "cancelledTaskCount": sum(1 for n in display_nodes if n.status == "cancelled"),
        "hasCycle": has_cycle,
        "cycleNodes": cycle_nodes,
        "overallCriticalPath": overall,
        "tasks": display_reports,
    }


def parse_snapshot_tasks(
    raw_tasks: list[dict[str, Any]] | None,
    *,
    samples: list[DurationSample],
    assumptions: dict[str, float | int] | None = None,
) -> list[TaskNode]:
    """将冻结快照中的 tasks 列表规范化为 TaskNode 列表。"""
    cfg = merge_assumptions(assumptions)
    out: list[TaskNode] = []
    for row in raw_tasks or []:
        if not isinstance(row, dict):
            continue
        tid = str(row.get("id") or "").strip()
        if not tid:
            continue
        status = str(row.get("status") or "ready").strip()
        risk = str(row.get("risk") or "medium").strip()
        topic = str(row["topic"]).strip() if isinstance(row.get("topic"), str) and row["topic"].strip() else None
        deps_raw = row.get("dependsOn") if "dependsOn" in row else row.get("depends_on", [])
        deps = tuple(str(d).strip() for d in (deps_raw or []) if isinstance(d, str) and d.strip())
        needs_review = bool(row.get("needsReview", True))
        extra_unknowns: list[str] = []

        rem_exec: int | None = None
        exec_fact = "unknown"
        elapsed_raw = row.get("elapsedDurationMs")
        has_elapsed = is_valid_number(elapsed_raw) and float(elapsed_raw) >= 0
        el = int(round(float(elapsed_raw))) if has_elapsed else 0
        if "remainingDurationMs" in row:
            val = row.get("remainingDurationMs")
            if is_valid_number(val) and float(val) >= 0:
                rem_exec = int(round(float(val)))
                exec_fact = "observed" if row.get("durationSource") == "observed" else "simulated"
        elif "estimatedDurationMs" in row:
            est = row.get("estimatedDurationMs")
            if is_valid_number(est) and float(est) >= 0:
                est_ms = int(round(float(est)))
                if status not in (*CLOSED, "cancelled", "review", "accept") and el >= est_ms and (status == "running" or el > 0):
                    rem_exec = None
                    exec_fact = "unknown"
                    extra_unknowns.append("exec_overrun_exceeds_forecast")
                else:
                    rem_exec = max(0, est_ms - el)
                    exec_fact = "simulated"
        elif samples and status not in (*CLOSED, "cancelled", "review", "accept"):
            fc = forecast_duration(samples, pool=str(row.get("pool") or ""), kind="实现", risk=risk, min_samples=int(cfg["minForecastSamples"]))
            if fc["predictedMs"] is not None:
                pred_ms = int(fc["predictedMs"])
                if has_elapsed and el >= pred_ms and (status == "running" or el > 0):
                    rem_exec = None
                    exec_fact = "unknown"
                    extra_unknowns.append("exec_overrun_exceeds_forecast")
                else:
                    rem_exec = max(0, pred_ms - el) if has_elapsed else pred_ms
                    exec_fact = "simulated"

        rev_dur: int | None = None
        rev_fact = "unknown"
        rev_elapsed_raw = row.get("reviewElapsedMs")
        has_rev_elapsed = is_valid_number(rev_elapsed_raw) and float(rev_elapsed_raw) >= 0
        rev_el = int(round(float(rev_elapsed_raw))) if has_rev_elapsed else 0
        if not needs_review or status in (*CLOSED, "cancelled", "accept"):
            rev_dur, rev_fact = 0, "observed"
        elif "reviewDurationMs" in row:
            rval = row.get("reviewDurationMs")
            if is_valid_number(rval) and float(rval) >= 0:
                rev_dur = int(round(float(rval)))
                rev_fact = "simulated"
        elif samples:
            rfc = forecast_duration(samples, pool=str(row.get("reviewPool") or ""), kind="审查", risk=risk, min_samples=int(cfg["minForecastSamples"]))
            if rfc["predictedMs"] is not None:
                rev_dur = int(rfc["predictedMs"])
                rev_fact = "simulated"
        elif rem_exec is not None and "remainingDurationMs" in row and "reviewDurationMs" not in row:
            # 当快照已显式提供任务剩余总工期且未另拆审查工期时，不因未填 reviewDurationMs 误标未知。
            rev_dur, rev_fact = 0, "assumed"

        if status == "review" and needs_review and has_rev_elapsed and rev_dur is not None:
            if rev_el >= rev_dur and rev_el > 0:
                rev_dur = None
                rev_fact = "unknown"
                extra_unknowns.append("review_overrun_exceeds_forecast")
            else:
                rev_dur = rev_dur - rev_el
                rev_fact = "simulated"

        rev_queue = int(round(float(row["reviewQueueMs"]))) if is_valid_number(row.get("reviewQueueMs")) and float(row["reviewQueueMs"]) >= 0 else 0
        if is_valid_number(row.get("handoffCostMs")) and float(row["handoffCostMs"]) >= 0:
            handoff = int(round(float(row["handoffCostMs"])))
        elif status == "review" and has_rev_elapsed:
            handoff = 0
        else:
            handoff = int(cfg["handoffReviewMs"]) if needs_review and status not in (*CLOSED, "cancelled", "accept") else 0
        waiting_since = int(row["waitingSinceMs"]) if is_valid_number(row.get("waitingSinceMs")) else None
        prio = float(row["priority"]) if is_valid_number(row.get("priority")) and float(row["priority"]) > 0 else 1.0
        proj_prio = float(row["projectPriority"]) if is_valid_number(row.get("projectPriority")) and float(row["projectPriority"]) > 0 else 1.0

        out.append(TaskNode(
            id=tid,
            status=status,
            risk=risk,
            topic=topic,
            depends_on=deps,
            remaining_exec_ms=rem_exec,
            exec_fact_class=exec_fact,
            needs_review=needs_review,
            review_duration_ms=rev_dur,
            review_fact_class=rev_fact,
            review_queue_ms=rev_queue,
            handoff_cost_ms=handoff,
            waiting_since_ms=waiting_since,
            priority=prio,
            project_priority=proj_prio,
            extra_unknown_reasons=tuple(extra_unknowns),
        ))
    return out


def load_db_dag_nodes(
    s: Session,
    project: str,
    *,
    topic: str | None = None,
    now_ms: int,
    samples: list[DurationSample],
    assumptions: dict[str, float | int] | None = None,
) -> list[TaskNode]:
    """只读读取项目完整任务依赖图（或主题的跨主题上下游闭包），结合工期样本与审查排队构造 TaskNode。"""
    cfg = merge_assumptions(assumptions)
    all_tasks = list(s.scalars(select(Task).where(Task.project == project).order_by(Task.id)))
    if not all_tasks:
        return []

    all_ids = [t.id for t in all_tasks]
    running_by_task: dict[str, Dispatch] = {}
    for d in s.scalars(select(Dispatch).where(Dispatch.task.in_(all_ids), Dispatch.state == "running").order_by(Dispatch.n)):
        running_by_task[d.task] = d

    waiting_reviews = sum(1 for t in all_tasks if t.status == "review" and (t.id not in running_by_task or running_by_task[t.id].kind != "审查"))
    base_review_queue_ms = waiting_reviews * int(cfg["reviewQueuePerWaitingMs"])

    if topic:
        by_id_all = {t.id: t for t in all_tasks}
        down_adj: dict[str, list[str]] = {t.id: [] for t in all_tasks}
        for t in all_tasks:
            for dep in t.depends_on or []:
                dep_s = str(dep)
                if dep_s in by_id_all:
                    down_adj[dep_s].append(t.id)
        seed: set[str] = {t.id for t in all_tasks if t.topic == topic}
        up_closure = set(seed)
        q = deque(seed)
        while q:
            cur = q.popleft()
            for dep in by_id_all[cur].depends_on or []:
                dep_s = str(dep)
                if dep_s in by_id_all and dep_s not in up_closure:
                    up_closure.add(dep_s)
                    q.append(dep_s)
        down_closure = set(seed)
        q = deque(seed)
        while q:
            cur = q.popleft()
            for nxt in down_adj.get(cur, ()):
                if nxt not in down_closure:
                    down_closure.add(nxt)
                    q.append(nxt)
        blocker_context: set[str] = set()
        for tid in down_closure:
            for dep in by_id_all[tid].depends_on or []:
                dep_s = str(dep)
                if dep_s in by_id_all:
                    blocker_context.add(dep_s)
        closure = up_closure | down_closure | blocker_context
        tasks = [t for t in all_tasks if t.id in closure]
    else:
        tasks = all_tasks

    nodes: list[TaskNode] = []
    for t in tasks:
        active_d = running_by_task.get(t.id)
        pool = active_d.pool if active_d and active_d.pool else ""
        exec_fc = forecast_duration(samples, pool=pool, kind="实现", risk=t.risk, min_samples=int(cfg["minForecastSamples"]))
        rev_pool = pool if (active_d and active_d.kind == "审查") else ""
        rev_fc = forecast_duration(samples, pool=rev_pool, kind="审查", risk=t.risk, min_samples=int(cfg["minForecastSamples"]))

        extra_unknowns: list[str] = []
        rem_exec: int | None = exec_fc["predictedMs"]
        exec_fact = "observed" if t.status in (*CLOSED, "cancelled", "review", "accept") else exec_fc["factClass"]
        if t.status == "running" and active_d and active_d.kind != "审查" and rem_exec is not None:
            elapsed = max(0, now_ms - int(active_d.started_at))
            if elapsed >= int(rem_exec):
                rem_exec = None
                exec_fact = "unknown"
                extra_unknowns.append("exec_overrun_exceeds_forecast")
            else:
                rem_exec = int(rem_exec) - elapsed
        elif t.status in ("review", "accept", *CLOSED, "cancelled"):
            rem_exec = 0

        needs_review = t.status not in (*CLOSED, "cancelled", "accept") and not (t.risk == "low" and t.exempt)
        rev_dur: int | None = 0 if not needs_review else rev_fc["predictedMs"]
        rev_fact = "observed" if not needs_review else rev_fc["factClass"]
        rev_queue_ms = base_review_queue_ms if needs_review else 0
        handoff_ms = int(cfg["handoffReviewMs"]) if needs_review else 0

        if t.status == "review" and needs_review and active_d and active_d.kind == "审查":
            # 审查已在运行：不重复计审查排队与交接成本，并扣减已审查时长；超时标未知。
            rev_queue_ms = 0
            handoff_ms = 0
            if rev_dur is not None:
                rev_elapsed = max(0, now_ms - int(active_d.started_at))
                if rev_elapsed >= int(rev_dur):
                    rev_dur = None
                    rev_fact = "unknown"
                    extra_unknowns.append("review_overrun_exceeds_forecast")
                else:
                    rev_dur = int(rev_dur) - rev_elapsed
                    rev_fact = "simulated"

        waiting_since = int(t.updated_at) if t.status in ("ready", "review", "blocked", "clarify") else None

        nodes.append(TaskNode(
            id=t.id,
            status=t.status,
            risk=t.risk,
            topic=t.topic,
            depends_on=tuple(str(x) for x in (t.depends_on or [])),
            remaining_exec_ms=rem_exec,
            exec_fact_class=exec_fact,
            needs_review=needs_review,
            review_duration_ms=rev_dur,
            review_fact_class=rev_fact,
            review_queue_ms=rev_queue_ms,
            handoff_cost_ms=handoff_ms,
            waiting_since_ms=waiting_since,
            priority=1.0,
            project_priority=1.0,
            extra_unknown_reasons=tuple(extra_unknowns),
        ))
    return nodes
