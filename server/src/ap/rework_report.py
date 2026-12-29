"""项目汇报与主题耗时共用的返修/阻断分列汇总。复用结构化交接与首败类别，不改写历史记录。"""
from collections import defaultdict

from sqlalchemy import select
from sqlalchemy.orm import Session

from . import outcome
from .db import Dispatch, Event, Run, Step, Task
from .rework import diagnose_task
from .rework_classify import CATEGORIES, DEFAULT_THRESHOLD, REWORK_VERSION, clean_text


def _preload(s: Session, tasks: list[Task], *, load_dispatches: bool = False) -> tuple[dict, dict, dict, dict, dict]:
    ids = [t.id for t in tasks]
    if not ids:
        return {}, {}, {}, {}, {}
    approvals = dict(s.execute(select(Task.id, Task.approval).where(Task.id.in_(ids))).all())
    runs_by_task: dict[str, list[Run]] = defaultdict(list)
    failed_ids: list[int] = []
    for r in s.scalars(select(Run).where(Run.task.in_(ids), Run.phase.is_(None)).order_by(Run.n)):
        runs_by_task[r.task].append(r)
        if r.status == "失败":
            failed_ids.append(r.n)
    steps_by_run: dict[int, list[Step]] = defaultdict(list)
    if failed_ids:
        for x in s.scalars(select(Step).where(Step.run.in_(failed_ids)).order_by(Step.run, Step.i)):
            steps_by_run[x.run].append(x)
    events_by_task: dict[str, list[Event]] = defaultdict(list)
    for e in s.scalars(select(Event).where(
        Event.task.in_(ids), Event.category.in_(("任务", "管理", "要求修订"))
    ).order_by(Event.seq)):
        events_by_task[e.task].append(e)
    dispatches_by_task: dict[str, list[Dispatch]] = defaultdict(list)
    if load_dispatches:
        for d in s.scalars(select(Dispatch).where(Dispatch.task.in_(ids)).order_by(Dispatch.n)):
            dispatches_by_task[d.task].append(d)
    return approvals, runs_by_task, steps_by_run, events_by_task, dispatches_by_task


def _in_window(item: dict, start: int, end: int) -> bool:
    at = item.get("at")
    if not at:
        return True
    return start <= int(at) <= end


def project_breakdown(
    s: Session,
    tasks: list[Task],
    start: int,
    end: int,
    by_task: dict[str, list[Dispatch]] | None = None,
    ctx: outcome.OutcomeContext | None = None,
    threshold: int = DEFAULT_THRESHOLD,
) -> dict:
    """按项目汇报窗口汇总重复阻断、新问题、需求变化、旧基线、夹具/设施失败、无证据、用例交接、性能负面结论与范围外建议。"""
    approvals, runs_by_task, steps_by_run, events_by_task, dispatches_by_task = _preload(
        s, tasks, load_dispatches=by_task is None,
    )
    counts = {cat: 0 for cat in CATEGORIES}
    categories: dict[str, list[dict]] = {cat: [] for cat in CATEGORIES}
    alerts: list[dict] = []
    by_task_summary: dict[str, dict] = {}
    out_of_scope: list[dict] = []
    experiments: list[dict] = []
    historical_blockers: list[dict] = []
    repeated_returns: list[dict] = []

    for t in tasks:
        diag = diagnose_task(
            s, t, threshold=threshold,
            approval=approvals.get(t.id),
            runs=runs_by_task.get(t.id, []),
            steps_by_run=steps_by_run,
            events=events_by_task.get(t.id, []),
            dispatches=(by_task if by_task is not None else dispatches_by_task).get(t.id, []),
            ctx=ctx,
        )
        alert = diag["repeatBlocker"]
        if alert.get("triggered"):
            alerts.append({"task": t.id, "title": clean_text(t.title, 80), **alert})
        task_counts = {cat: 0 for cat in CATEGORIES}
        for cat in CATEGORIES:
            scoped = [
                {"task": t.id, **row}
                for row in diag["categories"][cat]
                if _in_window(row, start, end)
            ]
            task_counts[cat] = len(scoped)
            counts[cat] += len(scoped)
            categories[cat].extend(scoped)
        scoped_sugs = [{"task": t.id, **x} for x in diag["outOfScopeSuggestions"] if _in_window(x, start, end)]
        scoped_exps = [{"task": t.id, **x} for x in diag["performanceConclusions"] if _in_window(x, start, end)]
        scoped_blockers = [{"task": t.id, **x} for x in diag["historicalBlockers"] if _in_window(x, start, end)]
        scoped_returns = [{"task": t.id, **x} for x in diag["repeatedReturns"] if _in_window(x, start, end)]
        out_of_scope.extend(scoped_sugs)
        experiments.extend(scoped_exps)
        historical_blockers.extend(scoped_blockers)
        repeated_returns.extend(scoped_returns)
        if any(task_counts.values()) or alert.get("triggered"):
            by_task_summary[t.id] = {
                "requirementsDigest": diag["requirementsDigest"],
                "repeatBlocker": alert,
                "counts": task_counts,
            }

    return {
        "version": REWORK_VERSION,
        "threshold": threshold,
        "counts": counts,
        "repeatBlockerAlerts": alerts,
        "categories": categories,
        "historicalBlockers": historical_blockers,
        "repeatedReturns": repeated_returns,
        "outOfScopeSuggestions": out_of_scope,
        "performanceConclusions": experiments,
        "byTask": by_task_summary,
    }


def enrich_rework_rows(rows: list[dict], breakdown: dict) -> None:
    """将窗口内返修事件与结构化分类 1 对 1 对账补充字段，保留原有字段不变。"""
    by_task_returns: dict[str, list[dict]] = defaultdict(list)
    for item in breakdown.get("repeatedReturns") or ():
        by_task_returns[item["task"]].append(item)
    used: dict[str, set[int]] = defaultdict(set)
    for row in rows:
        tid = row.get("task")
        candidates = by_task_returns.get(tid, [])
        row_seq = row.get("seq")
        row_at = int(row.get("at") or 0)
        best_i: int | None = None
        if row_seq is not None:
            for i, x in enumerate(candidates):
                if i not in used[tid] and x.get("eventSeq") == row_seq:
                    best_i = i
                    break
        if best_i is None:
            best_dt = 5001
            for i, x in enumerate(candidates):
                if i in used[tid]:
                    continue
                dt = abs(int(x.get("at") or 0) - row_at)
                if dt < best_dt:
                    best_dt = dt
                    best_i = i
        if best_i is not None:
            used[tid].add(best_i)
            match = candidates[best_i]
            row["reworkCategory"] = match.get("category")
            row["requirementsDigest"] = match.get("requirementsDigest")
            if match.get("blockerKey"):
                row["blockerKey"] = match["blockerKey"]
            if (ev := match.get("evidence")) and ev.get("firstFailureCategory"):
                row["firstFailureCategory"] = ev["firstFailureCategory"]
            row["consecutiveCount"] = match.get("consecutiveCount", 0)
            row["repeatTriggered"] = bool(match.get("repeatTriggered"))


def brief_lines(ref: str, breakdown: dict) -> list[str]:
    """生成汇报正文里的精简分列与重复阻断提示，不影响无相关事件时的原输出。"""
    lines: list[str] = []
    counts = breakdown.get("counts") or {}
    parts = [
        (label, counts.get(key, 0))
        for key, label in (
            ("repeat_blocker", "重复阻断"),
            ("new_problem", "新问题"),
            ("requirement_change", "需求变化"),
            ("old_baseline", "旧基线"),
            ("fixture_failure", "夹具故障"),
            ("infra_failure", "基础设施失败"),
            ("no_evidence", "无证据"),
            ("performance_negative", "性能负面结论"),
            ("out_of_scope_suggestion", "范围外建议"),
        )
        if counts.get(key, 0) > 0
    ]
    if parts and any(counts.get(k, 0) > 0 for k in (
        "repeat_blocker", "old_baseline", "fixture_failure", "infra_failure",
        "no_evidence", "performance_negative", "out_of_scope_suggestion",
    )):
        lines.append(f"{ref} 返修与阻断分列：" + "，".join(f"{label} {n} 次" for label, n in parts))
    for alert in (breakdown.get("repeatBlockerAlerts") or [])[:3]:
        lbl = clean_text(alert.get("blockerLabel") or "", 40)
        lines.append(
            f"{ref} {alert['task']} 重复阻断 {alert['consecutiveCount']} 次（{lbl}），建议核查方案、拆分或换人"
        )
    return lines


def timing_breakdown(s: Session, tasks: list[Task]) -> tuple[dict[str, dict], dict]:
    """供 timing.topic_timing 附带各任务返修原因分列和重复阻断摘要（不影响 summary 1024B 上限）。"""
    approvals, runs_by_task, steps_by_run, events_by_task, dispatches_by_task = _preload(
        s, tasks, load_dispatches=True,
    )
    per_task: dict[str, dict] = {}
    totals = {cat: 0 for cat in CATEGORIES}
    active_alerts: list[dict] = []
    for t in tasks:
        diag = diagnose_task(
            s, t,
            approval=approvals.get(t.id),
            runs=runs_by_task.get(t.id, []),
            steps_by_run=steps_by_run,
            events=events_by_task.get(t.id, []),
            dispatches=dispatches_by_task.get(t.id, []),
        )
        for cat in CATEGORIES:
            totals[cat] += diag["counts"][cat]
        alert = diag["repeatBlocker"]
        if alert.get("triggered"):
            active_alerts.append({"task": t.id, "blockerLabel": alert["blockerLabel"], "consecutiveCount": alert["consecutiveCount"]})
        if any(diag["counts"].values()) or alert.get("triggered"):
            per_task[t.id] = {"counts": diag["counts"], "repeatBlocker": alert}
    return per_task, {"version": REWORK_VERSION, "counts": totals, "repeatBlockerAlerts": active_alerts}
