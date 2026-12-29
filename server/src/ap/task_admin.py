"""任务与主题管理。管理写入在同一限时事务内检查租约、摘要和关联记录。"""
import json
import re

from sqlalchemy import select
from sqlalchemy.orm import Session, load_only

from . import limits, proofs
from .config import Refused, digest
from .core import CLOSED, LABEL, RANK, Actor, command, get, missing_for_ready, move, trusted_config
from .db import (
    Dispatch,
    Event,
    Integration,
    Project,
    Release,
    Run,
    Task,
    Topic,
    content_digest,
    log,
    now,
    tx,
)

DELETED = "永久删除"


def evidence_floor(s: Session, task: str) -> tuple[int, int]:
    """最后一次实质修订时已派出的审查和已启动的验证均不可作为证据。"""
    text = s.scalar(select(Event.text).where(Event.task == task, Event.category == "要求修订").order_by(Event.seq.desc()).limit(1))
    if not text:
        return 0, 0
    match = re.match(r"截至 D-(\d+)、RUN-(\d+)", text)
    if not match:
        raise Refused(f"{task} 修订记录缺少证据编号，请核实")
    return int(match[1]), int(match[2])


def current_run(s: Session, t: Task, run: Run | None, current: str | None) -> bool:
    from . import verification_scope as vs

    return bool(run and t.delivery and run.task == t.id and not run.trial and run.commit == t.delivery["commit"]
                and run.tests_hash == current and run.n > evidence_floor(s, t.id)[1]
                and vs.fresh(s, run, vs.steps_for(s, run.n)))


def next_id(s: Session, p: Project, model: type[Task] | type[Topic]) -> str:
    """删除事件的首段固定为完整编号。任务和主题分别取现存、曾删除编号的最大值。"""
    prefix = p.prefix + ("-T" if model is Topic else "-")
    ids = list(s.scalars(select(model.id).where(model.project == p.id)))
    deleted = select(Event.text).where(Event.project == p.id, Event.category == DELETED)
    ids.extend(text.partition(" 永久删除")[0] for text in s.scalars(deleted))
    high = max((int(x[len(prefix):]) for x in ids if x.startswith(prefix) and x[len(prefix):].isdigit()), default=0)
    return f"{prefix}{high + 1}"


def edit_digest(obj: Task | Topic) -> str:
    """覆盖表单、生命周期及版本。更新时即使在同一毫秒也推进版本。"""
    if isinstance(obj, Task):
        fields = [content_digest(obj), obj.title, obj.topic, obj.standalone]
    else:
        fields = [obj.name, obj.goal, obj.non_goals, obj.slug, obj.design_doc, obj.spec_path, obj.plan,
                  obj.exit_criteria, obj.planned_tasks, obj.target_at, obj.auto_deploy, obj.target_env]
    return digest(json.dumps([obj.id, obj.status, obj.updated_at, *fields], sort_keys=True).encode())


def check_write(s: Session, actor: Actor, obj: Project | Task | Topic, seen: str | None = None):
    from .lease import check_writer

    check_writer(s, actor, obj.id if isinstance(obj, Project) else obj.project)
    if seen is not None and seen != edit_digest(obj):
        raise Refused("内容已被改过，请刷新后重试")


def check_topic(s: Session, project: str, topic: str | None):
    if topic:
        tp = get(s, Topic, topic, "需求主题")
        if tp.project != project:
            raise Refused(f"需求主题 {topic} 不属于项目 {project}")
        if tp.status == "archived":
            raise Refused(f"需求主题 {topic} 已归档，请先恢复主题", next=f"ap restore {topic}")
    return topic or None


def dependencies(s: Session, project: str, task: str, ids: list[str]) -> list[str]:
    """只需检查从新增边能否回到本任务。迭代遍历，兼容旧库中的环和长链。"""
    ids = list(dict.fromkeys(x.strip() for x in ids))
    if not ids:
        return []
    edges = dict(s.execute(select(Task.id, Task.depends_on).where(Task.project == project)).all())
    for dep in ids:
        if dep != task and dep not in edges:
            get(s, Task, dep, "任务")
            raise Refused(f"依赖任务 {dep} 不属于项目 {project}")
    stack, visited = ids.copy(), set()
    while stack:
        dep = stack.pop()
        if dep == task:
            raise Refused(f"依赖成环：{task} 不能直接或间接依赖自己")
        if dep not in visited:
            visited.add(dep)
            stack.extend(edges.get(dep, ()))
    return ids


def _move(s, t, status, actor, text):
    previous = t.updated_at
    move(s, t, status, actor, text, "管理")
    t.updated_at = max(previous + 1, t.updated_at)


def edit(s: Session, actor: Actor, t: Task, title, goal, non_goals, scope, accept, risk, topic, depends_on, preview, reason):
    # 保留历史任务单独归类能力，集成合入前另有任务清单漂移检查。
    fields = {"title": title, "goal": goal, "non_goals": non_goals, "scope": scope, "risk": risk, "depends_on": depends_on}
    classify = topic is not None and accept is None and all(v is None for v in fields.values())
    if t.status not in ("clarify", "ready") and not (classify and t.status == "done"):
        raise Refused(f"{LABEL[t.status]}的任务不能改要求", next=f"进行中的任务请用 ap amend {t.id} --reason …")
    _check_execution(s, t)
    lowering = risk and RANK[risk] < RANK[t.risk]
    if lowering:
        if s.scalar(select(Dispatch.n).where(Dispatch.task == t.id)):
            raise Refused("只能在首次派工前调低风险等级")
        reason = _reason(reason)
    if title is not None:
        if not title.strip():
            raise Refused("请填写任务标题")
        fields["title"] = title.strip()
    if depends_on is not None:
        fields["depends_on"] = dependencies(s, t.project, t.id, depends_on)
    if accept is not None and accept != [c["text"] for c in t.criteria]:
        fields["criteria"] = [{"text": a, "state": "pending"} for a in accept]
    changes = {k: v for k, v in fields.items() if v is not None and v != getattr(t, k)}
    if topic is not None:
        new_topic = check_topic(s, t.project, topic)
        if new_topic != t.topic or t.standalone != (not new_topic):
            changes.update(topic=new_topic, standalone=not new_topic)
    if preview:
        return {"task": t.id, "preview": True, "digest": edit_digest(t), "changed": list(changes),
                **proofs.hint(changes.get("scope", t.scope), changes.get("criteria", t.criteria))}
    if changes:
        old_req = content_digest(t)
        for k, v in changes.items():
            setattr(t, k, v)
        new_req = content_digest(t)
        if new_req != old_req:
            from . import rework

            rework.record_requirement_change(s, t, actor, old_req, new_req, reason or "修改任务要求",
                                             changed_fields=list(changes), source="task_edit")
    missing = missing_for_ready(t)
    status = t.status if t.status in CLOSED else "clarify" if missing else "ready"
    if changes or status != t.status:
        why = f"，调低风险等级依据：{reason}" if lowering else ""
        _move(s, t, status, actor, f"修改任务要求（{'、'.join(changes)}）{why}")
    return {"task": t.id, "status": LABEL[t.status], "topic": t.topic, "missing": missing, "digest": edit_digest(t), **proofs.hint(t.scope, t.criteria)}


def _reason(reason: str) -> str:
    limits.check(("--reason", reason, limits.REASON))
    if not reason.strip():
        raise Refused("请用 --reason 写明原因")
    return reason.strip()


def _check_execution(s: Session, obj: Task):
    if n := s.scalar(select(Dispatch.n).where(Dispatch.task == obj.id, Dispatch.state == "running")):
        raise Refused(f"{obj.id} 有在途 Worker D-{n}，请等派工结束")
    if n := s.scalar(select(Run.n).where(Run.task == obj.id, Run.status == "运行中")):
        raise Refused(f"{obj.id} 的测试 RUN-{n} 仍在运行或排队")


def _check_idle(s: Session, obj: Task | Topic):
    from .integration import ACTIVE_INT

    task = isinstance(obj, Task)
    topic = obj.topic if task else obj.id
    if task:
        _check_execution(s, obj)
        if (obj.delivery or {}).get("merged"):
            raise Refused(f"任务 {obj.id} 已合入主线")
    for item in s.scalars(select(Integration).where(Integration.project == obj.project)):
        included = task and obj.id in item.tasks
        if included and (item.status == "已合入" or item.merged_at):
            raise Refused(f"任务 {obj.id} 已通过 INT-{item.n} 合入主线")
        if (included or topic == item.topic) and item.status in ACTIVE_INT:
            raise Refused(f"集成 INT-{item.n} 仍在进行（{item.status}）")


def archive_topic(s: Session, tp: Topic, reason: str) -> str:
    _check_idle(s, tp)
    live = select(Task.id).where(Task.topic == tp.id, Task.status.not_in((*CLOSED, "cancelled")))
    if tasks := list(s.scalars(live.limit(5))):
        raise Refused(f"主题 {tp.id} 还有未结束任务，不能归档", tasks, "请先逐个关闭或取消")
    return _reason(reason)


@command
def task_cancel(actor: Actor, task: str, reason: str, seen: str | None = None) -> dict:
    with tx(bounded=True) as s:
        t = get(s, Task, task, "任务")
        check_write(s, actor, t, seen)
        reason = _reason(reason)
        _check_idle(s, t)
        if t.status in (*CLOSED, "cancelled"):
            raise Refused(f"任务 {task} {LABEL[t.status]}，不能取消")
        # 已提交尚未审查的派工没有结果。保留派工，避免恢复后永远缺一条结论。
        for d in s.scalars(select(Dispatch).where(Dispatch.task == task, Dispatch.outcome.is_(None))):
            d.outcome = "任务取消"
        _move(s, t, "cancelled", actor, f"取消任务 {task}（{t.title[:100]}）：{reason}")
        return {"task": task, "status": LABEL[t.status], "digest": edit_digest(t)}


@command
def restore(actor: Actor, target: str, seen: str | None = None) -> dict:
    with tx(bounded=True) as s:
        obj = s.get(Task, target) or s.get(Topic, target)
        if not obj:
            raise Refused(f"没有这个任务或主题：{target}")
        check_write(s, actor, obj, seen)
        _check_idle(s, obj)
        if isinstance(obj, Topic):
            if obj.status != "archived":
                raise Refused("只有已归档的主题可以恢复")
            obj.status, obj.updated_at = "active", max(now(), obj.updated_at + 1)
            log(s, obj.project, f"恢复需求主题 {target}：{obj.name}", source=actor.source, actor=actor.label)
            return {"topic": target, "status": obj.status, "digest": edit_digest(obj)}
        if obj.status != "cancelled":
            raise Refused("只有已取消的任务可以恢复")
        check_topic(s, obj.project, obj.topic)
        obj.delivery = obj.test_review = obj.verified = None
        obj.exempt = obj.blocked = obj.risk_left = obj.base = None
        obj.criteria = [{"text": c["text"], "state": "pending"} for c in obj.criteria]
        missing = missing_for_ready(obj)
        _move(s, obj, "clarify" if missing else "ready", actor, f"恢复任务 {target}，须重新派工、交付和审查")
        return {"task": target, "status": LABEL[obj.status], "missing": missing, "digest": edit_digest(obj)}


def task_page(state, project, topic, status, risk, keyword, include_all, page):
    """CLI 读取看板快照。按真实 UTF-8 JSON 字节分页，保留换行和翻页提示的空间。"""
    archived = {tp["id"] for tp in state["milestones"] if tp["status"] == "archived"}
    status = next((key for key, label in LABEL.items() if label == status), status)
    query = (keyword or "").strip().casefold()

    def matches(t):
        if project and t["project"] != project or topic and t.get("milestone") != topic:
            return False
        if status and t["status"] != status or risk and t["risk"] != risk:
            return False
        if not include_all and status not in ("archived", "cancelled"):
            if t["status"] in ("cancelled", "archived") or t.get("milestone") in archived:
                return False
        return not query or any(query in t[k].casefold() for k in ("id", "title", "goal", "nonGoals"))

    tasks = sorted(filter(matches, state["tasks"]), key=lambda t: (-t["updatedAt"], t["id"]))
    rows, current, size = [], 1, 0
    for t in tasks:
        row = {"id": t["id"], "project": t["project"], "topic": t.get("milestone"),
               "title": t["title"][:48], "risk": t["risk"], "status": LABEL[t["status"]]}
        # 项目前缀可由用户指定，极长编号仅在列表里截短，避免单条突破字节上限。
        for key in ("id", "topic"):
            if row[key] and len(row[key]) > 40:
                row[key] = row[key][:20] + "…" + row[key][-16:]
        length = len(json.dumps(row, ensure_ascii=False, separators=(",", ":")).encode()) + 1
        if size and size + length > 880:
            if current == page:
                break
            current, size = current + 1, 0
        if current == page:
            rows.append(row)
        size += length
    else:
        return {"tasks": rows, "total": len(tasks), "page": page}
    return {"tasks": rows, "total": len(tasks), "page": page, "next": f"保留筛选条件，加 --page {page + 1}"}


def project_steps(s: Session, projects: dict[str, Project]):
    """一次读取项目配置和发布摘要，供发布待办与主题收尾共用。"""
    configs, actions = {}, []
    for p in projects.values():
        try:
            configs[p.id] = trusted_config(p)
        except Refused as e:
            actions.append({"do": f"ap trust {p.id} --reason …", "why": e.message})

    rows = select(Release).where(Release.project.in_(projects)).options(load_only(
        Release.project, Release.env, Release.status, Release.migrations, Release.topics, Release.tasks,
        Release.version, Release.commit, Release.updated_at, Release.deployed_at))
    releases = list(s.scalars(rows.order_by(Release.n.desc())))
    seen = set()
    for r in releases:
        key = r.project, r.env
        if r.status == "待批准" and not projects[r.project].paused:
            flag = " --migration-rollback …" if r.migrations else ""
            actions.append({"do": f"ap deploy REL-{r.n}{flag} --wait", "why": f"{r.project} {r.env} 已准备好，由主会话核对部署条件"})
        elif key not in seen and r.status in ("部署失败", "退回失败", "准备失败"):
            actions.append({"do": f"ap rel REL-{r.n}", "why": f"{r.project} {r.env} {r.status}"})
        seen.add(key)
    return configs, releases, actions


def _resolved(failed, releases, environments):
    """后续成功的分批发布可合并覆盖。只有准备失败能靠现网版本一致消除。"""
    from .services import found

    covered = set()
    for r in releases:
        if r["env"] != failed["env"] or r["project"] != failed["project"] or r["updatedAt"] <= failed["updatedAt"]:
            continue
        if r["status"] in ("已上线", "已取代"):
            if not r["services"]:
                return True
            covered.update(r["services"])
    if not failed["services"]:
        return False
    if failed["status"] == "准备失败" and failed["env"] in environments:
        got = found.get(tuple(failed["env"].split("/", 1)))
        if got and got["at"] > failed["updatedAt"] and not got["error"]:
            covered.update(x["name"] for x in got["items"] if x.get("managed") is not False and x.get("need") is False)
    return covered.issuperset(failed["services"])


def pending_deploy(dep: dict, active: set[str]) -> bool:
    return dep["state"] == "已合入，待部署" and not any(r["id"] in active for r in dep["releases"])


def attention(snapshot):
    """与看板 progress.ts 共用相同的快照范围，只列仍需要关注的事项。"""
    items = []

    def add(row, title, status, path, at=0):
        key = row["id"]
        items.append((at, {"id": f"{key} {status}", "title": status, "text": f"{key} {title}"[:120], "path": path}))

    for p in snapshot["projects"]:
        if not p["trusted"] or p.get("configError"):
            add(p, p["name"], "配置未确认", "/")

    topics, releases = snapshot["milestones"], snapshot["releases"]
    integrations = {i["run"] for m in topics for i in [m["integration"], *m["integrations"]] if i}
    seen = {r["id"] for r in releases}
    failures, passed = {}, set()
    for r in sorted(snapshot["runs"], key=lambda r: -r["startedAt"]):
        if r["id"] in integrations or r["release"] in seen:
            continue
        if r["release"]:
            seen.add(r["release"])
        if task := r["task"]:
            if r["status"] == "通过":
                passed.add(task)
            elif task not in passed and r["status"] == "失败":
                failures.setdefault(task, []).append(r)
        elif r["status"] == "失败" and not r["kind"].startswith("集成"):
            add(r, r["kind"], r["status"], f"/runs/{r['id']}", r["startedAt"])

    for t in snapshot["tasks"]:
        if t["status"] in (*CLOSED, "cancelled"):
            continue
        ds, issues, at = t["dispatches"], [], t["updatedAt"]
        if lost := [d["id"] for d in ds if d["state"] == "lost" and not d.get("finishedAt")]:
            issues.append(f"Worker 失联 · {'、'.join(lost)}")
        latest = max(reversed(ds), key=lambda d: d["startedAt"], default={})
        if latest.get("outcome") in ("未启动", "未交付"):
            issues.append(f"派工 {latest['id']} {latest['outcome']}")
        if runs := failures.get(t["id"]):
            why = f"连续失败 {len(runs)} 次" if len(runs) > 1 else "失败"
            issues.append(f"{runs[0]['id']} 验证{why}")
            at = max(at, runs[0]["startedAt"])
        if (rb := t.get("repeatBlocker")) and rb.get("triggered"):
            issues.append(f"重复阻断 {rb['consecutiveCount']} 次 · 建议核查方案/拆分/换人")
        if not issues and t["status"] == "blocked":
            issues.append("任务阻塞")
        if issues:
            add(t, t["title"], "，".join(issues), f"/task/{t['id']}", at)

    active = set()
    environments = {e["id"] for e in snapshot["environments"]}
    for r in releases:
        status = r["status"]
        if status in ("已取代", "已取消", "已上线", "已回退"):
            continue
        if status.endswith("失败"):
            if _resolved(r, releases, environments):
                continue
        else:
            status = "发布未完成 · " + ("等待发布" if status == "待批准" else status)
        active.add(r["id"])
        add(r, f"{r['env']} · {r['version']}", status, f"/release/{r['id']}", r["updatedAt"])

    for m in topics:
        if m["status"] == "archived":
            continue
        dep, current = m["deploy"], m["integration"]
        if pending_deploy(dep, active):
            merged = next((i for i in [current, *m["integrations"]] if i and i["status"] == "已合入"), {})
            prefix = f"{merged['id']} " if merged else ""
            add(m, m["name"], prefix + "已合入主线，发布未完成", "/topics", merged.get("mergedAt") or merged.get("updatedAt") or m["updatedAt"])
        if current and current["status"] in ("合并冲突", "验证失败", "合入失败", "待合入"):
            add(m, m["name"], f"{current['id']} {current['status']}", "/topics", current["updatedAt"])
    return [item for _, item in sorted(items, key=lambda pair: -pair[0])]
