"""业务规则。每个 @command 是一次完整操作：检查条件、修改状态、写事件，在同一事务内完成。"""
import re
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from pydantic import validate_call
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from . import config, limits
from . import git as g
from . import test_admission as admission
from .config import DATA, PROJECTS, URL, Refused, config_path, digest, kept_config, parse_config, state_fields
from .db import Artifact, Decision, Dispatch, Event, Project, Release, Run, Step, Task, log, now, read, tx
from .redact import redact

Risk = Literal["low", "medium", "high"]
RANK = {"low": 0, "medium": 1, "high": 2}
CLOSED = ("done", "archived")
LABEL = {"clarify": "待澄清", "ready": "就绪", "running": "执行中", "review": "待审查", "accept": "待验收",
         "done": "已完成", "archived": "已归档", "blocked": "阻塞", "cancelled": "已取消"}

PENDING = "等待平台采集"
DEPLOY_ATTENTION = ("部署失败", "退回失败")


@dataclass
class Actor:
    kind: Literal["user", "agent", "worker"]
    name: str = "主会话"
    dispatch: int | None = None
    session: str = ""

    @property
    def label(self) -> str:
        return "主会话" if self.name.strip() in ("你", "用户") else self.name  # 名称由会话自报，不能冒充用户

    @property
    def source(self) -> str:
        return "claimed"


COMMANDS: dict[str, Callable] = {}


def command(f):
    COMMANDS[f.__name__] = validate_call(config={"arbitrary_types_allowed": True})(f)
    return COMMANDS[f.__name__]


def get(s: Session, model, key, what: str):
    row = s.get(model, key)
    if not row:
        raise Refused(f"没有这个{what}：{key}")
    return row


def number(value: str, prefix: str) -> int:
    m = re.fullmatch(rf"{prefix}-(\d+)", value.strip().upper())
    if not m:
        raise Refused(f"编号应为 {prefix}-数字，收到 {value[:40]}")
    return int(m[1])


def require_manager(actor: Actor) -> None:
    if actor.kind != "agent":
        raise Refused("只有主会话能执行这个操作")


def require_active(p: Project) -> None:
    if p.paused:
        raise Refused(f"项目 {p.id} 已暂停派工、合入和部署，运行 ap pause {p.id} 恢复")


def trusted_config(p: Project) -> dict:
    hint = f"ap trust {p.id} --reason …"
    if not p.config:
        raise Refused("项目还没有确认信任", next=hint)
    if config.read_config(p.id) != p.config:
        raise Refused("项目配置在确认后改过，需要重新确认", next=hint)
    return parse_config(p.config)


def dispatches(s: Session, task: str) -> list[Dispatch]:
    return list(s.scalars(select(Dispatch).where(Dispatch.task == task).order_by(Dispatch.n)))


# ---------- 门禁 ----------

def missing_for_ready(t: Task) -> list[str]:
    fields = (("目标", t.goal.strip()), ("验收标准", t.criteria and all(c["text"].strip() for c in t.criteria)),
              ("允许修改的范围", t.scope and all(x.strip() for x in t.scope)), ("所属主题或独立小修", t.topic or t.standalone))
    return [f"没有写明{name}" for name, v in fields if not v]


def missing_for_dispatch(s: Session, t: Task) -> list[str]:
    p = s.get(Project, t.project)
    out = missing_for_ready(t)
    try:
        require_active(p)
        trusted_config(p)
    except Refused as e:
        out.append(e.message)
    for d in t.depends_on:
        dep = s.get(Task, d)
        if dep and dep.status == "cancelled":
            out.append(f"依赖已取消：{d}，请恢复依赖或修改任务要求")
        elif not dep or dep.status not in CLOSED:
            out.append(f"依赖未完成：{d}")
    others = s.scalars(select(Task).where(Task.project == t.project, Task.status.in_(("running", "review", "accept")), Task.id != t.id))
    out += [f"修改范围与 {o.id} 重叠" for o in others if config.scopes_overlap(o.scope, t.scope)]
    return out


def current_tests(s: Session, t: Task) -> str | None:
    cfg = parse_config(s.get(Project, t.project).config or "")
    return g.tests_hash(t.project, cfg, t.delivery["commit"]) if t.delivery else None


def missing_for_verify(t: Task, current: str | None) -> list[str]:
    out = []
    if not t.delivery:
        out.append("还没有提交代码")
    if not current:
        out.append("没有测试代码")
    if not t.test_review:
        out.append("测试代码还没有经过 QA 查验")
    elif t.test_review["hash"] != current:
        out.append("QA 查验后测试代码又改了，需要重新查验")
    elif t.delivery and t.test_review["commit"] != t.delivery["commit"]:
        out.append("QA 查验后又有新提交，需要重新查验")
    return out


def missing_for_close(s: Session, t: Task, risk_left: str = "") -> list[str]:
    out = [f"验收未通过：{c['text']}" for c in t.criteria if c["state"] != "pass" or not c.get("evidence")]
    ds = dispatches(s, t.id)
    if not ds:
        out.append("没有派工记录")
    for d in ds:
        if not d.outcome:
            out.append(f"派工 D-{d.n} 没有登记结果")
        if d.tokens is None and not d.tokens_missing:
            out.append(f"派工 D-{d.n} 没有用量，也没写原因")
    current = current_tests(s, t) if t.delivery else None
    if not t.verified:
        out.append("没有通过的验证流水线")
    elif t.verified["commit"] != (t.delivery or {}).get("commit") or t.verified["hash"] != current:
        out.append("验证流水线跑的不是当前提交和测试代码")
    review_floor, _ = task_admin.evidence_floor(s, t.id)
    out += review_gap([d for d in ds if d.kind != "审查" or d.n > review_floor], t)
    out += missing_for_verify(t, current)
    if t.verified:
        r = s.get(Run, number(t.verified["run"], "RUN")) if t.verified.get("run") else None
        if not task_admin.current_run(s, t, r, current):
            out.append("缺少当前要求下通过的正式测试")
    out += [f"阻断问题未处理：{f['text']}" for f in t.findings if f["blocking"] and not f.get("resolution")]
    if not risk_left.strip():
        out.append("没有写明剩余风险")
    return out


def review_gap(ds: list[Dispatch], t: Task) -> list[str]:
    builders = {d.family for d in ds if d.kind != "审查"}
    reviews = [d for d in ds if d.kind == "审查" and d.outcome == "已核收"]
    if t.risk == "high" or (t.delivery or {}).get("testCases"):
        return [] if any(d.family not in builders for d in reviews) else [("高风险任务" if t.risk == "high" else "附清单的交付") + "缺少不同模型家族的审查"]
    if reviews or (t.risk == "low" and t.exempt):
        return []
    return ["没有审查，也没写豁免理由" if t.risk == "low" else "缺少独立审查"]


def move(s: Session, t: Task, status: str, actor: Actor, text: str, category="任务"):
    t.status, t.updated_at = status, now()
    log(s, t.project, text, task=t.id, category=category, source=actor.source, actor=actor.label)


def refuse(s_project: str, task: str, action: str, missing: list[str], next: str | None = None):
    """拒绝也要留下记录，所以单独开一个事务。"""
    with tx() as s:
        log(s, s_project, f"拒绝{action}：{'；'.join(missing)}", task=task, actor="门禁")
    raise Refused(f"不能{action}", missing, next)


# ---------- 项目 ----------

@command
def project_add(actor: Actor, path: str, id: str | None = None, name: str | None = None, prefix: str | None = None,
                delivery_mode: str | None = None, env_url: str | None = None, service_cmd: str | None = None, release_cmd: str | None = None) -> dict:
    from . import onboarding
    onboarding.check_options(delivery_mode, env_url)
    src = Path(path).expanduser().resolve()
    pid = id or onboarding.project_id(src)
    if not re.fullmatch(r"[a-z0-9][a-z0-9-]{0,39}", pid):
        raise Refused("项目编号只能用小写字母、数字和连字符")
    code = (prefix or onboarding.default_prefix(pid)).upper()
    with read() as s:
        old = s.scalar(select(Project).where(Project.path == str(src)))
        if old:
            return {"project": old.id, "existing": True, "config": str(config_path(old.id))}
        if s.get(Project, pid):
            raise Refused(f"项目编号 {pid} 已被使用", next="用 --id 指定另一个编号")
        if s.scalar(select(Project).where(Project.prefix == code)):  # 在克隆和写草案之前拒绝，重试时参数才能生效
            raise Refused(f"任务前缀 {code} 已被使用", next="用 --prefix 指定另一个前缀")
    if not (src / ".git").exists():
        raise Refused(f"{src} 不是 Git 仓库的根目录")
    branch = g.git(src, "symbolic-ref", "--short", "HEAD")
    g.git(src, "rev-parse", "--verify", "HEAD")
    dirty = onboarding.dirty_files(src)
    if not g.repo(pid).exists():
        g.clone(src, pid)
    draft, info = onboarding.build_project_draft(g.repo(pid), pid, name or src.name, delivery_mode, env_url, service_cmd, release_cmd)
    cp = config_path(pid)
    cp.parent.mkdir(parents=True, exist_ok=True)
    kept = cp.exists()
    if not kept:
        cp.write_text(draft)
    mode, warnings = kept_config(cp) if kept else (info["deliveryMode"], info["warnings"])
    with tx() as s:
        s.add(Project(id=pid, name=name or src.name, prefix=code, path=str(src), branch=branch, config=None))
        s.flush()
        log(s, pid, f"导入项目 {src}，分支 {branch}，平台副本已建立，等待确认信任", source=actor.source, actor=actor.label)
    return {"project": pid, "config": str(cp), "test_files_found": info["testFilesFound"], "uncommitted_ignored": dirty,
            "deliveryMode": mode, "stacks": info["stacks"], "recommendedMode": info["recommendedMode"], "warnings": warnings,
            "next": f"检查配置后运行 ap trust {pid} --reason …"}


@command
def trust(actor: Actor, project: str, seen: str | None = None, reason: str = "") -> dict:
    require_manager(actor)
    why = redact(reason.strip())
    if not why:
        raise Refused("请写明确认信任的原因", next=f"ap trust {project} --reason …")
    from .lease import check_writer
    text = config.read_config(project)
    if seen is not None and seen != digest(text.encode()):
        raise Refused("配置刚被改过，请重新查看后再确认")
    cfg = config.checked_config(text)
    with tx() as s:
        p = get(s, Project, project, "项目")
        check_writer(s, actor, project)
        if config.read_config(project) != text:
            raise Refused("配置刚被改过，请重新查看后再确认")
        changes = config.trust_changes(p.config, cfg)
        p.config = text
        p.name = cfg.get("name") or p.name
        log(s, project, f"确认信任 {digest(text.encode())[:12]}，{why[:500]}", source=actor.source, actor=actor.label)
        for key, items in changes.items():
            for i in range(0, len(details := "、".join(items)), 1900):
                log(s, project, f"{config.TRUST_FIELDS[key]}：{details[i:i + 1900]}", source=actor.source, actor=actor.label)
    return {"project": project, "trusted": True, "steps": [x["name"] for x in cfg["verify"]], "changes": changes}


@command
def pause(actor: Actor, project: str) -> dict:
    with tx() as s:
        p = get(s, Project, project, "项目")
        p.paused = not p.paused
        log(s, project, "暂停新派工、合入和部署，已开始的工作不受影响" if p.paused else "恢复派工、合入和部署", source=actor.source, actor=actor.label)
        return {"project": project, "paused": p.paused}


# ---------- 任务 ----------

@command
def task_add(actor: Actor, project: str, title: str, goal: str = "", non_goals: str = "", scope: list[str] = [],
             accept: list[str] = [], risk: Risk = "medium", depends_on: list[str] = [],
             topic: str | None = None, standalone: bool = False) -> dict:
    with tx(bounded=True) as s:
        p = get(s, Project, project, "项目")
        task_admin.check_write(s, actor, p)
        if not title.strip():
            raise Refused("请填写任务标题")
        if not topic and not standalone:
            raise Refused("常规任务必须归属一个需求主题（Topic）",
                          ["请先用 ap topic list 查看已有主题，或 ap topic add 立项"],
                          f"紧急单点小修可加 --standalone；或先立项：ap topic add {project} '主题名' --goal …")
        topic = task_admin.check_topic(s, project, topic)
        tid = task_admin.next_id(s, p, Task)
        depends_on = task_admin.dependencies(s, project, tid, depends_on)
        same = s.scalar(select(Task).where(Task.project == project, Task.title == title.strip(), Task.status.not_in((*CLOSED, "cancelled"))))
        if same:
            return {"task": same.id, "digest": task_admin.edit_digest(same), "status": LABEL[same.status], "existing": True}
        t = Task(id=tid, project=project, title=title.strip(), goal=goal, non_goals=non_goals, scope=scope, risk=risk,
                 topic=topic, standalone=bool(standalone and not topic),
                 criteria=[{"text": a, "state": "pending"} for a in accept], depends_on=depends_on, findings=[], status="clarify", updated_at=now())
        missing = missing_for_ready(t)
        t.status = "clarify" if missing else "ready"
        s.add(t)
        s.flush()
        log(s, project, f"创建任务：{t.title}{f'（主题 {topic}）' if topic else '（独立小修）'}", task=t.id, source=actor.source, actor=actor.label)
        return {"task": t.id, "digest": task_admin.edit_digest(t), "status": LABEL[t.status], **({"topic": topic} if topic else {}),
                **({"missing": missing, "next": f"ap edit {t.id}"} if missing else {"next": f"ap dispatch {t.id}"})}


@command
def task_edit(actor: Actor, task: str, goal: str | None = None, non_goals: str | None = None, scope: list[str] | None = None,
              accept: list[str] | None = None, risk: Risk | None = None, topic: str | None = None,
              title: str | None = None, depends_on: list[str] | None = None, seen: str | None = None, preview: bool = False, reason: str = "") -> dict:
    with tx(bounded=True) as s:
        t = get(s, Task, task, "任务")
        task_admin.check_write(s, actor, t, seen)
        return task_admin.edit(s, actor, t, title, goal, non_goals, scope, accept, risk, topic, depends_on, preview, reason)


@command
def dispatch(actor: Actor, task: str, tool: str, model: str = "未提供", family: str = "",
             pool: str = "", effort: str = "", role: str = "", route_reason: str = "") -> dict:
    """检查条件并建立独立工作目录。已在执行时返回原来的派工，不会重复建立。"""
    from .routing import pool_of, validate_model_guard
    from .workers import model_family

    with read() as s:
        t = get(s, Task, task, "任务")
        running = next((d for d in dispatches(s, task) if d.state == "running" and d.kind != "审查"), None)
        if t.status == "running" and running:
            return {"task": task, "dispatch": f"D-{running.n}", "path": str(g.worktree(task)), "existing": True}
        if t.status != "ready":
            raise Refused(f"任务是“{LABEL[t.status]}”，只有就绪任务可以派工")
        validate_model_guard(None if model in ("", "默认", "未提供") else model, t.risk, s)
        missing = missing_for_dispatch(s, t)
        pid, branch, config_text = t.project, s.get(Project, t.project).branch, s.get(Project, t.project).config
        rework = bool(dispatches(s, task))
        seen = task_admin.edit_digest(t)
    if missing:
        refuse(pid, task, "派工", missing)
    wt, repo = g.worktree(task), g.repo(pid)
    baseline = admission.snapshot(pid, parse_config(config_text)) if not rework else None
    if not wt.exists():
        g.git(repo, "fetch", "--quiet", "origin", branch)
        wt.parent.mkdir(parents=True, exist_ok=True)
        g.git(repo, "worktree", "prune")
        exists = g.git(repo, "branch", "--list", f"ap/{task}")
        g.git(repo, "worktree", "add", "--quiet", str(wt), *([f"ap/{task}"] if exists else ["-b", f"ap/{task}", f"origin/{branch}"]))
    base = g.git(wt, "merge-base", "HEAD", f"origin/{branch}")
    eff_pool = pool or pool_of(tool.lower(), "" if model in ("默认", "未提供") else model)
    with tx(bounded=True) as s:
        t = get(s, Task, task, "任务")
        task_admin.check_write(s, actor, t, seen)
        if t.status != "ready":
            raise Refused("任务刚被其他会话派出", next=f"ap show {task}")
        if gaps := missing_for_dispatch(s, t):
            raise Refused("不能派工", gaps)
        d = Dispatch(task=task, kind="返修" if rework else "实现", tool=tool, model=model, family=family or model_family(tool.lower(), model),
                     pool=eff_pool, effort=effort or None, role=role or None, route_reason=route_reason[:300] if route_reason else None,
                     tests_hash=baseline, state="running", action="工作目录已建立", started_at=now(), last_beat=now())
        s.add(d)
        s.flush()
        t.base = base
        move(s, t, "running", actor, f"派工 D-{d.n}：{tool}，独立工作目录已建立", "Worker")
        cfg = trusted_config(s.get(Project, pid))
        return {"task": task, "dispatch": f"D-{d.n}", "path": str(wt), "branch": f"ap/{task}",
                "read_first": [str(wt / f) for f in cfg.get("instructions", [])],
                "tests_dir": str(PROJECTS / pid / "tests") if cfg["tests"] == "platform" else "项目内",
                "next": f"改完并提交后运行 ap submit {task} --summary …"}


@command
def progress(actor: Actor, task: str, text: str) -> dict:
    with tx() as s:
        t = get(s, Task, task, "任务")
        d = s.get(Dispatch, actor.dispatch) if actor.kind == "worker" else next((d for d in dispatches(s, task) if d.state == "running"), None)
        if not d:
            raise Refused("没有正在执行的派工")
        d.action, d.last_beat = text[:200], now()
        log(s, t.project, text, task=task, category="Worker", source="claimed", actor=actor.label if actor.kind == "worker" else f"Worker D-{d.n}")
        return {"ok": True}


def claim(d: Dispatch, tokens: int | None, missing: str | None) -> None:
    """登记自述的用量。平台已经实测到时，以实测为准。"""
    if not d.usage:
        d.tokens, d.tokens_missing = tokens, missing if tokens is None else None


@command
def submit(actor: Actor, task: str, summary: str, tokens: int | None = None, no_tokens: str | None = None, cases: str | list | None = None) -> dict:
    """交付。提交号、改动文件和范围由平台检查，不采用自述。"""
    limits.check(("--summary", summary, limits.SUMMARY))
    with read() as s:
        t = get(s, Task, task, "任务")
        if t.status != "running":
            raise Refused(f"任务是“{LABEL[t.status]}”，不能交付")
        cfg, pid, scope, base = trusted_config(s.get(Project, t.project)), t.project, t.scope, t.base
    wt = g.worktree(task)
    commit = g.git(wt, "rev-parse", "HEAD")
    files = g.changed(wt, base)
    missing = []
    if g.git(wt, "status", "--porcelain"):
        missing.append("工作目录还有没提交的改动")
    outside = sorted(files - g.changed(wt, base, *scope))
    if outside:
        missing.append(f"改动超出范围：{'、'.join(outside[:5])}{f' 等 {len(outside)} 个文件' if len(outside) > 5 else ''}")
    tests = g.tests_hash(pid, cfg, commit)
    if not tests:
        missing.append("没有测试代码")
    if not files and cfg["tests"] == "project":
        missing.append("没有任何改动")
    if tokens is None and not no_tokens and actor.kind != "worker":
        missing.append("没有用量，也没写原因")
    scan = admission.inspect_delivery(t, cfg, commit, tests)
    if missing:
        refuse(pid, task, "交付", [*missing, *scan.additions], admission.hint(actor, task) if scan.additions else None)
    high = g.changed(wt, base, *cfg["risk_high"]) if cfg.get("risk_high") else set()
    with tx(bounded=True) as s:
        t = get(s, Task, task, "任务")
        if t.status != "running":
            raise Refused(f"任务是“{LABEL[t.status]}”，不能交付")
        admitted = admission.admit(s, t, actor, scan, cases)
        t.delivery = {"branch": f"ap/{task}", "commit": commit, "files": len(files), "merged": False, "summary": summary, **admitted}
        for d in dispatches(s, task):
            if d.state == "running" and d.kind != "审查":
                done_at = now()
                d.state, d.action, d.last_beat, d.finished_at, d.problem = "finished", "等待审查", done_at, done_at, None
                claim(d, tokens, no_tokens or PENDING)
        if high and t.risk != "high":
            t.risk = "high"
            log(s, pid, f"改动了高风险文件，风险等级自动调为高：{sorted(high)[0]}", task=task)
        move(s, t, "review", actor, f"交付提交 {commit[:7]}，改动 {len(files)} 个文件")
        return {"task": task, "commit": commit[:7], "files": len(files), "risk": t.risk, "tests": tests[:8], **admitted,
                "next": f"派独立审查：ap dispatch {task} --review --agent …"}


@command
def review(actor: Actor, task: str, verdict: Literal["pass", "changes"], tool: str = "", family: str = "", model: str = "未提供",
           note: str = "", finding: list[str] = [], resolved: list[int] = [], exempt: str | None = None,
           tokens: int | None = None, no_tokens: str | None = None) -> dict:
    """登记审查。通过时同时锁定当前测试代码，之后测试再改动，查验失效。"""
    limits.check(("--note", note, limits.REVIEW_NOTE), *((f"第 {i} 条 --finding", f, limits.FINDING) for i, f in enumerate(finding, 1)))
    with tx(bounded=True) as s:
        t = get(s, Task, task, "任务")
        if t.status not in ("review", "accept"):
            raise Refused(f"任务是“{LABEL[t.status]}”，现在不能审查")
        ds, findings = dispatches(s, task), [{**f} for f in t.findings]
        for i in resolved:
            if not 1 <= i <= len(findings):
                raise Refused(f"没有第 {i} 条问题")
            findings[i - 1]["resolution"] = note or "已处理"
        t.findings = findings = [*findings, *({"text": f, "blocking": True} for f in finding)]
        mine = s.get(Dispatch, actor.dispatch) if actor.kind == "worker" else None
        floor, _ = task_admin.evidence_floor(s, task)
        if floor and (not mine or mine.n <= floor):
            raise Refused("要求已修订，须由修订后派出的审查 Worker 重新审查", next=f"核实旧审查已结束后，运行 ap dispatch {task} --review --auto")
        if mine and (mine.tests_hash != current_tests(s, t) or g.git(g.worktree(task), "status", "--porcelain")):
            raise Refused("审查期间文件被改动", ["审查者不能修改代码或测试"], "还原改动，或请主会话重新派审查")
        if verdict == "pass" and (t.delivery or {}).get("testCases") and (not mine or mine.kind != "审查" or mine.task != task or exempt):
            raise Refused("附清单的交付必须由独立异构审查 Worker 核对，不能豁免")
        if not mine and not exempt and t.risk != "low":
            raise Refused("中、高风险任务的审查须由平台派出的 Worker 登记", next=f"ap dispatch {task} --review --agent …")
        if exempt:
            if mine:
                raise Refused("审查者不能豁免审查")
            if t.risk != "low" or verdict != "pass":
                raise Refused("只有低风险任务可以豁免审查")
            t.exempt, by = exempt, f"豁免：{exempt[:80]}"
        else:
            if mine:
                tool, family, model, no_tokens = mine.tool, mine.family, mine.model, no_tokens or PENDING
            if not tool:
                raise Refused("请用 --tool 写明由谁审查")
            if tokens is None and not no_tokens:
                raise Refused("没有用量，也没写原因", next="加 --tokens 数字，或 --no-tokens 原因")
            fam = family or tool.lower()
            if verdict == "pass":
                admission.check_family(t, ds, fam)
            d = mine or Dispatch(task=task, kind="审查", tool=tool, model=model, family=fam, started_at=now())
            done_at = now()
            d.state, d.action, d.last_beat, d.finished_at, d.outcome, d.problem = "finished", note[:200] or "审查完成", done_at, done_at, "已核收", None
            claim(d, tokens, no_tokens)
            s.add(d)
            s.flush()
            by = f"{tool} · D-{d.n}"
        if note.strip():
            log(s, t.project, f"审查说明：{note}", task=task, category="任务", source=actor.source, actor=actor.label)
        opened = [f["text"] for f in findings if f["blocking"] and not f.get("resolution")]
        last = next((d for d in reversed(ds) if d.kind != "审查"), None)
        if verdict == "changes":
            if not opened:
                raise Refused("要求返修时，须用 --finding 写明问题")
            if last:
                last.outcome = "需返修"
            t.test_review = t.verified = None
            t.criteria = [{"text": c["text"], "state": "pending"} for c in t.criteria]
            move(s, t, "ready", actor, f"审查要求返修：{'；'.join(opened)[:300]}")
            return {"task": task, "status": LABEL["ready"], "next": f"ap dispatch {task} --tool …"}
        if opened:
            raise Refused("还有阻断问题没处理", opened, next="用 --resolved 序号 标明已处理的问题")
        if last:
            last.outcome = "通过"
        t.test_review = {"by": by, "hash": current_tests(s, t), "commit": t.delivery["commit"]}
        move(s, t, "accept", actor, f"审查通过（{by}），测试代码已锁定")
        return {"task": task, "status": LABEL["accept"], "next": f"ap test {task} --wait"}


@command
def accept(actor: Actor, task: str, item: int, run: str | None = None, note: str | None = None) -> dict:
    """用流水线结果证明一条验收标准。无法自动验证的，由主会话写明确认依据。"""
    with tx(bounded=True) as s:
        t = get(s, Task, task, "任务")
        if t.status != "accept":
            raise Refused(f"任务是“{LABEL[t.status]}”，不在验收阶段")
        if not 1 <= item <= len(t.criteria):
            raise Refused(f"没有第 {item} 条验收标准，共 {len(t.criteria)} 条")
        if run:
            r = get(s, Run, number(run, "RUN"), "运行")
            if not task_admin.current_run(s, t, r, current_tests(s, t)):
                raise Refused("这次运行不能作为证据", ["须是本任务最近一次实质修订后、当前提交和测试代码通过的正式运行"])
            evidence = f"RUN-{r.n}"
        elif note and note.strip():
            limits.check(("--note", note, limits.REASON))
            evidence = f"主会话确认：{note.strip()}"
        else:
            raise Refused("请用 --run 指明运行编号", next="无法自动验证的标准，用 --note 写明主会话确认依据")
        t.criteria = [{**c, "state": "pass", "evidence": evidence} if i == item - 1 else c for i, c in enumerate(t.criteria)]
        move(s, t, "accept", actor, f"验收标准 {item} 通过，证据 {evidence}")
        return {"task": task, "accepted": item, "left": sum(c["state"] != "pass" for c in t.criteria)}


@command
def close(actor: Actor, task: str, risk_left: str | None = None) -> dict:
    with tx(bounded=True) as s:
        t = get(s, Task, task, "任务")
        if t.status == "done":
            return {"task": task, "status": LABEL["done"], "existing": True}
        if t.status != "accept":
            raise Refused(f"任务是“{LABEL[t.status]}”，不能关闭")
        missing, pid, tid = missing_for_close(s, t, risk_left or ""), t.project, t.topic
        if not missing:
            t.risk_left = (risk_left or "").strip()
            move(s, t, "done", actor, "验收通过，任务已关闭", "管理")
            done = {"task": task, "status": LABEL["done"]}
    if missing:
        refuse(pid, task, "关闭", missing, f"用 ap show {task} 核对缺项，补齐后重新关闭")
    from .integration import maybe_auto_integrate
    trig = maybe_auto_integrate(actor, tid) if tid else None
    return {**done, **({"integration": trig} if trig else {})}


@command
def send_back(actor: Actor, task: str, reason: str) -> dict:
    if not reason.strip():
        raise Refused("请填写退回原因")
    with tx() as s:
        t = get(s, Task, task, "任务")
        if t.status not in ("review", "accept"):
            raise Refused(f"任务是“{LABEL[t.status]}”，不能退回")
        last = next((d for d in reversed(dispatches(s, task)) if d.kind != "审查"), None)
        if last:
            last.outcome = "需返修"
        t.test_review = t.verified = None
        t.criteria = [{"text": c["text"], "state": "pending"} for c in t.criteria]
        move(s, t, "ready", actor, f"退回返修：{reason.strip()}", "管理")
        return {"task": task, "status": LABEL["ready"]}


@command
def archive(actor: Actor, task: str) -> dict:
    with read() as s:
        t = get(s, Task, task, "任务")
        if t.status != "done":
            raise Refused("只有已完成的任务可以归档")
        pid = t.project
    if g.worktree(task).exists():
        g.git(g.repo(pid), "worktree", "remove", str(g.worktree(task)))  # 有未提交改动时 Git 会拒绝
    with tx() as s:
        move(s, get(s, Task, task, "任务"), "archived", actor, "任务已归档，工作目录已清理，分支保留", "管理")
    return {"task": task, "status": LABEL["archived"]}


# ---------- 决策 ----------

@command
def ask(actor: Actor, task: str, question: str, option: list[str], why: str = "", recommend: str = "") -> dict:
    if len(option) < 2:
        raise Refused("请用 --option 至少给出两个选项")
    with tx() as s:
        t = get(s, Task, task, "任务")
        same = s.scalar(select(Decision).where(Decision.task == task, Decision.question == question, Decision.answer.is_(None)))
        if same:
            return {"question": f"Q-{same.n}", "existing": True}
        d = Decision(project=t.project, task=task, question=question, why=why, options=option, recommended=recommend or option[0], created_at=now())
        s.add(d)
        s.flush()
        log(s, t.project, f"请主会话决定：{question}", task=task, source=actor.source, actor=actor.label)
        return {"question": f"Q-{d.n}", "url": f"{URL}/#/task/{task}"}


@command
def answer(actor: Actor, question: str, answer: str, reason: str) -> dict:
    require_manager(actor)
    limits.check(("--reason", reason, limits.REASON))
    if not reason.strip() or not answer.strip():
        raise Refused("请写明答复并用 --reason 说明理由")
    with tx() as s:
        d = get(s, Decision, number(question, "Q"), "问题")
        if d.answer:
            raise Refused("这个问题已经处理", [f"答复：{d.answer}"])
        d.answer = answer
        log(s, d.project, f"{d.question} → {answer}", task=d.task, source=actor.source, actor=actor.label, keep=f"（主会话依据：{reason.strip()}）")
        return {"question": question, "answer": answer}


# ---------- 查询 ----------

def pending_decisions():
    live = select(Task.id).where(Task.status != "cancelled")
    return select(Decision).where(Decision.answer.is_(None), Decision.task.is_(None) | Decision.task.in_(live))


@command
def next_steps(actor: Actor, project: str | None = None) -> dict:
    """现在该做什么。最多 5 项，按紧急程度排列。"""
    out = []
    with read() as s:
        ps = [p for p in s.scalars(select(Project)) if not project or p.id == project]
        ts = [t for t in s.scalars(select(Task).order_by(Task.updated_at)) if not project or t.project == project]
        for d in s.scalars(pending_decisions()):
            if not project or d.project == project:
                out.append({"do": f"ap answer Q-{d.n} … --reason …", "why": d.question[:60]})
        for p in ps:
            try:
                trusted_config(p)
            except Refused as e:
                out.append({"do": f"ap trust {p.id} --reason …", "why": e.message})
        for r in s.scalars(select(Release).where(Release.status.in_((*DEPLOY_ATTENTION, "准备失败", "待批准"))).order_by(Release.n.desc())):
            newest = s.scalar(select(func.max(Release.n)).where(Release.project == r.project, Release.env == r.env))
            if (r.status == "待批准" or r.n == newest) and (not project or r.project == project):
                flag = " --migration-rollback …" if r.migrations else ""
                out.append({"do": f"ap deploy REL-{r.n}{flag} --wait", "why": f"{r.project} {r.env} 已准备好，由主会话核对部署条件"} if r.status == "待批准"
                           else {"do": f"ap rel REL-{r.n}", "why": f"{r.project} {r.env} {r.status}"})
        mine = {t.id for t in ts}
        lost = {d.task: d for d in s.scalars(select(Dispatch).where(Dispatch.state == "running", Dispatch.problem.is_not(None))) if d.task in mine}
        out += [{"do": f"ap worker D-{d.n}", "why": f"{d.task} 的 Worker {d.problem}"} for d in lost.values()]
        for t in ts:
            if t.status == "accept" and t.delivery:
                gaps = missing_for_verify(t, current_tests(s, t))
                if gaps:
                    out.append({"do": f"ap dispatch {t.id} --review --agent …", "why": gaps[0]})
                elif not t.verified:
                    r = s.scalar(select(Run).where(Run.task == t.id, Run.trial.is_(False)).order_by(Run.n.desc()))
                    if r and r.status == "运行中":
                        out.append({"wait": f"RUN-{r.n} 运行中", "do": f"ap run RUN-{r.n} --wait"})
                    elif r and r.status == "失败" and r.commit == t.delivery["commit"]:
                        out.append({"do": f"ap run RUN-{r.n}", "why": f"{t.id} 测试失败，决定返修还是重跑"})
                    else:
                        out.append({"do": f"ap test {t.id} --wait", "why": "已查验，还没运行测试"})
                elif any(c["state"] != "pass" for c in t.criteria):
                    out.append({"do": f"ap accept {t.id} <序号> --run {t.verified['run']}", "why": "测试已通过，还没逐条验收"})
                else:
                    out.append({"do": f"关闭 {t.id}：ap close {t.id} --risk-left …"})
        for t in (t for t in ts if t.status == "review" and t.id not in lost):
            on = next((d for d in dispatches(s, t.id) if d.kind == "审查" and d.state == "running"), None)
            out.append({"wait": f"{t.id} 审查中 D-{on.n}"} if on else {"do": f"ap dispatch {t.id} --review --agent …", "why": f"{t.id} 等待审查"})
        out += [{"wait": f"{t.id} 执行中"} for t in ts if t.status == "running" and t.id not in lost]
        out += [{"wait": f"{t.id} 依赖已取消：{d}", "do": f"ap restore {d}"} for t in ts if t.status == "ready"
                for d in t.depends_on if (dep := s.get(Task, d)) and dep.status == "cancelled"]
        out += [{"do": f"ap dispatch {t.id}", "why": t.title[:40]} for t in ts if t.status == "ready" and not missing_for_dispatch(s, t)]
        out += [{"do": f"ap edit {t.id}", "why": (missing_for_ready(t) or ["请确认任务要求"])[0]} for t in ts if t.status == "clarify"]
    if not out:
        return {"next": "没有待办"}
    return {"next": out[:5], **({"more": len(out) - 5} if len(out) > 5 else {})}


def inbox() -> list[dict]:
    from .task_admin import attention
    return attention(state())


@command
def show(actor: Actor, task: str) -> dict:
    with read() as s:
        t = get(s, Task, task, "任务")
        r = s.scalar(select(Run).where(Run.task == task).order_by(Run.n.desc()))
        return {"task": t.id, "digest": task_admin.edit_digest(t), "topic": t.topic, "depends_on": t.depends_on,
                "cancelledDependencies": [d for d in t.depends_on if (dep := s.get(Task, d)) and dep.status == "cancelled"],
                "title": t.title, "status": LABEL[t.status], "risk": t.risk, "goal": t.goal[:300], "scope": t.scope,
                "criteria": [f"{i}. [{c['state']}] {c['text'][:80]}" for i, c in enumerate(t.criteria, 1)],
                "commit": t.delivery["commit"][:7] if t.delivery else None, "last_run": f"RUN-{r.n} {r.status}" if r else None,
                "open_findings": [f["text"] for f in t.findings if f["blocking"] and not f.get("resolution")],
                "missing_for_close": missing_for_close(s, t)[:8] if t.status == "accept" else None, "url": f"{URL}/#/task/{t.id}"}


@command
def history(actor: Actor, task: str | None = None, project: str | None = None, limit: int = 10) -> dict:
    q = select(Event).order_by(Event.seq.desc()).limit(min(max(limit, 1), 30))
    q = q.where(Event.task == task) if task else q.where(Event.project == project) if project else q
    with read() as s:
        return {"events": [f"{e.seq} {e.task or e.project} {e.actor}：{e.text[:120]}" for e in s.scalars(q)][::-1]}


def state(health: dict | None = None) -> dict:
    """看板需要的全部数据，字段与 web/src/model.ts 一致。"""
    drop = lambda d: {k: v for k, v in d.items() if v is not None}  # noqa: E731
    with read() as s:
        ps, ts = list(s.scalars(select(Project))), list(s.scalars(select(Task).order_by(Task.updated_at.desc())))
        ds, rs = list(s.scalars(select(Dispatch))), list(s.scalars(select(Run).order_by(Run.n.desc()).limit(200)))
        steps, arts = {}, {}
        for x in s.scalars(select(Step).where(Step.run.in_([r.n for r in rs])).order_by(Step.i)):
            steps.setdefault(x.run, []).append(x)
        for a in s.scalars(select(Artifact).where(Artifact.run.in_([r.n for r in rs])).order_by(Artifact.n)):
            arts.setdefault(a.run, []).append(a)
        from .lease import list_checkpoints, list_leases
        active_leases = {x["project"]: x for x in list_leases(s)}
        recent_cps = list_checkpoints(s, limit=30)
        latest_cp_by_project: dict[str, dict] = {}
        for cp in recent_cps:
            latest_cp_by_project.setdefault(cp["project"], cp)
        projects, parsed = [], {}
        for p in ps:
            text = config_path(p.id).read_text() if config_path(p.id).exists() else ""
            try:
                cfg = parse_config(text)
            except Refused:
                cfg = None
            trusted = bool(cfg and p.config == text)
            parsed[p.id] = cfg
            cur_lease = active_leases.get(p.id)
            cur_cp = latest_cp_by_project.get(p.id)
            projects.append(drop({"id": p.id, "name": p.name, "path": p.path, "branch": p.branch, "trusted": trusted, "mode": "手动", "paused": p.paused,
                                  "controller": f"{cur_lease['actor']}（{cur_lease['sessionId'][:12]}）" if cur_lease else None,
                                  "doing": cur_cp["doing"] if cur_cp else None,
                                  "testCommand": "；".join(f"{x['name']}（{x.get('use') or ' '.join(x['cmd'])}{'，安装 ' + x['requirements'] if x.get('requirements') else ''}）" for x in cfg["verify"]) if cfg else None,
                                  "configHash": digest(text.encode()), **state_fields(text, cfg),
                                  "configDiff": config_diff(p.config, text) if p.config and p.config != text else None}))
        tasks = []
        live_tasks = {t.id for t in ts if t.status != "cancelled"}
        cancelled = {t.id for t in ts if t.status == "cancelled"}
        for t in ts:
            own = [d for d in ds if d.task == t.id]
            cur = current_tests(s, t) if t.delivery and t.status in ("review", "accept") else (t.test_review or {}).get("hash")
            tasks.append(drop({
                "id": t.id, "project": t.project, "title": t.title, "goal": t.goal, "nonGoals": t.non_goals, "status": t.status, "risk": t.risk,
                "digest": task_admin.edit_digest(t), "cancelledDependencies": [d for d in t.depends_on if d in cancelled],
                "milestone": t.topic, "standalone": True if t.standalone else None,
                "scope": t.scope, "criteria": t.criteria, "findings": t.findings, "reviewExempt": t.exempt, "remainingRisk": t.risk_left,
                "dependsOn": t.depends_on, "blockedReason": t.blocked, "updatedAt": t.updated_at,
                "delivery": {**t.delivery, "commit": t.delivery["commit"][:7]} if t.delivery else None,
                "testReview": {"by": t.test_review["by"], "reviewedHash": t.test_review["hash"], "currentHash": cur or ""} if t.test_review else None,
                "verified": {"run": t.verified["run"], "commit": t.verified["commit"][:7]} if t.verified else None,
                "evidence": [{"id": f"RUN-{r.n}", "command": "、".join(x.name for x in steps.get(r.n, []) if x.tests), "exitCode": 0, "commit": r.commit[:7],
                              "seconds": round(((r.finished_at or r.started_at) - r.started_at) / 1000)} for r in rs
                             if r.task == t.id and r.status == "通过" and not r.trial],
                "dispatches": [drop({"id": f"D-{d.n}", "kind": d.kind, "tool": d.tool, "model": d.model, "family": d.family,
                                     "pool": d.pool, "effort": d.effort, "role": d.role, "routeReason": d.route_reason,
                                     "state": "lost" if d.problem else d.state, "action": d.problem or d.action,
                                     "startedAt": d.started_at, "lastBeat": d.last_beat, "finishedAt": d.finished_at,
                                     "minutes": round(((d.finished_at or d.last_beat) - d.started_at) / 60000),
                                     "outcome": d.outcome, "tokens": d.tokens, "tokensMissing": d.tokens_missing, "usage": d.usage}) for d in own]}))
        from .deploy import views
        from .queue_limits import positions
        from .topics import topic_views
        queued = positions(s)
        environments, releases = views(s, parsed, health or {})
        return {
            "projects": projects, "tasks": tasks, "milestones": topic_views(s, parsed, ps, ts), "environments": environments, "releases": releases,
            "decisions": [drop({"id": f"Q-{d.n}", "project": d.project, "task": d.task, "question": d.question, "why": d.why, "options": d.options,
                                "recommended": d.recommended, "answer": d.answer, "createdAt": d.created_at}) for d in s.scalars(select(Decision)) if d.answer is not None or not d.task or d.task in live_tasks],
            "events": [drop({"seq": e.seq, "time": e.time, "project": e.project, "task": e.task, "category": e.category, "source": e.source, "actor": e.actor,
                             "text": e.text}) for e in reversed(list(s.scalars(select(Event).order_by(Event.seq.desc()).limit(500))))],
            "checkpoints": recent_cps,
            "runs": [run_view(r, steps.get(r.n, []), arts.get(r.n, []), queued.get(r.n)) for r in rs],
        }


def config_diff(old: str, new: str) -> str:
    """上次确认后改了哪些行。"""
    from difflib import unified_diff
    return "\n".join(x for x in unified_diff(old.splitlines(), new.splitlines(), lineterm="", n=0) if not x.startswith(("---", "+++", "@@")))[:4000]


def run_view(r: Run, steps: list[Step], arts: list[Artifact], queue: dict | None = None) -> dict:
    day = 86_400_000
    return {
        "id": f"RUN-{r.n}", "project": r.project, "kind": f"发布 · {r.phase}" if r.release else ("集成 · 验证" if r.phase == "集成" else "验证"), "task": r.task,
        "release": f"REL-{r.release}" if r.release else None, "commit": r.commit[:7], "trigger": r.trigger, "trial": r.trial,
        "status": r.status, "startedAt": r.started_at, **({"queue": queue} if queue else {}),
        "steps": [{"name": x.name, "state": x.state, **({"seconds": round(x.seconds, 1)} if x.seconds is not None else {}), **({"startedAt": x.started_at} if x.started_at else {})} for x in steps],
        **({"tests": r.tests} if r.tests else {}), "failures": r.failures[:20], "moreFailures": max(0, len(r.failures) - 20),
        "artifacts": [{"id": f"A-{a.n}", "name": a.name, "type": a.type, "step": a.step, "bytes": a.bytes, "url": f"/api/artifacts/A-{a.n}",
                       "keep": f"到 {_date(a.expires_at)}" if a.expires_at else "长期保留"} for a in arts if not a.expires_at or a.expires_at > now() - day],
    }


def _date(ms: int) -> str:
    from datetime import datetime
    return f"{datetime.fromtimestamp(ms / 1000):%-m 月 %-d 日}"


def blob(sha: str) -> Path:
    return DATA / "blobs" / sha[:2] / sha


def config_hash(p: Project) -> str:
    return digest((p.config or "").encode())

from . import task_admin  # noqa: E402  放在末尾借此登记命令。只取模块不取名称，先导入哪一个都可以
