"""质量-效率-成本计分板：北极星指标与模型 × 额度池 × 类型 × 风险矩阵（口径 v2，含 v1 对比）。"""

from sqlalchemy.orm import Session

from . import coordinator_usage, metrics_query, outcome, review_policy
from .core import CLOSED, Actor, command, get, review_gap
from .db import Project, Task, now, read
from .metrics_query import DispatchMetrics, TaskMetrics

DAY_MS = 86_400_000
_net_tokens = outcome._net_tokens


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
    ctx = outcome.load_context(s, list(task_map), cutoff)
    agg = outcome.aggregate_v2(task_map, by_task_all, scoped_dispatches, ctx)
    finished = agg["finished"]
    rows = agg["rows"]

    return {
        "metricVersion": outcome.METRIC_VERSION,
        "project": project,
        "sinceDays": since_days,
        "coordinator": coordinator_usage.summary(project, cutoff, sum(r["netTokens"] for r in rows)),
        "northStar": {
            "closedTasks": len(closed),
            "trustedClosedTasks": trusted_closed,
            "trustedCompletionRate": round(trusted_closed / len(closed), 4) if closed else None,
            "finishedDispatches": finished,
            "outcomeRecorded": agg["outcomeRecorded"],
            "dispatchOutcomeRate": round(agg["outcomeRecorded"] / finished, 4) if finished else None,
            "usageCovered": agg["usageCovered"],
            "usageCoverageRate": round(agg["usageCovered"] / finished, 4) if finished else None,
        },
        "denominators": agg["denominators"],
        "comparison": agg["comparison"],
        "rows": rows,
    }


def to_markdown(data: dict) -> str:
    ns = data["northStar"]
    den = data.get("denominators") or {}
    cmp = data.get("comparison") or {}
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
        f"- 指标口径：{data.get('metricVersion', outcome.METRIC_VERSION)}",
        f"- 可信完成率：{pct(ns['trustedCompletionRate'])}（{ns['trustedClosedTasks']}/{ns['closedTasks']}）",
        f"- 派工结果登记率：{pct(ns['dispatchOutcomeRate'])}（{ns['outcomeRecorded']}/{ns['finishedDispatches']}）",
        f"- 用量覆盖率：{pct(ns['usageCoverageRate'])}（{ns['usageCovered']}/{ns['finishedDispatches']}）",
        f"- 主会话用量：{detail}",
    ]
    if den:
        lines.append(
            f"- 归类明细：首次实现 {den.get('firstImplPassed', 0)}/{den.get('firstImplEvaluated', 0)}（{pct(den.get('firstImplRate'))}），"
            f"返修 {den.get('defectRework', 0)}，用例交接 {den.get('caseHandoffs', 0)}，人工修订 {den.get('manualAmendments', 0)}，"
            f"未启动 {den.get('notStarted', 0)}，审查核收 {den.get('reviewAcknowledged', 0)}"
            f"（通过 {den.get('reviewPassed', 0)} / 要求修改 {den.get('reviewChanges', 0)} / 未知 {den.get('reviewVerdictUnknown', 0)}），"
            f"低可信历史未知 {den.get('lowConfidenceUnknown', 0)}"
        )
    if cmp.get("v1"):
        v1 = cmp["v1"]
        lines.append(
            f"- 旧口径对比（v1）：首交 {v1['firstPass']}/{v1['firstEvaluated']}（{pct(v1['firstPassRate'])}），"
            f"返修 {v1['reworkCount']}，交付 {v1['deliveries']}"
        )
    lines += [
        "",
        "| 模型 | 额度池 | 类型 | 风险 | 次数 | 首交通过 | 返修 | 未交付 | 核收/未知 | P50(s) | P95(s) | 净Token/交付 | 总Token/交付 |",
        "| --- | --- | --- | --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |",
    ]
    for r in data["rows"]:
        fp = f"{r['firstPass']}/{r['firstEvaluated']} ({pct(r['firstPassRate'])})" if r["firstEvaluated"] else "—"
        ack_col = f"{r.get('acknowledgedCount', 0)}/{r.get('unknownCount', 0)}" if (r.get("acknowledgedCount") or r.get("unknownCount")) else "—"
        lines.append(
            f"| {r['model']} | {r['pool']} | {r['kind']} | {r['risk']} | {r['attempts']} | {fp} | "
            f"{r['reworkCount']} | {r['incompleteCount']} | {ack_col} | {r['durationP50s'] if r['durationP50s'] is not None else '—'} | "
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
