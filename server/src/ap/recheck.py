"""用户报告的原问题。复验只对当时的问题、任务和对应的发布有效。"""
from pydantic import StrictInt
from sqlalchemy import select
from sqlalchemy.orm import Session, load_only

from . import limits, task_admin, timing
from .config import Refused, parse_config, read_config
from .core import Actor, command, get
from .db import Event, Project, Release, Task, Topic, bump, now, tx


def problem(tp: Topic) -> dict | None:
    items = tp.exit_criteria
    return items[0] if items and items[0].get("problem") else None


def criteria(items: list[dict], text: str | None, previous: dict | None = None) -> list[dict]:
    """普通达成条件可以整体替换。原问题改回旧文字时也不能复用旧结论。"""
    if text is not None:
        limits.check(("--problem", text, 500))
        if not text.strip():
            raise Refused("原问题不能为空，请用 --problem 写明位置、操作和现象")
        if not previous or text != previous["text"]:
            previous = {"problem": True, "text": text, "met": False,
                        "revision": (previous or {}).get("revision", 0) + 1,
                        "checks": (previous or {}).get("checks", [])}
    return [previous, *items] if previous else items


def evaluate(tp: Topic, delivered: bool, tids: set[str], live: list[Release], rolled: list[Release]) -> dict:
    """沿用上线判定的同一批记录。只看最新发布会漏掉分批发布中某一批的退回。"""
    item = problem(tp)
    if not tids or not delivered:
        return {"state": "未上线"}
    snapshot = {"revision": item["revision"], "tasks": sorted(tids),
                "releases": [f"REL-{n}" for n in sorted(r.n for r in live)],
                "rolledBack": [f"REL-{n}" for n in sorted(r.n for r in rolled)]}
    status = "待复验"
    if item["checks"]:
        last = item["checks"][-1]
        if all(last[k] == v for k, v in snapshot.items()):
            status = "已解决" if last["passed"] == last["total"] else "复验未通过"
    return {"state": status, "snapshot": snapshot}


def exits(tp: Topic, dep: dict) -> list[dict]:
    items = list(tp.exit_criteria or [])
    if problem(tp):
        items[0] = {**items[0], "met": dep["recheck"]["state"] == "已解决"}
    return items


def releases_by_topic(tasks: list[Task], releases: list[Release]) -> dict[str, list[Release]]:
    """批量复验时只扫描一次发布记录。任务改归属后也能找到原来的发布。"""
    owners = {t.id: t.topic for t in tasks if t.topic and t.status != "cancelled"}
    grouped = {}
    for r in releases:
        related = set(r.topics or [])
        related.update(owners[tid] for tid in r.tasks or [] if tid in owners)
        for topic in related:
            grouped.setdefault(topic, []).append(r)
    return grouped


def _summaries(s: Session, project: Project, topics: list[Topic]) -> dict:
    """写入和汇报按项目一次取数。看板和待办直接复用已有的上线摘要。"""
    from .topics import deploy_summary

    try:
        cfg = parse_config(read_config(project.id))
    except Refused:
        cfg = None
    local = timing.local_tasks(s, [project])
    tasks = list(s.scalars(select(Task).where(Task.project == project.id, Task.topic.in_([tp.id for tp in topics]))
                           .options(load_only(Task.project, Task.topic, Task.status, Task.delivery))))
    releases = list(s.scalars(select(Release).where(Release.project == project.id).options(load_only(
        Release.project, Release.tasks, Release.topics, Release.status, Release.env, Release.version,
        Release.commit, Release.deployed_at))))
    by_topic = {}
    for task in tasks:
        by_topic.setdefault(task.topic, []).append(task)
    grouped = releases_by_topic(tasks, releases)
    return {tp.id: deploy_summary(tp, by_topic.get(tp.id, []), grouped.get(tp.id, []), cfg, local, release_limit=0)["recheck"]
            for tp in topics}


def current(s: Session, tp: Topic) -> dict:
    return _summaries(s, get(s, Project, tp.project, "项目"), [tp])[tp.id]


def instruction(topic: str) -> str:
    return f"ap topic recheck {topic} --passed 通过次数 --total 总次数 --note 说明"


def next_step(tp: Topic, dep: dict) -> dict | None:
    state = dep["recheck"]["state"]
    if state not in ("待复验", "复验未通过"):
        return None
    action = instruction(tp.id) if state == "待复验" else f"ap add {tp.project} '继续修复原问题' --topic {tp.id}"
    return {"do": action, "why": f"{tp.id} {state}：{problem(tp)['text']}"}


@command
def topic_recheck(actor: Actor, topic: str, passed: StrictInt = -1, total: StrictInt = 0,
                  note: str = "", seen: str | None = None) -> dict:
    """主会话按原操作复验，登记一次完整结果。"""
    with tx(bounded=True) as s:
        tp = get(s, Topic, topic, "需求主题")
        task_admin.check_write(s, actor, tp, seen)
        if tp.status == "archived":
            raise Refused("主题已归档，请先恢复", next=f"ap restore {topic}")
        if not (item := problem(tp)):
            raise Refused("主题没有登记原问题", next=f"ap topic edit {topic} --problem 原问题")
        if total < 3 or not 0 <= passed <= total:
            raise Refused("至少复验 3 次，通过次数须在 0 和总次数之间", next=instruction(topic))
        limits.check(("--note", note, 500))
        if not note.strip():
            raise Refused("复验说明不能为空", next=instruction(topic))
        result = current(s, tp)
        if result["state"] == "未上线":
            raise Refused("主题任务还没有上线，须有未取消任务且全部按交付方式完成部署、本机生效或合入交付", next=f"ap next {tp.project}")

        met = passed == total
        if not met and tp.status == "done":
            tp.status = "active"
        event = Event(time=now(), project=tp.project, category="管理", source=actor.source, actor=actor.label,
                      text=f"{topic} 原问题复验{'通过' if met else '未通过'} {passed}/{total}")
        s.add(event)
        s.flush()
        check = {**result["snapshot"], "event": event.seq, "at": event.time, "text": item["text"],
                 "passed": passed, "total": total, "note": note}
        tp.exit_criteria = [{**item, "met": met, "checks": [*item["checks"], check]}, *tp.exit_criteria[1:]]
        tp.updated_at = max(event.time, tp.updated_at + 1)
        response = {"topic": topic, "digest": task_admin.edit_digest(tp), "status": tp.status,
                    "met": met, "passed": passed, "total": total}
    bump()
    return response


def metrics(s: Session, project: Project, events: list[Event]) -> dict | None:
    """本期按主题去重，首次解决须核对全部历史。待办反映当前状态，不受汇报起点限制。"""
    rows = select(Topic).where(Topic.project == project.id).order_by(Topic.id).options(
        load_only(Topic.project, Topic.exit_criteria, Topic.status, Topic.target_env))
    topics = [tp for tp in s.scalars(rows) if problem(tp)]
    if not topics:
        return None
    ids = {e.seq for e in events}
    evaluated, passed = [], []
    for tp in topics:
        checks = problem(tp)["checks"]
        if any(c["event"] in ids for c in checks):
            evaluated.append(tp.id)
            if all(c["passed"] == c["total"] for c in checks):
                passed.append(tp.id)
    active = [tp for tp in topics if tp.status != "archived"]
    states = _summaries(s, project, active) if active else {}
    return {"passed": len(passed), "evaluated": len(evaluated), "passedTopics": passed, "evaluatedTopics": evaluated,
            "rate": round(len(passed) / len(evaluated), 4) if evaluated else None,
            "pending": [tid for tid, x in states.items() if x["state"] == "待复验"],
            "unresolved": [tid for tid, x in states.items() if x["state"] == "复验未通过"]}


def line(stats: dict) -> str:
    parts = [f"原问题一次解决率 {stats['passed']}/{stats['evaluated']}"]
    if stats["pending"]:
        parts.append("待复验 " + "、".join(stats["pending"]))
    if stats["unresolved"]:
        parts.append("未解决 " + "、".join(stats["unresolved"]))
    return "，".join(parts)
