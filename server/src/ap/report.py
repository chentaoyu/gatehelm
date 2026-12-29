"""主会话在对话里汇报。事件序号划分批次，时间只用于回看与耗时。"""
import re
from collections import Counter, defaultdict
from datetime import datetime

from sqlalchemy import and_, func, or_, select

from . import coordinator_usage, lease, outcome, proofs, recheck, rework_report, scorecard, timing
from .config import Refused
from .core import CLOSED, LABEL, Actor, command, get, require_manager
from .db import Checkpoint, Decision, Dispatch, Event, Integration, Project, Release, Run, Task, now, tx
from .deploy_gates import LIVE, MIGRATION
from .dispatch_redaction import _clean

MARK = "汇报位置"
RELEASE_FAILURE = re.compile("准备失败|部署失败|退回失败|已退回|已回退")
STAGES = {"test": "验证", "queue": "排队", "review": "审查", "rework": "返修", "development": "开发",
          "userWait": "等主会话处理", "handoff": "交接", "mergeWait": "等合入"}


def _start(s, pid, since, at):
    if since is None:
        last = s.scalar(select(Event).where(Event.project == pid, Event.category == MARK)
                        .order_by(Event.seq.desc()).limit(1))
        if last:
            return last.time, last.seq, f"上次汇报 E-{last.seq} 后"
        return at - scorecard.DAY_MS, None, "首次汇报，最近 24 小时"
    value = since.strip()
    if re.fullmatch(r"CP-\d{1,18}", value, re.I):
        cp = s.get(Checkpoint, int(value[3:]))
        if not cp or cp.project != pid:
            raise Refused("该项目没有这个检查点")
        seq = s.scalar(select(Event.seq).where(Event.project == pid, Event.category == "管理",
                                                Event.text.startswith(f"主会话检查点 CP-{cp.n}：")))
        return cp.created_at, seq, f"检查点 CP-{cp.n} 后"
    try:
        if re.fullmatch(r"\d{1,13}", value):
            start = int(value) * (1000 if len(value) <= 10 else 1)
        else:
            start = int(datetime.fromisoformat(value).timestamp() * 1000)
        return start, None, f"自 {datetime.fromtimestamp(start / 1000):%Y-%m-%d %H:%M:%S} 起"
    except (ValueError, OverflowError, OSError):
        raise Refused("起点须为 CP-编号、ISO 日期时间或 Unix 秒/毫秒") from None


def _row(event, text, **fields):
    return {"event": event.seq, "at": event.time, "task": event.task, "text": text, **fields}


def _resolved_by(event, required, deliveries):
    """按事件顺序只记补齐缺项的批次，部分覆盖不算解决。"""
    remaining = set(required)
    refs = []
    for seq, ref, items in deliveries:
        if seq > event and not remaining.isdisjoint(items):
            refs.append(ref)
            remaining.difference_update(items)
            if not remaining:
                return refs
    return []


def _delivery(s, project, events, data):
    """发布看部署完成事件。平台自身则按时间线核对启动提交，合入不等于上线。"""
    stamps = {e.time: e for e in events if e.project == "_platform"}
    if stamps:
        starts = list(timing._starts(s))
        items = select(Integration).where(Integration.project == project, Integration.merged_at.is_not(None),
                                           Integration.status == "已合入").order_by(Integration.n)
        for item in s.scalars(items):
            effect = timing._effect(item, starts, [], None)
            if e := stamps.get(effect.get("at")):
                data["delivered"].append(_row(e, f"INT-{item.n} {item.topic} 已启动生效，{'、'.join(item.tasks)}",
                                              integration=f"INT-{item.n}", tasks=item.tasks, effect=effect))
    releases = defaultdict(list)
    failed = []
    for e in events:
        if e.category != "系统" or not (m := re.match(r"REL-(\d+) ", e.text)):
            continue
        r = s.get(Release, int(m[1]))
        release = {"release": f"REL-{m[1]}"}
        if r and r.project == project:
            release.update(env=r.env, services=r.services, status=r.status)
        if " 部署完成，" in e.text and "env" in release:
            services = "、".join(r.services) or "配置"
            rollback = f"（{r.status}）" if r.status in ("已回退", "退回失败") else ""
            data["delivered"].append(_row(e, f"REL-{r.n} {r.env} 上线{rollback} {r.version or r.commit[:7]}，{services}",
                                          tasks=r.tasks, version=r.version, **release))
            if r.status in (LIVE, "已取代"):
                # 无服务的配置发布只覆盖配置。
                releases[r.env].append((e.seq, release["release"], r.services or [None]))
        elif failure := RELEASE_FAILURE.search(e.text):
            row = _row(e, e.text, **release, resolvedBy=[])
            data["failures"].append(row)
            if failure[0] in ("准备失败", "部署失败") and "env" in row:
                failed.append(row)
    for row in failed:
        row["resolvedBy"] = _resolved_by(row["event"], row["services"] or [None], releases[row["env"]])


def _dispatch_row(e, task, d, data, ctx=None):
    from .dispatch_decision import report_row

    audit = report_row(task, d)
    why = d.route_reason or "没有数据，未记录选择理由"
    if audit and audit["mode"] == "directory":
        label = "主会话用例交接" if d.outcome == outcome.HANDOFF_OUTCOME else "主会话仅建工作目录"
        data["directories"].append(_row(e, f"D-{d.n} {label}，{why}", dispatch=f"D-{d.n}", outcome=d.outcome, decision=audit))
        return
    text = f"D-{d.n} {d.kind}交给 {d.tool} {d.model}，{why}"
    review_verdict = None
    if audit:
        rec = audit.get("beforeOverride", audit["recommendation"])
        result = audit["result"]
        original = f"推荐 {rec['agent']} {rec['model']}" if rec else "无可用推荐"
        state = result["outcome"] or result["problem"] or ("运行中" if result["executor"] else "尚无启动证据")
        if result["verdict"]:
            review_verdict = result["verdict"]
            state = "要求返修" if result["verdict"] == "changes" else "审查通过"
        elif d.kind == "审查" and d.outcome == "已核收":
            review_verdict, _ = outcome.review_verdict(d, ctx.entries(d.task) if ctx else {}, ctx.review_pass_dispatches if ctx else set())
            state = "审查通过" if review_verdict == "pass" else "要求返修" if review_verdict == "changes" else "已核收（结论未知）"
        kind = f"重试 {audit['retryOf']}" if audit["retryOf"] else d.kind
        why = audit["manualReason"] or audit["quotaWaived"] or why
        text = f"D-{d.n} {kind}，{original}，实选 {d.tool} {d.model}（{d.pool}），{state}，{why}"
    elif d.kind == "审查" and d.outcome == "已核收":
        review_verdict, _ = outcome.review_verdict(d, ctx.entries(d.task) if ctx else {}, ctx.review_pass_dispatches if ctx else set())
        state = "审查通过" if review_verdict == "pass" else "要求返修" if review_verdict == "changes" else "已核收（结论未知）"
        text = f"D-{d.n} {d.kind}交给 {d.tool} {d.model}，{state}，{why}"
    data["decisions"].append(_row(e, text, dispatch=f"D-{d.n}", kind=d.kind, reason=why,
                                  routeReason=d.route_reason, tool=d.tool, decision=audit,
                                  **({"reviewVerdict": review_verdict} if review_verdict else {})))


def _classify(s, e, task, data, by_task=None, ctx=None):
    text = e.text
    if e.category == "要求修订":
        data["metrics"]["manualAmendments"].append(_row(e, text))
        return
    if e.category == "Worker":
        if e.actor.startswith("Worker D-"):
            return  # Worker 的自由进度说明不能作为派工、启动失败等证据
        if m := re.match(r"派工 D-(\d{1,18})：", text):
            d = s.get(Dispatch, int(m[1]))
            if d and d.task == e.task:
                _dispatch_row(e, task, d, data, ctx)
        elif m := re.match(r"D-(\d+) .*(启动失败|未交付就结束|需要核实)", text):
            d = s.get(Dispatch, int(m[1]))
            recovered = bool(d and d.task == e.task and not d.problem and d.outcome not in ("未交付", "未启动"))
            data["failures"].append(_row(e, text, dispatch=f"D-{m[1]}", recovered=recovered))
        return
    if e.category == "系统":
        if "环境异常：" in text or "自动集成未启动" in text or "收尾没有成功" in text:
            data["failures"].append(_row(e, text))
        return
    if e.category not in ("任务", "管理"):
        return
    if text.startswith("拒绝派工"):
        from .dispatch_decision import entries

        dispatch = re.match(r"拒绝派工 (D-\d+) 发放前核验：", text)
        key = f"{dispatch[1]}:prepare:E-{e.seq}" if dispatch else f"E-{e.seq}"
        if decision := entries(task).get(key):
            row = _row(e, text, decision=decision, reason=decision["rejection"])
            if dispatch:
                row.update(dispatch=dispatch[1], stage=decision["stage"])
            data["failures"].append(row)
            return
    if e.category == "管理" and " → " in text and e.task:
        for q in s.scalars(select(Decision).where(Decision.project == e.project, Decision.task == e.task,
                                                  Decision.answer.is_not(None))):
            if text.startswith(f"{q.question} → {q.answer}"):
                reason = text.rpartition("（主会话依据：")[2].removesuffix("）") or "没有数据，旧记录未写理由"
                data["decisions"].append(_row(e, f"Q-{q.n} 答复 {q.answer}，依据是{reason}",
                                              question=f"Q-{q.n}", prompt=q.question, answer=q.answer, reason=reason))
                return
    if task and text.startswith("验收通过，任务已关闭"):
        counts = Counter(r["kind"] for r in proofs.rows(task))
        data["delivered"].append(_row(e, f"已关闭 {task.title}", topic=task.topic, **({"proofs": dict(counts)} if counts else {})))
        data["risks"].append(_row(e, task.risk_left or "没有数据，关闭记录未填剩余风险"))
    elif e.category == "任务" and text.startswith(outcome.HANDOFF_EVENT_PREFIX):
        row = _row(e, text)
        data["handoffs"].append(row)
        data["metrics"]["handoffs"].append(row)
    elif text.startswith("审查要求返修："):
        data["metrics"]["rework"].append(_row(e, text, source="review_changes", confidence="high"))
    elif text.startswith("退回返修："):
        if ctx is not None and outcome.is_low_confidence_return(e, (by_task or {}).get(e.task, []), ctx):
            data["metrics"]["unknownRework"].append(_row(e, text, source="unknown", confidence="low"))
        else:
            data["metrics"]["rework"].append(_row(e, text, source="manual_return", confidence="high"))
    elif m := re.match(r"RUN-(\d+)(?:（试跑）|（集成）)? 失败", text):
        run = s.get(Run, int(m[1]))
        failures = run.failures if run and run.project == e.project else []
        why = failures[0].get("name") if failures else None
        data["failures"].append(_row(e, text + (f"，{why}" if why else ""), run=f"RUN-{m[1]}", reason=why))
    elif m := re.match(r"(INT-\d+)（([^）]+)）", text):
        fields = {"integration": m[1], "topic": m[2]}
        item = s.get(Integration, int(m[1][4:]))
        batch = item.tasks if item and item.project == e.project and item.topic == m[2] and item.tasks else []
        if "已 fast-forward 合入" in text or "补记为已合入" in text or "全部任务提交已在主线" in text:
            data["delivered"].append(_row(e, text.split("（凭")[0], **fields, tasks=batch))
        elif "跳过集成验证" in text:
            data["decisions"].append(_row(e, text.replace("用户跳过集成验证", "跳过集成验证，旧记录没有原因数据"), **fields))
        elif any(x in text for x in (*timing.FAILED, "合入结果待核实", "没有合入")):
            data["failures"].append(_row(e, text, **fields, tasks=batch))
    elif text.startswith(("没有开始部署到 ", "拒绝交付", "拒绝关闭", "拒绝派工")) or " 已合入主线，未自动启动部署：" in text:
        data["failures"].append(_row(e, text))
    elif text.startswith(("确认信任", "运行中口径修订", "取消任务 ", "暂停新派工", "恢复派工", "退回 REL-")) or (
        "主会话依据：" in text or "调低风险等级依据：" in text or re.match(r"D-\d+ 未做额度检查", text)
        or (text.startswith("批准部署 REL-") and "可退回" in text)
    ):
        if text.startswith("确认信任，"):
            text = "确认信任，没有数据，旧记录未保存原因"
        data["decisions"].append(_row(e, text))


def _progress(s, events, tasks, data):
    for e in reversed(events):
        if e.category == "管理" and (m := re.match(r"主会话检查点 CP-(\d+)：", e.text)):
            cp = s.get(Checkpoint, int(m[1]))
            if cp and cp.project == e.project:
                step = cp.next_action or "没有数据，检查点未写下一步"
                data["next"].append(_row(e, f"CP-{cp.n} {cp.doing}。下一步，{step}", checkpoint=f"CP-{cp.n}",
                                         doing=cp.doing, nextAction=cp.next_action))
                break
    latest = {e.task: e for e in events if e.task}
    for t in tasks:
        if t.status in (*CLOSED, "cancelled"):
            continue
        e = latest[t.id]
        hint = {"ready": "核对依赖和范围后派工", "running": "等待交付", "review": "核对审查结果",
                "accept": "核对正式验证并逐条验收", "blocked": t.blocked or "排除阻塞", "clarify": "补齐任务要求"}
        data["next"].append(_row(e, f"{LABEL[t.status]}，{t.title}。下一步，{hint[t.status]}"))
        for f in t.findings:
            if f.get("blocking") and not f.get("resolution"):
                data["risks"].append(_row(e, f["text"], blocking=True))


def _metrics(s, events, tasks, data, by_task=None, ctx=None):
    m = data["metrics"]
    pid, start, end = data["project"], data["sinceMs"], data["untilMs"]
    # 审查派工的“已核收”只表示收到结论。以全历史中每个任务第一条实际结论为准。
    first = set(s.scalars(select(func.min(Event.seq)).where(
        Event.project == pid, Event.task.is_not(None), Event.category == "任务",
        or_(Event.text.startswith("审查要求返修："), and_(Event.text.startswith("审查通过（"),
                                                        ~Event.text.startswith("审查通过（豁免：")))).group_by(Event.task)))
    reviews = [_row(e, "通过" if e.text.startswith("审查通过") else "返修") for e in events if e.seq in first]
    passed = sum(r["text"] == "通过" for r in reviews)
    m["metricVersion"] = outcome.METRIC_VERSION
    m["firstReview"] = {"passed": passed, "evaluated": len(reviews), "items": reviews,
                        "rate": round(passed / len(reviews), 4) if reviews else None}
    m["reworkCount"] = len(m["rework"])
    m["handoffCount"] = len(m["handoffs"])
    m["manualAmendmentCount"] = len(m["manualAmendments"])
    m["unknownReworkCount"] = len(m["unknownRework"])
    times = timing.report_times(s, [t for t in tasks if t.status != "cancelled"], start, end)
    m["tasks"] = times
    m["partsMs"] = {k: sum(t["partsMs"][k] for t in times) for k in timing.PARTS} if times else None
    # 以本期派工事件为准，复用计分板净用量、主会话采集快照与 v2 分母归类。
    ids = [int(row["dispatch"][2:]) for row in data["decisions"] if "dispatch" in row]
    dir_ids = [int(row["dispatch"][2:]) for row in data["directories"] if "dispatch" in row]
    window_ids = sorted(set(ids) | set(dir_ids))
    window_dispatches = list(s.scalars(select(Dispatch).where(Dispatch.n.in_(window_ids)).order_by(Dispatch.n))) if window_ids else []
    usage = []
    for d in window_dispatches:
        if d.n in ids:
            usage.append({"dispatch": f"D-{d.n}", "task": d.task, "netTokens": scorecard._net_tokens(d),
                          "reason": d.tokens_missing or ("未采集到派工用量" if d.tokens is None else None)})
    m["workerUsage"] = usage
    m["coordinator"] = coordinator_usage.summary(pid, start, sum(d["netTokens"] or 0 for d in usage))
    task_map = {t.id: t for t in tasks}
    agg = outcome.aggregate_v2(task_map, by_task or {}, window_dispatches, ctx or outcome.OutcomeContext())
    m["denominators"] = agg["denominators"]
    m["comparison"] = {
        "baselineVersion": outcome.LEGACY_METRIC_VERSION,
        "currentVersion": outcome.METRIC_VERSION,
        "eventReworkV1": m["reworkCount"] + m["unknownReworkCount"],
        "eventReworkV2": m["reworkCount"],
        "unknownRework": m["unknownReworkCount"],
        "dispatches": agg["comparison"],
    }
    breakdown = rework_report.project_breakdown(s, tasks, start, end, by_task=by_task, ctx=ctx)
    rework_report.enrich_rework_rows(m["rework"], breakdown)
    m["reworkBreakdown"] = breakdown
    m["repeatBlockerAlerts"] = breakdown["repeatBlockerAlerts"]


def _flow(data):
    m = data["metrics"]
    review = m["firstReview"]
    if review["evaluated"]:
        result = f"{review['passed']}/{review['evaluated']}（{review['rate']:.1%}）"
    else:
        result = "没有数据，本期无首次审查结论"
    parts = m["partsMs"]
    duration = "、".join(f"{STAGES[k]} {_elapsed(v)}" for k, v in (parts or {}).items() if v)
    if not parts:
        duration = "没有数据，本期无可计时的派工"
    c = m["coordinator"]
    usage = f"{c['netTokens']} Token" if c["calls"] else "没有数据"
    if c["reason"]:
        usage += f"（{c['reason']}）"
    ref = f"E-{data['firstEvent']} 至 E-{data['lastEvent']}"
    yield f"{ref} 首次审查通过率 {result}，返工 {m['reworkCount']} 次。任务累计用时 {duration or '0 秒'}"
    den = m.get("denominators") or {}
    unknown_n = m.get("unknownReworkCount", 0) + den.get("reviewVerdictUnknown", 0)
    if m.get("handoffCount") or m.get("manualAmendmentCount") or unknown_n:
        yield (f"{ref} 口径 {m.get('metricVersion', outcome.METRIC_VERSION)}：用例交接 {m.get('handoffCount', 0)} 次，"
               f"人工修订 {m.get('manualAmendmentCount', 0)} 次，低可信历史未知 {unknown_n} 条")
    if breakdown := m.get("reworkBreakdown"):
        yield from rework_report.brief_lines(ref, breakdown)
    if stats := m.get("firstResolution"):
        yield f"{ref} {recheck.line(stats)}"
    yield f"{ref} 主会话净用量 {usage}"
    for r in reversed(m["rework"]):
        yield _line(r)


def _elapsed(ms):
    if ms < 60000:
        return "不足 1 秒" if 0 < ms < 1000 else f"{ms // 1000} 秒"
    minutes = (ms + 30000) // 60000
    if minutes >= 60:
        return f"{minutes // 60} 小时 {minutes % 60} 分"
    return f"{minutes} 分"


def _one(text, length=100):
    text = " ".join(text.split())
    if len(text) <= length:
        return text
    short = text[:length]
    end = max(short.rfind(c) for c in "，。；、（")
    if end < length * 0.6:
        end = short.rfind(" ")
    if re.match(r"[a-zA-Z0-9_./-]", text[length]) and re.search(r"[a-zA-Z0-9_./-]$", short):
        # 不把代码路径截在文件名中间。
        word = re.match(r"[a-zA-Z0-9_./-]+", text[length:])[0]
        if len(word) <= 30:
            return short + word + ("…" if length + len(word) < len(text) else "")
    return (short[:end] if end >= length * 0.6 else short) + "…"


def _line(row, text=None):
    text = text if text is not None else _one(row["text"])
    prefix = f"{row['task']} " if row["task"] else ""
    return f"E-{row['event']} {prefix}{text.removeprefix(prefix)}"


def _deliveries(rows):
    groups = defaultdict(list)
    for row in rows:
        if "topic" in row:
            groups[row["topic"]].append(row)
        else:
            yield _line(row)
    for topic, batch in groups.items():
        closed = sorted({r["task"] for r in batch if r["task"]}, key=lambda t: (len(t), t))
        merges = [r for r in batch if "integration" in r]
        parts = [f"E-{batch[0]['event']}", topic or "独立任务"]
        if closed:
            parts.append(f"关闭 {len(closed)} 个：{'、'.join(closed)}")
        for r in reversed(merges):
            ref = r["integration"] + ("（未验证）" if "未验证" in r["text"] else "")
            if not closed or not set(r["tasks"]) <= set(closed):
                ref += " " + "、".join(r["tasks"])
            parts.append(f"{ref} 已合入")
        yield " ".join(parts)
        for row in batch:
            if counts := row.get("proofs"):
                yield f"附件 {row['task']} " + "、".join(f"{k} {counts[k]}" for k in proofs.REQUIREMENTS if k in counts)


def _release_failure(row):
    text = row["text"]
    match = RELEASE_FAILURE.search(text)
    detail = _one(text[match.start():].removesuffix("，请看日志"), 70)
    if fixed := row["resolvedBy"]:
        detail += f"，已由 {'、'.join(fixed)} 解决"
    # 即使已再次上线，退回和数据库保留提示仍在第一段。
    resolved = bool(fixed and "退回" not in text and "回退" not in text)
    return resolved, _line(row, f"{row['release']} {detail}")


def _task_failure(rows):
    last = rows[0]
    counts = Counter()
    for r in rows:
        text = r["text"]
        if "run" in r:
            kind = "试跑失败" if "试跑" in text else "验证失败"
        elif r.get("stage") == "prepare_worker":
            kind = "发放前拒绝"
        elif "dispatch" in r:
            kind = "启动失败" if "启动失败" in text else "Worker 失联"
        else:
            kind = text.split("：")[0]
        counts[kind] += 1
    details = [f"{k} {n} 次" for k, n in counts.items()]
    why = last.get("reason") or last["text"].partition("：")[2] or last["text"]
    if last["text"].startswith("拒绝") and ("在看板上" in why or "授权单" in why):
        why = "旧流程权限限制"
    if last.get("stage") == "prepare_worker":
        why = f"{last['dispatch']} {why}"
    details.append(f"最近原因：{_one(why, 35)}")
    run = next((r for r in rows if "run" in r and r["reason"]), None)
    if run and run is not last:
        details.append(f"最近失败的检查是{_one(run['reason'], 28)}")
    status = last.get("status")
    state = "已关闭" if status in CLOSED else LABEL.get(status, "状态未知")
    return _line(last, f"{'，'.join(details)}，任务{state}")


def _integration_results(s, data):
    failures = [r for r in data["failures"] if "integration" in r]
    if not failures:
        return
    # 任务可能在本期没有单独事件。只排除有明确取消或移出主题记录的任务。
    ids = {tid for r in failures for tid in r["tasks"]}
    current = {tid: topic if status != "cancelled" else None for tid, topic, status in s.execute(
        select(Task.id, Task.topic, Task.status).where(Task.project == data["project"], Task.id.in_(ids)))}
    merges = defaultdict(list)
    for r in data["delivered"]:
        if "integration" in r and "topic" in r and r["tasks"]:
            merges[r["topic"]].append((r["event"], r["integration"], r["tasks"]))
    for r in failures:
        topic = r["topic"]
        required = {tid for tid in r["tasks"] if current.get(tid, topic) == topic}
        r["resolvedBy"] = _resolved_by(r["event"], required, merges[topic])
        r["resolved"] = bool(r["tasks"]) and (not required or bool(r["resolvedBy"]))


def _failures(rows):
    tasks, topics = defaultdict(dict), defaultdict(dict)
    for r in rows:
        text = r["text"]
        if "release" in r:
            yield _release_failure(r)
        elif "topic" in r:
            # 交叉验证的 INT 与 RUN 是同一次失败，保留最新的事件编号。
            topics[r["topic"]].setdefault(r["integration"], r)
        elif r["task"] and ("dispatch" in r or "run" in r or text.startswith("拒绝")):
            if "分钟没有动静" in text and r.get("recovered"):
                continue
            # 同一次退出可能先报告失联，再由主会话登记未交付。
            key = r["event"] if r.get("stage") == "prepare_worker" else r.get("dispatch", r["event"])
            tasks[r["task"]].setdefault(key, r)
        else:
            yield False, _line(r)
    for topic, items in topics.items():
        pending = next((r for r in items.values() if not r["resolved"]), None)
        last = pending or next(iter(items.values()))
        if pending:
            state = "尚未合入" if last["tasks"] else "缺少任务清单，无法确认合入"
        else:
            state = "、".join(last["resolvedBy"]) + " 已合入" if last["resolvedBy"] else "任务已取消或移出"
        which = "最近未解决的" if pending and len(items) > 1 else "最近"
        why = last.get("reason") or last["text"].partition("：")[2] or last["text"]
        yield pending is None, _line(last, f"{topic} 集成失败 {len(items)} 次，{which} {last['integration']} {_one(why, 32)}，{state}")
    for group in tasks.values():
        batch = list(group.values())
        yield batch[0].get("status") in (*CLOSED, "cancelled"), _task_failure(batch)


def _decisions(rows):
    dispatches = {r["dispatch"]: r for r in rows if "dispatch" in r}
    overrides = {}
    short = sum("dispatch" not in r for r in rows) > 8
    for r in rows:
        text = r["text"].split("（凭授权单")[0]
        if "dispatch" in r:
            continue
        if m := re.match(r"(D-\d+) 未做额度检查", text):
            overrides[m[1]] = r
            continue
        if text.startswith("运行中口径修订"):
            reason, _, change = text.partition("）：")
            reason = re.sub(r"^运行中口径修订（(?:依据|原因)：", "", reason)
            if short and len(reason) > 50:
                reason = re.sub(r"（[^（）]+）", " ", reason)
            text = "修订，" + reason
            if short and (path := re.match(r"扩权范围\(\+1：([^)]+)\)", change)):
                yield _line(r, f"扩大范围至 {_one(path[1], 70)}，{_one(reason, 38)}")
                continue
            if change and not short:
                text += "，" + change
        elif text.startswith("取消任务 ") and "）：" in text:
            text = "取消，" + text.partition("）：")[2]
        elif "integration" in r:
            why = text.partition("跳过集成验证")[2].removesuffix("），待确认合入主线）")
            text = f"{r['integration']} {r['topic']} 跳过集成验证{why}"
        elif text.startswith("批准部署 REL-"):
            proof = next((v for v in reversed(MIGRATION.values()) if v in text), None)
            if proof:
                text = f"{text.split('：')[0]}，迁移{proof}"
        yield _line(r, _one(text, 52 if short else 180))
    if dispatches:
        kinds = Counter("重试" if (r.get("decision") or {}).get("retryOf") else r["kind"] for r in dispatches.values())
        counts = "、".join(f"{k} {kinds[k]}" for k in ("实现", "审查", "返修", "重试") if kinds[k])
        missing = sum(not r["routeReason"] and d not in overrides for d, r in dispatches.items())
        latest = next(iter(dispatches.values()))
        yield f"E-{latest['event']} 派工 {len(dispatches)} 次（{counts}），其中 {missing} 次未记录理由"
        for d, r in dispatches.items():
            if d not in overrides and (r.get("decision") or (r["routeReason"] or "").startswith(("指定", "手动指定"))):
                yield _line(r)
    for d, r in overrides.items():
        tool = dispatches.get(d, {}).get("tool")
        yield _line(r, _one(r["text"].replace(d, f"{d} 指定 {tool}", 1) if tool else r["text"]))


def _risk(row, compact):
    text = " ".join(row["text"].split())
    if len(text) > (100 if compact else 220):
        # 从完整句中选风险，避免只留下前面的交付总结或末尾的回退命令。
        sentences = re.split(r"(?<=[。！？；])|(?<=[.!?])\s+", text)
        candidates = [x.strip() for x in sentences if x.strip() and len(x) <= 180]
        text = next((x for x in candidates if re.search("残留|风险|尚未|尚待|待.*切换|仍需|须先", x)),
                    candidates[0] if candidates else "风险说明较长，请用 --json 查看原文")
    if row.get("blocking"):
        text = "未解决的阻断：" + text
    return _line(row, text)


def _progress_line(row):
    if "checkpoint" not in row:
        return _line(row)
    step = row["nextAction"] or "检查点未写下一步"
    doing = _one(row["doing"], 65).rstrip("。")
    sep = " " if doing.endswith("…") else "。"
    return _line(row, f"{row['checkpoint']} {doing}{sep}检查点记录的下一步，{_one(step, 85)}")


def _brief(data):
    title = f"{data['project']}（{data['window']}）"
    if data["empty"]:
        text = title + "\n没有新内容。"
        if stats := data["metrics"].get("firstResolution"):
            text += "\n流程数据\n"
            line = recheck.line(stats)
            if len((text + line + "\n").encode()) > 4096:
                line = f"原问题一次解决率 {stats['passed']}/{stats['evaluated']}，主题清单详见 --json"
            text += line
        return text

    def recent(key):
        return sorted(data[key], key=lambda r: -r["event"])

    delivered = recent("delivered")
    pending, resolved = [], []
    for done, line in _failures(recent("failures")):
        (resolved if done else pending).append(line)
    sections = {
        "失败和回退": pending,
        "上线和关闭": list(_deliveries(delivered)),
        "用例交接": [_line(r) for r in recent("handoffs")],
        "自主决定和理由": list(_decisions(recent("decisions"))),
        "主会话仅建目录": [_line(r) for r in recent("directories")],
        "剩余风险": [_risk(r, len(data["risks"]) > 4) for r in
                     sorted(recent("risks"), key=lambda r: not r.get("blocking"))],
        "正在做和下一步": [_progress_line(r) for r in data["next"]],
        "流程数据": list(_flow(data)),
        "已解决的失败": resolved,
    }
    # 每段先留一行，再按段落优先级补齐。标题、换行与省略提示也计入 4 KiB。
    sections = {k: v for k, v in sections.items() if v}
    result = [title]
    budget = 4096 - len((title + "\n").encode()) - 72
    budget -= sum(len((heading + "\n").encode()) for heading in sections)
    omitted = 0
    for i, lines in enumerate(sections.values()):
        # 极大的单批任务清单可能单行就超过上限。给后续每段保留一条带事件号的索引。
        if len(lines[0].encode()) + 1 > budget - 64 * (len(sections) - i - 1):
            lines[0] = f"{lines[0].split()[0]} 详见 --json"
            omitted += 1
        budget -= len(lines[0].encode()) + 1
    for heading, lines in sections.items():
        result.extend([heading, lines[0]])
        for line in lines[1:]:
            size = len(line.encode()) + 1
            if size <= budget:
                result.append(line)
                budget -= size
            else:
                omitted += 1
    if omitted:
        result.append(f"省略 {omitted} 条，可用 --since 起点 --json 回看。")
    return "\n".join(result)


def _build(s, p, since, at):
    start, seq, label = _start(s, p.id, since, at)
    scope = Event.project == p.id
    if timing._is_platform(p):
        scope = or_(scope, and_(Event.project == "_platform", Event.category == "系统", Event.text.startswith(timing.START)))
    boundary = Event.seq > seq if seq is not None else Event.time >= start
    events = list(s.scalars(select(Event).where(scope, boundary, Event.category != MARK).order_by(Event.seq)))
    data = {"project": p.id, "window": label, "sinceMs": start, "afterEvent": seq,
            "untilMs": max((e.time for e in events), default=start) if since is not None else at,
            "firstEvent": events[0].seq if events else None, "lastEvent": events[-1].seq if events else None,
            "empty": not events, "delivered": [], "handoffs": [], "failures": [], "decisions": [], "directories": [], "risks": [], "next": [],
            "metrics": {"metricVersion": outcome.METRIC_VERSION, "rework": [], "handoffs": [], "manualAmendments": [], "unknownRework": []}}
    if events:
        tasks = {t.id: t for t in s.scalars(select(Task).where(Task.project == p.id,
                                                               Task.id.in_({e.task for e in events if e.task})).order_by(Task.id))}
        by_task: dict[str, list[Dispatch]] = defaultdict(list)
        if tasks:
            for d in s.scalars(select(Dispatch).where(Dispatch.task.in_(list(tasks))).order_by(Dispatch.n)):
                by_task[d.task].append(d)
        ctx = outcome.load_context(s, list(tasks), start) if tasks else outcome.OutcomeContext()
        _delivery(s, p.id, events, data)
        for e in events:
            _classify(s, e, tasks.get(e.task), data, by_task, ctx)
        # RUN 事件本身没有主题。按运行编号精确关联，不能靠相邻事件或时间推测。
        runs = [int(r["run"][4:]) for r in data["failures"] if "run" in r and not r["task"]]
        links = {item.run: item for item in s.scalars(select(Integration).where(
            Integration.project == p.id, Integration.run.in_(runs)))}
        for row in data["failures"]:
            if row["task"] in tasks:
                row["status"] = tasks[row["task"]].status
            elif "run" in row and (item := links.get(int(row["run"][4:]))):
                row.update(topic=item.topic, integration=f"INT-{item.n}", tasks=item.tasks or [])
        _integration_results(s, data)
        _progress(s, events, tasks.values(), data)
        _metrics(s, events, list(tasks.values()), data, by_task, ctx)
    if stats := recheck.metrics(s, p, events):
        data["metrics"]["firstResolution"] = stats
    return _clean(data)


@command
def report(actor: Actor, project: str, since: str | None = None, full: bool = True):
    """项目写锁内复核租约、按序读取、生成并登记。回看不续租也不移动位置。"""
    require_manager(actor)
    coordinator_usage.ensure_fresh(coalesce_ms=0)
    with tx(bounded=True) as s:
        # sqlite3 默认在首个写语句时才开事务，先固定查询快照和写入顺序。
        s.connection().exec_driver_sql("BEGIN IMMEDIATE" if since is None else "BEGIN")
        p = get(s, Project, project, "项目")
        if since is None:
            lease.check_writer(s, actor, project)
        at = now()
        data = _build(s, p, since, at)
        result = data if full else {"text": _brief(data)}
        if since is None:
            s.add(Event(time=at, project=project, category=MARK, source=actor.source, actor=actor.label,
                        text="主会话生成项目汇报"))
        return result
