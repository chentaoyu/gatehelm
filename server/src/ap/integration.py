"""需求主题集成合入（Stage 3 Merge Train）与风险分级自动部署（Stage 4-5 CD 衔接）。

完整契约：
1. 半自动集成闸门：Topic 下全部非取消任务关闭后，自动（或手动 ap topic integrate）在隔离副本合并各任务分支并跑交叉门禁；
   绿灯后落入 `待合入`，由用户或主会话确认执行 `ap topic merge <TOPIC>`（网页一键按钮）安全 fast-forward 写入原仓库主线。
2. 风险分级自动部署：合入原仓库主线后，若 Topic 开启 `auto_deploy` 且项目配了目标环境，自动发起发布：
   - 发布内容（现网基线 → 合入提交，不限于本 Topic）含高风险任务、高风险路径、SQL 迁移或人工处理的变更时，
     由 deploy.release() 强制停在 `待批准`，任何入口都一样；未处理的 block_paths 直接不发布；
   - 这里另外要求停下的：避让时段，以及 approve=user 的生产环境。后者是两段确认：合入一次，部署再批准一次；
   - 其余为纯代码 → 自动部署上线。
3. 同一 Topic 的集成与合入互斥执行。拿到锁时仍是 `合并中` 的记录，只可能是上次中断留下的，收尾为 `合入失败`。
"""
import shutil
import subprocess
import threading
from datetime import datetime
from pathlib import Path

from dbos import DBOS, SetWorkflowID
from sqlalchemy import select
from sqlalchemy.orm import Session

from . import deploy as dp
from . import git as g
from . import pipeline as pl
from .config import DATA, Refused, in_window
from .core import CLOSED, Actor, command, config_hash, get, number, trusted_config
from .db import Integration, Project, Run, Step, Task, Topic, bump, log, now, read, tx
from .deploy_gates import commits, tested_run

ACTIVE_INT = ("合并中", "验证中", "待合入")
UNVERIFIED = "未验证"
NO_SIGN = ("-c", "commit.gpgsign=false", "-c", "tag.gpgsign=false")  # 平台的合并提交不签名，避免全局签名设置让合并失败
_locks: dict[tuple[str, str], threading.Lock] = {}
GIT_ENV = {
    "GIT_AUTHOR_NAME": "agent-platform",
    "GIT_AUTHOR_EMAIL": "ap@localhost",
    "GIT_COMMITTER_NAME": "agent-platform",
    "GIT_COMMITTER_EMAIL": "ap@localhost",
}


def _git_raw(cwd: Path, *args: str, env: dict | None = None) -> subprocess.CompletedProcess:
    import os
    merged = {**os.environ, **(env or {})}
    return subprocess.run(
        ["git", "-c", "core.hooksPath=/dev/null", "-c", "core.quotePath=false", "-C", str(cwd), *args],
        capture_output=True, text=True, timeout=300, env=merged,
    )


def topological_order(tasks: list[Task]) -> list[Task]:
    """按 depends_on 拓扑排序合并顺序，同层按更新时间与编号稳定排序，环依赖安全退化。"""
    by_id = {t.id: t for t in tasks}
    indeg = {t.id: 0 for t in tasks}
    children: dict[str, list[str]] = {t.id: [] for t in tasks}
    for t in tasks:
        for dep in (t.depends_on or []):
            if dep in by_id and dep != t.id:
                indeg[t.id] += 1
                children[dep].append(t.id)
    ready = sorted([tid for tid, d in indeg.items() if d == 0], key=lambda x: (by_id[x].updated_at, x))
    out: list[Task] = []
    while ready:
        cur = ready.pop(0)
        out.append(by_id[cur])
        for nxt in children[cur]:
            indeg[nxt] -= 1
            if indeg[nxt] == 0:
                ready.append(nxt)
                ready.sort(key=lambda x: (by_id[x].updated_at, x))
    seen = {t.id for t in out}
    for t in sorted(tasks, key=lambda x: (x.updated_at, x.id)):
        if t.id not in seen:
            out.append(t)
    return out


def integration_view(item: Integration) -> dict:
    return {
        "id": f"INT-{item.n}",
        "topic": item.topic,
        "project": item.project,
        "baseCommit": item.base_commit[:7],
        "commit": item.commit[:7] if item.commit else None,
        "tasks": list(item.tasks or []),
        "branches": list(item.branches or []),
        "run": f"RUN-{item.run}" if item.run else None,
        "status": item.status,
        "conflicts": list(item.conflicts or []),
        "error": item.error,
        "release": f"REL-{item.release}" if item.release else None,
        "mergedBy": item.merged_by,
        "mergedAt": item.merged_at,
        "createdAt": item.created_at,
        "updatedAt": item.updated_at,
    }


def integration_snapshot(s: Session, topic_id: str) -> tuple[dict | None, list[dict]]:
    rows = list(s.scalars(select(Integration).where(Integration.topic == topic_id).order_by(Integration.n.desc()).limit(6)))
    views = [integration_view(x) for x in rows]
    return (views[0] if views else None), views


def _resolve_target_env(cfg: dict, tp: Topic, explicit: str | None = None) -> str | None:
    """指定了环境就必须存在，不能改用别的环境。只有主题没写目标环境时才用默认环境。"""
    envs = cfg.get("environments") or {}
    if name := explicit or tp.target_env:
        if name not in envs:
            raise Refused(f"项目没有配置环境 {name}", [f"已有环境：{'、'.join(envs) or '无'}"],
                          None if explicit else f"ap topic edit {tp.id} --target-env <环境>，或合入时加 --no-deploy")
        return name
    if not envs:
        return None
    for name, e in envs.items():
        if isinstance(e, dict) and e.get("production"):
            return name
    return next(iter(envs))


def _unmerged_closed_tasks(project: str, main_ref: str, tasks: list[Task]) -> list[Task]:
    out = []
    for t in topological_order(tasks):
        c = (t.delivery or {}).get("commit")
        if not c or not t.delivery.get("files"):
            continue
        if not dp.ancestor(project, c, main_ref):
            out.append(t)
    return out


def _topic_gate_issues(tasks: list[Task]) -> list[str]:
    scoped = [t for t in tasks if t.status != "cancelled"]
    if not scoped:
        return ["该需求主题还没有关联任务"]
    missing = []
    for t in scoped:
        if t.status not in CLOSED:
            missing.append(f"任务 {t.id} 尚未关闭（当前：{t.status}）")
        for f in (t.findings or []):
            if f.get("blocking") and not f.get("resolution"):
                missing.append(f"任务 {t.id} 存在未处理的阻断性审查问题")
    return missing


def _drift(project: str, item: Integration, todo: list[Task]) -> list[str]:
    """集成之后任务集合或任务提交有没有变。todo 是现在相对集成基线还没合入的任务。"""
    have, want = set(item.tasks or []), {t.id for t in todo}
    out = [f"任务 {x} 是集成之后加入的" for x in sorted(want - have)] + [f"任务 {x} 已不在待合入范围" for x in sorted(have - want)]
    if out or not item.commit:
        return out
    mine = {t.delivery["commit"]: t.id for t in todo}
    if set(mine) == {item.commit}:  # 单任务快进，集成提交就是任务提交
        return []
    try:
        inside = commits(project, item.base_commit, item.commit)
        lines = g.git(g.repo(project), "rev-list", "--first-parent", "--parents", f"{item.base_commit}..{item.commit}").splitlines()
    except Refused:
        return [f"集成提交 {item.commit[:7]} 已经读不到"]
    out = [f"任务 {tid} 的提交已变为 {c[:7]}" for c, tid in mine.items() if c not in inside]
    # 集成分支的第一父链只有平台的合并提交，第二父提交就是当时合入的任务提交
    merged = {c for x in lines for c in x.split()[2:] or x.split()[:1]}
    return out + [f"集成里的提交 {c[:7]} 已不是任何任务的交付" for c in sorted(merged - set(mine))]


def _fail(s: Session, item: Integration, status: str, why: str) -> None:
    item.status, item.error, item.updated_at = status, why[:400], now()
    log(s, item.project, f"INT-{item.n}（{item.topic}）{status}：{item.error[:160]}", category="管理", actor="流水线")


def cancel_integration(s: Session, run_n: int, reason: str = "") -> None:
    """集成 RUN 被取消时收尾，让主题可以重新集成。"""
    for item in s.scalars(select(Integration).where(Integration.run == run_n, Integration.status == "验证中")):
        _fail(s, item, "验证失败", f"集成验证已取消{f'：{reason}' if reason else ''}")


def _recover(s: Session, item: Integration) -> None:
    """收尾中断留下的记录。调用方须确认此刻没有线程在合并这个主题。"""
    if item.status == "合并中":
        _fail(s, item, "合入失败", "上次合并中途中断，请重新集成")
    elif item.status == "验证中":
        run = s.get(Run, item.run) if item.run else None
        if run and run.status == "通过":
            settle_integration(s, run.n, True, [])
        elif not run or run.status != "运行中":
            _fail(s, item, "验证失败", "集成验证已取消" if run and run.status == "已取消" else "集成验证没有正常结束")


def recover_interrupted() -> None:
    """服务启动时调用，此时还没有请求进来。"""
    with tx() as s:
        for item in s.scalars(select(Integration).where(Integration.status.in_(("合并中", "验证中")))):
            _recover(s, item)


def settle_integration(s: Session, run_n: int, ok: bool, failures: list[dict]) -> None:
    """集成交叉验证 RUN 结束时推进 INT 状态：通过 → 待合入；失败 → 验证失败。"""
    item = s.scalar(select(Integration).where(Integration.run == run_n).order_by(Integration.n.desc()))
    if not item or item.status != "验证中":
        return
    if ok:
        item.status = "待合入"
        item.error = None
        log(s, item.project, f"INT-{item.n}（{item.topic}）分支合并与交叉验证通过，待确认合入主线",
            category="管理", actor="流水线")
    else:
        item.status = "验证失败"
        first = failures[0] if failures else {}
        item.error = f"{first.get('name', '验证')}：{first.get('message', '未通过')}"[:400] if first else "交叉验证未通过"
        log(s, item.project, f"INT-{item.n}（{item.topic}）交叉验证失败：{item.error[:120]}",
            category="管理", actor="流水线")
    item.updated_at = now()


def _merge_in_worktree(project: str, int_n: int, topic_id: str, base_sha: str, tasks: list[Task]) -> tuple[str | None, list[str], str | None]:
    """在隔离临时 worktree 内按拓扑顺序合并任务提交，成功时写入 refs/heads/ap-int/<topic>-<n>。"""
    repo = g.repo(project)
    ref = f"refs/heads/ap-int/{topic_id}-{int_n}"
    if len(tasks) == 1:
        only = tasks[0].delivery["commit"]
        if dp.ancestor(project, base_sha, only):
            g.git(repo, "update-ref", ref, only)
            return only, [], None

    wt = DATA / "integrations" / f"INT-{int_n}"
    wt.parent.mkdir(parents=True, exist_ok=True)
    try:
        g.git(repo, "worktree", "prune")
        g.git(repo, "worktree", "add", "--quiet", "--detach", str(wt), base_sha)
        for t in tasks:
            sha = t.delivery["commit"]
            msg = f"integrate({topic_id}): merge {t.id} {t.title[:60]}"
            p = _git_raw(wt, *NO_SIGN, "merge", "--no-ff", "-m", msg, sha, env=GIT_ENV)
            if p.returncode != 0:
                u = _git_raw(wt, "diff", "--name-only", "--diff-filter=U")
                conflicts = [x.strip() for x in u.stdout.splitlines() if x.strip()]
                _git_raw(wt, "merge", "--abort")
                err = (p.stderr or p.stdout).strip()[-300:] or f"合并 {t.id} 时发生冲突"
                return None, conflicts, err
        head = g.git(wt, "rev-parse", "HEAD")
        g.git(repo, "update-ref", ref, head)
        return head, [], None
    finally:
        _git_raw(repo, "worktree", "remove", "--force", str(wt))
        shutil.rmtree(wt, ignore_errors=True)


def _trigger_tiered_release(actor: Actor, project: str, tp: Topic, target_env: str, sha: str) -> tuple[dict | None, str | None, str | None]:
    """合入主线后自动触发部署。风险由 release() 按实际发布内容判断，返回的策略说明取自它的结论，和部署记录一致。"""
    try:
        insp = dp.inspect(project, target_env, sha, [])
        if insp["known"] and not insp["services"]:
            return None, "现网服务已是最新，无需重复部署", None
        hold = []
        if insp["e"].get("production") and insp["e"].get("approve", "user") == "user":
            hold.append("环境要求用户批准部署")
        if hit := in_window(insp["windows"], f"{datetime.now():%H:%M}"):
            hold.append(f"命中避让窗口 {hit}")
        rel = dp.release(actor, project, target_env, commit=sha, topic=tp.id, note=f"Topic {tp.id} 集成合入自动触发", auto=True, hold=hold)
    except Refused as e:
        return None, f"{e.message}{'：' + '；'.join(e.missing) if e.missing else ''}", None
    return rel, None, f"人工审批闸门（{'、'.join(rel['gate'])}）" if rel.get("gate") else "纯代码自动部署（CD）"


def _exclusive(topic: str) -> threading.Lock:
    """每个 (项目, 主题) 一把锁，集成与合入不能同时进行。"""
    with read() as s:
        tp = get(s, Topic, topic, "需求主题")
        return _locks.setdefault((tp.project, tp.id), threading.Lock())


@command
def topic_integrate(actor: Actor, topic: str, skip_verify: bool = False) -> dict:
    """阶段 3（Merge Train）：合并 Topic 下全部已关闭任务分支并运行交叉验证，通过后进入待合入闸门。"""
    if skip_verify and actor.kind != "user":
        raise Refused("只有用户可以跳过集成验证", next=f"ap topic integrate {topic}")
    with _exclusive(topic):
        return _integrate(actor, topic, skip_verify)


def _integrate(actor: Actor, topic: str, skip_verify: bool) -> dict:
    with read() as s:
        tp = get(s, Topic, topic, "需求主题")
        p = get(s, Project, tp.project, "项目")
        cfg = trusted_config(p)
        branch, pid = p.branch, p.id
        scoped = list(s.scalars(select(Task).where(Task.topic == tp.id, Task.status != "cancelled")))
        missing = _topic_gate_issues(scoped)
        if missing:
            raise Refused(f"{tp.id} 尚未达到集成条件", missing)
        s.expunge_all()
    dp.sync(pid)
    main_ref = f"origin/{branch}"
    base_sha = g.git(g.repo(pid), "rev-parse", "--verify", f"{main_ref}^{{commit}}")
    todo = _unmerged_closed_tasks(pid, main_ref, scoped)
    todo_ids, t_now = [t.id for t in todo], now()

    with tx() as s:
        same = None
        for old in s.scalars(select(Integration).where(Integration.topic == tp.id, Integration.status.in_(ACTIVE_INT)).order_by(Integration.n.desc())):
            _recover(s, old)
            if old.status not in ACTIVE_INT:
                continue
            if not same and old.base_commit == base_sha and not _drift(pid, old, todo):
                same = old  # 基线、任务和提交都没变，直接用它
            else:
                old.status, old.updated_at = "已取消", t_now
        if same:
            return {"integration": f"INT-{same.n}", "topic": tp.id, "status": same.status,
                    "commit": same.commit[:7] if same.commit else None,
                    "run": f"RUN-{same.run}" if same.run else None, "existing": True}
        if not todo:
            item = Integration(project=pid, topic=tp.id, base_commit=base_sha, commit=base_sha,
                               tasks=[t.id for t in scoped], branches=[], status="已合入", conflicts=[],
                               merged_by="主线已包含", merged_at=t_now, created_at=t_now, updated_at=t_now)
            s.add(item); s.flush()  # noqa: E702
            for t in s.scalars(select(Task).where(Task.topic == tp.id, Task.status != "cancelled")):
                if t.delivery and not t.delivery.get("merged"):
                    t.delivery = {**t.delivery, "merged": True}
            log(s, pid, f"INT-{item.n}（{tp.id}）全部任务提交已在主线 {branch} 中（{base_sha[:7]}）",
                category="管理", source=actor.source, actor=actor.label)
            return {"integration": f"INT-{item.n}", "topic": tp.id, "status": "已合入", "commit": base_sha[:7], "alreadyMerged": True}
        item = Integration(
            project=pid, topic=tp.id, base_commit=base_sha, commit=None,
            tasks=todo_ids, branches=[(t.delivery or {}).get("branch") or f"ap/{t.id}" for t in todo],
            status="合并中", conflicts=[], created_at=t_now, updated_at=t_now,
        )
        s.add(item); s.flush()  # noqa: E702
        int_n = item.n

    try:
        return _merge_and_verify(actor, cfg, pid, tp.id, int_n, base_sha, todo, skip_verify)
    except Exception as e:  # 不论哪一步出错都要收尾，否则主题会一直停在“合并中”
        why = f"{type(e).__name__}：{getattr(e, 'message', e)}"
        with tx() as s:
            item = s.get(Integration, int_n)
            run = s.get(Run, item.run) if item.run else None
            if run and run.status == "运行中":
                pl.settle(s, run, "失败")
            _fail(s, item, "合入失败", why)
        bump()
        return {"integration": f"INT-{int_n}", "topic": tp.id, "status": "合入失败", "error": why[:400], "next": f"ap topic integrate {tp.id}"}


def _merge_and_verify(actor: Actor, cfg: dict, pid: str, topic: str, int_n: int, base_sha: str, todo: list[Task], skip_verify: bool) -> dict:
    int_sha, conflicts, err = _merge_in_worktree(pid, int_n, topic, base_sha, todo)
    if not int_sha:
        if not conflicts:  # Git 本身失败，不是内容冲突
            raise Refused(err or "合并失败")
        with tx() as s:
            item = s.get(Integration, int_n)
            item.status, item.conflicts, item.error, item.updated_at = "合并冲突", conflicts, err, now()
            log(s, pid, f"INT-{int_n}（{topic}）合并冲突（{len(conflicts)} 个文件）：{'、'.join(conflicts[:3])}", category="管理", actor="流水线")
        bump()
        return {"integration": f"INT-{int_n}", "topic": topic, "status": "合并冲突", "conflicts": conflicts, "error": err}

    # 检查是否可复用已通过验证（仅当单分支快进且提交/测试均已绿灯）或发起 DBOS 集成交叉验证
    changed = set(g.git(g.repo(pid), "diff", "--no-renames", "--name-only", base_sha, int_sha).splitlines())
    max_risk = "high" if any(t.risk == "high" for t in todo) else ("medium" if any(t.risk == "medium" for t in todo) else "low")
    prof_name, picked, _ = pl.select_profile(cfg, max_risk, changed)
    verify_steps = pl.guard_runtime(cfg, pid, base_sha, int_sha, picked)
    prof_name = prof_name if verify_steps == picked else "default"
    tests_h = g.tests_hash(pid, cfg, int_sha) or ""
    todo_ids, launch_args = [t.id for t in todo], None

    with tx() as s:
        item = s.get(Integration, int_n)
        p = s.get(Project, pid)
        item.commit, item.updated_at = int_sha, now()
        reused = tested_run(s, pid, int_sha, tests_h, verify_steps, base_sha) if (tests_h and len(todo) == 1) else None
        if skip_verify or reused or not tests_h:
            item.status = "待合入"
            if reused:
                item.run = number(reused, "RUN")
            else:  # 留在记录里，合入后也不清除
                item.error = f"{UNVERIFIED}（用户跳过集成验证）" if skip_verify else f"{UNVERIFIED}（项目没有测试代码）"
            log(s, pid, f"INT-{int_n}（{topic}）集成提交 {int_sha[:7]} 就绪（{'复用 ' + reused if reused else item.error + '，待确认合入主线'}）",
                category="管理", source=actor.source, actor=actor.label)
            res = {"integration": f"INT-{int_n}", "topic": topic, "status": "待合入", "commit": int_sha[:7],
                   "tasks": todo_ids, **({"run": reused, "reused": True} if reused else {"warning": item.error}),
                   "next": f"确认合入原仓库主线并触发部署：ap topic merge {topic}"}
        else:
            steps = pl.plan(cfg, verify_steps, base=base_sha)
            run = Run(project=pid, task=None, release=None, phase="集成", commit=int_sha, tests_hash=tests_h,
                      config_hash=pl.profile_hash(config_hash(p), cfg, verify_steps), trial=False, trigger=f"{actor.label}（{topic} 集成）",
                      status="运行中", started_at=now(), failures=[])
            s.add(run); s.flush()  # noqa: E702
            s.add_all(Step(run=run.n, i=i, name=x["name"], spec=x | {"tests": cfg["tests"]}, state="pending", attempts=0) for i, x in enumerate(steps))
            item.run, item.status = run.n, "验证中"
            log(s, pid, f"INT-{int_n}（{topic}）已合并 {len(todo_ids)} 个分支 → {int_sha[:7]}，启动交叉验证 RUN-{run.n}（{prof_name}）",
                category="管理", source=actor.source, actor=actor.label)
            launch_args = (run.n, [x["do"] for x in steps])
            res = {"integration": f"INT-{int_n}", "topic": topic, "status": "验证中", "commit": int_sha[:7],
                   "tasks": todo_ids, "run": f"RUN-{run.n}", "profile": prof_name, "next": f"ap run RUN-{run.n} --wait"}
    bump()
    if launch_args:
        with SetWorkflowID(f"RUN-{launch_args[0]}"):
            DBOS.enqueue_workflow("verify", pl.verify, launch_args[0], launch_args[1])
    return res


@command
def topic_merge(actor: Actor, topic: str, auto_deploy: bool = True, env: str | None = None) -> dict:
    """阶段 3→4 半自动闸门：核验原仓库干净且未漂移后 fast-forward 合入主线，并按风险分级自动触发部署。"""
    with _exclusive(topic):
        return _merge(actor, topic, auto_deploy, env)


def _merge(actor: Actor, topic: str, auto_deploy: bool, env: str | None) -> dict:
    with read() as s:
        tp = get(s, Topic, topic, "需求主题")
        p = get(s, Project, tp.project, "项目")
        cfg = trusted_config(p)
        item = s.scalar(select(Integration).where(Integration.topic == tp.id).order_by(Integration.n.desc()))
        scoped = list(s.scalars(select(Task).where(Task.topic == tp.id, Task.status != "cancelled")))
        if not item:
            raise Refused(f"{tp.id} 还没有集成记录", next=f"先运行：ap topic integrate {tp.id}")
        if item.status == "已合入":
            return {"integration": f"INT-{item.n}", "topic": tp.id, "status": "已合入",
                    "commit": item.commit[:7] if item.commit else None,
                    "release": f"REL-{item.release}" if item.release else None, "existing": True}
        if item.status != "待合入":
            raise Refused(f"INT-{item.n} 当前是「{item.status}」，只有「待合入」状态才能写入原仓库主线",
                          next=f"ap topic integrate {tp.id}" if item.status in ("合并冲突", "验证失败", "合入失败") else "")
        # 集成之后任务可能新增、重开或重新提交，按现在的状态重新核对
        stale = _topic_gate_issues(scoped) or _drift(p.id, item, _unmerged_closed_tasks(p.id, item.base_commit, scoped))
        if stale:
            raise Refused(f"INT-{item.n} 集成之后主题有变化，请重新集成", stale, f"ap topic integrate {tp.id}")
        src_path, branch, pid, int_n, base_sha, int_sha = Path(p.path), p.branch, p.id, item.n, item.base_commit, item.commit
        target_env = _resolve_target_env(cfg, tp, env) if env or (auto_deploy and tp.auto_deploy) else None
        s.expunge_all()

    if not src_path.is_dir():
        raise Refused(f"原仓库目录不存在：{src_path}")
    dirty = _git_raw(src_path, "status", "--porcelain").stdout.splitlines()
    if dirty:
        raise Refused("原仓库存在未提交改动，拒绝覆盖写入主线", [x.strip() for x in dirty[:5]],
                      "请先在原仓库提交或暂存未保存改动后再点「批准合入主线」")
    cur_branch = _git_raw(src_path, "rev-parse", "--abbrev-ref", "HEAD").stdout.strip()
    if cur_branch != branch:
        raise Refused(f"原仓库当前在分支 {cur_branch}，而非主线 {branch}", next=f"请在原仓库切回 {branch} 后再合入")
    src_head = _git_raw(src_path, "rev-parse", "HEAD").stdout.strip()
    if src_head != base_sha:
        raise Refused(f"原仓库 {branch} 已前进（现 {src_head[:7]}，集成基于 {base_sha[:7]}），请重新集成验证",
                      next=f"ap topic integrate {tp.id}")

    ref = f"refs/heads/ap-int/{tp.id}-{int_n}"
    fetch_p = _git_raw(src_path, "fetch", "--quiet", str(g.repo(pid)), ref)
    if fetch_p.returncode != 0:
        raise Refused(f"拉取集成提交失败：{fetch_p.stderr.strip()[-200:]}")
    # 用提交号而不是 FETCH_HEAD，后台 fetch 会改写它；被忽略的同名本地文件不在 git status 里，须由 Git 拒绝覆盖
    ff_p = _git_raw(src_path, "merge", "--ff-only", "--no-overwrite-ignore", int_sha)
    if ff_p.returncode != 0:
        raise Refused(f"无法 fast-forward 合入原仓库 {branch}：{ff_p.stderr.strip()[-200:]}")
    dp.sync(pid)

    with tx() as s:
        row = s.get(Integration, int_n)
        row.status, row.merged_by, row.merged_at, row.updated_at = "已合入", actor.label, now(), now()
        row.error = row.error if (row.error or "").startswith(UNVERIFIED) else None
        for t in s.scalars(select(Task).where(Task.topic == tp.id, Task.status != "cancelled")):
            if t.delivery and dp.ancestor(pid, t.delivery["commit"], f"origin/{branch}"):
                t.delivery = {**t.delivery, "merged": True}
        log(s, pid, f"INT-{int_n}（{tp.id}）已 fast-forward 合入原仓库 {branch} → {int_sha[:7]}{f'，{row.error}' if row.error else ''}",
            category="管理", source=actor.source, actor=actor.label)
        warning = row.error
    bump()

    rel, rel_err, policy = None, None, None
    if auto_deploy and tp.auto_deploy and target_env:
        rel, rel_err, policy = _trigger_tiered_release(actor, pid, tp, target_env, int_sha)
        with tx() as s:
            row = s.get(Integration, int_n)
            if rel:
                row.release = number(rel["release"], "REL")
                log(s, pid, f"{tp.id} 合入后已自动触发 {rel['release']}（{rel['version']} · {policy}）",
                    category="管理", actor="流水线")
            elif rel_err:
                log(s, pid, f"{tp.id} 已合入主线，未自动启动部署：{rel_err[:200]}", category="管理", actor="门禁")
            row.updated_at = now()
        bump()

    return {
        "integration": f"INT-{int_n}", "topic": tp.id, "status": "已合入", "commit": int_sha[:7], "branch": branch,
        **({"release": rel["release"], "version": rel["version"], "policy": policy, "approver": rel.get("approver")} if rel else {}),
        **({"releaseSkipped": rel_err} if rel_err else {}), **({"warning": warning} if warning else {}),
    }


def maybe_auto_integrate(actor: Actor, topic_id: str) -> dict | None:
    """任务关闭后自动检查：若该 Topic 开启 auto_deploy 且所有任务已关闭，自动启动阶段 3 集成验证。"""
    with read() as s:
        tp = s.get(Topic, topic_id)
        if not tp or not tp.auto_deploy or tp.status == "archived":
            return None
        p = s.get(Project, tp.project)
        if not p or p.paused or not p.config:
            return None
        scoped = list(s.scalars(select(Task).where(Task.topic == topic_id, Task.status != "cancelled")))
        if _topic_gate_issues(scoped):
            return None
    try:
        return topic_integrate(actor, topic_id)
    except Refused as e:
        with tx() as s:
            log(s, tp.project, f"{topic_id} 自动集成未启动：{e.message[:160]}", category="系统", actor="流水线")
        bump()
        return {"error": e.message}
