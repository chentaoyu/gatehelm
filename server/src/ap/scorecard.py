"""质量-效率-成本计分板：北极星指标与模型 × 额度池 × 类型 × 风险矩阵。"""
import math

from sqlalchemy.orm import Session

from . import coordinator_usage, metrics_query, review_policy
from .core import CLOSED, Actor, command, get, review_gap
from .db import Project, Task, now, read
from .metrics_query import DispatchMetrics, TaskMetrics
from .routing import pool_of

DAY_MS = 86_400_000


def _percentile(values: list[float], pct: float) -> float | None:
    if not values:
        return None
    s = sorted(values)
    if len(s) == 1:
        return round(s[0], 2)
    if pct == 50:
        mid = len(s) // 2
        val = s[mid] if len(s) % 2 else (s[mid - 1] + s[mid]) / 2.0
        return round(val, 2)
    idx = max(0, min(len(s) - 1, math.ceil(len(s) * pct / 100.0) - 1))
    return round(s[idx], 2)


def _net_tokens(d: DispatchMetrics) -> int | None:
    if isinstance(d.usage, dict) and ("input" in d.usage or "output" in d.usage):
        return int(d.usage.get("input", 0)) + int(d.usage.get("output", 0))
    return d.tokens


def compute(s: Session, project: str | None = None, since_days: int | None = None) -> dict:
    """基于数据库权威记录计算北极星指标与分组矩阵。"""
    if project:
        get(s, Project, project, "项目")
    cutoff = now() - since_days * DAY_MS if since_days and since_days > 0 else 0

    return _aggregate(s, *metrics_query.query(s, project, cutoff), project, since_days, cutoff)


def dashboard(s: Session, tasks: list[dict]) -> dict:
    return _aggregate(s, *metrics_query.dashboard(s, tasks), None, None, 0)


def _accepted(t: TaskMetrics | Task) -> bool:
    return bool(t.verified and t.criteria and all(c.get("state") == "pass" and c.get("evidence") for c in t.criteria))


def _trusted_count(s: Session, closed, by_task_all, cutoff: int) -> int:
    legacy_count = 0
    independent = []
    for t in closed:
        if not _accepted(t):
            continue
        # 只有 v2 关闭判定需要完整的提交、审查绑定及执行身份。
        if t.project == review_policy.GATEHELM and (t.delivery or {}).get("reviewPolicy") in review_policy.GATEHELM_RULES:
            independent.append(t.id)
        elif not review_gap(by_task_all.get(t.id, []), t):
            legacy_count += 1

    return legacy_count + sum(
        t.status in CLOSED and t.updated_at >= cutoff and _accepted(t) and not review_gap(ds, t)
        for t, ds in metrics_query.review_records(s, independent).values()
    )


def _aggregate(s: Session, tasks, all_dispatches, project, since_days, cutoff):
    task_map = {t.id: t for t in tasks}
    by_task_all: dict[str, list[DispatchMetrics]] = {}
    for d in all_dispatches:
        if d.task in task_map:
            by_task_all.setdefault(d.task, []).append(d)

    # 窗口过滤：任务按 updated_at，派工按 started_at
    scoped_dispatches = [d for d in all_dispatches if d.task in task_map and d.started_at >= cutoff]

    closed = [t for t in tasks if t.status in CLOSED and t.updated_at >= cutoff]
    trusted_closed = _trusted_count(s, closed, by_task_all, cutoff)

    finished = outcome_recorded = usage_covered = 0

    # 识别每个任务的“首次实现派工”，避免返修污染首交率分母
    first_impl_ids: set[int] = set()
    for ds in by_task_all.values():
        first_impl = next((d for d in ds if d.kind != "审查"), None)
        if first_impl:
            first_impl_ids.add(first_impl.n)

    groups: dict[tuple[str, str, str, str], dict] = {}
    for d in scoped_dispatches:
        if d.state == "finished":
            finished += 1
            outcome_recorded += bool(d.outcome)
            usage_covered += d.tokens is not None
        t = task_map[d.task]
        pool = d.pool or pool_of(d.tool, "" if d.model in ("默认", "未提供") else d.model)
        role_kind = "审查" if d.kind == "审查" else "实现"
        key = (d.model or "未提供", pool, role_kind, t.risk)
        g = groups.setdefault(key, {
            "model": key[0],
            "family": d.family,
            "pool": pool,
            "kind": role_kind,
            "risk": t.risk,
            "attempts": 0,
            "firstEvaluated": 0,
            "firstPass": 0,
            "reworkCount": 0,
            "incompleteCount": 0,
            "deliveries": 0,
            "durations": [],
            "netTokens": 0,
            "totalTokens": 0,
            "usageKnown": 0,
            "usageMissing": 0,
        })
        g["attempts"] += 1
        if d.outcome == "需返修":
            g["reworkCount"] += 1
        elif d.outcome in ("未交付", "未启动"):
            g["incompleteCount"] += 1
        if d.outcome in ("通过", "已核收"):
            g["deliveries"] += 1

        # 首交口径：实现类仅统计任务首次实现派工；审查类统计每次独立审查
        is_first_candidate = (d.kind == "审查") or (d.n in first_impl_ids)
        if is_first_candidate and d.outcome in ("通过", "需返修", "未交付", "已核收"):
            g["firstEvaluated"] += 1
            if d.outcome in ("通过", "已核收"):
                g["firstPass"] += 1

        if d.finished_at and d.finished_at >= d.started_at:
            g["durations"].append((d.finished_at - d.started_at) / 1000.0)

        nt = _net_tokens(d)
        if nt is not None and d.tokens is not None:
            g["usageKnown"] += 1
            g["netTokens"] += nt
            g["totalTokens"] += d.tokens
        elif d.state == "finished":
            g["usageMissing"] += 1

    rows = []
    for g in sorted(groups.values(), key=lambda x: (-x["attempts"], x["pool"], x["model"], x["kind"], x["risk"])):
        deliv = g["deliveries"]
        rows.append({
            "model": g["model"],
            "family": g["family"],
            "pool": g["pool"],
            "kind": g["kind"],
            "risk": g["risk"],
            "attempts": g["attempts"],
            "firstEvaluated": g["firstEvaluated"],
            "firstPass": g["firstPass"],
            "firstPassRate": round(g["firstPass"] / g["firstEvaluated"], 4) if g["firstEvaluated"] else None,
            "reworkCount": g["reworkCount"],
            "incompleteCount": g["incompleteCount"],
            "deliveries": deliv,
            "durationP50s": _percentile(g["durations"], 50),
            "durationP95s": _percentile(g["durations"], 95),
            "netTokens": g["netTokens"],
            "totalTokens": g["totalTokens"],
            "netTokensPerDelivery": round(g["netTokens"] / deliv) if (deliv and g["usageKnown"]) else None,
            "totalTokensPerDelivery": round(g["totalTokens"] / deliv) if (deliv and g["usageKnown"]) else None,
            "usageKnown": g["usageKnown"],
            "usageMissing": g["usageMissing"],
        })

    return {
        "project": project,
        "sinceDays": since_days,
        "coordinator": coordinator_usage.summary(project, cutoff, sum(r["netTokens"] for r in rows)),
        "northStar": {
            "closedTasks": len(closed),
            "trustedClosedTasks": trusted_closed,
            "trustedCompletionRate": round(trusted_closed / len(closed), 4) if closed else None,
            "finishedDispatches": finished,
            "outcomeRecorded": outcome_recorded,
            "dispatchOutcomeRate": round(outcome_recorded / finished, 4) if finished else None,
            "usageCovered": usage_covered,
            "usageCoverageRate": round(usage_covered / finished, 4) if finished else None,
        },
        "rows": rows,
    }


def to_markdown(data: dict) -> str:
    ns = data["northStar"]
    pct = lambda v: "—" if v is None else f"{v * 100:.1f}%"  # noqa: E731
    title_suffix = f"（{data['project']}）" if data.get("project") else ""
    c = data.get("coordinator") or {}
    detail = "未知"
    if c.get("calls"):
        detail = (f"净用量 {c['netTokens']}（占已知净用量 {pct(c['netShare'])}），缓存读取 {c['cachedTokens']}，"
                  f"调用 {c['calls']} 次，平均上下文 {c['avgContext']} Token")
        if c["unknownSessions"]:
            detail += f"，另有 {c['unknownSessions']} 个会话未知"
    if c.get("reason"):
        detail += f"（{c['reason']}）"
    lines = [
        f"# 绩效计分板{title_suffix}",
        "",
        f"- 可信完成率：{pct(ns['trustedCompletionRate'])}（{ns['trustedClosedTasks']}/{ns['closedTasks']}）",
        f"- 派工结果登记率：{pct(ns['dispatchOutcomeRate'])}（{ns['outcomeRecorded']}/{ns['finishedDispatches']}）",
        f"- 用量覆盖率：{pct(ns['usageCoverageRate'])}（{ns['usageCovered']}/{ns['finishedDispatches']}）",
        f"- 主会话用量：{detail}",
        "",
        "| 模型 | 额度池 | 类型 | 风险 | 次数 | 首交通过 | 返修 | 未交付 | P50(s) | P95(s) | 净Token/交付 | 总Token/交付 |",
        "| --- | --- | --- | --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |",
    ]
    for r in data["rows"]:
        fp = f"{r['firstPass']}/{r['firstEvaluated']} ({pct(r['firstPassRate'])})" if r["firstEvaluated"] else "—"
        lines.append(
            f"| {r['model']} | {r['pool']} | {r['kind']} | {r['risk']} | {r['attempts']} | {fp} | "
            f"{r['reworkCount']} | {r['incompleteCount']} | {r['durationP50s'] if r['durationP50s'] is not None else '—'} | "
            f"{r['durationP95s'] if r['durationP95s'] is not None else '—'} | "
            f"{r['netTokensPerDelivery'] if r['netTokensPerDelivery'] is not None else '—'} | "
            f"{r['totalTokensPerDelivery'] if r['totalTokensPerDelivery'] is not None else '—'} |"
        )
    return "\n".join(lines) + "\n"


@command
def scorecard(actor: Actor, project: str | None = None, since_days: int | None = None) -> dict:
    """输出质量-效率-成本计分板与北极星指标。"""
    with read() as s:
        return compute(s, project=project, since_days=since_days)
