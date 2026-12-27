"""需求主题（Topic / 里程碑）：提炼需求、承载设计文档与实施计划、聚合任务进度与生产上线版本。"""
import re
import shlex
from pathlib import Path
from typing import Literal

from sqlalchemy import func, select
from sqlalchemy.orm import Session, load_only

from . import recheck, task_admin, timing
from .config import Refused, infer_delivery_mode, inside
from .core import CLOSED, LABEL, Actor, command, get, trusted_config
from .db import Checkpoint, Integration, Project, Release, Task, Topic, bump, log, now, read, tx

DAY_MS = 86_400_000
SEMVER = re.compile(r"v?(\d+)\.(\d+)\.(\d+)", re.ASCII)
RECYCLABLE_STATUSES = ("准备失败", "已取消")  # 没有碰过现网，版本号可以回收
DEPLOYED_STATUSES = ("已上线", "观察中", "已取代")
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

    准备失败和已取消的发布单回收版本号。其余发布单都占号，只有显式指定版本号，
    且该号的所有占用记录均已回退、提交与本次相同时，才允许重发。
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
    taken: set[tuple[int, int, int]] = set()
    released_topics: set[str] = set()
    for r in s.scalars(select(Release).where(Release.project == project, Release.status.not_in(RECYCLABLE_STATUSES)).order_by(Release.n)):
        if used := _parse_semver(r.version):
            if used == wanted:
                if r.status == "已回退" and r.commit == commit:
                    continue
                hint = "，只能用原提交重发或换新版本号" if r.status == "已回退" else ""
                raise Refused(f"版本号 {r.version} 已被 REL-{r.n}（{r.status}）占用{hint}")
            taken.add(used)
            released_topics.update(r.topics or [])

    if not wanted:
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


def _release_coverage(related: list[Release], envs: set[str], tids: set[str]) -> tuple[set[str], list[Release], list[Release]]:
    live = [r for r in related if r.env in envs and r.status in DEPLOYED_STATUSES]
    rolled = [r for r in related if r.env in envs and r.status == "已回退"]
    covered = {tid for r in live for tid in r.tasks or [] if tid in tids}
    return covered, live, rolled


def deploy_summary(tp: Topic, tasks: list[Task], releases: list[Release], cfg: dict | None, local: set[str],
                   *, release_limit: int | None = 10) -> dict:
    """生产发布优先。合入按未取消任务的交付记录判断，生效另查实际集成提交。"""
    scoped = [t for t in tasks if t.project == tp.project and t.topic == tp.id and t.status != "cancelled"]
    closed = [t for t in scoped if t.status in CLOSED]
    tids = {t.id for t in scoped}
    merged = {t.id for t in scoped if t.delivery and t.delivery.get("merged")}

    envs = (cfg or {}).get("environments") or {}
    prod_envs = {name for name, e in envs.items() if isinstance(e, dict) and e.get("production")}
    related = [r for r in releases if r.project == tp.project and
               (tp.id in (r.topics or []) or tids.intersection(r.tasks or []))]
    live_task_ids, prod_live, prod_rolled = _release_coverage(related, prod_envs, tids)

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

    summary = {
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
            for r in sorted(related, key=lambda x: -x.n)[:release_limit]
        ],
    }
    if recheck.problem(tp):
        # 看板汇总生产发布，复验单独按交付范围判断并记录同一范围内的发布和退回。
        if tp.target_env:
            covered, live, rolled = _release_coverage(related, {tp.target_env}, tids)
            delivered = tp.target_env in envs and covered == tids
        elif tids <= local:
            live, rolled = prod_live, prod_rolled
            delivered = True
        elif cfg and infer_delivery_mode(cfg) == "merge_only":
            live, rolled = [], []
            delivered = merged == tids
        elif prod_envs:
            live, rolled = prod_live, prod_rolled
            delivered = live_task_ids == tids
        else:
            from .integration import _resolve_target_env

            target = _resolve_target_env(cfg or {}, tp)
            covered, live, rolled = _release_coverage(related, {target} if target else set(), tids)
            delivered = covered == tids
        summary["recheck"] = recheck.evaluate(tp, delivered, tids, live, rolled)
    return summary


def _integration_step(tp: Topic, current: Integration | None, tasks: list[Task], paused: bool, trusted: bool) -> dict | None:
    from .integration import _drift, _merging, _unmerged_closed_tasks

    why = f"{tp.id} {tp.name}"
    if current and current.status not in ("已取消", "已合入"):
        why += f" · INT-{current.n} {current.status}"
        if _merging(current):
            if "合入结果待核实" in (current.error or ""):
                if not trusted:
                    return {"wait": "合入结果待核实", "why": why}
                return {"do": f"ap topic show {tp.id}", "why": f"{why}，合入结果待核实，请核对原仓库主线"}
            return {"wait": "正在合入", "why": why}
        if current.status in ("合并中", "验证中"):
            wait = f"RUN-{current.run} 验证中" if current.run else current.status
            return {"wait": wait, "why": why}
        if current.status == "待合入":
            if not trusted:
                return None
            try:
                todo = _unmerged_closed_tasks(tp.project, current.base_commit, tasks)
            except Refused as exc:
                return {"do": f"ap topic show {tp.id}", "why": f"{why}，{exc.message}"}
            if not _drift(tp.project, current, todo):
                return None if paused else {"do": f"ap topic merge {tp.id}", "why": why}
            why += "，集成后任务有变化，需重新集成"
        else:
            why += "，处理后重新集成"
    else:
        why += " · 任务已全部关闭，待集成"
    return {"do": f"ap topic integrate {tp.id}", "why": why} if trusted else None


def _release_step(s: Session, p: Project, tp: Topic, tasks: list[Task], cfg: dict, local: set[str],
                  deployed: dict, busy: list[Release]) -> dict | None:
    from .deploy_gates import service_names, staging
    from .integration import _look, _resolve_target_env
    from .services import found

    # 看板汇总所有生产环境。这里按目标环境单独判断，退回的发布不再覆盖任务。
    tids = {t.id for t in tasks}
    if tids <= local and not (tp.target_env and recheck.problem(tp)):
        return None
    if any(r.project == p.id and (tp.id in (r.topics or []) or tids.intersection(r.tasks or [])) for r in busy):
        return None
    envs = cfg.get("environments") or {}
    why = f"{tp.id} {tp.name} · 已合入，待部署"
    if tp.target_env and tp.target_env not in envs:
        return {"do": f"ap topic show {tp.id}", "why": f"{why}，目标环境 {tp.target_env} 已不在配置中"}
    if not (env := _resolve_target_env(cfg, tp)) or tids <= deployed.get((p.id, env), set()):
        return None
    if not tp.target_env and len(envs) > 1:
        why += f"（可选环境：{'、'.join(envs)}）"
    if envs[env].get("after"):
        why += f"，预发布与 {env} 须使用同一构建（相同提交和服务）"
    seen, head = set(), None
    while env not in seen:
        seen.add(env)
        e = envs[env]
        active = [r for r in busy if r.project == p.id and r.env == env]
        if active and e["use"] != "kubernetes":
            return None
        if not active and not e.get("after"):
            break
        # 只读主线和服务清单快照，查询待办不能触发同步或访问集群。
        if not head:
            try:
                head = _look(Path(p.path), "rev-parse", "--verify", f"refs/heads/{p.branch}^{{commit}}")
            except Refused as exc:
                return {"do": f"ap topic show {tp.id}", "why": f"{why}，{exc.message}"}
        services = service_names(cfg, e)
        snapshot = found.get((p.id, env))
        if services and snapshot and not snapshot.get("error") and snapshot.get("head") == head[:7]:
            services = [x["name"] for x in snapshot["items"] if x.get("need") and x["name"] in services]
            if not services:
                return None
        if active and any(set(r.services).intersection(services) for r in active):
            return None
        if not e.get("after") or staging(s, p.id, e, head, services):
            break
        env = e["after"]
    else:
        return {"do": f"ap topic show {tp.id}", "why": f"{why}，环境 after 配置形成循环"}
    return {"do": f"ap release {tp.project} {env}", "why": why}


def topic_steps(s: Session, projects: dict[str, Project], tasks: list[Task], releases: list[Release], configs: dict):
    """只取当前集成与计划，收尾和建单分开排序。"""
    from .deploy import BUSY
    from .integration import _topic_gate_issues

    by_topic, closing, plans = {}, [], []
    for t in tasks:
        if t.topic and t.status != "cancelled":
            by_topic.setdefault(t.topic, []).append(t)
    busy = [r for r in releases if r.status in BUSY]
    deployed = {}
    for r in releases:
        if r.status in DEPLOYED_STATUSES:
            deployed.setdefault((r.project, r.env), set()).update(r.tasks or [])
    local = timing.local_tasks(s, list(projects.values()))
    latest = select(func.max(Integration.n)).where(Integration.project.in_(projects)).group_by(Integration.topic)
    integrations = select(Integration).where(Integration.n.in_(latest)).options(
        load_only(Integration.topic, Integration.status, Integration.run, Integration.merged_by, Integration.merged_at,
                  Integration.tasks, Integration.base_commit, Integration.commit, Integration.error))
    current = {i.topic: i for i in s.scalars(integrations)}
    rows = select(Topic).where(Topic.project.in_(projects), Topic.status != "archived").options(
        load_only(Topic.project, Topic.name, Topic.status, Topic.plan, Topic.target_env, Topic.exit_criteria))
    related = None
    for tp in s.scalars(rows.order_by(Topic.updated_at.desc())):
        scoped = by_topic.get(tp.id, [])
        if any(t.status not in CLOSED for t in scoped):
            continue
        if recheck.problem(tp):
            if related is None:
                related = recheck.releases_by_topic(tasks, releases)
            dep = deploy_summary(tp, scoped, related.get(tp.id, []), configs.get(tp.project), local, release_limit=0)
            if action := recheck.next_step(tp, dep):
                closing.append(action)
                continue
        if tp.status == "active" and (step := next((x for x in tp.plan or [] if not x.get("done")), None)):
            title = step["step"]
            plans.append({"do": f"ap add {tp.project} {shlex.quote(title)} --topic {tp.id}", "why": f"{tp.id} 下一步：{title}"})
        if _topic_gate_issues(scoped):
            continue
        paused = projects[tp.project].paused
        if not all((t.delivery or {}).get("merged") for t in scoped):
            action = _integration_step(tp, current.get(tp.id), scoped, paused, tp.project in configs)
        elif not paused and tp.project in configs:
            action = _release_step(s, projects[tp.project], tp, scoped, configs[tp.project], local, deployed, busy)
        else:
            continue
        if action:
            closing.append(action)
    return closing, plans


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
            "exit": recheck.exits(tp, dep),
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
              auto_deploy: bool = True, target_env: str | None = None, problem: str | None = None) -> dict:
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
        items = recheck.criteria(_normalize_exit(exit_criteria), problem)
        same = s.scalar(select(Topic).where(Topic.project == project, Topic.name == clean_name, Topic.status != "archived"))
        if same:
            if problem is not None and (recheck.problem(same) or {}).get("text") != problem:
                raise Refused(f"同名主题 {same.id} 没有登记原问题或登记的原问题不同",
                              next=f"ap topic edit {same.id} --problem 原问题")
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
            exit_criteria=items,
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
               auto_deploy: bool | None = None, target_env: str | None = None, reason: str = "", seen: str | None = None,
               problem: str | None = None) -> dict:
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
        if exit_criteria is not None or problem is not None:
            old = recheck.problem(tp)
            ordinary = _normalize_exit(exit_criteria) if exit_criteria is not None else tp.exit_criteria[1 if old else 0:]
            tp.exit_criteria = recheck.criteria(ordinary, problem, old)
            if problem is not None:
                changed.append("原问题")
                if tp.status == "done" and (not old or old["text"] != problem):
                    tp.status = "active"
                    changed.append("重新打开")
            if exit_criteria is not None:
                changed.append(f"达成条件({len(tp.exit_criteria)}条)")
        if planned_tasks is not None:
            tp.planned_tasks = max(0, int(planned_tasks))
            changed.append("计划任务数")
        if target_days is not None:
            tp.target_at = (now() + target_days * DAY_MS) if target_days > 0 else 0
            changed.append("目标日期")
        if target_env is not None:
            tp.target_env = _checked_env(get(s, Project, tp.project, "项目"), target_env)
            changed.append(f"目标环境→{tp.target_env or '默认'}")
        if status == "done" and recheck.problem(tp) and recheck.current(s, tp)["state"] != "已解决":
            raise Refused("原问题复验尚未全部通过，不能标记为完成", next=recheck.instruction(topic))
        if status is not None:
            tp.status = status
            changed.append(f"状态→{status}")
        if auto_deploy is not None:
            tp.auto_deploy = bool(auto_deploy)
            changed.append(f"自动部署→{'开' if tp.auto_deploy else '关'}")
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
        if items[item - 1].get("problem"):
            raise Refused("原问题只能用 ap topic recheck 登记复验结果", next=recheck.instruction(topic))
        if recheck.problem(tp):
            items[0]["met"] = recheck.current(s, tp)["state"] == "已解决"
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
            "exit": recheck.exits(tp, dep),
            "plannedTasks": tp.planned_tasks,
            "tasks": own_tasks,
            "deploy": dep,
            "checkpoints": cps,
        }
