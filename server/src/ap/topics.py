"""需求主题（Topic / 里程碑）：提炼需求、承载设计文档与实施计划、聚合任务进度与生产上线版本。"""
import re
from typing import Literal

from sqlalchemy import select
from sqlalchemy.orm import Session

from . import task_admin, timing
from .config import Refused, infer_delivery_mode, inside
from .core import CLOSED, LABEL, Actor, command, get, trusted_config
from .db import Checkpoint, Project, Release, Task, Topic, bump, log, now, read, tx

DAY_MS = 86_400_000
SEMVER = re.compile(r"v?(\d+)\.(\d+)\.(\d+)", re.ASCII)
RECYCLABLE_STATUSES = ("准备失败", "已取消")  # 没有碰过现网，版本号可以回收
BUMPS = ("major", "minor", "patch")
TopicStatus = Literal["draft", "active", "done", "archived"]


def _parse_semver(text: str | None) -> tuple[int, int, int] | None:
    m = SEMVER.fullmatch(text or "")
    return (int(m[1]), int(m[2]), int(m[3])) if m else None


def _next_version(highest: tuple[int, int, int] | None, bump: str | None, new_topic: bool) -> tuple[int, int, int]:
    if not highest:  # 首个版本：v1.0.0 起跳，显式升位时按 v1.0.0 之上计算
        return {"major": (2, 0, 0), "minor": (1, 1, 0)}.get(bump, (1, 0, 0))
    major, minor, patch = highest
    bump = bump or ("minor" if new_topic else "patch")
    return {"major": (major + 1, 0, 0), "minor": (major, minor + 1, 0), "patch": (major, minor, patch + 1)}[bump]


def resolve_release_meta(s: Session, project: str, task_ids: list[str], commit: str, explicit_topic: str | None = None, *,
                         version: str | None = None, bump: str | None = None) -> tuple[str, list[str]]:
    """根据本次发布包含的任务或显式 --topic 推导关联 Topic，并分配 SemVer 版本号 vX.Y.Z。

    准备失败和已取消的发布单没有碰过现网，版本号回收给下一单；其余状态一律占号。
    须在写入发布单的同一个事务里调用，防止并发撞号。
    """
    if version is not None and bump is not None:
        raise Refused("--version 和 --bump 只能二选一")
    if bump is not None and bump not in BUMPS:
        raise Refused(f"--bump 只能是 {'、'.join(BUMPS)}，收到 {bump[:40]}")
    wanted = _parse_semver(version)
    if version is not None and not wanted:
        raise Refused(f"版本号应为 vX.Y.Z，收到 {version[:40]}")

    found: list[str] = []
    if explicit_topic:
        tp = get(s, Topic, explicit_topic, "需求主题")
        if tp.project != project:
            raise Refused(f"需求主题 {explicit_topic} 不属于项目 {project}")
        found.append(tp.id)
    for tid in task_ids:
        t = s.get(Task, tid)
        if t and t.topic and t.topic not in found:
            found.append(t.topic)

    # 历史的日期加提交号版本不是 SemVer，这里自然忽略
    taken: dict[tuple[int, int, int], Release] = {}
    released_topics: set[str] = set()
    for r in s.scalars(select(Release).where(Release.project == project, Release.status.not_in(RECYCLABLE_STATUSES)).order_by(Release.n)):
        if used := _parse_semver(r.version):
            taken[used] = r
            released_topics.update(r.topics or [])

    if wanted:
        if holder := taken.get(wanted):
            raise Refused(f"版本号 {holder.version} 已被 REL-{holder.n}（{holder.status}）占用")
    else:
        wanted = _next_version(max(taken, default=None), bump, bool(set(found) - released_topics))
    return "v{}.{}.{}".format(*wanted), found


def _clean_slug(raw: str) -> str:
    s = re.sub(r"[^a-z0-9-]+", "-", raw.strip().lower()).strip("-")
    return s[:48]


def _checked_env(p: Project, target_env: str | None) -> str | None:
    """目标环境须在已确认的项目配置里。写错时当场拒绝，不能留到合入时才发现。空值表示用默认环境。"""
    name = (target_env or "").strip()
    if not name:
        return None
    envs = trusted_config(p).get("environments") or {}
    if name not in envs:
        raise Refused(f"项目 {p.id} 没有配置环境 {name}", [f"已有环境：{'、'.join(envs) or '无'}"], "用 --target-env 写明其中一个，或留空使用默认环境")
    return name


def _normalize_plan(items: list[str] | list[dict] | None) -> list[dict]:
    out = []
    for item in items or []:
        if isinstance(item, dict):
            step = str(item.get("step") or "").strip()[:160]
            if step:
                out.append({"step": step, "detail": str(item.get("detail") or "").strip()[:300], "done": bool(item.get("done", False))})
        elif isinstance(item, str) and item.strip():
            head, _, tail = item.strip().partition("：")
            if not tail:
                head, _, tail = item.strip().partition(":")
            out.append({"step": head.strip()[:160], "detail": tail.strip()[:300], "done": False})
    return out[:30]


def _normalize_exit(items: list[str] | list[dict] | None) -> list[dict]:
    out = []
    for item in items or []:
        if isinstance(item, dict):
            text = str(item.get("text") or "").strip()[:200]
            if text:
                out.append({"text": text, "met": bool(item.get("met", False))})
        elif isinstance(item, str) and item.strip():
            out.append({"text": item.strip()[:200], "met": False})
    return out[:20]


def deploy_summary(tp: Topic, tasks: list[Task], releases: list[Release], cfg: dict | None, local: set[str]) -> dict:
    """生产发布优先。合入按未取消任务的交付记录判断，生效另查实际集成提交。"""
    scoped = [t for t in tasks if t.project == tp.project and t.topic == tp.id and t.status != "cancelled"]
    closed = [t for t in scoped if t.status in CLOSED]
    tids = {t.id for t in scoped}
    merged = {t.id for t in scoped if t.delivery and t.delivery.get("merged")}

    envs = (cfg or {}).get("environments") or {}
    prod_envs = {name for name, e in envs.items() if isinstance(e, dict) and e.get("production")}
    related = [r for r in releases if r.project == tp.project and
               (tp.id in (r.topics or []) or tids.intersection(r.tasks or []))]
    prod_live = [r for r in related if r.env in prod_envs and r.status in ("已上线", "观察中", "已取代")]
    prod_rolled = [r for r in related if r.env in prod_envs and r.status == "已回退"]

    live_task_ids: set[str] = set()
    for r in prod_live:
        live_task_ids |= (set(r.tasks or []) & tids)

    # 若显式带 --topic 发布到 prod 且该 topic 尚无任务，按最新有效发布计
    latest_live = max(prod_live, key=lambda r: r.n, default=None)
    latest_rolled = max(prod_rolled, key=lambda r: r.n, default=None)
    latest_any = max(related, key=lambda r: r.n, default=None)
    if scoped and len(live_task_ids) == len(scoped):
        state = "已上线"
    elif live_task_ids:
        state = "部分上线"
    elif latest_rolled and (not latest_live or latest_rolled.n > latest_live.n):
        state = "已回退"
    elif not scoped and latest_live:
        state = "已上线"
    elif not scoped:
        state = "无任务"
    elif not merged:
        state = "未合入"
    elif merged != tids:
        state = "部分合入"
    elif tids <= local:
        state = "本机已生效"
    elif cfg and infer_delivery_mode(cfg) == "merge_only" and not tp.target_env and not related:
        state = "已合入交付"
    else:
        state = "已合入，待部署"

    return {
        "state": state,
        "liveTasks": len(live_task_ids),
        "closedTasks": len(closed),
        "totalTasks": len(scoped),
        "latestVersion": (latest_live.version or latest_live.commit[:7]) if latest_live else ((latest_any.version or latest_any.commit[:7]) if latest_any else None),
        "latestRelease": f"REL-{latest_live.n}" if latest_live else (f"REL-{latest_any.n}" if latest_any else None),
        "deployedAt": latest_live.deployed_at if latest_live else None,
        "releases": [
            {
                "id": f"REL-{r.n}",
                "version": r.version or r.commit[:7],
                "env": r.env,
                "status": r.status,
                "updatedAt": r.updated_at,
            }
            for r in sorted(related, key=lambda x: -x.n)[:10]
        ],
    }


def topic_views(s: Session, parsed: dict[str, dict | None], projects: list[Project], tasks: list[Task]) -> list[dict]:
    """供 /api/state 返回全部 Topic（字段完全兼容原 Milestone，同时携带设计文档、计划、集成状态与上线版本）。"""
    from .integration import integration_snapshot

    tps = list(s.scalars(select(Topic).order_by(Topic.updated_at.desc())))
    if not tps:
        return []
    releases = list(s.scalars(select(Release).order_by(Release.n.desc())))
    cps = list(s.scalars(select(Checkpoint).where(Checkpoint.topic.is_not(None)).order_by(Checkpoint.n.desc()).limit(100)))
    local = timing.local_tasks(s, projects)

    out = []
    for tp in tps:
        dep = deploy_summary(tp, tasks, releases, parsed.get(tp.project), local)
        latest_int, recent_ints = integration_snapshot(s, tp.id)
        tcps = [
            {"id": f"CP-{c.n}", "actor": c.actor, "doing": c.doing, "nextAction": c.next_action, "createdAt": c.created_at}
            for c in cps if c.topic == tp.id
        ][:5]
        out.append({
            "id": tp.id, "digest": task_admin.edit_digest(tp),
            "project": tp.project,
            "slug": tp.slug,
            "name": tp.name,
            "goal": tp.goal,
            "nonGoals": tp.non_goals,
            "designDoc": tp.design_doc,
            "specPath": tp.spec_path,
            "plan": list(tp.plan or []),
            "exit": list(tp.exit_criteria or []),
            "planned": tp.planned_tasks,
            "target": tp.target_at,
            "status": tp.status,
            "autoDeploy": bool(tp.auto_deploy),
            "targetEnv": tp.target_env,
            "integration": latest_int,
            "integrations": recent_ints,
            "deploy": dep,
            "checkpoints": tcps,
            "createdAt": tp.created_at,
            "updatedAt": tp.updated_at,
        })
    return out


@command
def topic_add(actor: Actor, project: str, name: str, goal: str, non_goals: str = "", slug: str = "",
              design_doc: str = "", spec_path: str | None = None, plan: list[str] = [],
              exit_criteria: list[str] = [], planned_tasks: int = 0, target_days: int = 0,
              auto_deploy: bool = True, target_env: str | None = None) -> dict:
    """立项一个新的需求主题（Topic）：承载需求摘要、设计文档、分步计划与达成条件。"""
    clean_name = name.strip()[:100]
    clean_goal = goal.strip()[:600]
    if not clean_name or not clean_goal:
        raise Refused("立项需求主题须填写名称（name）和目标（--goal）")
    if spec_path:
        inside(spec_path, "spec_path")
    with tx(bounded=True) as s:
        t = now()
        p = get(s, Project, project, "项目")
        task_admin.check_write(s, actor, p)
        env = _checked_env(p, target_env)
        same = s.scalar(select(Topic).where(Topic.project == project, Topic.name == clean_name, Topic.status != "archived"))
        if same:
            return {"topic": same.id, "digest": task_admin.edit_digest(same), "name": same.name, "existing": True}
        tid = task_admin.next_id(s, p, Topic)
        tp = Topic(
            id=tid,
            project=project,
            slug=_clean_slug(slug),
            name=clean_name,
            goal=clean_goal,
            non_goals=non_goals.strip()[:400],
            design_doc=design_doc.strip()[:32000],
            spec_path=spec_path.strip() if spec_path else None,
            plan=_normalize_plan(plan),
            exit_criteria=_normalize_exit(exit_criteria),
            planned_tasks=max(0, int(planned_tasks)),
            target_at=(t + target_days * DAY_MS) if target_days > 0 else 0,
            status="active",
            auto_deploy=bool(auto_deploy),
            target_env=env,
            created_at=t,
            updated_at=t,
        )
        s.add(tp)
        s.flush()
        created = task_admin.edit_digest(tp)
        log(s, project, f"立项需求主题 {tid}：{clean_name}", category="管理", source=actor.source, actor=actor.label)
    bump()
    return {"topic": tid, "digest": created, "project": project, "name": clean_name, "status": "active",
            "next": f"拆分任务：ap add {project} '任务标题' --topic {tid} …"}


@command
def topic_edit(actor: Actor, topic: str, name: str | None = None, goal: str | None = None, non_goals: str | None = None,
               slug: str | None = None, design_doc: str | None = None, spec_path: str | None = None,
               plan: list[str] | None = None, exit_criteria: list[str] | None = None,
               planned_tasks: int | None = None, target_days: int | None = None, status: TopicStatus | None = None,
               auto_deploy: bool | None = None, target_env: str | None = None, reason: str = "", seen: str | None = None) -> dict:
    """更新需求主题的设计文档、计划、达成条件或状态。"""
    if spec_path:
        inside(spec_path, "spec_path")
    with tx(bounded=True) as s:
        tp = get(s, Topic, topic, "需求主题")
        task_admin.check_write(s, actor, tp, seen)
        if tp.status == "archived":
            raise Refused("主题已归档，请先恢复", next=f"ap restore {topic}")
        changed = []
        if status == "archived":
            reason = task_admin.archive_topic(s, tp, reason)
            changed.append(f"归档原因 {reason}")
        if name is not None and name.strip():
            tp.name = name.strip()[:100]
            changed.append("名称")
        if goal is not None and goal.strip():
            tp.goal = goal.strip()[:600]
            changed.append("目标")
        if non_goals is not None:
            tp.non_goals = non_goals.strip()[:400]
            changed.append("非目标")
        if slug is not None:
            tp.slug = _clean_slug(slug)
            changed.append("简码")
        if design_doc is not None:
            tp.design_doc = design_doc.strip()[:32000]
            changed.append("设计文档")
        if spec_path is not None:
            tp.spec_path = spec_path.strip() or None
            changed.append("文档路径")
        if plan is not None:
            tp.plan = _normalize_plan(plan)
            changed.append(f"计划({len(tp.plan)}步)")
        if exit_criteria is not None:
            tp.exit_criteria = _normalize_exit(exit_criteria)
            changed.append(f"达成条件({len(tp.exit_criteria)}条)")
        if planned_tasks is not None:
            tp.planned_tasks = max(0, int(planned_tasks))
            changed.append("计划任务数")
        if target_days is not None:
            tp.target_at = (now() + target_days * DAY_MS) if target_days > 0 else 0
            changed.append("目标日期")
        if status is not None:
            tp.status = status
            changed.append(f"状态→{status}")
        if auto_deploy is not None:
            tp.auto_deploy = bool(auto_deploy)
            changed.append(f"自动部署→{'开' if tp.auto_deploy else '关'}")
        if target_env is not None:
            tp.target_env = _checked_env(get(s, Project, tp.project, "项目"), target_env)
            changed.append(f"目标环境→{tp.target_env or '默认'}")
        if not changed:
            raise Refused("没有指定要修改的字段")
        tp.updated_at = max(now(), tp.updated_at + 1)
        log(s, tp.project, f"更新需求主题 {tp.id}：{'、'.join(changed)}", category="管理", source=actor.source, actor=actor.label)
        res = {"topic": tp.id, "digest": task_admin.edit_digest(tp), "name": tp.name, "status": tp.status, "changed": changed}
    bump()
    return res


@command
def topic_plan_check(actor: Actor, topic: str, step: int, done: bool = True, seen: str | None = None) -> dict:
    """勾选或取消勾选需求主题计划中的某一步。"""
    with tx(bounded=True) as s:
        tp = get(s, Topic, topic, "需求主题")
        task_admin.check_write(s, actor, tp, seen)
        if tp.status == "archived":
            raise Refused("主题已归档，请先恢复", next=f"ap restore {topic}")
        items = [dict(x) for x in (tp.plan or [])]
        if not 1 <= step <= len(items):
            raise Refused(f"没有第 {step} 步计划，共 {len(items)} 步")
        items[step - 1]["done"] = done
        tp.plan = items
        tp.updated_at = max(now(), tp.updated_at + 1)
        log(s, tp.project, f"{tp.id} 计划第 {step} 步标记为{'完成' if done else '未完成'}：{items[step - 1]['step']}",
            category="管理", source=actor.source, actor=actor.label)
        res = {"topic": tp.id, "digest": task_admin.edit_digest(tp), "step": step, "done": done, "completed": sum(1 for x in items if x["done"]), "total": len(items)}
    bump()
    return res


@command
def topic_exit_check(actor: Actor, topic: str, item: int, met: bool = True, seen: str | None = None) -> dict:
    """标记需求主题的第 N 条达成条件已满足或未满足。"""
    with tx(bounded=True) as s:
        tp = get(s, Topic, topic, "需求主题")
        task_admin.check_write(s, actor, tp, seen)
        if tp.status == "archived":
            raise Refused("主题已归档，请先恢复", next=f"ap restore {topic}")
        items = [dict(x) for x in (tp.exit_criteria or [])]
        if not 1 <= item <= len(items):
            raise Refused(f"没有第 {item} 条达成条件，共 {len(items)} 条")
        items[item - 1]["met"] = met
        tp.exit_criteria = items
        tp.updated_at = max(now(), tp.updated_at + 1)
        log(s, tp.project, f"{tp.id} 达成条件 {item} 标记为{'已达成' if met else '未达成'}：{items[item - 1]['text']}",
            category="管理", source=actor.source, actor=actor.label)
        res = {"topic": tp.id, "digest": task_admin.edit_digest(tp), "item": item, "met": met, "left": sum(1 for x in items if not x["met"])}
    bump()
    return res


@command
def topic_list(actor: Actor, project: str | None = None, include_archived: bool = False) -> dict:
    """列出项目的全部需求主题、任务完成进度与上线状态。"""
    from .config import config_path, parse_config

    with read() as s:
        if project:
            get(s, Project, project, "项目")
        q = select(Topic).order_by(Topic.updated_at.desc())
        if project:
            q = q.where(Topic.project == project)
        tps = [x for x in s.scalars(q) if include_archived or x.status != "archived"]
        tasks = list(s.scalars(select(Task)))
        releases = list(s.scalars(select(Release).order_by(Release.n.desc())))
        parsed: dict[str, dict | None] = {}
        projects = list(s.scalars(select(Project)))
        for p in projects:
            text = config_path(p.id).read_text() if config_path(p.id).exists() else ""
            try:
                parsed[p.id] = parse_config(text)
            except Refused:
                parsed[p.id] = None
        local = timing.local_tasks(s, projects)
        items = []
        for tp in tps:
            dep = deploy_summary(tp, tasks, releases, parsed.get(tp.project), local)
            items.append({
                "id": tp.id, "digest": task_admin.edit_digest(tp),
                "project": tp.project,
                "slug": tp.slug,
                "name": tp.name,
                "status": tp.status,
                "goal": tp.goal[:120],
                "progress": f"{dep['closedTasks']}/{dep['totalTasks']}",
                "deployState": dep["state"],
                "latestVersion": dep["latestVersion"],
                "planDone": f"{sum(1 for x in (tp.plan or []) if x.get('done'))}/{len(tp.plan or [])}",
            })
    return {"topics": items, "count": len(items)}


@command
def topic_show(actor: Actor, topic: str) -> dict:
    """查看单个需求主题的完整设计文档、计划、关联任务、上线版本与近期检查点。"""
    from .config import config_path, parse_config
    from .integration import integration_snapshot

    with read() as s:
        tp = get(s, Topic, topic, "需求主题")
        p = get(s, Project, tp.project, "项目")
        text = config_path(p.id).read_text() if config_path(p.id).exists() else ""
        try:
            cfg = parse_config(text)
        except Refused:
            cfg = None
        ptasks = list(s.scalars(select(Task).where(Task.project == tp.project).order_by(Task.updated_at.desc())))
        prels = list(s.scalars(select(Release).where(Release.project == tp.project).order_by(Release.n.desc())))
        dep = deploy_summary(tp, ptasks, prels, cfg, timing.local_tasks(s, [p]))
        latest_int, recent_ints = integration_snapshot(s, tp.id)
        own_tasks = [
            {"id": t.id, "digest": task_admin.edit_digest(t), "title": t.title, "status": LABEL[t.status], "risk": t.risk,
             "commit": t.delivery["commit"][:7] if t.delivery else None}
            for t in ptasks if t.topic == tp.id
        ]
        cps = [
            {"id": f"CP-{c.n}", "actor": c.actor, "doing": c.doing, "nextAction": c.next_action, "createdAt": c.created_at}
            for c in s.scalars(select(Checkpoint).where(Checkpoint.topic == tp.id).order_by(Checkpoint.n.desc()).limit(5))
        ]
        return {
            "id": tp.id, "digest": task_admin.edit_digest(tp),
            "project": tp.project,
            "slug": tp.slug,
            "name": tp.name,
            "status": tp.status,
            "autoDeploy": bool(tp.auto_deploy),
            "targetEnv": tp.target_env,
            "integration": latest_int,
            "integrations": recent_ints,
            "goal": tp.goal,
            "nonGoals": tp.non_goals,
            "designDoc": tp.design_doc,
            "specPath": tp.spec_path,
            "plan": list(tp.plan or []),
            "exit": list(tp.exit_criteria or []),
            "plannedTasks": tp.planned_tasks,
            "tasks": own_tasks,
            "deploy": dep,
            "checkpoints": cps,
        }
