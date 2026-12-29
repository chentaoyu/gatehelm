"""重复阻断追踪、结构化退回审计、范围外建议与性能实验结论落库。"""
from collections import defaultdict

from sqlalchemy import select
from sqlalchemy.orm import Session

from . import outcome
from .config import Refused
from .core import CLOSED, Actor, command, get, number, require_manager
from .db import Dispatch, Event, Run, Step, Task, content_digest, log, now, tx
from .rework_classify import (
    DEFAULT_THRESHOLD,
    EXPLICIT_RETURN_CATEGORIES,
    REWORK_AUDIT,
    REWORK_VERSION,
    check_threshold,
    clean_text,
    evaluate_diagnosis,
    extract_first_failure,
    normalize_blocker_key,
    validate_experiment,
    validate_suggestions,
)
from .rework_history import (
    handoff_records,
    merge_entries,
    run_timeline_entries,
    steps_for_runs,
)


def audit_data(t: Task | None, approval: dict | None = None) -> dict:
    raw = approval if approval is not None else (t.approval if t is not None else None)
    if raw is None:
        return {"version": REWORK_VERSION, "entries": [], "suggestions": [], "experiments": []}
    if not isinstance(raw, dict):
        raise Refused("任务审计记录格式异常，已保留原数据，请核实")
    slot = raw.get(REWORK_AUDIT)
    if slot is None:
        return {"version": REWORK_VERSION, "entries": [], "suggestions": [], "experiments": []}
    if not isinstance(slot, dict):
        raise Refused("返修审计记录格式异常，已保留原数据，请核实")
    return {
        "version": str(slot.get("version") or REWORK_VERSION),
        "entries": [dict(x) for x in (slot.get("entries") or []) if isinstance(x, dict)],
        "suggestions": [dict(x) for x in (slot.get("suggestions") or []) if isinstance(x, dict)],
        "experiments": [dict(x) for x in (slot.get("experiments") or []) if isinstance(x, dict)],
    }


def _save_audit(t: Task, data: dict) -> None:
    t.approval = {**(t.approval or {}), REWORK_AUDIT: data}


def _next_seq(rows: list[dict], prefix: str) -> tuple[int, str]:
    seq = len(rows) + 1
    return seq, f"{prefix}-{seq}"


def _find_tx_event(s: Session, task_id: str, category: str, prefix: str = "") -> Event | None:
    """在任何延迟列读取触发 autoflush 之前，捕获当前事务内刚写入的任务事件对象。"""
    return next(
        (
            obj for obj in reversed(list(s.new))
            if isinstance(obj, Event)
            and obj.task == task_id
            and obj.category == category
            and (not prefix or (obj.text or "").startswith(prefix))
        ),
        None,
    )


def _resolve_tx_event_seq(s: Session, ev: Event | None) -> int | None:
    if ev is None:
        return None
    if ev.seq is None:
        s.flush()
    return ev.seq


def _run_lookup(s: Session, t: Task):
    def _find(run_id: str) -> Run:
        r = get(s, Run, number(run_id, "RUN"), "运行")
        if r.task != t.id:
            raise Refused(f"运行 {run_id} 不属于任务 {t.id}")
        return r
    return _find


def _latest_failed_run(s: Session, t: Task, explicit_run: str | None = None) -> tuple[Run | None, dict | None]:
    if explicit_run:
        r = _run_lookup(s, t)(explicit_run)
        steps = list(s.scalars(select(Step).where(Step.run == r.n).order_by(Step.i)))
        return r, extract_first_failure(r, steps)
    commit = (t.delivery or {}).get("commit")
    q = (
        select(Run)
        .where(Run.task == t.id, Run.phase.is_(None), Run.status.in_(("通过", "失败")))
        .order_by(Run.n.desc())
        .limit(10)
    )
    for r in s.scalars(q):
        if commit and r.commit != commit:
            continue
        # 同提交已有更新的通过运行，旧失败已过时，不再作为默认退回依据。
        if r.status == "通过":
            return None, None
        steps = list(s.scalars(select(Step).where(Step.run == r.n).order_by(Step.i)))
        return r, extract_first_failure(r, steps)
    return None, None


def _acceptance_passed(t: Task) -> bool:
    if t.status in CLOSED:
        return True
    return t.status == "accept" and bool(t.criteria) and all(c.get("state") == "pass" for c in t.criteria)


def diagnose_task(
    s: Session,
    t: Task,
    threshold: int = DEFAULT_THRESHOLD,
    *,
    approval: dict | None = None,
    runs: list[Run] | None = None,
    steps_by_run: dict[int, list[Step]] | None = None,
    events: list[Event] | None = None,
    dispatches: list[Dispatch] | None = None,
    ctx: outcome.OutcomeContext | None = None,
) -> dict:
    """读取任务的结构化返修审计、升级前历史事件、首败运行与用例交接，输出完整诊断。"""
    threshold = check_threshold(threshold)
    audit = audit_data(t, approval=approval)
    if runs is None:
        runs = list(s.scalars(select(Run).where(Run.task == t.id, Run.phase.is_(None)).order_by(Run.n)))
    if steps_by_run is None:
        steps_by_run = steps_for_runs(s, [r.n for r in runs if r.status == "失败"])
    if events is None:
        events = list(s.scalars(select(Event).where(
            Event.task == t.id, Event.category.in_(("任务", "管理", "要求修订"))
        ).order_by(Event.seq)))
    if dispatches is None:
        dispatches = list(s.scalars(select(Dispatch).where(Dispatch.task == t.id).order_by(Dispatch.n)))
    entries = merge_entries(t, audit["entries"], events, dispatches, ctx)
    handoffs = handoff_records(t, events, dispatches)
    run_entries = run_timeline_entries(t, runs, steps_by_run, entries)
    return evaluate_diagnosis(
        entries=entries,
        suggestions=audit["suggestions"],
        experiments=audit["experiments"],
        findings=t.findings or [],
        handoffs=handoffs,
        unlinked_runs=run_entries,
        current_req=content_digest(t),
        threshold=threshold,
        acceptance_passed=_acceptance_passed(t),
    )


def show_fields(s: Session, t: Task, threshold: int = DEFAULT_THRESHOLD) -> dict:
    diag = diagnose_task(s, t, threshold=threshold)
    return {"repeatBlocker": diag["repeatBlocker"], "reworkDiagnosis": diag}


def repeat_alert(
    s: Session,
    t: Task,
    threshold: int = DEFAULT_THRESHOLD,
    **preloaded,
) -> dict:
    return diagnose_task(s, t, threshold=threshold, **preloaded)["repeatBlocker"]


def ready_why(t: Task, alerts: dict[str, dict]) -> str:
    alert = alerts.get(t.id)
    if alert and alert.get("triggered"):
        lbl = clean_text(alert.get("blockerLabel") or "", 30)
        return f"重复阻断 {alert['consecutiveCount']} 次（{lbl}），先核查方案、拆分或换人"
    return t.title[:40]


def batch_alerts(s: Session, tasks: list[Task], threshold: int = DEFAULT_THRESHOLD) -> dict[str, dict]:
    """一次查询批量计算活跃任务的重复阻断状态，避免看板/恢复上下文 N+1 查询。"""
    if not tasks:
        return {}
    ids = [t.id for t in tasks]
    approvals = dict(s.execute(select(Task.id, Task.approval).where(Task.id.in_(ids))).all())
    runs_by_task: dict[str, list[Run]] = defaultdict(list)
    failed_ids: list[int] = []
    for r in s.scalars(select(Run).where(Run.task.in_(ids), Run.phase.is_(None)).order_by(Run.n)):
        runs_by_task[r.task].append(r)
        if r.status == "失败":
            failed_ids.append(r.n)
    steps_by_run = steps_for_runs(s, failed_ids)
    events_by_task: dict[str, list[Event]] = defaultdict(list)
    for e in s.scalars(select(Event).where(
        Event.task.in_(ids), Event.category.in_(("任务", "管理", "要求修订"))
    ).order_by(Event.seq)):
        events_by_task[e.task].append(e)
    dispatches_by_task: dict[str, list[Dispatch]] = defaultdict(list)
    for d in s.scalars(select(Dispatch).where(Dispatch.task.in_(ids)).order_by(Dispatch.n)):
        dispatches_by_task[d.task].append(d)
    out: dict[str, dict] = {}
    for t in tasks:
        diag = diagnose_task(
            s, t, threshold=threshold,
            approval=approvals.get(t.id),
            runs=runs_by_task.get(t.id, []),
            steps_by_run=steps_by_run,
            events=events_by_task.get(t.id, []),
            dispatches=dispatches_by_task.get(t.id, []),
        )
        out[t.id] = diag["repeatBlocker"]
    return out


def _append_suggestions(audit: dict, t: Task, actor: Actor, items: list[str], *,
                        source: str, dispatch: str | None = None) -> list[dict]:
    added: list[dict] = []
    at = now()
    req = content_digest(t)
    commit = (t.delivery or {}).get("commit")
    for text in items:
        _, sid = _next_seq(audit["suggestions"], "SG")
        row = {
            "id": sid,
            "at": at,
            "actor": actor.label,
            "source": source,
            "dispatch": dispatch,
            "commit": commit,
            "requirementsDigest": req,
            "text": text,
            "outOfScope": True,
            "blocking": False,
        }
        audit["suggestions"].append(row)
        added.append(row)
    return added


def _append_experiment(audit: dict, t: Task, actor: Actor, exp: dict, *,
                       source: str, dispatch: str | None = None, add_entry: bool = True) -> dict:
    at = now()
    req = content_digest(t)
    commit = (t.delivery or {}).get("commit")
    _, eid = _next_seq(audit["experiments"], "EXP")
    row = {
        "id": eid,
        "at": at,
        "actor": actor.label,
        "source": source,
        "dispatch": dispatch,
        "commit": commit,
        "requirementsDigest": req,
        **exp,
    }
    audit["experiments"].append(row)
    if add_entry and exp["conclusion"] == "negative":
        seq, rwid = _next_seq(audit["entries"], "RW")
        audit["entries"].append({
            "id": rwid,
            "seq": seq,
            "kind": "experiment",
            "category": "performance_negative",
            "at": at,
            "actor": actor.label,
            "dispatch": dispatch,
            "commit": commit,
            "requirementsDigest": req,
            "reason": exp["evidence"],
            "evidence": {
                "source": "performance_experiment",
                "experiment": eid,
                "targetMet": False,
                "run": exp.get("run"),
                "detail": exp["evidence"],
            },
        })
    return row


def _log_repeat_alert(s: Session, t: Task, alert: dict) -> None:
    if not alert.get("triggered"):
        return
    req_short = (alert.get("requirementsDigest") or "")[:12]
    label = clean_text(alert.get("blockerLabel") or "", 100)
    log(
        s,
        t.project,
        f"重复阻断提醒：同一阻断项（{label}）在要求版本 {req_short} 下已连续出现 {alert['consecutiveCount']} 次，"
        "建议主会话核查方案、拆分任务或换人（不按次数自动判模型差）",
        task=t.id,
        category="管理",
        actor="平台",
    )


def _prior_review_keys(entries: list[dict]) -> dict[str, str]:
    out: dict[str, str] = {}
    for prev in entries:
        if prev.get("kind") != "review_changes":
            continue
        p_keys = prev.get("blockerKeys") or ([prev["blockerKey"]] if prev.get("blockerKey") else [])
        p_labels = prev.get("blockerLabels") or prev.get("findings") or []
        for lbl, key in zip(p_labels, p_keys, strict=False):
            if lbl and key:
                out[clean_text(lbl, 300)] = str(key)
    return out


def _collect_review_blockers(t: Task, audit_entries: list[dict], new_findings: list[str],
                             blocker_key: str | None) -> tuple[list[str], list[str]]:
    """本轮阻断集合取“仍未关闭的旧阻断 + 新 finding”，已标 resolved 不计入，按阻断键去重。"""
    open_texts = [
        clean_text(f.get("text"), 300)
        for f in (t.findings or [])
        if isinstance(f, dict) and f.get("blocking") and not f.get("resolution") and clean_text(f.get("text"), 300)
    ]
    new_texts = [clean_text(f, 300) for f in new_findings if f and f.strip()]
    combined = list(dict.fromkeys([*open_texts, *new_texts]))
    prior_keys = _prior_review_keys(audit_entries)
    keys: list[str] = []
    labels: list[str] = []
    seen_keys: set[str] = set()
    for text in combined:
        use_explicit = (
            blocker_key
            if blocker_key and (len(combined) == 1 or (len(new_texts) == 1 and text == new_texts[0]))
            else None
        )
        key = (
            normalize_blocker_key("finding", text, use_explicit)
            if use_explicit
            else (prior_keys.get(text) or normalize_blocker_key("finding", text))
        )
        if key and key not in seen_keys:
            seen_keys.add(key)
            keys.append(key)
            labels.append(text)
    return keys, labels


def record_review(
    s: Session,
    t: Task,
    actor: Actor,
    verdict: str,
    new_findings: list[str],
    resolved: list[int],
    review_dispatch: Dispatch | None,
    impl_dispatch: Dispatch | None,
    *,
    suggestions: list[str] | None = None,
    blocker_key: str | None = None,
    experiment: dict | None = None,
    note: str = "",
) -> dict:
    """在审查事务内写入结构化返修/阻断/建议/实验记录，并返回重复阻断评估。"""
    tx_ev = _find_tx_event(s, t.id, "任务", "审查通过（" if verdict == "pass" else "审查要求返修：")
    clean_sugs = validate_suggestions(suggestions)
    clean_exp = validate_experiment(experiment, run_lookup=_run_lookup(s, t))
    audit = audit_data(t)
    at = now()
    req = content_digest(t)
    commit = (t.delivery or {}).get("commit")
    rev_id = f"D-{review_dispatch.n}" if review_dispatch else None
    impl_id = f"D-{impl_dispatch.n}" if impl_dispatch else None
    ev_seq = _resolve_tx_event_seq(s, tx_ev)

    added_sugs = _append_suggestions(audit, t, actor, clean_sugs, source="review", dispatch=rev_id)
    if added_sugs:
        log(s, t.project, f"记录 {len(added_sugs)} 条范围外建议（不升级为阻断）",
            task=t.id, category="管理", source=actor.source, actor=actor.label)
    if clean_exp:
        exp_row = _append_experiment(audit, t, actor, clean_exp, source="review", dispatch=rev_id)
        if exp_row["conclusion"] == "negative":
            log(s, t.project, f"性能实验负面结论（未达标，已附证据）：{exp_row['evidence'][:180]}",
                task=t.id, category="任务", source=actor.source, actor=actor.label)

    seq, rwid = _next_seq(audit["entries"], "RW")
    if verdict == "pass":
        audit["entries"].append({
            "id": rwid,
            "seq": seq,
            "eventSeq": ev_seq,
            "kind": "review_pass",
            "at": at,
            "actor": actor.label,
            "dispatch": impl_id,
            "reviewDispatch": rev_id,
            "commit": commit,
            "requirementsDigest": req,
            "resolvedFindings": list(resolved),
            "reason": clean_text(note, 200) or "审查通过",
        })
        _save_audit(t, audit)
        diag = diagnose_task(s, t)
        return {"reworkCategory": None, "repeatBlocker": diag["repeatBlocker"],
                **({"outOfScopeSuggestions": added_sugs} if added_sugs else {})}

    keys, active_texts = _collect_review_blockers(t, audit["entries"], new_findings, blocker_key)
    audit["entries"].append({
        "id": rwid,
        "seq": seq,
        "eventSeq": ev_seq,
        "kind": "review_changes",
        "category": "blocker" if keys else "no_evidence",
        "at": at,
        "actor": actor.label,
        "dispatch": impl_id,
        "reviewDispatch": rev_id,
        "commit": commit,
        "requirementsDigest": req,
        "blockerKey": keys[0] if keys else None,
        "blockerKeys": keys,
        "blockerLabel": active_texts[0] if active_texts else "",
        "blockerLabels": active_texts,
        "findings": active_texts,
        "newFindings": len(new_findings),
        "resolvedFindings": list(resolved),
        "reason": clean_text(note or "；".join(active_texts), 300),
        "evidence": {
            "source": "review_finding" if keys else "none",
            "reviewDispatch": rev_id,
            "count": len(active_texts),
        },
    })
    _save_audit(t, audit)
    diag = diagnose_task(s, t)
    last_entry = next((x for x in reversed(diag["history"]) if x.get("id") == rwid), {})
    alert = diag["repeatBlocker"]
    if last_entry.get("repeatTriggered"):
        _log_repeat_alert(s, t, alert)
    return {
        "reworkCategory": last_entry.get("category"),
        "repeatBlocker": alert,
        **({"outOfScopeSuggestions": added_sugs} if added_sugs else {}),
    }


def _run_ev_meta(ff: dict) -> dict:
    return {
        "source": "run_first_failure",
        "run": ff["run"],
        "stepName": ff["stepName"],
        "firstFailureCategory": ff["firstFailureCategory"],
        "failureName": ff["failureName"],
        "exitCode": ff["exitCode"],
    }


def record_send_back(
    s: Session,
    t: Task,
    actor: Actor,
    reason: str,
    impl_dispatch: Dispatch | None,
    *,
    category: str | None = None,
    blocker_key: str | None = None,
    evidence: str | None = None,
    run: str | None = None,
    suggestions: list[str] | None = None,
    experiment: dict | None = None,
) -> dict:
    """在退回返修事务内按结构化证据（明确证据优先于旧运行、实验与退回分账）落库并检测重复阻断。"""
    tx_ev = _find_tx_event(s, t.id, "管理", "退回返修：")
    if category is not None and category not in EXPLICIT_RETURN_CATEGORIES:
        raise Refused(f"退回类别不受支持：{category}", sorted(EXPLICIT_RETURN_CATEGORIES))
    clean_sugs = validate_suggestions(suggestions)
    clean_exp = validate_experiment(experiment, run_lookup=_run_lookup(s, t))
    if category == "performance_negative":
        if clean_exp is None:
            raise Refused("记录性能实验负面结论须提供 experiment 对象并附带实测证据")
        if clean_exp["conclusion"] != "negative":
            raise Refused("category=performance_negative 须配合 conclusion=negative 的性能实验结论")
    clean_reason = clean_text(reason, 300)
    clean_ev = clean_text(evidence, 400) if evidence else ""
    has_explicit_evidence = bool(clean_ev or (blocker_key and blocker_key.strip()))

    audit = audit_data(t)
    at = now()
    req = content_digest(t)
    commit = (t.delivery or {}).get("commit")
    impl_id = f"D-{impl_dispatch.n}" if impl_dispatch else None
    ev_seq = _resolve_tx_event_seq(s, tx_ev)

    added_sugs = _append_suggestions(audit, t, actor, clean_sugs, source="send_back", dispatch=impl_id)
    if added_sugs:
        log(s, t.project, f"记录 {len(added_sugs)} 条范围外建议（不升级为阻断）",
            task=t.id, category="管理", source=actor.source, actor=actor.label)

    # 明确指定的 run 优先；未指定 run 但给出了明确 evidence/blocker_key 时，不被同提交旧失败运行覆盖。
    has_explicit_run = bool(run and str(run).strip())
    ff = _latest_failed_run(s, t, explicit_run=run)[1] if has_explicit_run else (
        None if has_explicit_evidence else _latest_failed_run(s, t)[1]
    )
    open_findings = list(dict.fromkeys(
        clean_text(f["text"], 300) for f in (t.findings or []) if f.get("blocking") and not f.get("resolution")
    ))

    ev_meta: dict = {"source": "none", "detail": clean_reason}
    b_keys: list[str] = []
    b_labels: list[str] = []
    resolved_cat = category

    if resolved_cat is None:
        if has_explicit_run and ff:
            resolved_cat = ff["reworkCategory"]
            ev_meta = _run_ev_meta(ff)
            if resolved_cat == "blocker":
                lbl = clean_ev or ff["failureName"] or ff["message"] or clean_reason
                key = normalize_blocker_key(ff["firstFailureCategory"], lbl, blocker_key)
                if key:
                    b_keys, b_labels = [key], [lbl]
        elif has_explicit_evidence:
            resolved_cat = "blocker"
            lbl = clean_ev or clean_reason
            key = normalize_blocker_key("blocker", lbl, blocker_key)
            if key:
                b_keys, b_labels = [key], [lbl]
            ev_meta = {"source": "send_back_evidence", "detail": clean_ev or lbl}
        elif ff:
            resolved_cat = ff["reworkCategory"]
            ev_meta = _run_ev_meta(ff)
            if resolved_cat == "blocker":
                lbl = ff["failureName"] or ff["message"] or clean_reason
                key = normalize_blocker_key(ff["firstFailureCategory"], lbl, blocker_key)
                if key:
                    b_keys, b_labels = [key], [lbl]
        elif open_findings:
            resolved_cat = "blocker"
            b_keys, b_labels = _collect_review_blockers(t, audit["entries"], [], blocker_key)
            ev_meta = {"source": "open_finding", "detail": b_labels[-1] if b_labels else open_findings[-1]}
        elif clean_exp and clean_exp["conclusion"] == "negative":
            resolved_cat = "performance_negative"
        else:
            resolved_cat = "no_evidence"
            ev_meta = {"source": "none", "detail": clean_reason}
    elif resolved_cat != "performance_negative":
        if has_explicit_run and ff:
            ev_meta = _run_ev_meta(ff)
        elif has_explicit_evidence:
            ev_meta = {"source": "send_back_evidence", "detail": clean_ev or clean_reason}
        elif ff:
            ev_meta = _run_ev_meta(ff)
        elif open_findings and resolved_cat == "blocker":
            ev_meta = {"source": "open_finding", "detail": open_findings[-1]}
        if resolved_cat == "blocker":
            lbl = clean_ev or (ff["failureName"] if ff else "") or (open_findings[-1] if open_findings else "") or clean_reason
            src = (ff["firstFailureCategory"] if (ev_meta.get("source") == "run_first_failure" and ff)
                   else ("finding" if ev_meta.get("source") == "open_finding" else "blocker"))
            key = normalize_blocker_key(src, lbl, blocker_key)
            if not key:
                raise Refused("按阻断退回须提供具体问题证据或阻断键")
            b_keys, b_labels = [key], [lbl]

    exp_row: dict | None = None
    if clean_exp:
        is_perf_return = resolved_cat == "performance_negative"
        exp_row = _append_experiment(audit, t, actor, clean_exp, source="send_back", dispatch=impl_id,
                                     add_entry=not is_perf_return)
        if exp_row["conclusion"] == "negative":
            log(s, t.project, f"性能实验负面结论（未达标，已附证据）：{exp_row['evidence'][:180]}",
                task=t.id, category="任务", source=actor.source, actor=actor.label)
        if is_perf_return:
            ev_meta = {
                "source": "performance_experiment",
                "experiment": exp_row["id"],
                "targetMet": False,
                "run": exp_row.get("run"),
                "detail": exp_row["evidence"],
            }
        else:
            ev_meta = {**ev_meta, "experiment": exp_row["id"]}

    seq, rwid = _next_seq(audit["entries"], "RW")
    audit["entries"].append({
        "id": rwid,
        "seq": seq,
        "eventSeq": ev_seq,
        "kind": "send_back",
        "category": resolved_cat,
        "at": at,
        "actor": actor.label,
        "dispatch": impl_id,
        "commit": commit,
        "requirementsDigest": req,
        "blockerKey": b_keys[0] if b_keys else None,
        "blockerKeys": b_keys,
        "blockerLabel": b_labels[0] if b_labels else "",
        "blockerLabels": b_labels,
        "reason": clean_reason,
        "evidence": ev_meta,
    })
    _save_audit(t, audit)
    diag = diagnose_task(s, t)
    last_entry = next((x for x in reversed(diag["history"]) if x.get("id") == rwid), {})
    alert = diag["repeatBlocker"]
    if last_entry.get("repeatTriggered"):
        _log_repeat_alert(s, t, alert)
    return {
        "reworkCategory": last_entry.get("category"),
        "repeatBlocker": alert,
        **({"experiment": exp_row} if exp_row else {}),
        **({"outOfScopeSuggestions": added_sugs} if added_sugs else {}),
    }


def record_requirement_change(
    s: Session,
    t: Task,
    actor: Actor,
    old_req: str,
    new_req: str,
    reason: str,
    *,
    changed_fields: list[str] | None = None,
    source: str = "task_amend",
) -> None:
    """要求版本变化时写入需求变化分界记录，重置旧版本下的连续阻断计数并保留历史阻断。"""
    if old_req == new_req:
        return
    tx_ev = _find_tx_event(s, t.id, "要求修订") if source == "task_amend" else None
    audit = audit_data(t)
    ev_seq = _resolve_tx_event_seq(s, tx_ev)
    seq, rwid = _next_seq(audit["entries"], "RW")
    audit["entries"].append({
        "id": rwid,
        "seq": seq,
        "eventSeq": ev_seq,
        "kind": "requirement_change",
        "category": "requirement_change",
        "at": now(),
        "actor": actor.label,
        "commit": (t.delivery or {}).get("commit"),
        "previousRequirementsDigest": old_req,
        "requirementsDigest": new_req,
        "changedFields": list(changed_fields or []),
        "reason": clean_text(reason, 300),
        "evidence": {"source": source, "from": old_req, "to": new_req},
    })
    _save_audit(t, audit)


def record_submit_experiment(s: Session, t: Task, actor: Actor, experiment: dict | None,
                             impl_dispatch: Dispatch | None = None) -> dict | None:
    if experiment is None:
        return None
    clean_exp = validate_experiment(experiment, run_lookup=_run_lookup(s, t))
    audit = audit_data(t)
    impl_id = f"D-{impl_dispatch.n}" if impl_dispatch else None
    row = _append_experiment(audit, t, actor, clean_exp, source="submit", dispatch=impl_id)
    _save_audit(t, audit)
    if row["conclusion"] == "negative":
        log(s, t.project, f"性能实验负面结论（未达标，已附证据）：{row['evidence'][:180]}",
            task=t.id, category="任务", source=actor.source, actor=actor.label)
    return row


@command
def rework_record(
    actor: Actor,
    task: str,
    suggestions: list[str] = [],
    experiment: dict | None = None,
    reason: str = "",
) -> dict:
    """由主会话记录范围外建议（不升级为阻断）或性能实验结论（允许有证据的负面结论，禁止虚报达标）。"""
    require_manager(actor)
    if not suggestions and experiment is None:
        raise Refused("请至少提供范围外建议（suggestions）或性能实验结论（experiment）")
    clean_sugs = validate_suggestions(suggestions)
    with tx(bounded=True) as s:
        t = get(s, Task, task, "任务")
        if t.status in (*CLOSED, "cancelled"):
            raise Refused(f"任务 {task} 已结束，不能继续追加记录")
        clean_exp = validate_experiment(experiment, run_lookup=_run_lookup(s, t))
        audit = audit_data(t)
        added_sugs = _append_suggestions(audit, t, actor, clean_sugs, source="rework_record")
        exp_row = _append_experiment(audit, t, actor, clean_exp, source="rework_record") if clean_exp else None
        _save_audit(t, audit)
        if added_sugs:
            why = f"（{clean_text(reason, 120)}）" if reason.strip() else ""
            log(s, t.project, f"记录 {len(added_sugs)} 条范围外建议（不升级为阻断）{why}",
                task=t.id, category="管理", source=actor.source, actor=actor.label)
        if exp_row and exp_row["conclusion"] == "negative":
            log(s, t.project, f"性能实验负面结论（未达标，已附证据）：{exp_row['evidence'][:180]}",
                task=t.id, category="任务", source=actor.source, actor=actor.label)
        elif exp_row:
            log(s, t.project, f"性能实验正向结论（已附证据）：{exp_row['evidence'][:180]}",
                task=t.id, category="任务", source=actor.source, actor=actor.label)
        diag = diagnose_task(s, t)
        return {
            "task": task,
            "suggestionsAdded": added_sugs,
            **({"experiment": exp_row} if exp_row else {}),
            "repeatBlocker": diag["repeatBlocker"],
            "reworkDiagnosis": diag,
        }
