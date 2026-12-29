"""派工结果分类与口径版本化（v2）。只读原始记录，不改写历史事件，不按文案猜测历史责任。"""
import math
import re
from dataclasses import dataclass, field
from itertools import batched

from sqlalchemy import select
from sqlalchemy.orm import Session

from .db import Dispatch, Event, Task

METRIC_VERSION = "v2"
LEGACY_METRIC_VERSION = "v1"
HANDOFF_OUTCOME = "用例交接"
HANDOFF_EVENT_PREFIX = "主会话用例交接"
AUDIT = "dispatchAuditV1"
BATCH_SIZE = 500
_PASS_DISPATCH_RE = re.compile(r"· D-(\d+)）")
_DISPATCH_EVENT_RE = re.compile(r"^派工 D-(\d+)：")


def _audit_entries(approval) -> dict:
    if isinstance(approval, dict) and isinstance(approval.get(AUDIT), dict):
        return approval[AUDIT]
    return {}


def is_directory_dispatch(t: Task | None, d) -> bool:
    if t is None:
        return False
    record = _audit_entries(getattr(t, "approval", None)).get(f"D-{d.n}")
    return isinstance(record, dict) and record.get("mode") == "directory" and not getattr(d, "token_hash", None)


def has_prior_impl(t: Task, ds: list) -> bool:
    """仅当存在真实实现/返修派工时后续才算返修。用例交接和未启动不触发返修类型。"""
    return any(d.kind != "审查" and d.outcome not in (HANDOFF_OUTCOME, "未启动") for d in ds)


@dataclass
class OutcomeContext:
    approvals: dict[str, dict] = field(default_factory=dict)
    review_pass_dispatches: set[int] = field(default_factory=set)
    review_verdict_events: dict[str, list[tuple[int, int]]] = field(default_factory=dict)
    dispatch_seqs: dict[int, int] = field(default_factory=dict)
    worker_launched_dispatches: set[int] = field(default_factory=set)
    manual_amendments: int = 0

    def entries(self, task_id: str) -> dict:
        return _audit_entries(self.approvals.get(task_id))


@dataclass(frozen=True)
class DispatchClassification:
    category: str  # not_started | case_handoff | review | impl | low_confidence_unknown
    verdict: str | None = None  # pass | changes | unknown | None
    confidence: str = "high"  # high | low
    reason: str | None = None


def load_context(s: Session, task_ids: list[str], cutoff: int = 0) -> OutcomeContext:
    """按批只读加载审计记录、派工启动证据与结构化事件，供 scorecard 和 report 复用。"""
    ctx = OutcomeContext()
    unique_ids = sorted(set(task_ids))
    for batch in batched(unique_ids, BATCH_SIZE):
        for tid, approval in s.execute(select(Task.id, Task.approval).where(Task.id.in_(batch))):
            if approval is not None:
                ctx.approvals[tid] = approval
        for n, ref, token_hash in s.execute(
            select(Dispatch.n, Dispatch.ref, Dispatch.token_hash).where(Dispatch.task.in_(batch))
        ):
            if (ref and not str(ref).startswith("handoff:")) or token_hash:
                ctx.worker_launched_dispatches.add(n)
        ev_stmt = select(Event.seq, Event.task, Event.category, Event.actor, Event.text, Event.time).where(
            Event.task.in_(batch), Event.category.in_(("任务", "要求修订", "Worker"))
        )
        for seq, tid, category, actor, text, at in s.execute(ev_stmt):
            if category == "要求修订":
                if at >= cutoff:
                    ctx.manual_amendments += 1
                continue
            if category == "Worker":
                if not (actor or "").startswith("Worker D-") and (m := _DISPATCH_EVENT_RE.match(text)):
                    ctx.dispatch_seqs[int(m[1])] = seq
                continue
            if text.startswith("审查通过（") and not text.startswith("审查通过（豁免："):
                if m := _PASS_DISPATCH_RE.search(text):
                    ctx.review_pass_dispatches.add(int(m[1]))
                ctx.review_verdict_events.setdefault(tid, []).append((seq, at))
            elif text.startswith("审查要求返修："):
                ctx.review_verdict_events.setdefault(tid, []).append((seq, at))
    for rows in ctx.review_verdict_events.values():
        rows.sort()
    return ctx


def review_verdict(d, entries: dict, pass_dispatches: set[int]) -> tuple[str | None, str]:
    """区分审查核收与审查结论。无法从结构化记录证实结论时显式返回 unknown。"""
    raw = entries.get(f"D-{d.n}:verdict")
    if raw in ("pass", "changes"):
        return raw, "high"
    if d.n in pass_dispatches:
        return "pass", "high"
    if d.outcome == "已核收":
        return "unknown", "low"
    return None, "high"


def _has_worker_launch_evidence(d, ctx: OutcomeContext) -> bool:
    ref = getattr(d, "ref", None)
    has_ref = bool(ref and not str(ref).startswith("handoff:"))
    return d.n in ctx.worker_launched_dispatches or has_ref or bool(getattr(d, "token_hash", None)) or bool(d.usage)


def _had_review_verdict_after(d, task_dispatches: list, ctx: OutcomeContext) -> bool:
    """判断该次派工之后、下一次实现之前是否存在任何审查结论（pass 或 changes）。"""
    entries = ctx.entries(d.task)
    next_impl = next((x for x in task_dispatches if x.n > d.n and x.kind != "审查"), None)
    upper = next_impl.n if next_impl else None
    has_ack_review = False
    for other in task_dispatches:
        if other.n <= d.n or (upper is not None and other.n >= upper):
            continue
        if other.kind == "审查":
            verdict, _ = review_verdict(other, entries, ctx.review_pass_dispatches)
            if verdict in ("pass", "changes"):
                return True
            if other.outcome == "已核收":
                has_ack_review = True
    verdict_events = ctx.review_verdict_events.get(d.task, ())
    if not verdict_events:
        return False
    d_seq = ctx.dispatch_seqs.get(d.n)
    next_seq = ctx.dispatch_seqs.get(next_impl.n) if next_impl else None
    if d_seq is not None and (next_impl is None or next_seq is not None):
        return any(seq > d_seq and (next_seq is None or seq < next_seq) for seq, _ in verdict_events)
    upper_time = next_impl.started_at if next_impl else None
    return any(
        at >= d.started_at and (upper_time is None or at < upper_time or (at == upper_time and has_ack_review))
        for _, at in verdict_events
    )


def classify_dispatch(d, ctx: OutcomeContext, task_dispatches: list) -> DispatchClassification:
    if d.outcome == "未启动":
        return DispatchClassification("not_started")
    if d.outcome == HANDOFF_OUTCOME:
        return DispatchClassification("case_handoff")
    entries = ctx.entries(d.task)
    if d.kind == "审查":
        verdict, conf = review_verdict(d, entries, ctx.review_pass_dispatches)
        return DispatchClassification("review", verdict=verdict, confidence=conf,
                                      reason="legacy_receipt_without_verdict" if conf == "low" else None)
    if d.outcome == "已核收":
        return DispatchClassification("low_confidence_unknown", confidence="low", reason="receipt_on_impl")
    if d.outcome == "需返修":
        record = entries.get(f"D-{d.n}")
        is_dir = isinstance(record, dict) and record.get("mode") == "directory"
        unlaunched_legacy = record is None and not _has_worker_launch_evidence(d, ctx)
        if (is_dir or unlaunched_legacy) and not _had_review_verdict_after(d, task_dispatches, ctx):
            reason = "legacy_directory_return" if is_dir else "legacy_unverified_return"
            return DispatchClassification("low_confidence_unknown", confidence="low", reason=reason)
    return DispatchClassification("impl")


def first_impl_ids(by_task_all: dict[str, list], ctx: OutcomeContext) -> set[int]:
    """每个任务首个真实实现派工（跳过未启动、用例交接和低可信历史目录退回）。"""
    ids: set[int] = set()
    for ds in by_task_all.values():
        for d in ds:
            if classify_dispatch(d, ctx, ds).category == "impl":
                ids.add(d.n)
                break
    return ids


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


def _net_tokens(d) -> int | None:
    if isinstance(d.usage, dict) and ("input" in d.usage or "output" in d.usage):
        return int(d.usage.get("input", 0)) + int(d.usage.get("output", 0))
    return d.tokens


def _legacy_v1_totals(by_task_all: dict[str, list], scoped_dispatches: list) -> dict:
    """沿用旧版 v1 口径计算总量，保证新旧口径同批可比。"""
    v1_first: set[int] = set()
    for ds in by_task_all.values():
        first = next((d for d in ds if d.kind != "审查"), None)
        if first:
            v1_first.add(first.n)
    fe = fp = rework = deliveries = 0
    for d in scoped_dispatches:
        if d.outcome == "需返修":
            rework += 1
        if d.outcome in ("通过", "已核收"):
            deliveries += 1
        if ((d.kind == "审查") or (d.n in v1_first)) and d.outcome in ("通过", "需返修", "未交付", "已核收"):
            fe += 1
            if d.outcome in ("通过", "已核收"):
                fp += 1
    return {
        "firstEvaluated": fe,
        "firstPass": fp,
        "firstPassRate": round(fp / fe, 4) if fe else None,
        "reworkCount": rework,
        "deliveries": deliveries,
    }


def aggregate_v2(task_map: dict, by_task_all: dict[str, list], scoped_dispatches: list, ctx: OutcomeContext) -> dict:
    """计算 v2 矩阵、可复算分母明细以及与 v1 的对比。"""
    from .routing import pool_of

    first_ids = first_impl_ids(by_task_all, ctx)
    v1 = _legacy_v1_totals(by_task_all, scoped_dispatches)

    finished = outcome_recorded = usage_covered = 0
    case_handoffs = not_started = low_conf_unknown = 0
    review_ack = review_pass = review_changes = review_unknown = 0
    impl_first_eval = impl_first_pass = impl_deliveries = defect_rework = 0

    groups: dict[tuple[str, str, str, str], dict] = {}
    for d in scoped_dispatches:
        if d.state == "finished":
            finished += 1
            outcome_recorded += bool(d.outcome)
            usage_covered += d.tokens is not None

        task_ds = by_task_all.get(d.task, [])
        cls = classify_dispatch(d, ctx, task_ds)
        if cls.category == "case_handoff":
            case_handoffs += 1
            continue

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
            "notStartedCount": 0,
            "deliveries": 0,
            "acknowledgedCount": 0,
            "reviewPassCount": 0,
            "reviewChangesCount": 0,
            "unknownCount": 0,
            "durations": [],
            "netTokens": 0,
            "totalTokens": 0,
            "usageKnown": 0,
            "usageMissing": 0,
        })

        if cls.category == "not_started":
            not_started += 1
            g["notStartedCount"] += 1
            continue

        g["attempts"] += 1
        if cls.category == "low_confidence_unknown":
            low_conf_unknown += 1
            g["unknownCount"] += 1
        elif cls.category == "review":
            if d.outcome == "已核收":
                review_ack += 1
                g["acknowledgedCount"] += 1
                if cls.verdict == "pass":
                    review_pass += 1
                    g["reviewPassCount"] += 1
                elif cls.verdict == "changes":
                    review_changes += 1
                    g["reviewChangesCount"] += 1
                else:
                    review_unknown += 1
                    g["unknownCount"] += 1
            elif d.outcome == "未交付":
                g["incompleteCount"] += 1
        else:  # impl
            if d.outcome == "需返修":
                defect_rework += 1
                g["reworkCount"] += 1
            elif d.outcome == "未交付":
                g["incompleteCount"] += 1
            elif d.outcome == "通过":
                impl_deliveries += 1
                g["deliveries"] += 1
            if d.n in first_ids and d.outcome in ("通过", "需返修", "未交付"):
                impl_first_eval += 1
                g["firstEvaluated"] += 1
                if d.outcome == "通过":
                    impl_first_pass += 1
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
        ack = g["acknowledgedCount"]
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
            "notStartedCount": g["notStartedCount"],
            "deliveries": deliv,
            "acknowledgedCount": ack,
            "reviewPassCount": g["reviewPassCount"],
            "reviewChangesCount": g["reviewChangesCount"],
            "unknownCount": g["unknownCount"],
            "durationP50s": _percentile(g["durations"], 50),
            "durationP95s": _percentile(g["durations"], 95),
            "netTokens": g["netTokens"],
            "totalTokens": g["totalTokens"],
            "netTokensPerDelivery": round(g["netTokens"] / deliv) if (deliv and g["usageKnown"]) else None,
            "totalTokensPerDelivery": round(g["totalTokens"] / deliv) if (deliv and g["usageKnown"]) else None,
            "netTokensPerReview": round(g["netTokens"] / ack) if (ack and g["usageKnown"]) else None,
            "usageKnown": g["usageKnown"],
            "usageMissing": g["usageMissing"],
        })

    denominators = {
        "metricVersion": METRIC_VERSION,
        "totalDispatches": len(scoped_dispatches),
        "finishedDispatches": finished,
        "caseHandoffs": case_handoffs,
        "notStarted": not_started,
        "manualAmendments": ctx.manual_amendments,
        "firstImplEvaluated": impl_first_eval,
        "firstImplPassed": impl_first_pass,
        "firstImplRate": round(impl_first_pass / impl_first_eval, 4) if impl_first_eval else None,
        "implDeliveries": impl_deliveries,
        "defectRework": defect_rework,
        "reviewAcknowledged": review_ack,
        "reviewPassed": review_pass,
        "reviewChanges": review_changes,
        "reviewVerdictUnknown": review_unknown,
        "lowConfidenceUnknown": low_conf_unknown,
        "unknownTotal": review_unknown + low_conf_unknown,
    }
    v2_summary = {
        "firstEvaluated": impl_first_eval,
        "firstPass": impl_first_pass,
        "firstPassRate": denominators["firstImplRate"],
        "reworkCount": defect_rework,
        "deliveries": impl_deliveries,
        "reviewAcknowledged": review_ack,
        "caseHandoffs": case_handoffs,
        "notStarted": not_started,
        "unknownCount": denominators["unknownTotal"],
    }
    comparison = {
        "baselineVersion": LEGACY_METRIC_VERSION,
        "currentVersion": METRIC_VERSION,
        "v1": v1,
        "v2": v2_summary,
        "delta": {
            "firstEvaluated": impl_first_eval - v1["firstEvaluated"],
            "firstPass": impl_first_pass - v1["firstPass"],
            "reworkCount": defect_rework - v1["reworkCount"],
            "deliveries": impl_deliveries - v1["deliveries"],
        },
    }
    return {
        "finished": finished,
        "outcomeRecorded": outcome_recorded,
        "usageCovered": usage_covered,
        "rows": rows,
        "denominators": denominators,
        "comparison": comparison,
    }


def is_low_confidence_return(e: Event, task_dispatches: list, ctx: OutcomeContext) -> bool:
    """历史手动目录或无启动证据派工退回且无审查结论，无法判断是旧用例交接还是返修，显示为低可信未知。"""
    if not e.text.startswith("退回返修："):
        return False
    prior = None
    e_seq = getattr(e, "seq", None)
    for d in reversed(task_dispatches):
        if d.kind == "审查":
            continue
        d_seq = ctx.dispatch_seqs.get(d.n)
        if d_seq is not None and e_seq is not None:
            if d_seq < e_seq:
                prior = d
                break
        elif d.started_at <= e.time:
            prior = d
            break
    if not prior:
        return False
    return classify_dispatch(prior, ctx, task_dispatches).category == "low_confidence_unknown"
