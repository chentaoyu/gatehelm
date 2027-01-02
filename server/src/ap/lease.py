"""按项目单写主控租约与主会话自检（DESIGN.md §4）。"""
import re
from collections import Counter

from sqlalchemy import and_, func, or_, select
from sqlalchemy import event as sa_event
from sqlalchemy.orm import Session

from . import config, limits, monitor_events, rework
from . import git as g
from .config import Refused
from .core import Actor, command, get, pending_decisions, trusted_config
from .db import (
    Checkpoint,
    Decision,
    Dispatch,
    Event,
    Lease,
    Project,
    Run,
    Task,
    bump,
    content_digest,
    log,
    now,
    read,
    tx,
)
from .routing import evaluate_all

DEFAULT_TTL = 1800  # 秒
MIN_TTL, MAX_TTL = 60, 86400

# 需要受主控租约保护的写操作，以及如何解析其目标项目
PROJECT_ARG_WRITES = {"task_add", "pause", "release", "checkpoint_save", "topic_add", "trust", "project_config_save"}
TASK_ARG_WRITES = {"task_edit", "task_cancel", "task_amend", "dispatch", "dispatch_review", "submit", "review", "accept", "close", "send_back", "archive", "test", "ask", "progress", "rework_record"}
TOPIC_ARG_WRITES = {"topic_edit", "topic_plan_check", "topic_exit_check", "topic_recheck", "topic_integrate", "topic_merge"}
DISPATCH_ARG_WRITES = {"prepare_worker", "worker_started", "worker_ended"}
RELEASE_ARG_WRITES = {"deploy", "rollback", "release_cancel"}
RUN_ARG_WRITES = {"run_cancel"}
QUESTION_ARG_WRITES = {"answer"}


def _active_lease(s: Session, project: str, at: int | None = None) -> Lease | None:
    t = now() if at is None else at
    row = s.get(Lease, project)
    if row and row.expires_at > t:
        return row
    return None


def resolve_project(s: Session, name: str, args: dict) -> str | None:
    from .core import number
    from .db import Release

    if name in PROJECT_ARG_WRITES:
        return args.get("project")
    if name in TASK_ARG_WRITES and (tid := args.get("task")):
        t = s.get(Task, tid)
        return t.project if t else None
    if name in TOPIC_ARG_WRITES and (tpid := args.get("topic")):
        from .db import Topic

        tp = s.get(Topic, tpid)
        return tp.project if tp else None
    if name in DISPATCH_ARG_WRITES and (did := args.get("dispatch")):
        try:
            d = s.get(Dispatch, number(str(did), "D"))
            t = s.get(Task, d.task) if d else None
            return t.project if t else None
        except Refused:
            return None
    if name in RELEASE_ARG_WRITES and (rid := args.get("release")):
        try:
            r = s.get(Release, number(str(rid), "REL"))
            return r.project if r else None
        except Refused:
            return None
    if name in RUN_ARG_WRITES and (nid := args.get("run")):
        try:
            x = s.get(Run, number(str(nid), "RUN"))
            return x.project if x else None
        except Refused:
            return None
    if name in QUESTION_ARG_WRITES and (qid := args.get("question")):
        try:
            q = s.get(Decision, number(str(qid), "Q"))
            return q.project if q else None
        except Refused:
            return None
    if name == "restore" and (target := str(args.get("target") or "")):
        from .db import Topic

        obj = s.get(Task, target) or s.get(Topic, target)
        return obj.project if obj else None
    return None


# 这些命令在业务写事务内核对并续租，拒绝时一并回滚续租。
ADMIN_WRITES = {"cleanup", "project_config_save", "trust", "task_add", "task_edit", "task_cancel", "restore", "task_amend",
                "topic_add", "topic_edit", "topic_plan_check", "topic_exit_check", "topic_recheck"}


def check_writer(s: Session, actor: Actor, project: str, *, renew: bool = True) -> None:
    if actor.kind != "agent":
        raise Refused("Worker 不能执行这个操作")
    t = now()
    row = _active_lease(s, project, t)
    if not row:
        return
    if not actor.session or row.session_id != actor.session:
        raise Refused(
            f"项目 {project} 主控租约由 {row.actor}（{row.session_id[:16]}）持有，当前会话只读",
            next=f"接管主控：ap claim {project} --takeover",
        )
    if not renew:
        return
    row.last_seen_at = t
    row.expires_at = max(row.expires_at, t + DEFAULT_TTL * 1000)
    expires_at = row.expires_at
    sa_event.listen(s, "after_commit", lambda _session: monitor_events.lease_updated(project, expires_at), once=True)


def enforce_write_lease(actor: Actor, name: str, args: dict) -> None:
    """无活跃租约时放行；有活跃租约时仅允许持有会话写入并自动续期。"""
    if actor.kind != "agent" or name in ADMIN_WRITES:
        return
    with tx(bounded=True) as s:
        if pid := resolve_project(s, name, args):
            check_writer(s, actor, pid)


def _lease_view(row: Lease, at: int) -> dict:
    return {
        "project": row.project,
        "sessionId": row.session_id,
        "actor": row.actor,
        "acquiredAt": row.acquired_at,
        "expiresAt": row.expires_at,
        "lastSeenAt": row.last_seen_at,
        "active": row.expires_at > at,
        "head": row.head,
    }


def list_leases(s: Session, at: int | None = None) -> list[dict]:
    t = now() if at is None else at
    return [_lease_view(r, t) for r in s.scalars(select(Lease).order_by(Lease.project)) if r.expires_at > t]


@command
def claim_lease(actor: Actor, project: str, ttl: int = DEFAULT_TTL, takeover: bool = False) -> dict:
    """申请、续期或显式接管项目主控租约。"""
    if not MIN_TTL <= ttl <= MAX_TTL:
        raise Refused(f"ttl 须在 {MIN_TTL} 到 {MAX_TTL} 秒之间")
    sid = actor.session
    if not sid:
        raise Refused("缺少会话标识（AP_SESSION_ID）", next="通过 ap 命令行调用，或设置 AP_SESSION_ID")
    t = now()
    with tx() as s:
        get(s, Project, project, "项目")
        cur = _active_lease(s, project, t)
        if cur and cur.session_id != sid and not takeover:
            raise Refused(
                f"项目 {project} 主控租约正由 {cur.actor}（{cur.session_id[:16]}）持有",
                next=f"确认需要接班时加 --takeover：ap claim {project} --takeover",
            )
        head = None
        if g.repo(project).exists():
            try:
                head = g.git(g.repo(project), "rev-parse", "--short=12", "HEAD")
            except Refused:
                head = None
        taken_from = cur.actor if (cur and cur.session_id != sid) else None
        row = s.get(Lease, project)
        if not row:
            row = Lease(project=project, session_id=sid, actor=actor.label, acquired_at=t, expires_at=t + ttl * 1000, last_seen_at=t, head=head)
            s.add(row)
        else:
            if row.session_id != sid:
                row.acquired_at = t
            row.session_id = sid
            row.actor = actor.label
            row.expires_at = t + ttl * 1000
            row.last_seen_at = t
            row.head = head
        msg = (f"接管主控租约（原持有者 {taken_from} 已转为只读），TTL {ttl}s" if taken_from
               else f"持有/续期主控租约，TTL {ttl}s")
        log(s, project, msg, source=actor.source, actor=actor.label)
        open_tasks = len(list(s.scalars(select(Task).where(Task.project == project, Task.status.not_in(("done", "archived", "cancelled"))))))
        running_workers = len(list(s.scalars(select(Dispatch).join(Task, Dispatch.task == Task.id).where(Task.project == project, Dispatch.state == "running"))))
    bump()
    monitor_events.lease_updated(project, t + ttl * 1000)
    from . import coordinator_usage

    coordinator_usage.mark_dirty()
    return {"project": project, "session": sid, "actor": actor.label, "expiresAt": t + ttl * 1000, "head": head,
            "takenOverFrom": taken_from, "openTasks": open_tasks, "runningWorkers": running_workers}


@command
def release_lease(actor: Actor, project: str) -> dict:
    """主动释放项目主控租约（仅持有者可释放）。"""
    with tx() as s:
        get(s, Project, project, "项目")
        row = s.get(Lease, project)
        if not row or row.expires_at <= now():
            return {"project": project, "released": False, "note": "当前无活跃租约"}
        if row.session_id != actor.session:
            raise Refused(f"只能由租约持有者 {row.actor} 释放", next=f"需要接管请用 ap claim {project} --takeover")
        old_actor = row.actor
        s.delete(row)
        log(s, project, f"释放主控租约（原持有者 {old_actor}）", source=actor.source, actor=actor.label)
    bump()
    monitor_events.lease_released(project)
    return {"project": project, "released": True}


def doctor_snapshot(s: Session, actor: Actor, project: str | None = None, quota_pools: list[dict] | None = None) -> dict:
    """在既有只读事务中计算主会话自检结果（供 ap doctor 与 /api/state 复用）。"""
    t = now()
    checks: list[dict] = [{"name": "管理服务与数据库", "state": "pass", "detail": "正常"}]
    ps = [p for p in s.scalars(select(Project).order_by(Project.id)) if not project or p.id == project]
    if project and not ps:
        raise Refused(f"没有这个项目：{project}")
    untrusted = []
    leases = []
    for p in ps:
        try:
            trusted_config(p)
        except Refused as e:
            untrusted.append(f"{p.id}（{e.message}）")
        row = _active_lease(s, p.id, t)
        if row:
            mine = bool(actor.session and row.session_id == actor.session)
            leases.append({**_lease_view(row, t), "mine": mine})
            checks.append({
                "name": f"主控租约 · {p.id}",
                "state": "pass" if mine or actor.kind != "agent" else "block",
                "detail": "本会话持有写权限" if mine else f"由 {row.actor} 持有，本会话只读（接管：ap claim {p.id} --takeover）",
            })
        else:
            checks.append({"name": f"主控租约 · {p.id}", "state": "pass", "detail": "空闲（可写，建议 ap claim 声明主控）"})
    if untrusted:
        checks.append({"name": "项目配置与信任", "state": "block", "detail": "、".join(untrusted)})
    elif ps:
        checks.append({"name": "项目配置与信任", "state": "pass", "detail": f"{len(ps)} 个项目均已确认信任"})

    pids = {p.id for p in ps}
    running = [d for d in s.scalars(select(Dispatch).where(Dispatch.state == "running"))
               if not project or (s.get(Task, d.task) and s.get(Task, d.task).project in pids)]
    stalled = [f"D-{d.n}({d.task}: {d.problem})" for d in running if d.problem]
    checks.append({
        "name": "在途 Worker",
        "state": "warn" if stalled else "pass",
        "detail": f"异常需核实：{'、'.join(stalled)}" if stalled else f"{len(running)} 个运行中，无异常",
    })

    evals = evaluate_all(s, quota_pools or [], t)
    usable = [e for e in evals if e["available"]]
    paused = [e["pool"] for e in evals if e["paused"]]
    low = [f"{e['pool']}({e['reason']})" for e in evals if not e["available"] and not e["paused"]]
    q_state = "block" if not usable else ("warn" if (paused or low) else "pass")
    q_parts = [f"可用 {len(usable)}/{len(evals)}"]
    if paused:
        q_parts.append(f"暂停：{'、'.join(paused)}")
    if low:
        q_parts.append(f"受限：{'、'.join(low[:3])}")
    checks.append({"name": "模型额度池", "state": q_state, "detail": " · ".join(q_parts)})

    active_tasks = list(s.scalars(select(Task).where(
        Task.project.in_(pids), Task.status.not_in(("done", "archived", "cancelled"))
    ))) if pids else []
    repeat_alerts = [
        f"{tid}({a['consecutiveCount']}次: {a['blockerLabel'][:24]})"
        for tid, a in rework.batch_alerts(s, active_tasks).items()
        if a.get("triggered")
    ]
    if repeat_alerts:
        checks.append({
            "name": "重复阻断核查",
            "state": "warn",
            "detail": f"同一阻断项连续出现，建议核查方案、拆分或换人：{'、'.join(repeat_alerts[:4])}",
        })

    ok = not any(c["state"] == "block" for c in checks)
    return {"ok": ok, "checks": checks, "leases": leases, "pools": evals, "stalledWorkers": stalled}


@command
def doctor(actor: Actor, project: str | None = None, quota_pools: list[dict] | None = None) -> dict:
    """主会话只读自检（DESIGN.md §4）：服务、项目信任、租约读写态、失联 Worker 与各额度池。"""
    from . import monitor

    live_pools = quota_pools if quota_pools is not None else (monitor.ensure_quota().get("pools") or [])
    with read() as s:
        return doctor_snapshot(s, actor, project=project, quota_pools=live_pools)


def _checkpoint_view(c: Checkpoint) -> dict:
    return {
        "id": f"CP-{c.n}",
        "project": c.project,
        "topic": c.topic,
        "sessionId": c.session_id,
        "actor": c.actor,
        "goal": c.goal,
        "doing": c.doing,
        "agreements": list(c.agreements or []),
        "nextAction": c.next_action,
        "notes": c.notes,
        "createdAt": c.created_at,
    }


def list_checkpoints(s: Session, project: str | None = None, limit: int = 20) -> list[dict]:
    q = select(Checkpoint).order_by(Checkpoint.n.desc()).limit(limit)
    if project:
        q = q.where(Checkpoint.project == project)
    return [_checkpoint_view(c) for c in s.scalars(q)]


@command
def checkpoint_save(actor: Actor, project: str, doing: str, goal: str = "", agreements: list[str] = [],
                    next_action: str = "", notes: str = "", topic: str | None = None) -> dict:
    """持久化主会话当前工作流进度、批次目标、已达成共识与下一棒指令（供任意新会话/换模型无缝接管）。"""
    from .db import Topic

    clean_doing = doing.strip()[:240]
    if not clean_doing:
        raise Refused("请用 --doing 写明主会话当前正在推进什么")
    clean_goal = goal.strip()[:300]
    clean_agreements = [x.strip()[:200] for x in agreements if x and x.strip()][:12]
    clean_next = next_action.strip()[:240]
    clean_notes = notes.strip()[:400]
    t = now()
    with tx() as s:
        get(s, Project, project, "项目")
        if topic:
            tp = get(s, Topic, topic, "需求主题")
            if tp.project != project:
                raise Refused(f"需求主题 {topic} 不属于项目 {project}")
        cp = Checkpoint(
            project=project,
            topic=topic,
            session_id=actor.session or "",
            actor=actor.label,
            goal=clean_goal,
            doing=clean_doing,
            agreements=clean_agreements,
            next_action=clean_next,
            notes=clean_notes,
            created_at=t,
        )
        s.add(cp)
        s.flush()
        summary = f"主会话检查点 CP-{cp.n}：{clean_doing}" + (f" · 下一棒：{clean_next[:80]}" if clean_next else "")
        log(s, project, summary, category="管理", source=actor.source, actor=actor.label)
        view = _checkpoint_view(cp)
    bump()
    from . import coordinator_usage

    coordinator_usage.mark_dirty()
    view["rules"] = "派工、确认配置信任、合入和部署由主会话自行决定并记录依据，无需用户确认，运行 ap resume 查看完整规则。"
    return view


# 裁决单独记一条事件，用专门的类别标明来源：Worker 的进展和提问写不出这个类别
RULING_CATEGORY, RULING_HEAD = "裁决", "裁决："
# 旧格式把裁决接在修订事件末尾。新的修订事件改用“依据”开头，两者不会混淆
OLD_AMEND_HEAD = "运行中口径修订（原因："
OLD_AMEND = re.compile(rf"{OLD_AMEND_HEAD}.*?）：(?:(?:目标|非目标|扩权范围\(\+\d+：.*?\)|验收标准\(\d+条\))；)*裁决：(.*)", re.DOTALL)


def rulings(s: Session, task: str) -> list[str]:
    """任务的全部裁决，按时间顺序。旧记录当时已被截断的，照现状返回。"""
    # 答复提问的事件以 Worker 写的问题开头，类别也是“管理”，要排除，否则问题可以冒充旧格式的裁决
    answered = tuple(f"{q} → {a}"[:2000] for q, a in s.execute(
        select(Decision.question, Decision.answer).where(Decision.task == task, Decision.answer.is_not(None))))
    out = []
    for e in s.scalars(select(Event).where(Event.task == task, or_(
            Event.category == RULING_CATEGORY,
            and_(Event.category == "管理", Event.text.startswith(OLD_AMEND_HEAD)))).order_by(Event.seq)):
        if e.category == RULING_CATEGORY:
            out.append(e.text.removeprefix(RULING_HEAD))
        elif not e.text.startswith(answered) and (m := OLD_AMEND.fullmatch(e.text)):
            out.append(m[1])
    return out


@command
def task_amend(actor: Actor, task: str, reason: str, goal: str | None = None, non_goals: str | None = None,
               scope: list[str] | None = None, accept: list[str] | None = None, note: str = "") -> dict:
    """实质性修订使旧证据失效。裁决与修订前后的内容写进后续任务书。"""
    from .core import LABEL

    limits.check(("--reason", reason, limits.REASON), ("--note", note, limits.RULING))
    if not reason.strip():
        raise Refused("修订运行中任务必须填写 --reason 说明依据")
    if goal is None and non_goals is None and not scope and not accept and not note.strip():
        raise Refused("请至少提供 --goal、--non-goals、--scope、--accept 或 --note 之一")
    with tx(bounded=True) as s:
        t = get(s, Task, task, "任务")
        check_writer(s, actor, t.project)
        if t.status not in ("running", "review", "accept"):
            raise Refused(f"{LABEL[t.status]}的任务请用 ap edit（仅执行中/待审查/待验收支持 ap amend）")
        if scope:
            if any(not x.strip() for x in scope):
                raise Refused("范围不能为空")
            others = s.scalars(select(Task).where(Task.project == t.project, Task.status.in_(("running", "review", "accept")), Task.id != t.id))
            overlap = [f"与 {o.id} 重叠" for o in others if config.scopes_overlap(o.scope, scope)]
            if overlap:
                raise Refused("扩权范围与在途任务冲突", overlap)
        before = [c["text"] for c in t.criteria]
        old_req = content_digest(t)
        if accept is not None and (not accept or any(not a.strip() for a in accept)):
            raise Refused("请保留至少一条验收标准，每条都要写明内容")
        old = {"目标": t.goal, "不做": t.non_goals, "范围": t.scope, "验收标准": before}
        changed = []
        if goal is not None:
            if not goal.strip():
                raise Refused("目标不能为空")
            t.goal = goal
            changed.append("目标")
        if non_goals is not None:
            t.non_goals = non_goals.strip()
            changed.append("非目标")
        if scope:
            merged = list(dict.fromkeys([*t.scope, *scope]))
            added = [x for x in merged if x not in t.scope]
            t.scope = merged
            if added:
                changed.append(f"扩权范围(+{len(added)}：{', '.join(added[:3])})")
        invalidated = False
        if accept:
            remaining = list(t.criteria)
            criteria = []
            for a in accept:
                match = next((c for c in remaining if c["text"] == a), None)
                if match:
                    remaining.remove(match)
                criteria.append(match or {"text": a, "state": "pending"})
            t.criteria = criteria
            t.test_review = None
            t.verified = None
            invalidated = True
            changed.append(f"验收标准({len(accept)}条)")
        new = {"目标": t.goal, "不做": t.non_goals, "范围": t.scope, "验收标准": accept or before}
        diff = [f"{k}改前：{v}\n{k}改后：{new[k]}" for k, v in old.items() if new[k] != v]
        if any(old[k] != new[k] for k in ("目标", "不做", "范围")) or Counter(before) - Counter(new["验收标准"]):
            # 用事务内已分配的编号划界，避免同毫秒启动的旧审查或迟到的正式结果被复用。
            d = s.scalar(select(func.max(Dispatch.n)).where(Dispatch.task == task)) or 0
            r = s.scalar(select(func.max(Run.n)).where(Run.task == task)) or 0
            detail = "\n".join([f"截至 D-{d}、RUN-{r} 的证据已失效。依据：{reason}", *diff])
            s.add(Event(time=now(), project=t.project, task=task, category="要求修订", source=actor.source, actor=actor.label, text=detail))
            t.criteria = [{"text": a, "state": "pending"} for a in new["验收标准"]]
            t.test_review = t.verified = t.risk_left = t.exempt = None
            if t.status == "accept":
                t.status = "review"
            invalidated = True
        if note.strip():
            changed.append(f"裁决（{len(note)} 字，全文另记）")
        new_req = content_digest(t)
        if new_req != old_req:
            rework.record_requirement_change(s, t, actor, old_req, new_req, reason, changed_fields=changed, source="task_amend")
        t.updated_at = now()
        text = f"运行中口径修订（依据：{reason}）：{'；'.join(changed)}"
        log(s, t.project, text, task=t.id, category="管理", source=actor.source, actor=actor.label)
        if note.strip():  # 不经过 log()：它会把超过 2000 字的正文截断
            s.add(Event(time=now(), project=t.project, task=t.id, category=RULING_CATEGORY, source=actor.source, actor=actor.label,
                        text=RULING_HEAD + note))
        return {"task": task, "status": LABEL[t.status], "changed": changed, "scope": t.scope, "invalidatedReview": invalidated,
                "criteria": [f"{i}. [{c['state']}] {c['text'][:80]}" for i, c in enumerate(t.criteria, 1)]}


@command
def resume(actor: Actor, project: str, claim: bool = False, takeover: bool = False, ttl: int = DEFAULT_TTL,
           quota_pools: list[dict] | None = None) -> dict:
    """任意新会话/新模型/新 Agent 一键无缝接管项目：打包自检、租约、最新检查点、在途任务/Worker、近期决策与下一步。"""
    from . import monitor
    from .clients import BEGIN_MARK, END_MARK, RULES
    from .config import config_path, parse_config
    from .core import LABEL, next_steps

    if takeover:
        claim_lease(actor, project=project, ttl=ttl, takeover=True)
    elif claim:
        claim_lease(actor, project=project, ttl=ttl, takeover=False)

    t = now()
    live_pools = quota_pools if quota_pools is not None else (monitor.ensure_quota().get("pools") or [])
    with read() as s:
        p = get(s, Project, project, "项目")
        doc = doctor_snapshot(s, actor, project=project, quota_pools=live_pools)
        text = config_path(p.id).read_text() if config_path(p.id).exists() else ""
        try:
            cfg = parse_config(text)
        except Refused:
            cfg = None
        cur = _active_lease(s, p.id, t)
        cps = list_checkpoints(s, project=p.id, limit=4)
        open_objs = list(s.scalars(select(Task).where(Task.project == p.id, Task.status.not_in(("done", "archived", "cancelled"))).order_by(Task.updated_at.desc()).limit(10)))
        open_alerts = rework.batch_alerts(s, open_objs)
        open_tasks = []
        for x in open_objs:
            rb = open_alerts.get(x.id)
            open_tasks.append({
                "id": x.id,
                "title": x.title[:60],
                "status": LABEL[x.status],
                "risk": x.risk,
                "commit": x.delivery["commit"][:7] if x.delivery else None,
                "openFindings": sum(1 for f in x.findings if f.get("blocking") and not f.get("resolution")),
                "criteriaLeft": sum(1 for c in x.criteria if c.get("state") != "pass"),
                **({"repeatBlocker": rb} if rb and rb.get("triggered") else {}),
            })
        repeat_blockers = [{"task": tid, **a} for tid, a in open_alerts.items() if a.get("triggered")]
        running = [
            {"dispatch": f"D-{d.n}", "task": d.task, "kind": d.kind, "model": d.model, "pool": d.pool, "action": d.action, "problem": d.problem}
            for d in s.scalars(select(Dispatch).join(Task, Dispatch.task == Task.id).where(Task.project == p.id, Dispatch.state == "running"))
        ]
        pending_q = [
            {"id": f"Q-{q.n}", "task": q.task, "question": q.question[:80]}
            for q in s.scalars(pending_decisions().where(Decision.project == p.id))
        ]
        recent_q = [
            {"id": f"Q-{q.n}", "task": q.task, "question": q.question[:60], "answer": q.answer[:80]}
            for q in s.scalars(select(Decision).where(Decision.project == p.id, Decision.answer.is_not(None)).order_by(Decision.n.desc()).limit(5))
        ]
        from .db import Release, Topic
        from .timing import local_tasks
        from .topics import deploy_summary

        ptasks_all = list(s.scalars(select(Task).where(Task.project == p.id)))
        prels_all = list(s.scalars(select(Release).where(Release.project == p.id).order_by(Release.n.desc())))
        local = local_tasks(s, [p])
        active_topics = []
        for tp in s.scalars(select(Topic).where(Topic.project == p.id, Topic.status != "archived").order_by(Topic.updated_at.desc()).limit(8)):
            dep = deploy_summary(tp, ptasks_all, prels_all, cfg, local)
            active_topics.append({
                "id": tp.id,
                "name": tp.name,
                "status": tp.status,
                "progress": f"{dep['closedTasks']}/{dep['totalTasks']}",
                "deployState": dep["state"],
                "latestVersion": dep["latestVersion"],
            })
    nxt = next_steps(actor, project=project)
    lease_info = {**_lease_view(cur, t), "mine": bool(actor.session and cur.session_id == actor.session)} if cur else None
    return {
        "project": p.id,
        "name": p.name,
        "rules": RULES.removeprefix(BEGIN_MARK).removesuffix(END_MARK).strip(),
        "branch": p.branch,
        "trusted": bool(cfg and p.config == text),
        "paused": p.paused,
        "doctorOk": doc["ok"],
        "doctorAlerts": [c for c in doc["checks"] if c["state"] != "pass"],
        "lease": lease_info,
        "topics": active_topics,
        "latestCheckpoint": cps[0] if cps else None,
        "recentCheckpoints": [{"id": c["id"], "actor": c["actor"], "doing": c["doing"], "createdAt": c["createdAt"]} for c in cps[1:]],
        "instructions": (cfg or {}).get("instructions") or [],
        "verifyProfiles": sorted(((cfg or {}).get("verify_profiles") or {}).keys()),
        "openTasks": open_tasks,
        "repeatBlockers": repeat_blockers,
        "runningWorkers": running,
        "pendingDecisions": pending_q,
        "recentDecisions": recent_q,
        "next": nxt.get("next"),
    }


@command
def project_context(actor: Actor, project: str) -> dict:
    """单项目最小恢复上下文摘要：租约、配置概况、活跃任务、待决定事项与下一步。"""
    from .config import config_path, parse_config
    from .core import LABEL, next_steps

    t = now()
    with read() as s:
        p = get(s, Project, project, "项目")
        text = config_path(p.id).read_text() if config_path(p.id).exists() else ""
        try:
            cfg = parse_config(text)
        except Refused:
            cfg = None
        trusted = bool(cfg and p.config == text)
        cur = _active_lease(s, p.id, t)
        ctx_objs = list(s.scalars(select(Task).where(Task.project == p.id, Task.status.not_in(("done", "archived", "cancelled"))).order_by(Task.updated_at.desc()).limit(10)))
        ctx_alerts = rework.batch_alerts(s, ctx_objs)
        open_tasks = [
            {"id": x.id, "title": x.title[:60], "status": LABEL[x.status], "risk": x.risk,
             **({"repeatBlocker": a} if (a := ctx_alerts.get(x.id)) and a.get("triggered") else {})}
            for x in ctx_objs
        ]
        repeat_blockers = [{"task": tid, **a} for tid, a in ctx_alerts.items() if a.get("triggered")]
        running = [
            {"dispatch": f"D-{d.n}", "task": d.task, "kind": d.kind, "model": d.model, "problem": d.problem}
            for d in s.scalars(select(Dispatch).join(Task, Dispatch.task == Task.id).where(Task.project == p.id, Dispatch.state == "running"))
        ]
        pending_q = [
            {"id": f"Q-{q.n}", "task": q.task, "question": q.question[:80]}
            for q in s.scalars(pending_decisions().where(Decision.project == p.id))
        ]
    nxt = next_steps(actor, project=project)
    return {
        "project": p.id,
        "name": p.name,
        "branch": p.branch,
        "trusted": trusted,
        "paused": p.paused,
        "controller": _lease_view(cur, t) if cur else None,
        "instructions": (cfg or {}).get("instructions") or [],
        "rulesCount": len((cfg or {}).get("rules") or []),
        "verifyProfiles": sorted(((cfg or {}).get("verify_profiles") or {}).keys()),
        "openTasks": open_tasks,
        "repeatBlockers": repeat_blockers,
        "runningWorkers": running,
        "pendingDecisions": pending_q,
        "next": nxt.get("next"),
    }
