"""离线回放只读接口：从 GH-77 脱敏记录或冻结快照可复现地回放影子策略与依赖图。"""
from __future__ import annotations

import hashlib
import json
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from .config import Refused
from .core import Actor, get, number, require_manager
from .db import Dispatch, Project, Task, Topic, now, read
from .dispatch_replay import historical_committed_load, load_sanitized_audit
from .quota_forecast import (
    DEFAULT_ASSUMPTIONS,
    POLICY_VERSION,
    actual_vs_predicted_error,
    check_scope,
    is_valid_number,
    load_db_duration_samples,
    merge_assumptions,
    parse_snapshot_samples,
)
from .shadow import evaluate_candidates
from .shadow_graph import analyze_dag, load_db_dag_nodes, parse_snapshot_tasks

SUPPORTED_POLICIES = frozenset({POLICY_VERSION})
MAX_LIMIT = 100
MAX_SNAPSHOT_CANDIDATES = 64
MAX_SNAPSHOT_TASKS = 200
MAX_SNAPSHOT_HISTORY = 2000


def _canonical_json(obj: Any) -> str:
    return json.dumps(obj, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _canonical_digest(payload: dict[str, Any]) -> str:
    """对顺序无关的规范化快照计算 SHA-256，证明交换候选/任务/历史顺序得到同一输入摘要与回放结果。"""
    norm = dict(payload)
    if isinstance(norm.get("candidates"), list):
        norm["candidates"] = sorted(
            [c for c in norm["candidates"] if isinstance(c, dict)],
            key=lambda c: (
                str(c.get("pool") or ""),
                str(c.get("agent") or ""),
                str(c.get("model") or ""),
                str(c.get("effort") or ""),
                _canonical_json(c),
            ),
        )
    if isinstance(norm.get("tasks"), list):
        norm["tasks"] = sorted(
            [t for t in norm["tasks"] if isinstance(t, dict)],
            key=lambda t: (str(t.get("id") or ""), _canonical_json(t)),
        )
    if isinstance(norm.get("history"), list):
        norm["history"] = sorted(
            [h for h in norm["history"] if isinstance(h, dict)],
            key=lambda h: (
                0 if is_valid_number(h.get("startedAt")) else 1,
                int(h["startedAt"]) if is_valid_number(h.get("startedAt")) else 0,
                0 if is_valid_number(h.get("finishedAt")) else 1,
                int(h["finishedAt"]) if is_valid_number(h.get("finishedAt")) else 0,
                str(h.get("pool") or ""),
                str(h.get("kind") or ""),
                str(h.get("risk") or ""),
                int(h["durationMs"]) if is_valid_number(h.get("durationMs")) else 0,
                _canonical_json(h),
            ),
        )
    return hashlib.sha256(_canonical_json(norm).encode("utf-8")).hexdigest()


def _validate_policy_version(policy_version: str | None) -> str:
    ver = POLICY_VERSION if policy_version is None else str(policy_version).strip()
    if ver not in SUPPORTED_POLICIES:
        raise Refused(f"不支持的策略版本 {ver!r}，当前仅支持：{'、'.join(sorted(SUPPORTED_POLICIES))}")
    return ver


def _validate_snapshot(snapshot: dict[str, Any]) -> None:
    if not isinstance(snapshot, dict) or not snapshot:
        raise Refused("snapshot 须为非空对象")
    evaluated_at = snapshot.get("evaluatedAt")
    if isinstance(evaluated_at, bool) or not isinstance(evaluated_at, int) or evaluated_at <= 0:
        raise Refused("snapshot 必须提供正整数毫秒时间戳 evaluatedAt，确保回放可复现")
    candidates = snapshot.get("candidates")
    if candidates is not None:
        if not isinstance(candidates, list) or len(candidates) > MAX_SNAPSHOT_CANDIDATES:
            raise Refused(f"snapshot.candidates 须为列表且不超过 {MAX_SNAPSHOT_CANDIDATES} 项")
        seen_cands: set[tuple[str, str, str, str]] = set()
        for c in candidates:
            if not isinstance(c, dict):
                continue
            pool = str(c.get("pool") or "").strip()
            if not pool:
                continue
            agent = str(c.get("agent") or ("antigravity" if pool.startswith("antigravity:") else pool)).strip().lower()
            model = str(c.get("model") or "").strip()
            effort = str(c.get("effort") or "").strip()
            cand_key = (pool, agent, model, effort)
            if cand_key in seen_cands:
                raise Refused(
                    f"snapshot.candidates 存在重复候选（pool={pool}, agent={agent}, model={model or '-'}, effort={effort or '-'}）"
                )
            seen_cands.add(cand_key)
    tasks = snapshot.get("tasks")
    if tasks is not None:
        if not isinstance(tasks, list) or len(tasks) > MAX_SNAPSHOT_TASKS:
            raise Refused(f"snapshot.tasks 须为列表且不超过 {MAX_SNAPSHOT_TASKS} 项")
        seen_tasks: set[str] = set()
        for t in tasks:
            if not isinstance(t, dict):
                continue
            tid = str(t.get("id") or "").strip()
            if not tid:
                continue
            if tid in seen_tasks:
                raise Refused(f"snapshot.tasks 存在重复任务编号：{tid}")
            seen_tasks.add(tid)
    history = snapshot.get("history")
    if history is not None:
        if not isinstance(history, list) or len(history) > MAX_SNAPSHOT_HISTORY:
            raise Refused(f"snapshot.history 须为列表且不超过 {MAX_SNAPSHOT_HISTORY} 项")
    if candidates is None and tasks is None and not snapshot.get("missingHistory"):
        raise Refused("snapshot 至少须提供 candidates、tasks 或 missingHistory 之一")


def _replay_snapshot(
    actor: Actor,
    snapshot: dict[str, Any],
    *,
    policy_version: str,
    allow_synthetic: bool,
) -> dict[str, Any]:
    _validate_snapshot(snapshot)
    project = str(snapshot.get("project") or (snapshot.get("task") or {}).get("project") or "").strip()
    ok, reason = check_scope(actor, project, allow_synthetic=allow_synthetic)
    if not ok:
        raise Refused(reason or "离线回放超出授权范围")

    now_ms = int(snapshot["evaluatedAt"])
    cfg = merge_assumptions(snapshot.get("assumptions") if isinstance(snapshot.get("assumptions"), dict) else None)
    input_digest = _canonical_digest(snapshot)
    samples = parse_snapshot_samples(snapshot.get("history"), cutoff_ms=now_ms)

    dag_report: dict[str, Any] | None = None
    if snapshot.get("tasks") is not None:
        dag_nodes = parse_snapshot_tasks(snapshot.get("tasks"), samples=samples, assumptions=cfg)
        display_topic = snapshot.get("displayTopic") or snapshot.get("topic")
        filter_topic = str(display_topic).strip() if isinstance(display_topic, str) and display_topic.strip() else None
        dag_report = analyze_dag(dag_nodes, now_ms=now_ms, assumptions=cfg, filter_topic=filter_topic)

    if snapshot.get("missingHistory") or (snapshot.get("candidates") is None and dag_report is None):
        return {
            "mode": "snapshot",
            "policyVersion": policy_version,
            "project": project,
            "inputDigest": input_digest,
            "evaluatedAt": now_ms,
            "replayable": False,
            "status": "unreconstructable",
            "factClass": "unknown",
            "reason": "缺少历史实际快照（未记录当时候选与额度窗口），明确无法复原，不补造历史",
            "dag": dag_report,
            "assumptions": cfg,
            "sideEffects": {"writesPerformed": 0, "extraQuotaCalls": 0, "dispatchesTriggered": 0},
        }

    evaluation: dict[str, Any] | None = None
    prediction_error: dict[str, Any] | None = None
    if snapshot.get("candidates") is not None:
        task_ctx = dict(snapshot.get("task") or {})
        task_ctx.setdefault("project", project)
        quota_ctx = dict(snapshot.get("quota") or {})
        actual = snapshot.get("actualDispatch")
        evaluation = evaluate_candidates(
            snapshot["candidates"],
            task_ctx=task_ctx,
            quota_ctx=quota_ctx,
            samples=samples,
            now_ms=now_ms,
            dag_report=dag_report,
            assumptions=cfg,
            policy_version=policy_version,
            actual_execution=actual if isinstance(actual, dict) else None,
        )
        if isinstance(actual, dict):
            actual_pool = str(actual.get("pool") or "")
            actual_dur = actual.get("durationMs")
            if not is_valid_number(actual_dur) and is_valid_number(actual.get("startedAt")) and is_valid_number(actual.get("finishedAt")):
                actual_dur = int(actual["finishedAt"]) - int(actual["startedAt"])
            matched = next((c for c in evaluation["quotaAnalysis"]["candidates"] if c["pool"] == actual_pool), None)
            pred_ms = matched["forecast"]["predictedMs"] if matched else None
            prediction_error = {
                "dispatch": actual.get("dispatch"),
                "actualPool": actual_pool or None,
                **actual_vs_predicted_error(pred_ms, int(actual_dur) if is_valid_number(actual_dur) else None),
            }

    return {
        "mode": "snapshot",
        "policyVersion": policy_version,
        "project": project,
        "inputDigest": input_digest,
        "evaluatedAt": now_ms,
        "replayable": True,
        "status": evaluation["status"] if evaluation else "ok",
        "evaluation": evaluation,
        "predictionError": prediction_error,
        "dag": dag_report,
        "assumptions": cfg,
        "sideEffects": {"writesPerformed": 0, "extraQuotaCalls": 0, "dispatchesTriggered": 0},
    }


def _replay_single_db_dispatch(
    s: Session,
    t: Task,
    d: Dispatch,
    *,
    policy_version: str,
    assumptions: dict[str, float | int],
) -> dict[str, Any]:
    audit = load_sanitized_audit(t, d)
    if audit is None:
        return {
            "dispatch": f"D-{d.n}",
            "task": t.id,
            "kind": d.kind,
            "replayable": False,
            "status": "unreconstructable",
            "factClass": "unknown",
            "reason": "缺少历史实际快照（升级前或未记录 GH-77 脱敏快照），无法复原当时候选与额度，不补造历史",
            "observed": {
                "pool": d.pool,
                "state": d.state,
                "outcome": d.outcome,
                "startedAt": d.started_at,
                "finishedAt": d.finished_at,
            },
        }

    eval_at = int(audit["evaluatedAt"])
    # 严格因果截断：仅使用 finished_at <= evaluatedAt 的历史样本
    samples = load_db_duration_samples(s, t.project, cutoff_ms=eval_at)
    committed_map = historical_committed_load(s, eval_at, exclude_dispatch_n=d.n)

    raw_candidates: list[dict[str, Any]] = []
    for c in audit["candidates"]:
        pool = c["pool"]
        raw_candidates.append({
            **c,
            "committed": max(int(c.get("running", 0)), int(committed_map.get(pool, 0))),
        })

    prior_ds = list(
        s.scalars(select(Dispatch).where(Dispatch.task == t.id, Dispatch.n < d.n).order_by(Dispatch.n))
    )
    builder_fams = sorted({x.family for x in prior_ds if x.kind != "审查" and x.outcome != "未启动" and x.family})
    prev_family = prior_ds[-1].family if prior_ds else ""

    # 严格仅使用 evaluatedAt 时刻可还原的数据：历史审查排队与事后测试清单不读当前库状态，无法还原时标为 None（unknown）。
    task_ctx = {
        "id": t.id,
        "project": t.project,
        "risk": audit["risk"],
        "role": audit["role"],
        "review": audit["kind"] == "审查",
        "kind": audit["kind"],
        "reviewPolicy": audit["reviewPolicy"],
        "hasTestCases": audit.get("hasTestCases"),
        "builderFamilies": builder_fams,
        "previousFamily": prev_family,
        "reviewQueueCount": audit.get("reviewQueueCount"),
    }
    input_digest = _canonical_digest({
        "dispatch": f"D-{d.n}",
        "policyVersion": policy_version,
        "evaluatedAt": eval_at,
        "task": task_ctx,
        "quota": audit["quota"],
        "candidates": raw_candidates,
        "history": [
            {
                "pool": x.pool,
                "kind": x.kind,
                "risk": x.risk,
                "durationMs": x.duration_ms,
                "startedAt": x.started_at,
                "finishedAt": x.finished_at,
            }
            for x in samples
        ],
        "assumptions": assumptions,
    })
    actual = audit["actualExecution"]
    evaluation = evaluate_candidates(
        raw_candidates,
        task_ctx=task_ctx,
        quota_ctx=audit["quota"],
        samples=samples,
        now_ms=eval_at,
        assumptions=assumptions,
        policy_version=policy_version,
        actual_execution=actual,
    )

    rec_current = evaluation["strategies"]["current"]["recommended"]
    recorded_rec = audit["recordedRecommendation"]
    matches_recorded = (
        (rec_current is None and recorded_rec is None)
        or (rec_current is not None and recorded_rec is not None and rec_current["pool"] == recorded_rec.get("pool"))
    )

    actual_pool = actual.get("pool")
    matched_cand = next((c for c in evaluation["quotaAnalysis"]["candidates"] if c["pool"] == actual_pool), None)
    pred_ms = matched_cand["forecast"]["predictedMs"] if matched_cand else None
    pred_err = actual_vs_predicted_error(pred_ms, actual.get("durationMs"))

    return {
        "dispatch": f"D-{d.n}",
        "task": t.id,
        "kind": audit["kind"],
        "mode": audit["mode"],
        "auditSource": audit["auditSource"],
        "inputDigest": input_digest,
        "replayable": True,
        "status": evaluation["status"],
        "evaluatedAt": eval_at,
        "recordedRecommendation": recorded_rec,
        "recordedSelected": audit["recordedSelected"],
        "matchesRecordedCurrent": matches_recorded,
        "hasManualReason": audit["hasManualReason"],
        "hasQuotaWaived": audit["hasQuotaWaived"],
        "observedExecution": actual,
        "predictionError": pred_err,
        "evaluation": evaluation,
    }


def run_replay(
    actor: Actor,
    *,
    project: str | None = None,
    task: str | None = None,
    dispatch: str | None = None,
    topic: str | None = None,
    policy_version: str | None = None,
    snapshot: dict[str, Any] | None = None,
    allow_synthetic: bool = False,
    limit: int = 20,
) -> dict[str, Any]:
    """主会话只读离线回放入口：支持 GH-77 历史记录回放与冻结合成快照回放。"""
    require_manager(actor)
    ver = _validate_policy_version(policy_version)
    if isinstance(limit, bool) or not isinstance(limit, int) or not (1 <= limit <= MAX_LIMIT):
        raise Refused(f"limit 须为 1 到 {MAX_LIMIT} 之间的整数")

    if snapshot is not None:
        if any(x is not None for x in (dispatch, topic)) or (task and task.strip()):
            raise Refused("使用冻结快照 snapshot 回放时不能同时指定 task、dispatch 或 topic")
        return _replay_snapshot(actor, snapshot, policy_version=ver, allow_synthetic=allow_synthetic)

    task_id = (task or "").strip() or None
    if not any((project, task_id, dispatch, topic)):
        raise Refused("请至少提供 project、task、dispatch、topic 或 snapshot 之一")

    with read() as s:
        target_dispatches: list[tuple[Task, Dispatch]] = []
        resolved_project: str | None = project
        resolved_topic: str | None = topic

        if dispatch is not None:
            dn = number(dispatch, "D")
            d = get(s, Dispatch, dn, "派工")
            t = get(s, Task, d.task, "任务")
            if resolved_project and t.project != resolved_project:
                raise Refused(f"派工 D-{d.n} 属于项目 {t.project}，与指定项目 {resolved_project} 不一致")
            if task_id and t.id != task_id:
                raise Refused(f"派工 D-{d.n} 属于任务 {t.id}，与指定任务 {task_id} 不一致")
            resolved_project = t.project
            resolved_topic = resolved_topic or t.topic
            ok, reason = check_scope(actor, resolved_project, allow_synthetic=allow_synthetic)
            if not ok:
                raise Refused(reason or "离线回放超出授权范围")
            target_dispatches = [(t, d)]
        elif task_id is not None:
            t = get(s, Task, task_id, "任务")
            if resolved_project and t.project != resolved_project:
                raise Refused(f"任务 {t.id} 属于项目 {t.project}，与指定项目 {resolved_project} 不一致")
            resolved_project = t.project
            resolved_topic = resolved_topic or t.topic
            ok, reason = check_scope(actor, resolved_project, allow_synthetic=allow_synthetic)
            if not ok:
                raise Refused(reason or "离线回放超出授权范围")
            ds = list(s.scalars(select(Dispatch).where(Dispatch.task == t.id).order_by(Dispatch.n.desc()).limit(limit)))
            target_dispatches = [(t, d) for d in reversed(ds)]
        elif topic is not None:
            tp = get(s, Topic, topic, "主题")
            if resolved_project and tp.project != resolved_project:
                raise Refused(f"主题 {tp.id} 属于项目 {tp.project}，与指定项目 {resolved_project} 不一致")
            resolved_project = tp.project
            resolved_topic = tp.id
            ok, reason = check_scope(actor, resolved_project, allow_synthetic=allow_synthetic)
            if not ok:
                raise Refused(reason or "离线回放超出授权范围")
            rows = list(
                s.execute(
                    select(Task, Dispatch)
                    .join(Dispatch, Dispatch.task == Task.id)
                    .where(Task.project == resolved_project, Task.topic == tp.id)
                    .order_by(Dispatch.n.desc())
                    .limit(limit)
                )
            )
            target_dispatches = list(reversed(rows))
        else:
            p = get(s, Project, str(resolved_project), "项目")
            resolved_project = p.id
            ok, reason = check_scope(actor, resolved_project, allow_synthetic=allow_synthetic)
            if not ok:
                raise Refused(reason or "离线回放超出授权范围")
            rows = list(
                s.execute(
                    select(Task, Dispatch)
                    .join(Dispatch, Dispatch.task == Task.id)
                    .where(Task.project == resolved_project)
                    .order_by(Dispatch.n.desc())
                    .limit(limit)
                )
            )
            target_dispatches = list(reversed(rows))

        eval_now = now()
        items = [
            _replay_single_db_dispatch(s, t, d, policy_version=ver, assumptions=DEFAULT_ASSUMPTIONS)
            for t, d in target_dispatches
        ]
        all_samples = load_db_duration_samples(s, resolved_project, cutoff_ms=eval_now)
        display_topic = resolved_topic if topic is not None else None
        dag_nodes = load_db_dag_nodes(
            s,
            resolved_project,
            topic=display_topic,
            now_ms=eval_now,
            samples=all_samples,
            assumptions=DEFAULT_ASSUMPTIONS,
        )
        dag_report = analyze_dag(
            dag_nodes,
            now_ms=eval_now,
            assumptions=DEFAULT_ASSUMPTIONS,
            filter_topic=display_topic,
        )

        replayable_count = sum(1 for x in items if x["replayable"])
        unreconstructable_count = len(items) - replayable_count
        divergent_count = sum(
            1
            for x in items
            if x["replayable"]
            and any(x["evaluation"]["strategies"][k]["divergesFromCurrent"] for k in ("remaining", "load", "eta"))
        )
        abs_errors = [
            x["predictionError"]["absoluteErrorMs"]
            for x in items
            if x["replayable"] and x["predictionError"]["absoluteErrorMs"] is not None
        ]
        rel_errors = [
            x["predictionError"]["relativeError"]
            for x in items
            if x["replayable"] and x["predictionError"]["relativeError"] is not None
        ]

        return {
            "mode": "database",
            "policyVersion": ver,
            "project": resolved_project,
            "topic": resolved_topic,
            "task": task_id,
            "dispatch": dispatch,
            "evaluatedAt": eval_now,
            "auditSource": "dispatchAuditV1",
            "summary": {
                "totalDispatches": len(items),
                "replayableCount": replayable_count,
                "unreconstructableCount": unreconstructable_count,
                "divergentCount": divergent_count,
                "errorEvaluatedCount": len(abs_errors),
                "meanAbsoluteErrorMs": int(round(sum(abs_errors) / len(abs_errors))) if abs_errors else None,
                "meanRelativeError": round(sum(rel_errors) / len(rel_errors), 4) if rel_errors else None,
            },
            "dispatches": items,
            "dag": dag_report,
            "assumptions": dict(DEFAULT_ASSUMPTIONS),
            "sideEffects": {"writesPerformed": 0, "extraQuotaCalls": 0, "dispatchesTriggered": 0},
        }
