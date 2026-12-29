"""按需重建主题墙钟时间线和互斥的任务用时。只有启动记录会写库。"""
import json
import logging
import re
import subprocess
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from functools import lru_cache
from pathlib import Path

from sqlalchemy import func, select

from . import rework_report
from .config import APP_VERSION, Refused, parse_config, pkg_root
from .core import CLOSED, get, review_gap
from .db import Dispatch, Event, Grant, Integration, Project, Release, Run, Step, Task, Topic, log, now, read, tx
from .deploy_gates import ancestor
from .outcome import HANDOFF_OUTCOME

INTEGRATED = "集成通过"  # 历史主题的耗时统计
START = "平台启动 "
PARTS = ("test", "queue", "review", "rework", "development", "userWait", "mergeWait", "handoff")
ACTIVE = ("development", "rework", "review", "test")
FAILED = ("合并冲突", "验证失败", "合入失败")


def record_startup():
    """源码目录与数据目录可能不同。Git 和事件库都不是启动的前置条件。"""
    info = {"version": APP_VERSION}
    try:
        if (pkg_root / ".git").exists():
            info["commit"] = subprocess.check_output(
                ["git", "-C", str(pkg_root), "rev-parse", "--verify", "HEAD"],
                text=True, stderr=subprocess.DEVNULL, timeout=2).strip()
    except (OSError, subprocess.SubprocessError, UnicodeError):
        pass
    try:
        with tx(bounded=True) as s:
            log(s, "_platform", START + json.dumps(info, separators=(",", ":")), category="系统")
    except Exception:
        logging.getLogger(__name__).warning("未能记录平台启动事件", exc_info=True)


@dataclass
class History:
    task: Task
    dispatches: list[Dispatch] = field(default_factory=list)
    runs: list[tuple[Run, int | None]] = field(default_factory=list)
    closed: int | None = None
    accepted: dict[int, int] = field(default_factory=dict)

    @property
    def start(self):
        return self.dispatches[0].started_at if self.dispatches else None

    def event(self, text, at):
        if text.startswith("验收通过，任务已关闭"):
            self.closed = at
        elif text.startswith(("退回返修", "审查要求返修", "恢复任务 ", "取消任务 ")):
            self.closed = None
            self.accepted.clear()
        elif match := re.match(r"验收标准 (\d+) 通过，证据 ", text):
            self.accepted.setdefault(int(match[1]), at)

    def close_gate(self):
        """高风险任务证据齐备后到关闭的等待时间沿用 userWait 字段。"""
        t = self.task
        if t.risk != "high" or t.status not in (*CLOSED, "accept") or not t.verified or not t.criteria:
            return None
        if (not t.delivery or not t.delivery.get("commit") or t.verified.get("commit") != t.delivery["commit"]
                or not t.test_review or t.test_review.get("commit") != t.delivery["commit"]
                or t.test_review.get("hash") != t.verified.get("hash")
                or any(c.get("state") != "pass" or not c.get("evidence") or i not in self.accepted
                       for i, c in enumerate(t.criteria, 1))
                or any(f.get("blocking") and not f.get("resolution") for f in t.findings)
                or any(not d.outcome or (d.tokens is None and not d.tokens_missing) for d in self.dispatches)):
            return None
        if review_gap(self.dispatches, t):
            return None
        # 人工验收可以早于正式验证。复用旧运行也只取首次满足当前提交的时间。
        verified = min((r.finished_at for r, _ in self.runs if r.finished_at and not r.trial and r.status == "通过"
                        and r.commit == t.delivery["commit"] and r.tests_hash == t.verified.get("hash")), default=None)
        if verified is None:
            return None
        return max(verified, max(self.accepted.values()), max(d.finished_at or d.last_beat for d in self.dispatches))


def _user_wait(start, end, grants, *, integration=None, verified=True):
    """兼容历史记录的扣减规则。新记录表示等主会话关闭或合入，不能解读为等用户。"""
    cursor = start
    for g in grants:
        if not verified and INTEGRATED in g.conditions:
            continue
        until = min(g.expires_at, g.revoked_at or end, g.void_at or end, end)
        if integration and any(u.get("for") == integration for u in g.uses):
            until = end
        elif len(g.uses) >= g.times and (integration or g.uses[-1]["at"] < start):
            until = min(until, g.uses[-1]["at"])
        if until <= max(cursor, g.created_at):
            continue
        if g.created_at > cursor:
            yield "userWait", cursor, g.created_at, False
        cursor = until
    if cursor < end:
        yield "userWait", cursor, end, False


def _partition(start, end, spans):
    """半开区间扫线。同类并发只算一次，试跑是胜出环节的子集。"""
    changes = defaultdict(Counter)
    for key, left, right, trial in spans:
        left, right = max(start, left), min(end, right)
        if left < right:
            changes[left][key, trial] += 1
            changes[right][key, trial] -= 1
    parts, trials = dict.fromkeys(PARTS, 0), {"test": 0, "queue": 0}
    active = Counter()
    previous = start
    for at in sorted({*changes, end}):
        key = next((k for k in PARTS if active[k, False] or active[k, True]), "handoff")
        parts[key] += at - previous
        if active[key, True]:
            trials[key] += at - previous
        active.update(changes[at])
        previous = at
    return parts, trials


def _metrics(parts):
    total = sum(parts.values())
    return {"totalMs": total, "partsMs": parts,
            "shares": {k: round(v / total, 6) if total else None for k, v in parts.items()},
            "flowEfficiency": round(sum(parts[k] for k in ACTIVE) / total, 6) if total else None,
            "bottleneck": max(parts, key=parts.get) if total else None}


def _task(h, end, batch, grants, merge_wait, *, since=0):
    spans = []
    for d in h.dispatches:
        stop = d.finished_at or (end if d.state == "running" and not d.problem else d.last_beat)
        key = "handoff" if d.outcome == HANDOFF_OUTCOME else {"审查": "review", "返修": "rework"}.get(d.kind, "development")
        spans.append((key, d.started_at, stop, False))
    for run, first in h.runs:
        stop = run.finished_at or (end if run.status == "运行中" else first or run.started_at)
        spans.append(("queue", run.started_at, first if first is not None else stop, run.trial))
        if first is not None:
            spans.append(("test", first, stop, run.trial))
    if h.closed is not None:
        spans.append(("mergeWait", h.closed, end, False))
    if (gate := h.close_gate()) is not None:
        spans.extend(_user_wait(gate, h.closed or end, grants))
    spans.extend(merge_wait)
    start = min(end, max(since, h.start)) if h.start is not None else end
    parts, trials = _partition(start, end, spans)
    return {"task": h.task.id, "status": h.task.status, "batch": batch, "startedAt": h.start,
            "closedAt": h.closed, "endAt": end, **_metrics(parts), "trialMs": trials}


def _histories(s, tasks):
    histories = {t.id: History(t) for t in tasks}
    ids = list(histories)
    for d in s.scalars(select(Dispatch).where(Dispatch.task.in_(ids)).order_by(Dispatch.started_at, Dispatch.n)):
        if d.outcome != "未启动":
            histories[d.task].dispatches.append(d)
    for r, first in s.execute(select(Run, func.min(Step.started_at)).outerjoin(Step, Step.run == Run.n)
                              .where(Run.task.in_(ids), Run.phase.is_(None)).group_by(Run.n)):
        histories[r.task].runs.append((r, first))
    events = select(Event.task, Event.text, Event.time).where(
        Event.task.in_(ids), Event.category.in_(("任务", "管理"))).order_by(Event.seq)
    for tid, text, at in s.execute(events):
        histories[tid].event(text, at)
    for h in histories.values():
        if h.task.status not in CLOSED:
            h.closed = None
    return histories


def report_times(s, tasks, since, end):
    """本期有活动的任务，截取首派到关闭之间与汇报期重叠的部分。"""
    histories = _histories(s, tasks)
    grants = defaultdict(list)
    for g in s.scalars(select(Grant).where(Grant.target.in_(histories), Grant.action == "close").order_by(Grant.created_at)):
        grants[g.target].append(g)
    return [_task(h, min(end, h.closed or end), None, grants[tid], [], since=since)
            for tid, h in histories.items() if h.start is not None and (h.closed or end) >= since]


def _ready_times(s, project, items):
    ready = {}
    events = select(Event.text, Event.time).where(Event.project == project, Event.task.is_(None),
                                                  Event.category == "管理", Event.text.like("INT-%"))
    for text, at in s.execute(events):
        if m := re.match(r"INT-(\d+)（[^）]+）(?:分支合并与交叉验证通过|集成提交 \S+ 就绪)", text):
            ready[int(m[1])] = at
    runs = dict(s.execute(select(Run.n, Run.finished_at).where(
        Run.n.in_([x.run for x in items if x.run]), Run.status == "通过")).all())
    for x in items:
        if x.status in ("待合入", "已合入") and x.n not in ready:
            # 复用的正式运行可能早于集成。合入后 updated_at 还会被发布回写。
            fallback = x.updated_at if not x.merged_at else x.created_at
            ready[x.n] = max(x.created_at, runs.get(x.run) or fallback)
    return ready, runs


def _starts(s, *, latest=False):
    rows = select(Event.time, Event.text).where(Event.project == "_platform", Event.category == "系统",
                                                 Event.text.startswith(START))
    rows = rows.order_by(Event.seq.desc()).limit(1) if latest else rows.order_by(Event.time, Event.seq)
    for at, text in s.execute(rows):
        try:
            info = json.loads(text[len(START):])
        except ValueError:
            info = {}
        # 没有提交的启动也划定记录边界，不能跳过它而沿用上一次运行的提交。
        yield at, info if isinstance(info, dict) and isinstance(info.get("commit"), str) else {}


def _is_platform(project):
    try:
        return Path(project.path).resolve() == pkg_root
    except (OSError, RuntimeError):
        return False


@lru_cache(maxsize=1)
def _history(root: Path, commit: str) -> frozenset[str]:
    """同一启动提交只遍历一次，失败不缓存。不得以当前工作目录的 HEAD 代替。"""
    output = subprocess.check_output(["git", "-C", str(root), "rev-list", commit, "--"],
                                     text=True, stderr=subprocess.DEVNULL, timeout=2)
    return frozenset(output.splitlines())


def local_tasks(s, projects: list[Project]) -> set[str]:
    """按任务首次实际合入的批次核对当前版本，包括随其他主题合入的任务。"""
    local = [p.id for p in projects if _is_platform(p)]
    if not local:
        return set()
    _, info = next(_starts(s, latest=True), (None, {}))
    commit = info.get("commit", "")
    if not re.fullmatch(r"[0-9a-f]{40}(?:[0-9a-f]{24})?", commit):
        return set()
    try:
        history = _history(pkg_root, commit)
    except (OSError, subprocess.SubprocessError, UnicodeError):
        return set()
    first = {}
    rows = select(Integration.tasks, Integration.commit).where(
        Integration.project.in_(local), Integration.merged_at.is_not(None),
        Integration.status == "已合入").order_by(Integration.merged_at, Integration.n)
    for tasks, sha in s.execute(rows):
        for tid in tasks:
            first.setdefault(tid, sha)
    return {tid for tid, sha in first.items() if sha in history}


def _effect(item, starts, releases, target):
    """返回生效依据和时间。没有可核实的历史启动时，时间线止于合入。"""
    if starts is not None:
        if item.merged_at is None:
            return {"mode": "startup", "status": "未合入"}
        if starts and item.merged_at < starts[0][0] and starts[0][1].get("commit") != item.commit:
            return {"mode": "startup", "status": "未记录"}
        for at, info in starts:
            if at < item.merged_at or not item.commit or not info.get("commit"):
                continue
            try:
                if info["commit"] == item.commit or ancestor(pkg_root, item.commit, info["commit"]):
                    return {"mode": "startup", "status": "已生效", "at": at, "version": info.get("version"),
                            "commit": info["commit"]}
            except Refused:
                continue
        return {"mode": "startup", "status": "未记录"}
    linked = next((r for r in releases if r.n == item.release), None)
    if not (target or item.release):
        return {"mode": "merge", "status": "已生效" if item.merged_at else "未合入", "at": item.merged_at}
    env = linked.env if linked else target
    for r in releases:
        if not item.merged_at or not r.deployed_at or r.deployed_at < item.merged_at or (env and r.env != env):
            continue
        if r.n == item.release or r.commit == item.commit or (item.tasks and set(item.tasks) <= set(r.tasks or [])):
            return {"mode": "release", "status": "已生效", "at": r.deployed_at, "release": f"REL-{r.n}", "env": r.env}
    return {"mode": "release", "status": "等待上线" if item.merged_at else "未合入", "env": env}


def _stages(start, end, first, closed, ready, merged, effect):
    stages = []
    cursor = start
    for key, at in (("dispatchWait", first), ("development", closed), ("integration", ready),
                    ("mergeWait", merged), ("effectWait", effect.get("at"))):
        if key == "effectWait" and (effect["mode"] == "merge" or effect["status"] == "未记录"):
            break
        stop = end if at is None else min(max(at, cursor), end)
        stages.append({"key": key, "startAt": cursor, "endAt": stop, "ms": stop - cursor})
        cursor = stop
        if at is None:
            break
    return stages


def _groups(topic, ids, items):
    """按首次真实合入分组。后续“主线已包含”记录不能再次结算同一任务。"""
    pending = set(ids)
    groups = []
    failures = [x for x in items if x.status in FAILED]
    for item in sorted(items, key=lambda x: (x.merged_at is None, x.merged_at, x.n)):
        if item.merged_at is None or not (members := pending.intersection(item.tasks)):
            continue
        groups.append((item, members))
        pending -= members
    if pending or not groups:
        current = next((x for x in reversed(items) if x.status in ("合并中", "验证中", "待合入")
                        and pending.intersection(x.tasks)), None)
        groups.append((current, pending))
    for item, members in groups:
        attempts = [f for f in failures if (not item or f.n < item.n) and
                    (members.intersection(f.tasks) or (not f.tasks and f.topic == topic))]
        failures = [f for f in failures if f not in attempts]
        yield item, sorted(members), len(attempts)


@dataclass
class Snapshot:
    topic: Topic
    project: Project
    as_of: int
    groups: list
    histories: dict[str, History]
    ready: dict
    passed: dict
    envs: dict
    grants: dict
    starts: list | None
    releases: list
    cancelled: list[str]
    rework_tasks: dict[str, dict] = field(default_factory=dict)
    rework_summary: dict = field(default_factory=dict)


def _snapshot(topic):
    with read() as s:
        # SQLite 默认不为 SELECT 开事务。固定一次 WAL 快照，不占平台写锁。
        s.connection().exec_driver_sql("BEGIN")
        tp = get(s, Topic, topic, "需求主题")
        as_of = now()
        p = get(s, Project, tp.project, "项目")
        tasks = list(s.scalars(select(Task).where(Task.topic == topic).order_by(Task.id)))
        ids = {t.id for t in tasks if t.status != "cancelled"}
        items = [x for x in s.scalars(select(Integration).where(Integration.project == p.id).order_by(Integration.n))
                 if x.topic == topic or ids.intersection(x.tasks)]
        groups = list(_groups(topic, ids, items))
        # 跨主题合入时，批次的关闭点取实际同批任务，占比只统计查询主题内的任务。
        peers = {tid for x, _, _ in groups if x for tid in x.tasks} - ids
        tasks.extend(s.scalars(select(Task).where(Task.id.in_(peers), Task.project == p.id, Task.topic.is_distinct_from(topic))))
        histories = _histories(s, [t for t in tasks if t.status != "cancelled"])
        ready, passed = _ready_times(s, p.id, items)
        targets = {topic, *(x.topic for x in items)}
        envs = dict(s.execute(select(Topic.id, Topic.target_env).where(Topic.id.in_(targets))).all())
        grants = defaultdict(list)
        for g in s.scalars(select(Grant).where(Grant.target.in_(targets | ids), Grant.action.in_(("close", "merge")))
                           .order_by(Grant.created_at)):
            grants[g.target].append(g)
        starts = list(_starts(s)) if _is_platform(p) else None
        releases = s.execute(select(Release.n, Release.env, Release.commit, Release.tasks, Release.deployed_at)
                             .where(Release.project == p.id).order_by(Release.deployed_at, Release.n)).all()
        rework_tasks, rework_summary = rework_report.timing_breakdown(s, [t for t in tasks if t.topic == topic and t.status != "cancelled"])
        s.expunge_all()
    cancelled = sorted(t.id for t in tasks if t.topic == topic and t.status == "cancelled")
    return Snapshot(tp, p, as_of, groups, histories, ready, passed, envs, grants, starts, releases, cancelled, rework_tasks, rework_summary)


def _batch(snap, index, group, cutoff, default_env, tasks):
    item, ids, failures = group
    owner = item.topic if item else snap.topic.id
    merged = item.merged_at if item else None
    task_end = merged or cutoff
    peers = set(ids).union(item.tasks if item else [])
    members = [snap.histories[k] for k in peers if k in snap.histories]
    first = min((h.start for h in members if h.start is not None), default=None)
    closed = max(h.closed for h in members) if members and all(h.closed is not None for h in members) else None
    gate = snap.ready.get(item.n) if item and closed is not None and set(ids) <= set(item.tasks) else None
    if gate is not None:
        gate = max(gate, closed)
    waits = []
    if gate is not None and item.merged_by != "主线已包含" and not (item.merged_by and not merged):
        waits = list(_user_wait(gate, task_end, snap.grants[owner], integration=f"INT-{item.n}", verified=item.run in snap.passed))
    for tid in ids:
        row = _task(snap.histories[tid], task_end, index, snap.grants[tid], waits)
        if rw := snap.rework_tasks.get(tid):
            row["reworkBreakdown"] = rw
        tasks.append(row)
    effect = (_effect(item, snap.starts, snap.releases, snap.envs.get(owner) or default_env) if item
              else {"mode": "pending", "status": "未合入"})
    end = effect.get("at") or (merged if effect["status"] == "未记录" else cutoff)
    return {"batch": index, "tasks": ids, "topic": owner, "integration": f"INT-{item.n}" if item else None,
            "failures": failures, "firstDispatchAt": first, "closedAt": closed, "readyAt": gate,
            "mergedAt": merged, "effect": effect, "endAt": max(end, task_end)}


def topic_timing(topic: str):
    snap = _snapshot(topic)
    tp = snap.topic
    try:
        environments = parse_config(snap.project.config or "").get("environments") or {}
    except Refused:
        environments = {}
    default_env = next((k for k, v in environments.items() if v.get("production")), next(iter(environments), None))
    cutoff = min(tp.updated_at, snap.as_of) if tp.status == "archived" and tp.updated_at else snap.as_of
    tasks = []
    batches = [_batch(snap, i, group, cutoff, default_env, tasks) for i, group in enumerate(snap.groups, 1)]
    # 相邻批次重叠时，后一批从前批合入后开始占用墙钟，实际里程碑另存。
    cursor = tp.created_at
    for i, b in enumerate(batches):
        end = b["endAt"]
        if i + 1 < len(batches):
            following = batches[i + 1]
            end = min(end, max(b["mergedAt"], following["firstDispatchAt"] or b["mergedAt"]))
        end = max(cursor, end)
        b.update(startAt=cursor, endAt=end, totalMs=end - cursor,
                 stages=_stages(cursor, end, b["firstDispatchAt"], b["closedAt"], b["readyAt"], b["mergedAt"], b["effect"]))
        cursor = end
    parts = {k: sum(t["partsMs"][k] for t in tasks) for k in PARTS}
    trials = {k: sum(t["trialMs"][k] for t in tasks) for k in ("queue", "test")}
    stages = Counter()
    for b in batches:
        for stage in b["stages"]:
            stages[stage["key"]] += stage["ms"]
    summary = {"topic": topic, "status": tp.status, "wallMs": cursor - tp.created_at,
               "stagesMs": dict(stages), "lastEffect": batches[-1]["effect"]["status"],
               "batchCount": len(batches), "taskCount": len(tasks), "cancelledCount": len(snap.cancelled),
               "failures": sum(b["failures"] for b in batches), "trialMs": trials, **_metrics(parts)}
    # 项目前缀由调用方指定，可能很长。CLI 与接口共用的汇总含换行最多 1024 字节。
    for optional in ("topic", "stagesMs", "shares"):
        if len(json.dumps(summary, ensure_ascii=False, separators=(",", ":")).encode()) < 1024:
            break
        del summary[optional]
    return {"topic": topic, "status": tp.status, "asOf": snap.as_of, "batches": batches,
            "tasks": tasks, "cancelled": snap.cancelled, "reworkBreakdown": snap.rework_summary, "summary": summary}
