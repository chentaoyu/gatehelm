"""需求主题集成合入（Stage 3 Merge Train）与风险分级自动部署（Stage 4-5 CD 衔接）。

完整契约：
1. 半自动集成闸门：Topic 下全部非取消任务关闭后，自动（或手动 ap topic integrate）在隔离副本合并各任务分支并跑交叉门禁；
   绿灯后落入 `待合入`，由主会话执行 `ap topic merge <TOPIC>`，安全 fast-forward 写入原仓库主线。
2. 风险分级自动部署：合入原仓库主线后，若 Topic 开启 `auto_deploy` 且项目配了目标环境，自动发起发布：
   - 发布内容（现网基线 → 合入提交，不限于本 Topic）含高风险任务、高风险路径、SQL 迁移或人工处理的变更时，
     由 deploy.release_inspected() 强制停在 `待批准`，任何入口都一样；未处理的 block_paths 直接不发布；
   - 这里另外要求停下的：避让时段。准备完成后自动部署与手动批准使用相同门禁；
   - 其余为纯代码 → 自动部署上线。
3. 同一 Topic 的集成与合入互斥执行，等锁有上限。拿到锁时仍是 `合并中` 的记录，只可能是上次中断留下的，收尾为 `合入失败`。
4. 合入主线的结果在 Git 里，不能和数据库一起回滚，所以分两步写：先写下合入意图（操作者，合入前后的提交在集成记录里已有），
   再快进并登记结果。中断后按原仓库主线的实际位置结算，可以重复执行；判断不了时等待核实。
5. 合入之后的同步和自动发布单独执行，失败不影响合入结果，重新运行 `ap topic merge` 会接着做。
"""
import fcntl
import re
import shutil
import subprocess
import threading
import time
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from uuid import uuid4
from weakref import WeakValueDictionary

from sqlalchemy import select
from sqlalchemy.orm import Session

from . import deploy as dp
from . import git as g
from . import pipeline as pl
from . import precheck, queue_limits, storage_schedule
from . import verification_scope as vs
from .config import DATA, Refused, in_window
from .core import CLOSED, Actor, command, config_hash, get, number, require_active, require_manager, trusted_config
from .db import (
    LOCK_WAIT_S,
    Integration,
    Project,
    Release,
    Run,
    Step,
    Task,
    Topic,
    WriteTimeout,
    bump,
    hold_writes,
    log,
    now,
    read,
    tx,
)
from .deploy_gates import ancestor
from .redact import redact

ACTIVE_INT = ("合并中", "验证中", "待合入")
UNVERIFIED = "未验证"
NO_SIGN = ("-c", "commit.gpgsign=false", "-c", "tag.gpgsign=false")  # 平台的合并提交不签名，避免全局签名设置让合并失败
LANDED, ABSENT, MOVED, UNKNOWN = "已合入", "未合入", "主线已变", "读不到"  # 核实合入结果时的四种结论
# 单位秒：快进的上限，期间占着写锁，要比等锁的上限短；核实主线时每条 Git 命令和等 Git 进程退出的上限
FF_S, LOOK_S = 45, 10
_locks: dict[tuple[str, str], threading.Lock] = {}
_after: WeakValueDictionary = WeakValueDictionary()  # 按集成编号互斥续办，旧请求不会占用新集成的锁
GIT_ENV = {
    "GIT_AUTHOR_NAME": "agent-platform",
    "GIT_AUTHOR_EMAIL": "ap@localhost",
    "GIT_COMMITTER_NAME": "agent-platform",
    "GIT_COMMITTER_EMAIL": "ap@localhost",
}


def _git_raw(cwd: Path, *args: str, env: dict | None = None, timeout: float = 300, pass_fds: tuple = ()) -> subprocess.CompletedProcess:
    import os
    merged = {**os.environ, **(env or {})}
    return subprocess.run(
        ["git", "-c", "core.hooksPath=/dev/null", "-c", "core.quotePath=false", "-C", str(cwd), *args],
        capture_output=True, text=True, timeout=timeout, env=merged, pass_fds=pass_fds,
    )


def _look(src: Path, *args: str) -> str:
    """短时查询，失败不能解释成空结果，尤其是 git status。"""
    try:
        result = _git_raw(src, *args, timeout=LOOK_S)
        if result.returncode:
            raise Refused(f"读取仓库失败：git {args[0]}：{result.stderr.strip()[-200:]}")
        return result.stdout.strip()
    except (OSError, subprocess.TimeoutExpired) as e:
        raise Refused(f"读取原仓库失败：git {args[0]}（{type(e).__name__}）", next="确认原仓库可以访问后重试") from e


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
        if not ancestor(g.repo(project), c, main_ref):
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
        inside = set(_look(g.repo(project), "rev-list", f"{item.base_commit}..{item.commit}").splitlines())
        lines = _look(g.repo(project), "rev-list", "--first-parent", "--parents", f"{item.base_commit}..{item.commit}").splitlines()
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


# ---------- 合入结果的登记与核实 ----------

def _merging(item: Integration) -> bool:
    """写下了合入意图，但还没有登记结果。"""
    return item.status == "待合入" and bool(item.merged_by) and not item.merged_at


def _notes(item: Integration, todo: str | None = None, stuck: str | None = None) -> str | None:
    """error 依次写：没有验证的原因（一直保留）、合入后还没做完的事、合入结果为什么判断不了。"""
    m = re.match(rf"{UNVERIFIED}（[^）]*）", item.error or "")
    return "；".join(x for x in (m and m[0], todo, stuck and f"合入结果待核实：{stuck}"[:300]) if x) or None


def _todo(item: Integration) -> str | None:
    """合入之后还没做完的事，见 _plan_after。"""
    m = re.search(r"(?:^|；)(合入后待同步(?:并发布到 [^；]+)?)", item.error or "")
    return m[1] if m else None


def _plan_after(target: str | None, explicit: str | None) -> str:
    if not target:
        return "合入后待同步"
    return "合入后待同步并发布到 " + (f"指定环境 {explicit}" if explicit else "主题目标环境")


@contextmanager
def _git_slot(project: str, seconds: float):
    """快进时由 Git 进程继承的文件锁，给出是否拿到。服务被强杀后 Git 仍持有它，拿到了才说明快进已经停下，主线位置不会再变。"""
    path = DATA / "integrations" / f"merge-{project}.lock"
    path.parent.mkdir(parents=True, exist_ok=True)
    end = time.monotonic() + seconds
    with path.open("a") as f:
        while True:
            try:
                fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() >= end:
                    yield None
                    return
                time.sleep(0.1)
        yield f.fileno()


def _land(s: Session, item: Integration, branch: str, inside: list[Task], actor: Actor | None) -> None:
    """登记已合入：集成状态、任务交付和日志在同一事务里。"""
    item.status, item.merged_at, item.updated_at, item.error = "已合入", now(), now(), _notes(item, _todo(item))
    for t in inside:
        t.delivery = {**t.delivery, "merged": True}
    storage_schedule.enqueue(s, item, inside)
    note = f"，{_notes(item)}" if _notes(item) else ""
    if actor:
        log(s, item.project, f"INT-{item.n}（{item.topic}）已 fast-forward 合入原仓库 {branch} → {item.commit[:7]}{note}",
            category="管理", source=actor.source, actor=actor.label)
    else:
        log(s, item.project, f"INT-{item.n}（{item.topic}）合入时中断，核实原仓库 {branch} 已包含 {item.commit[:7]}，补记为已合入，发起者 {item.merged_by}{note}",
            category="管理")


def _reconcile(s: Session, item: Integration, actor: Actor | None = None) -> tuple[str, str]:
    """正常登记与恢复只认原仓库。确认 Git 已结束，并在登记前读完全部证据。"""
    p = s.get(Project, item.project)
    src, base, sha = Path(p.path), item.base_commit, item.commit
    try:
        if actor is None:  # 正常路径已持有 Git 锁，重启后可能仍有上次的 Git 子进程
            with _git_slot(p.id, LOOK_S) as fd:
                if fd is None:
                    raise Refused("上次合入的 Git 进程还没有结束")
        main = _look(src, "rev-parse", "--verify", f"refs/heads/{p.branch}^{{commit}}")
        if main == base:
            state, why = ABSENT, ""
        elif ancestor(src, sha, main):
            tasks = s.scalars(select(Task).where(Task.id.in_(item.tasks)))
            inside = [t for t in tasks if t.delivery and ancestor(src, t.delivery["commit"], main)]
            state, why = LANDED, ""
        else:
            state, why = MOVED, f"主线 {p.branch} 现在是 {main[:7]}，既不是合入前的 {base[:7]}，也不包含 {sha[:7]}"
    except Refused as e:
        state, why = UNKNOWN, e.message
    if state == LANDED:
        _land(s, item, p.branch, inside, actor)
    elif state == ABSENT:
        item.merged_by, item.error, item.updated_at = None, _notes(item), now()
        log(s, item.project, f"INT-{item.n}（{item.topic}）没有合入，原仓库 {p.branch} 仍是 {item.base_commit[:7]}", category="管理")
    elif (stuck := _notes(item, _todo(item), why)) != item.error:  # 原因没变就不重复记录
        item.error, item.updated_at = stuck, now()
        log(s, item.project, f"INT-{item.n}（{item.topic}）合入结果待核实：{why}", category="管理", actor="门禁")
    return state, why


def _recover(s: Session, item: Integration) -> None:
    """收尾中断留下的记录。调用方须确认此刻没有线程在合并这个主题。"""
    if _merging(item):
        _reconcile(s, item)
    elif item.status == "合并中":
        _fail(s, item, "合入失败", "上次合并中途中断，请重新集成")
    elif item.status == "验证中":
        run = s.get(Run, item.run) if item.run else None
        if run and run.status == "通过":
            settle_integration(s, run.n, True, [])
        elif not run or run.status != "运行中":
            _fail(s, item, "验证失败", "集成验证已取消" if run and run.status == "已取消" else "集成验证没有正常结束")


def recover_interrupted() -> None:
    """服务启动时调用，此时还没有请求进来。"""
    with read() as s:
        todo = list(s.scalars(select(Integration.n).where(Integration.status.in_(ACTIVE_INT))))
    for n in todo:
        try:
            with tx(bounded=True) as s:
                _recover(s, s.get(Integration, n))
        except Exception as e:  # 一条记录收不了尾，不能让服务起不来。状态没变，下次合入、集成或重启时再试
            with tx(bounded=True) as s:
                log(s, s.get(Integration, n).project, f"INT-{n} 收尾没有成功：{type(e).__name__}", category="系统")


def settle_integration(s: Session, run_n: int, ok: bool, failures: list[dict]) -> None:
    """集成交叉验证 RUN 结束时推进 INT 状态：通过 → 待合入；失败 → 验证失败。"""
    item = s.scalar(select(Integration).where(Integration.run == run_n).order_by(Integration.n.desc()))
    if not item or item.status != "验证中":
        return
    if ok:
        item.status = "待合入"
        item.error = _notes(item)
        log(s, item.project, f"INT-{item.n}（{item.topic}）分支合并与交叉验证通过，待确认合入主线",
            category="管理", actor="流水线")
    else:
        item.status = "验证失败"
        first = failures[-1] if failures else {}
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
        if ancestor(g.repo(project), base_sha, only):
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


@contextmanager
def _exclusive(topic: str):
    """每个 (项目, 主题) 一把锁，集成与合入不能同时进行。耗时的 Git 拉取都在拿锁之前做。"""
    with read() as s:
        tp = get(s, Topic, topic, "需求主题")
        lock = _locks.setdefault((tp.project, tp.id), threading.Lock())
    if not lock.acquire(timeout=LOCK_WAIT_S):
        raise Refused(f"{topic} 正在集成或合入，等了 {LOCK_WAIT_S} 秒还没有结束，这次什么都没做", next=f"看进度：ap topic show {topic}，结束后重试")
    try:
        yield
    finally:
        lock.release()


@command
def topic_integrate(actor: Actor, topic: str, skip_verify: bool = False, reason: str = "") -> dict:
    """阶段 3（Merge Train）：合并 Topic 下全部已关闭任务分支并运行交叉验证，通过后进入待合入闸门。"""
    require_manager(actor)
    if skip_verify and not reason.strip():
        raise Refused("跳过集成验证须写明原因", next=f"ap topic integrate {topic} --skip-verify --reason …")
    skip_reason = redact(reason.strip())[:300].replace("）", ")").replace("；", ",") if skip_verify else ""
    for _ in range(3):
        with read() as s:
            tp = get(s, Topic, topic, "需求主题")
            pid = tp.project
            trusted_config(get(s, Project, pid, "项目"))
            if missing := _topic_gate_issues(list(s.scalars(select(Task).where(Task.topic == tp.id)))):
                raise Refused(f"{tp.id} 尚未达到集成条件", missing)
        dp.sync(pid)
        with _exclusive(topic):
            if res := _integrate(actor, topic, skip_reason):
                return res
    raise Refused("主线或主题任务持续变化，没有开始集成", next=f"稍后重试：ap topic integrate {topic}")


def _integrate(actor: Actor, topic: str, skip_reason: str) -> dict | None:
    """副本已同步。计算期间主题任务或主线变化时返回 None，由调用方重新同步、重算。"""
    with read() as s:
        tp = get(s, Topic, topic, "需求主题")
        p = get(s, Project, tp.project, "项目")
        cfg = trusted_config(p)
        branch, pid, src = p.branch, p.id, Path(p.path)
        scoped = list(s.scalars(select(Task).where(Task.topic == tp.id, Task.status != "cancelled")))
        missing = _topic_gate_issues(scoped)
        if missing:
            raise Refused(f"{tp.id} 尚未达到集成条件", missing)
        s.expunge_all()
    target = _resolve_target_env(cfg, tp) if not tp.target_env or tp.target_env in (cfg.get("environments") or {}) else None
    main_ref = f"origin/{branch}"
    base_sha = g.git(g.repo(pid), "rev-parse", "--verify", f"{main_ref}^{{commit}}")
    todo = _unmerged_closed_tasks(pid, base_sha, scoped)
    todo_ids, t_now = [t.id for t in todo], now()
    included = {t.id for t in scoped if t.delivery and t.delivery.get("commit") and t.delivery.get("files")
                and t.id not in todo_ids and ancestor(src, t.delivery["commit"], base_sha)}

    def deliveries(tasks):
        return {t.id: (t.status, t.delivery, t.depends_on) for t in tasks}

    with tx(bounded=True) as s:
        current = list(s.scalars(select(Task).where(Task.topic == topic, Task.status != "cancelled")))
        if deliveries(current) != deliveries(scoped) or _topic_gate_issues(current):
            return None
        if _look(src, "rev-parse", "--verify", f"refs/heads/{branch}^{{commit}}") != base_sha:
            return None
        same = None
        for old in s.scalars(select(Integration).where(Integration.topic == tp.id, Integration.status.in_(ACTIVE_INT)).order_by(Integration.n.desc())):
            if _merging(old):
                state, why = _reconcile(s, old)
                if state == UNKNOWN:
                    raise Refused(f"INT-{old.n} 上次合入的结果还不能确定，没有重新集成", [why], "处理后重试")
                if state == MOVED:  # 主线已经走到别处，这次集成作废
                    old.status, old.error = "合入失败", _notes(old, stuck=why)
            else:
                _recover(s, old)
            if old.status not in ACTIVE_INT:
                continue
            prior = s.get(Run, old.run) if old.run else None
            prior_steps = vs.steps_for(s, prior.n) if prior else []
            stable = prior and vs.fresh(s, prior, prior_steps, passed=prior.status != "运行中")
            if stable and cfg.get("services"):
                stable = prior_steps[0].spec["verification"].get("targetEnvironment") == target
            if not same and old.base_commit == base_sha and not _drift(pid, old, todo) and (skip_reason or stable and not _notes(old)):
                same = old  # 基线、任务和提交都没变，直接用它
            else:
                old.status, old.updated_at = "已取消", t_now
        if same:
            return {"integration": f"INT-{same.n}", "topic": tp.id, "status": same.status,
                    "commit": same.commit[:7] if same.commit else None,
                    "run": f"RUN-{same.run}" if same.run else None, "existing": True, "warning": _notes(same)}
        last = _latest(s, topic)
        if last and last.status == "已合入" and _todo(last):  # 合入后的同步或发布还没做完，不能被新记录盖住
            return {"integration": f"INT-{last.n}", "topic": tp.id, "status": "已合入", "commit": last.commit[:7], "existing": True,
                    "next": f"{_todo(last)}：ap topic merge {tp.id}"}
        for t in current:
            if t.id in included and not t.delivery.get("merged"):
                t.delivery = {**t.delivery, "merged": True}
        if not todo:
            item = Integration(project=pid, topic=tp.id, base_commit=base_sha, commit=base_sha,
                               tasks=[t.id for t in scoped], branches=[], status="已合入", conflicts=[],
                               merged_by="主线已包含", merged_at=t_now, created_at=t_now, updated_at=t_now)
            s.add(item); s.flush()  # noqa: E702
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
        return _merge_and_verify(actor, cfg, pid, tp.id, int_n, base_sha, todo, skip_reason, target)
    except WriteTimeout:
        raise  # 下一次拿到主题锁时会收尾“合并中”的记录
    except Exception as e:  # 不论哪一步出错都要收尾，否则主题会一直停在“合并中”
        why = f"{type(e).__name__}：{getattr(e, 'message', e)}"
        with tx(bounded=True) as s:
            item = s.get(Integration, int_n)
            run = s.get(Run, item.run) if item.run else None
            if run and run.status == "运行中":
                pl.settle(s, run, "失败")
            _fail(s, item, "合入失败", why)
        bump()
        return {"integration": f"INT-{int_n}", "topic": tp.id, "status": "合入失败", "error": why[:400], "next": f"ap topic integrate {tp.id}"}


def _merge_and_verify(actor: Actor, cfg: dict, pid: str, topic: str, int_n: int, base_sha: str, todo: list[Task], skip_reason: str, target: str | None) -> dict:
    int_sha, conflicts, err = _merge_in_worktree(pid, int_n, topic, base_sha, todo)
    if not int_sha:
        if not conflicts:  # Git 本身失败，不是内容冲突
            raise Refused(err or "合并失败")
        with tx(bounded=True) as s:
            item = s.get(Integration, int_n)
            item.status, item.conflicts, item.error, item.updated_at = "合并冲突", conflicts, err, now()
            log(s, pid, f"INT-{int_n}（{topic}）合并冲突（{len(conflicts)} 个文件）：{'、'.join(conflicts[:3])}", category="管理", actor="流水线")
        bump()
        return {"integration": f"INT-{int_n}", "topic": topic, "status": "合并冲突", "conflicts": conflicts, "error": err}

    # 检查是否可复用已通过验证（仅当单分支快进且提交/测试均已绿灯）或发起 DBOS 集成交叉验证
    changed = g.changed_between(pid, base_sha, int_sha)
    max_risk = "high" if any(t.risk == "high" for t in todo) else ("medium" if any(t.risk == "medium" for t in todo) else "low")
    prof_name, picked, reason = pl.select_profile(cfg, max_risk, changed)
    guarded = pl.guard_runtime(cfg, pid, base_sha, int_sha, picked)
    verify_steps, builds = precheck.checks(pid, cfg, None if skip_reason else target, base_sha, int_sha, guarded)
    if [x["name"] for x in verify_steps] != [x["name"] for x in picked]:
        prof_name, reason = "default", "集成范围与目标环境要求补齐检查"
    verify_steps = vs.selection(pid, cfg, base_sha, int_sha, verify_steps)
    tests_h = g.tests_hash(pid, cfg, int_sha) or ""
    todo_ids = [t.id for t in todo]

    with tx(bounded=True) as s:
        item = s.get(Integration, int_n)
        p = s.get(Project, pid)
        item.commit, item.updated_at = int_sha, now()
        if trusted_config(p) != cfg:
            raise Refused("计算集成计划时项目配置已变化，请重新集成")
        if skip_reason or not tests_h:
            item.error = f"{UNVERIFIED}（跳过集成验证：{skip_reason}）" if skip_reason else f"{UNVERIFIED}（项目没有测试代码）"
        if not builds and (skip_reason or not tests_h):
            item.status = "待合入"
            log(s, pid, f"INT-{int_n}（{topic}）集成提交 {int_sha[:7]} 就绪（{item.error}，待确认合入主线）",
                category="管理", source=actor.source, actor=actor.label)
            res = {"integration": f"INT-{int_n}", "topic": topic, "status": "待合入", "commit": int_sha[:7],
                   "tasks": todo_ids, "warning": item.error, "next": f"确认合入原仓库主线并触发部署：ap topic merge {topic}"}
        else:
            selected = [{**x, "reuse": True} for x in verify_steps] if len(todo) == 1 else verify_steps
            selected = selected if tests_h else []
            steps = pl.plan(cfg, selected, base=base_sha)
            steps[0]["tests"] = cfg["tests"] if tests_h else "project"
            steps[-1:-1] = builds
            run = Run(project=pid, task=None, release=None, phase="集成", commit=int_sha, tests_hash=tests_h,
                      config_hash=pl.profile_hash(config_hash(p), cfg, selected), trial=False, trigger=f"{actor.label}（{topic} 集成）",
                      status="运行中", started_at=now(), failures=[])
            s.add(run)
            s.flush()
            previous = s.scalar(select(Integration).where(Integration.topic == topic, Integration.n < int_n)
                                .order_by(Integration.n.desc()).limit(1))
            first = s.scalar(select(Integration.base_commit).where(Integration.topic == topic).order_by(Integration.n).limit(1))
            vs.freeze(run, steps, cfg, base=base_sha, phase="integration", purpose="integration",
                      risk=max_risk, profile=prof_name, reason=reason, integration=f"INT-{int_n}",
                      history={"initialBase": first or base_sha, "previousBase": previous.base_commit if previous else None,
                               "previousIntegration": f"INT-{previous.n}" if previous else None, "targetMain": base_sha,
                               "targetEnvironment": target})
            vs.refuse_unknown(s, run, steps)
            s.add_all(Step(run=run.n, i=i, name=x["name"], spec=x, state="pending", attempts=0) for i, x in enumerate(steps))
            item.run, item.status = run.n, "验证中"
            detail = item.error or prof_name
            log(s, pid, f"INT-{int_n}（{topic}）已合并 {len(todo_ids)} 个分支 → {int_sha[:7]}，启动交叉验证 RUN-{run.n}（{detail}）",
                category="管理", source=actor.source, actor=actor.label)
            res = {"integration": f"INT-{int_n}", "topic": topic, "status": "验证中", "commit": int_sha[:7],
                   "tasks": todo_ids, "run": f"RUN-{run.n}", "profile": prof_name, "next": f"ap run RUN-{run.n} --wait"}
    bump()
    if res["status"] == "验证中":
        queue_limits.wake()
    return res


@command
def topic_merge(actor: Actor, topic: str, auto_deploy: bool = True, env: str | None = None) -> dict:
    """锁外只拉取对象。锁内核实上次结果、判断本次合入，锁外按集成编号续办。"""
    with read() as s:
        tp = get(s, Topic, topic, "需求主题")
        item = _latest(s, topic)
        if not item:
            raise Refused(f"{topic} 还没有集成记录", next=f"先运行：ap topic integrate {topic}")
        require_active(s.get(Project, tp.project))
        n, src, pid = item.n, Path(s.get(Project, tp.project).path), tp.project
        pending, fetch = _merging(item), item.status == "待合入"
    if pending:  # 恢复不依赖平台副本。只有确认上次没有合入才需要拉取
        with _exclusive(topic):
            fetch = _settle_first(topic, n) == "待合入"
    try:
        sha = _fetch(src, pid, topic, n) if fetch else None
    except (OSError, subprocess.TimeoutExpired) as e:
        raise Refused(f"拉取集成提交失败：{type(e).__name__}") from e
    with _exclusive(topic):
        status = _settle_first(topic, n)
        merged = {} if status == LANDED else _fast_forward(actor, topic, pid, n, sha, auto_deploy, env)
        after = _after.setdefault(n, threading.Lock())
        mine = after.acquire(blocking=False)
    try:
        return _continue(actor, topic, n, merged, mine, auto_deploy, env)
    finally:
        if mine:
            after.release()


def _latest(s: Session, topic: str) -> Integration | None:
    return s.scalar(select(Integration).where(Integration.topic == topic).order_by(Integration.n.desc()))


def _current(s: Session, topic: str, n: int) -> Integration:
    item = _latest(s, topic)
    if not item or item.n != n:
        raise Refused(f"{topic} 的最新集成已经变化，不能继续处理 INT-{n}", next=f"查看最新集成：ap topic show {topic}")
    return item


def _settle_first(topic: str, n: int) -> str:
    """已持有主题锁，先单独提交中断的结算，不能被后续拒绝回滚。"""
    with tx(bounded=True) as s:
        item = _current(s, topic, n)
        if not _merging(item):
            return item.status
        state, why = _reconcile(s, item)
        status = item.status
    bump()
    if state in (MOVED, UNKNOWN):
        raise Refused(f"INT-{n} 上次合入的结果待核实", [why],
                      f"核对原仓库主线后重新集成：ap topic integrate {topic}" if state == MOVED else f"处理后重试：ap topic merge {topic}")
    return status


def _fetch(src: Path, pid: str, topic: str, n: int) -> str:
    """用本次拉取的临时引用读出实际提交，避开并发 fetch 改写 FETCH_HEAD。"""
    ref = f"refs/gatehelm/fetch/{uuid4().hex}"
    g.git(src, "fetch", "--quiet", "--no-tags", str(g.repo(pid)), f"refs/heads/ap-int/{topic}-{n}:{ref}")
    try:
        return _look(src, "rev-parse", "--verify", f"{ref}^{{commit}}")
    finally:
        g.git(src, "update-ref", "-d", ref)


def _check_source(src: Path, branch: str, base_sha: str, topic: str) -> None:
    cur_branch = _look(src, "rev-parse", "--abbrev-ref", "HEAD")
    if cur_branch != branch:
        raise Refused(f"原仓库当前在分支 {cur_branch}，而非主线 {branch}", next=f"请在原仓库切回 {branch} 后再合入")
    src_head = _look(src, "rev-parse", "HEAD")
    if src_head != base_sha:
        raise Refused(f"原仓库 {branch} 已前进（现 {src_head[:7]}，集成基于 {base_sha[:7]}），请重新集成验证", next=f"ap topic integrate {topic}")
    if dirty := _look(src, "status", "--porcelain", "--untracked-files=normal"):
        raise Refused("原仓库存在未提交改动，拒绝覆盖写入主线", dirty.splitlines()[:5], "请先在原仓库提交或暂存未保存改动后再合入")


def _fast_forward(actor: Actor, topic: str, pid: str, n: int, sha: str | None, auto_deploy: bool, env: str | None) -> dict:
    with hold_writes(), _git_slot(pid, LOOK_S) as fd:
        if fd is None:
            raise Refused("上次合入的 Git 进程还没有结束，没有开始合入", next=f"稍后重试：ap topic merge {topic}")
        with tx(bounded=True) as s:
            item = _current(s, topic, n)
            if item.status != "待合入" or _merging(item):
                raise Refused(f"INT-{n} 当前是「{item.status}」，只有「待合入」状态才能写入原仓库主线", next=f"ap topic integrate {topic}")
            if not sha or item.commit != sha:
                raise Refused(f"拉取的提交和 INT-{n} 不一致，没有合入", next=f"ap topic integrate {topic}")
            tp, p = get(s, Topic, topic, "需求主题"), get(s, Project, item.project, "项目")
            require_active(p)
            src, branch, cfg = Path(p.path), p.branch, trusted_config(p)
            target = _resolve_target_env(cfg, tp, env) if auto_deploy and tp.auto_deploy else None
            run = s.get(Run, item.run) if item.run else None
            skipped = not item.run and _notes(item)  # GH-41 明确标注的未验证提交仍受生产门禁约束
            if not skipped and (not run or run.project != pid or run.trial or run.commit != sha
                                or not vs.fresh(s, run, vs.steps_for(s, run.n))):
                raise Refused(f"INT-{n} 缺少当前提交通过的集成验证", next=f"ap topic integrate {topic}")
            if not skipped and target and cfg.get("services") and s.get(Step, (run.n, 0)).spec["verification"].get("targetEnvironment") != target:
                raise Refused(f"目标环境 {target} 与已验证环境不同，请重新集成")
            scoped = list(s.scalars(select(Task).where(Task.topic == topic, Task.status != "cancelled")))
            if stale := _topic_gate_issues(scoped) or _drift(p.id, item, _unmerged_closed_tasks(p.id, item.base_commit, scoped)):
                raise Refused(f"INT-{n} 集成之后主题有变化，请重新集成", stale, f"ap topic integrate {topic}")
            _check_source(src, branch, item.base_commit, topic)
            item.merged_by, item.updated_at, item.error = actor.label, now(), _notes(item, _plan_after(target, env))
            warning = _notes(item)
        error = ""
        try:
            ff = _git_raw(src, "-c", "gc.auto=0", "-c", "maintenance.auto=false", "-c", "core.fsmonitor=false",
                          "merge", "--ff-only", "--no-overwrite-ignore", sha, timeout=FF_S, pass_fds=(fd,))
            error = ff.stderr.strip()[-200:]
        except (OSError, subprocess.TimeoutExpired, UnicodeError) as e:
            error = type(e).__name__
        try:  # Git 可能在超时之前已经快进，正常与异常路径都以原仓库的实际位置结算
            with tx(bounded=True) as s:
                state, why = _reconcile(s, s.get(Integration, n), actor)
        except Exception as e:
            state, why = UNKNOWN, f"登记结果失败（{type(e).__name__}）"
    bump()
    if state == ABSENT:
        raise Refused(f"无法 fast-forward 合入原仓库 {branch}：{error}，主线没有变化")
    if state != LANDED:
        raise Refused(f"INT-{n} 的合入结果待核实", [why], f"处理后重试：ap topic merge {topic}")
    return {"integration": f"INT-{n}", "topic": topic, "status": LANDED, "commit": sha[:7], "branch": branch,
            **({"warning": warning} if warning else {})}


def _continue(actor: Actor, topic: str, n: int, merged: dict, mine: bool, auto_deploy: bool, env: str | None) -> dict:
    with read() as s:
        item = _current(s, topic, n)
        if item.status != LANDED:
            raise Refused(f"INT-{n} 当前是「{item.status}」，不能续办")
        result = merged or {"integration": f"INT-{n}", "topic": topic, "status": LANDED, "commit": item.commit[:7],
                            "release": f"REL-{item.release}" if item.release else None, "existing": True}
        if not mine or not (todo := _todo(item)):
            return result
        pid, sha = item.project, item.commit
    try:
        dp.sync(pid)
        rel, skipped, policy = _publish(actor, topic, n, pid, sha, todo, auto_deploy, env)
        with tx(bounded=True) as s:
            row = _current(s, topic, n)
            row.error, row.updated_at = _notes(row), now()
            if rel:
                row.release = number(rel["release"], "REL")
                log(s, pid, f"{topic} 合入后已自动触发 {rel['release']}（{rel['version']} · {policy}）", category="管理", actor="流水线")
                result.update(release=rel["release"], version=rel["version"], policy=policy, approver=rel.get("approver"))
            elif skipped:
                log(s, pid, f"{topic} 已合入主线，未自动启动部署：{skipped[:200]}", category="管理", actor="门禁")
                result.update(releaseSkipped=skipped)
    except Exception as e:
        why = str(getattr(e, "message", None) or type(e).__name__)[:200]
        result.update(followUpFailed=why, next=f"合入已完成，接着做剩下的：ap topic merge {topic}")
    bump()
    return result


def _publish(actor: Actor, topic: str, n: int, pid: str, sha: str, todo: str, auto_deploy: bool, env: str | None):
    """同步后重读设置。发布和集成编号一起落库，重启后不会再发一次。"""
    def target(s):
        tp = get(s, Topic, topic, "需求主题")
        if not auto_deploy or not tp.auto_deploy or "并发布到 " not in todo:
            return None
        explicit = todo.partition("并发布到 指定环境 ")[2]
        return _resolve_target_env(trusted_config(s.get(Project, pid)), tp, env or explicit)

    with read() as s:
        item = _current(s, topic, n)
        if item.release:
            old = s.get(Release, item.release)
            return {"release": f"REL-{old.n}", "version": old.version, "approver": "主会话"}, None, "上次已发起"
        dest = target(s)
    if not dest:
        return None, None, None
    x = dp.inspect(pid, dest, sha, [])
    hold = []
    if hit := in_window(x["windows"], f"{datetime.now():%H:%M}"):
        hold.append(f"命中避让窗口 {hit}")

    def confirm(s):
        item = _current(s, topic, n)
        if not (current := target(s)):
            raise dp.ReleaseBlocked("主题已关闭自动部署或没有目标环境")
        if current != dest or s.get(Project, pid).config != x["text"]:
            raise Refused("自动部署设置已经变化，请重新确认")
        return item

    try:
        rel = dp.release_inspected(actor, pid, dest, x, f"Topic {topic} 集成合入自动触发", True, topic, hold, before_release=confirm)
    except dp.ReleaseBlocked as e:
        return None, f"{e.message}{'：' + '；'.join(e.missing) if e.missing else ''}", None
    return rel, None, f"主会话核对（{'、'.join(rel['gate'])}）" if rel.get("gate") else "纯代码自动部署（CD）"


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
    except WriteTimeout as e:
        return {"error": e.message}
    except Refused as e:
        with tx(bounded=True) as s:
            log(s, tp.project, f"{topic_id} 自动集成未启动：{e.message[:160]}", category="系统", actor="流水线")
        bump()
        return {"error": e.message}
