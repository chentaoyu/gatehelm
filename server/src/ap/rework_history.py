"""返修审计历史合并与运行时间线提取：兼容升级前旧事件，区分试跑、正式失败与正式通过。"""
from collections import defaultdict
from functools import lru_cache

from sqlalchemy import select
from sqlalchemy.orm import Session

from . import outcome
from .db import Dispatch, Event, Run, Step, Task, content_digest
from .rework_classify import clean_text, extract_first_failure, normalize_blocker_key

LEGACY_MATCH_KINDS = frozenset({"requirement_change", "review_pass", "review_changes", "send_back"})
REVIEW_CHANGES_PREFIX = "审查要求返修："
REVIEW_APPROVED_PREFIX = "审查通过（"
REVIEW_BODY_LIMIT = 300  # core.review 写事件时，把全部未关闭问题用“；”连接后只留前 300 字
MAX_RESTORE_STATES = 2000


def steps_for_runs(s: Session, run_ids: list[int]) -> dict[int, list[Step]]:
    out: dict[int, list[Step]] = defaultdict(list)
    if not run_ids:
        return out
    for x in s.scalars(select(Step).where(Step.run.in_(run_ids)).order_by(Step.run, Step.i)):
        out[x.run].append(x)
    return out


def handoff_records(t: Task, events: list[Event] | None = None, dispatches: list[Dispatch] | None = None) -> list[dict]:
    out: list[dict] = []
    seen_commits: set[str] = set()
    info = (t.delivery or {}).get("caseHandoff")
    if isinstance(info, dict):
        commit = str(info.get("commit") or "")
        seen_commits.add(commit[:7])
        out.append({
            "id": "HO-1",
            "kind": "case_handoff",
            "category": "case_handoff",
            "at": info.get("handedOffAt") or 0,
            "actor": info.get("actor") or "主会话",
            "dispatch": info.get("dispatch"),
            "commit": commit,
            "requirementsDigest": info.get("requirementsDigest") or content_digest(t),
            "reason": clean_text(info.get("summary") or "主会话用例交接", 200),
            "evidence": {"source": "handoff", "casesCount": info.get("casesCount")},
        })
    for e in events or ():
        if e.category == "任务" and e.text.startswith(outcome.HANDOFF_EVENT_PREFIX):
            if any(c and c in e.text for c in seen_commits):
                continue
            out.append({
                "id": f"E-{e.seq}",
                "kind": "case_handoff",
                "category": "case_handoff",
                "at": e.time,
                "actor": e.actor,
                "requirementsDigest": content_digest(t),
                "reason": clean_text(e.text, 200),
                "evidence": {"source": "handoff", "event": e.seq},
            })
    if not out and dispatches:
        for d in dispatches:
            if d.outcome == outcome.HANDOFF_OUTCOME:
                out.append({
                    "id": f"D-{d.n}",
                    "kind": "case_handoff",
                    "category": "case_handoff",
                    "at": d.finished_at or d.started_at,
                    "dispatch": f"D-{d.n}",
                    "requirementsDigest": content_digest(t),
                    "reason": "主会话用例交接",
                    "evidence": {"source": "handoff"},
                })
    return out


def legacy_entries(t: Task, events: list[Event], dispatches: list[Dispatch],
                   ctx: outcome.OutcomeContext | None = None) -> list[dict]:
    """解析升级前事件表中的返修、审查与要求修订记录，不改写原库。"""
    out: list[dict] = []
    cur_req = content_digest(t)
    for e in events:
        if e.category == "要求修订":
            out.append({
                "id": f"E-{e.seq}",
                "eventSeq": e.seq,
                "kind": "requirement_change",
                "category": "requirement_change",
                "at": e.time,
                "actor": e.actor,
                "requirementsDigest": f"rev:{e.seq}",
                "reason": clean_text(e.text, 200),
                "evidence": {"source": "amendment", "event": e.seq},
            })
        elif e.category == "任务" and e.text.startswith(REVIEW_APPROVED_PREFIX):
            out.append({
                "id": f"E-{e.seq}",
                "eventSeq": e.seq,
                "kind": "review_pass",
                "at": e.time,
                "actor": e.actor,
                "requirementsDigest": cur_req,
                "reason": clean_text(e.text, 200),
                "evidence": {"source": "review_pass", "event": e.seq},
            })
        elif e.category == "任务" and e.text.startswith(REVIEW_CHANGES_PREFIX):
            # 阻断键由 _restore_review_blockers 按任务 findings 原文还原，事件正文只是截断摘要。
            out.append({
                "id": f"E-{e.seq}",
                "eventSeq": e.seq,
                "kind": "review_changes",
                "category": "blocker",
                "at": e.time,
                "actor": e.actor,
                "requirementsDigest": cur_req,
                "reason": clean_text(e.text.removeprefix(REVIEW_CHANGES_PREFIX), 200),
                "evidence": {"source": "none", "event": e.seq},
            })
        elif e.category == "管理" and e.text.startswith("退回返修："):
            is_unknown = ctx is not None and outcome.is_low_confidence_return(e, dispatches, ctx)
            out.append({
                "id": f"E-{e.seq}",
                "eventSeq": e.seq,
                "kind": "send_back",
                "category": "no_evidence",
                "at": e.time,
                "actor": e.actor,
                "requirementsDigest": cur_req,
                "reason": clean_text(e.text.removeprefix("退回返修："), 200),
                "evidence": {"source": "legacy_unknown" if is_unknown else "none", "event": e.seq},
            })
    return out


def _advance(body: str, pos: int, text: str) -> int | None:
    """把一条问题接到摘要的已匹配位置之后，返回新位置；对不上返回 None。pos=-1 表示还没有问题。"""
    if pos == REVIEW_BODY_LIMIT:
        return pos  # 摘要已截满，后面的问题看不到，也不矛盾
    piece = text if pos < 0 else f"；{text}"
    rest = body[max(pos, 0):]
    if rest.startswith(piece):
        return max(pos, 0) + len(piece)
    return REVIEW_BODY_LIMIT if len(body) == REVIEW_BODY_LIMIT and piece.startswith(rest) else None


def _certain_open(texts: tuple[str, ...], options: list[list[tuple[int, set[int]]]],
                  bodies: tuple[str, ...]) -> list[set[int]] | None:
    """求每次审查时必定未关闭的问题。

    options[j] 是问题 j 可能的（提出轮次，可能的关闭轮次集合），问题按提出先后排列。逐条推演所有与摘要吻合的经过，
    只留下每种经过里都成立的结论。返回各轮的问题序号（同文问题取首个序号）；没有吻合的经过或分支过多时返回 None。
    """
    n = len(bodies)
    first = {text: j for j, text in reversed(list(enumerate(texts)))}
    start = (0, (-1,) * n)
    layers: list[dict[tuple, list[tuple[int, tuple]]]] = []
    states = {start}
    for text, opts in zip(texts, options, strict=True):
        layer: dict[tuple, list[tuple[int, tuple]]] = {}
        for state in states:
            born, positions = state
            edges = layer[state] = []
            for begin, ends in opts:
                if begin < born:
                    continue
                pos, mask = list(positions), 0
                for i in range(begin, max(ends) + 1):
                    if i in ends:
                        edges.append((mask, (begin, tuple(pos))))
                    if i == n or (moved := _advance(bodies[i], pos[i], text)) is None:
                        break
                    pos[i] = moved
                    mask |= 1 << (first[text] * n + i)
        layers.append(layer)
        states = {nxt for edges in layer.values() for _, nxt in edges}
        if len(states) > MAX_RESTORE_STATES:
            return None
    done = tuple(len(body) for body in bodies)
    certain: dict[tuple, int] = {state: 0 for state in states if state[1] == done}
    for layer in reversed(layers):
        before: dict[tuple, int] = {}
        for state, edges in layer.items():
            for mask, nxt in edges:
                if nxt in certain:
                    got = mask | certain[nxt]
                    before[state] = before[state] & got if state in before else got
        certain = before
    if start not in certain:
        return None
    return [{j for j in range(len(texts)) if certain[start] >> (j * n + i) & 1} for i in range(n)]


@lru_cache(maxsize=512)
def _open_by_review(findings: tuple[tuple[str, bool], ...],
                    reviews: tuple[tuple[str, bool, int | None], ...]) -> tuple[tuple[int, ...] | None, ...]:
    """按 findings（原文，是否已关闭）还原每次“要求返修”（摘要，其后是否审查通过，已知新增条数）时未关闭的问题。

    依据平台写入规则：问题只在要求返修时追加，只在审查时关闭，关闭后不再打开，审查通过时全部关闭。
    None 表示这次摘要与 findings 对不上。
    """
    n, m = len(reviews), len(findings)
    texts, bodies = tuple(text for text, _ in findings), tuple(body for body, _, _ in reviews)
    # 最近几轮若有结构化记录写明新增条数，就能确定这些问题是哪一轮提出的，不倒填到更早。
    begins: list[range] = [range(n)] * m
    left, last = m, n - 1
    while last >= 0 and (added := reviews[last][2]) is not None:
        low = max(left - added, 0)
        begins[low:left] = [range(last, last + 1)] * (left - low)
        left, last = low, last - 1
    begins[:left] = [range(last + 1)] * left
    stop = [next((k + 1 for k in range(i, n) if reviews[k][1]), n) for i in range(n)]
    passed_last = bool(n) and reviews[-1][1]
    options: list[list[tuple[int, set[int]]]] = []
    for (_, closed), begin in zip(findings, begins, strict=True):
        if closed:
            opts = [(b, {d for d in range(b + 1, stop[b] + 1) if d < n or passed_last}) for b in begin]
        else:
            opts = [(b, {n}) for b in begin if stop[b] == n and not passed_last]
        options.append([(b, ends) for b, ends in opts if ends])
    if (got := _certain_open(texts, options, bodies)) is not None:
        return tuple(tuple(sorted(x)) for x in got)
    # 事件不全、整体对不上时，只看单次摘要自身能确定的问题。
    alone = [_certain_open(texts, [[(0, {0, 1})]] * m, (body,)) for body in bodies]
    return tuple(tuple(sorted(x[0])) if x is not None else None for x in alone)


def _restore_review_blockers(t: Task, unclaimed: list[dict], audit_entries: list[dict], events: list[Event]) -> None:
    """给升级前的“要求返修”记录补上当轮阻断，与新审查同一取键口径。证据不足的只保留历史，不推测。"""
    pending = {x["eventSeq"]: x for x in unclaimed if x.get("kind") == "review_changes"}
    if not pending:
        return
    added: dict[int, int] = {}
    known_keys: dict[str, str] = {}
    for entry in audit_entries:
        if entry.get("kind") != "review_changes":
            continue
        seq, count = _entry_event_seq(entry), entry.get("newFindings")
        if seq is not None and isinstance(count, int):
            added[seq] = count
        for label, key in zip(entry.get("blockerLabels") or [], entry.get("blockerKeys") or [], strict=False):
            known_keys.setdefault(label, key)
    seqs: list[int] = []
    reviews: list[tuple[str, bool, int | None]] = []
    for e in events:
        if e.category != "任务":
            continue
        if e.text.startswith(REVIEW_CHANGES_PREFIX):
            seqs.append(e.seq)
            reviews.append((e.text.removeprefix(REVIEW_CHANGES_PREFIX), False, added.get(e.seq)))
        elif e.text.startswith(REVIEW_APPROVED_PREFIX) and reviews:
            reviews[-1] = (reviews[-1][0], True, reviews[-1][2])
    findings = tuple(
        (str(f.get("text") or ""), bool(f.get("resolution")))
        for f in (t.findings or []) if isinstance(f, dict) and f.get("blocking")
    )
    for seq, (body, _, _), found in zip(seqs, reviews, _open_by_review(findings, tuple(reviews)), strict=True):
        if (entry := pending.get(seq)) is None:
            continue
        truncated = len(body) >= REVIEW_BODY_LIMIT
        if found is not None:
            texts = [findings[j][0] for j in found]
        else:
            texts = [] if truncated else [body]  # 没有原文可对照时，完整摘要整体算一项，不按“；”拆
        blockers: dict[str, str] = {}
        for text in texts:
            label = clean_text(text, 300)
            if key := known_keys.get(label) or normalize_blocker_key("finding", label):
                blockers.setdefault(key, label)
        keys, labels = list(blockers), list(blockers.values())
        entry.update({
            "blockerKey": keys[0] if keys else None,
            "blockerKeys": keys,
            "blockerLabel": labels[0] if labels else "",
            "blockerLabels": labels,
            "findings": labels,
            "evidence": {
                "source": "review_finding" if keys else "none",
                "event": seq,
                **({"truncated": True} if truncated else {}),
            },
        })


def _entry_event_seq(entry: dict) -> int | None:
    seq = entry.get("eventSeq")
    if seq is None and isinstance(entry.get("evidence"), dict):
        seq = entry["evidence"].get("event")
    return int(seq) if isinstance(seq, int) and not isinstance(seq, bool) else None


def _is_before_rev(leg: dict, rc: dict) -> bool:
    leg_seq = _entry_event_seq(leg)
    rc_seq = _entry_event_seq(rc)
    if leg_seq is not None and rc_seq is not None:
        return leg_seq < rc_seq
    return int(leg.get("at") or 0) < int(rc.get("at") or 0)


def merge_entries(t: Task, audit_entries: list[dict], events: list[Event], dispatches: list[Dispatch],
                  ctx: outcome.OutcomeContext | None = None) -> list[dict]:
    """合并升级前历史事件与结构化 reworkAuditV1 条目，1 对 1 去重避免重复计数或丢史。"""
    legacy = legacy_entries(t, events, dispatches, ctx)
    if not audit_entries:
        unclaimed = legacy
    else:
        claimed: set[int] = set()
        seq_to_idx = {
            seq: i for i, item in enumerate(legacy) if (seq := _entry_event_seq(item)) is not None
        }
        unmatched_audit: list[dict] = []
        for entry in audit_entries:
            if "eventSeq" in entry:
                ev_seq = _entry_event_seq(entry)
                if ev_seq is not None and ev_seq in seq_to_idx and seq_to_idx[ev_seq] not in claimed:
                    claimed.add(seq_to_idx[ev_seq])
                continue
            ev_seq = _entry_event_seq(entry)
            if ev_seq is not None and ev_seq in seq_to_idx and seq_to_idx[ev_seq] not in claimed:
                claimed.add(seq_to_idx[ev_seq])
            else:
                unmatched_audit.append(entry)

        # 兼容无 eventSeq 的旧版结构化条目：按 kind + actor + reason + 最接近时间 1 对 1 匹配
        for entry in unmatched_audit:
            kind = entry.get("kind")
            if kind not in LEGACY_MATCH_KINDS:
                continue
            if kind == "requirement_change" and (entry.get("evidence") or {}).get("source") == "task_edit":
                continue
            e_at = int(entry.get("at") or 0)
            e_actor = entry.get("actor") or ""
            e_reason = clean_text(entry.get("reason") or "", 120)
            best_i: int | None = None
            best_score: tuple[int, int, int] | None = None
            for i, leg in enumerate(legacy):
                if i in claimed or leg.get("kind") != kind:
                    continue
                dt = abs(int(leg.get("at") or 0) - e_at)
                if dt > 5000:
                    continue
                actor_diff = 0 if (not e_actor or not leg.get("actor") or leg.get("actor") == e_actor) else 1
                leg_reason = clean_text(leg.get("reason") or "", 120)
                reason_diff = (
                    0 if (not e_reason or not leg_reason or e_reason == leg_reason
                          or e_reason in leg_reason or leg_reason in e_reason)
                    else 1
                )
                score = (actor_diff, reason_diff, dt)
                if best_score is None or score < best_score:
                    best_score = score
                    best_i = i
            if best_i is not None:
                claimed.add(best_i)
        unclaimed = [item for i, item in enumerate(legacy) if i not in claimed]
    _restore_review_blockers(t, unclaimed, audit_entries, events)

    cur_req = content_digest(t)
    rev_entries = sorted(
        [x for x in [*audit_entries, *unclaimed] if x.get("kind") == "requirement_change"],
        key=lambda x: (int(x.get("at") or 0), _entry_event_seq(x) or 0),
    )
    for leg in unclaimed:
        if leg.get("kind") == "requirement_change":
            continue
        assigned = cur_req
        for rc in rev_entries:
            if _is_before_rev(leg, rc):
                assigned = rc.get("previousRequirementsDigest") or f"legacy:before:{rc.get('id')}"
                break
        leg["requirementsDigest"] = assigned

    merged = [*unclaimed, *audit_entries]
    merged.sort(key=lambda x: (
        int(x.get("at") or 0),
        0 if str(x.get("id") or "").startswith("E-") else 1,
        _entry_event_seq(x) or 0,
        int(x.get("seq") or 0),
    ))
    return merged


def run_timeline_entries(t: Task, runs: list[Run], steps_by_run: dict[int, list[Step]],
                         entries: list[dict]) -> list[dict]:
    """提取未关联失败运行首败（区分试跑与正式）与正式通过运行，供诊断分列与清零。"""
    linked_runs = {
        (e.get("evidence") or {}).get("run")
        for e in entries
        if isinstance(e.get("evidence"), dict) and (e.get("evidence") or {}).get("run")
    }
    recorded_commit_keys = {
        (e.get("commit"), k)
        for e in entries
        if e.get("kind") in ("review_changes", "send_back")
        for k in (e.get("blockerKeys") or ([e.get("blockerKey")] if e.get("blockerKey") else []))
        if k
    }
    rev_times = sorted(
        (int(e.get("at") or 0), e.get("previousRequirementsDigest"), e.get("requirementsDigest"))
        for e in entries
        if e.get("kind") == "requirement_change"
    )
    cur_req = content_digest(t)

    def _req_at(ts: int) -> str:
        for rev_at, prev_req, _ in rev_times:
            if ts < rev_at:
                return prev_req or f"before:{rev_at}"
        return cur_req

    out: list[dict] = []
    for r in sorted(runs, key=lambda x: x.n):
        run_id = f"RUN-{r.n}"
        if r.status == "通过" and not r.trial:
            at = r.finished_at or r.started_at
            out.append({
                "id": run_id,
                "kind": "run_pass",
                "at": at,
                "commit": r.commit,
                "runNum": r.n,
                "trial": False,
                "requirementsDigest": _req_at(at),
                "reason": "正式测试通过",
                "evidence": {"source": "run_pass", "run": run_id},
            })
            continue
        if r.status != "失败":
            continue
        run_steps = steps_by_run.get(r.n, [])
        passed_steps = [clean_text(x.name, 100) for x in run_steps if x.state == "pass" and x.name] if not r.trial else []
        if run_id in linked_runs:
            if passed_steps:
                for e in entries:
                    if isinstance(e.get("evidence"), dict) and e["evidence"].get("run") == run_id:
                        e.setdefault("passedSteps", passed_steps)
                        e.setdefault("runNum", r.n)
            continue
        ff = extract_first_failure(r, run_steps)
        if not ff:
            continue
        cat = ff["reworkCategory"]
        key = None
        label = ff["failureName"] or ff["message"] or f"{run_id} 失败"
        if cat == "blocker":
            key = normalize_blocker_key(ff["firstFailureCategory"], ff["failureName"] or ff["message"])
            if not r.trial and key and (r.commit, key) in recorded_commit_keys:
                continue
        out.append({
            "id": run_id,
            "kind": "run_failure",
            "category": cat,
            "trial": bool(r.trial),
            "runNum": r.n,
            "stepName": ff["stepName"],
            "passedSteps": passed_steps,
            "at": ff["at"],
            "commit": r.commit,
            "requirementsDigest": _req_at(ff["at"]),
            "blockerKey": key,
            "blockerLabel": label,
            "reason": clean_text(ff["message"] or label, 200),
            "evidence": {
                "source": "run_first_failure",
                "run": run_id,
                "trial": bool(r.trial),
                "stepName": ff["stepName"],
                "firstFailureCategory": ff["firstFailureCategory"],
                "failureName": ff["failureName"],
                "exitCode": ff["exitCode"],
            },
        })
    return out
