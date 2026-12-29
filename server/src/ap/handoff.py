"""主会话先写用例后交实现的专用交接动作。保留清单与要求版本，不制造虚假返修。"""
import json
import re

from sqlalchemy import select

from . import git as g
from . import limits, task_admin
from . import test_admission as admission
from .config import Refused, digest
from .core import (
    LABEL,
    Actor,
    claim,
    command,
    dispatches,
    get,
    refuse,
    require_manager,
    trusted_config,
)
from .db import Project, Run, Task, content_digest, hold_writes, log, now, read, tx
from .outcome import HANDOFF_EVENT_PREFIX, HANDOFF_OUTCOME, is_directory_dispatch

HANDOFF_VERSION = "v1"
DEFAULT_SUMMARY = "主会话先写新增用例并交接给实现"


def carry(t: Task) -> dict:
    """实现 Worker 交付时保留早先登记的用例交接元信息，供任务书、历史报告与对账读取。"""
    info = (t.delivery or {}).get("caseHandoff")
    return {"caseHandoff": info} if isinstance(info, dict) else {}


def show_fields(t: Task) -> dict:
    """供 ap show 返回当前要求版本与已登记的用例交接摘要。"""
    info = (t.delivery or {}).get("caseHandoff")
    out: dict = {"requirementsDigest": content_digest(t)}
    if isinstance(info, dict):
        out["caseHandoff"] = {
            "commit": str(info.get("commit") or "")[:7],
            "casesCount": info.get("casesCount"),
            "requirementsDigest": info.get("requirementsDigest"),
            "handedOffAt": info.get("handedOffAt"),
        }
    return out


def brief_lines(t: Task, is_review: bool) -> list[str]:
    """把已登记的主会话用例交接写进实现与审查任务书，保持清单约束一致。"""
    delivery = t.delivery or {}
    info = delivery.get("caseHandoff")
    cases = delivery.get("testCases") or []
    if not isinstance(info, dict):
        return []
    commit = str(info.get("commit") or "")[:7]
    req = str(info.get("requirementsDigest") or "")[:12]
    count = info.get("casesCount") or len(cases)
    if is_review:
        return [f"用例交接基线：主会话于提交 {commit} 预先登记 {count} 条新增用例（要求版本 {req}），须随本次交付清单逐项核对。", ""]
    note = str(info.get("summary") or "").strip()
    fence = "`" * max(3, 1 + max(map(len, re.findall("`+", note)), default=0))
    lines = [
        "## 主会话用例交接",
        "",
        f"主会话已于提交 {commit} 写入并登记 {count} 条新增用例（要求版本 {req}）。",
        "请在现有分支上完成实现并让全部检查通过；不要在清单外新增用例，也不要擅自删除或削弱已交接用例（需要调整请用 ap ask）。",
        *[f"- 已登记用例：{row['case']}" for row in cases if isinstance(row, dict) and row.get("case")],
    ]
    if note:
        lines += ["", "交接说明：", "", fence, note, fence]
    return [*lines, ""]


def _cases_digest(rows: list[dict]) -> str:
    return digest(json.dumps(rows, ensure_ascii=False, sort_keys=True).encode())


def _idempotent_match(t: Task, commit: str, tests: str | None, cases_digest: str, seen: str | None, req_digest: str | None) -> dict | None:
    if t.status != "ready":
        return None
    delivery = t.delivery or {}
    info = delivery.get("caseHandoff")
    if not isinstance(info, dict):
        return None
    cur_seen = task_admin.edit_digest(t)
    cur_req = content_digest(t)
    if req_digest is not None and req_digest.strip() != cur_req:
        return None
    if info.get("requirementsDigest") != cur_req:
        return None
    if delivery.get("commit") != commit or info.get("commit") != commit or info.get("testsHash") != tests or info.get("casesDigest") != cases_digest:
        return None
    if seen is not None:
        same_snapshot = info.get("taskDigest") == cur_seen and seen == info.get("sourceDigest")
        if seen != cur_seen and not same_snapshot:
            return None
    return info


def _validate_state(s, t: Task, ds: list):
    """限定合法状态：仅允许手动建目录的执行中/未审待审查，或已建目录的就绪任务。"""
    if t.status not in ("running", "review", "ready"):
        raise Refused(
            f"任务是“{LABEL[t.status]}”，只有执行中、待审查或已建目录的就绪任务可以执行用例交接",
            next=f"用 ap show {t.id} 核对任务状态",
        )
    if run_n := s.scalar(select(Run.n).where(Run.task == t.id, Run.status == "运行中")):
        raise Refused(f"{t.id} 的测试 RUN-{run_n} 仍在运行或排队，请等待结束")
    if t.status == "running":
        running_impl = [d for d in ds if d.state == "running" and d.kind != "审查"]
        running_rev = [d for d in ds if d.state == "running" and d.kind == "审查"]
        if running_rev:
            raise Refused(f"{t.id} 有在途审查 D-{running_rev[0].n}，不能执行用例交接")
        if not running_impl:
            raise Refused(f"{t.id} 没有在途手动工作目录派工，不能执行用例交接")
        target = running_impl[-1]
        if not is_directory_dispatch(t, target):
            raise Refused(f"当前在途派工 D-{target.n} 是实现 Worker，不能执行主会话用例交接")
        return target
    if t.status == "review":
        if running := [d for d in ds if d.state == "running"]:
            raise Refused(f"{t.id} 有在途派工 D-{running[0].n}，不能执行用例交接")
        if t.test_review or t.verified:
            raise Refused(f"{t.id} 已有审查或验证记录，不能再转为用例交接")
        last_impl = next((d for d in reversed(ds) if d.kind != "审查"), None)
        if not last_impl or not is_directory_dispatch(t, last_impl) or last_impl.outcome not in (None, HANDOFF_OUTCOME):
            raise Refused("当前待审查交付来自实现 Worker，不能直接转为用例交接")
        return last_impl
    # status == "ready"
    if running := [d for d in ds if d.state == "running"]:
        raise Refused(f"{t.id} 有在途派工 D-{running[0].n}，不能执行用例交接")
    if not g.worktree(t.id).exists() or not t.base:
        raise Refused(
            "尚未建立任务工作目录，不能执行用例交接",
            next=f"先建目录并提交新增用例：ap dispatch {t.id} --agent <agent> --model <model> --manual",
        )
    return None


def _receipt(t: Task, commit: str, files_count: int, tests: str, rows: list[dict], req_digest: str,
             idempotent: bool, dispatch_n: int | None = None, warnings: list[str] | None = None) -> dict:
    return {
        "task": t.id,
        "status": LABEL[t.status],
        "commit": commit[:7],
        "files": files_count,
        "risk": t.risk,
        "tests": tests[:8],
        "casesCount": len(rows),
        "testCases": rows,
        **({"testWarnings": warnings} if warnings else {}),
        "requirementsDigest": req_digest,
        "digest": task_admin.edit_digest(t),
        "idempotent": idempotent,
        **({"existing": True} if idempotent else {}),
        **({"dispatch": f"D-{dispatch_n}"} if dispatch_n else {}),
        "next": f"派实现 Worker：ap dispatch {t.id} --auto",
    }


@command
def handoff_cases(actor: Actor, task: str, cases: str | list | None = None, summary: str = "",
                  seen: str | None = None, requirements_digest: str | None = None,
                  tokens: int | None = None, no_tokens: str | None = None) -> dict:
    """主会话先写新增用例并交接给实现：校验租约、状态、清单和当前要求版本，保留清单且不计返修。"""
    from .lease import check_writer
    from .workers import fetch_main

    require_manager(actor)
    summary_text = (summary or "").strip() or DEFAULT_SUMMARY
    limits.check(("--summary", summary_text, limits.SUMMARY))

    with read() as s:
        t = get(s, Task, task, "任务")
        check_writer(s, actor, t.project)
        if cases is None:
            raise Refused("用例交接必须附上新增用例清单", next="用 --cases-file 指定清单，格式见 docs/TESTING.md")
        rows = admission.manifest(cases)
        cases_hash = _cases_digest(rows)
        ds = dispatches(s, task)
        _validate_state(s, t, ds)
        p = s.get(Project, t.project)
        cfg, pid, scope, old_base = trusted_config(p), t.project, t.scope, t.base
        cur_req = content_digest(t)
        if requirements_digest is not None and requirements_digest.strip() != cur_req:
            raise Refused("任务要求版本已变化，请核对当前要求后再执行用例交接", next=f"ap show {task}")
        old_seen = task_admin.edit_digest(t)
        wt = g.worktree(task)
        commit = g.git(wt, "rev-parse", "HEAD")
        dirty = bool(g.git(wt, "status", "--porcelain"))
        tests = g.tests_hash(pid, cfg, commit)
        if not dirty and (existing := _idempotent_match(t, commit, tests, cases_hash, seen, requirements_digest)):
            base = g.git(wt, "merge-base", commit, fetch_main(p))
            return _receipt(t, commit, len(g.changed(wt, base)), tests or "", (t.delivery or {}).get("testCases", rows),
                            existing["requirementsDigest"], True, warnings=(t.delivery or {}).get("testWarnings"))
        if seen is not None and seen != old_seen:
            raise Refused("内容已被改过，请刷新后重试")
        t.base = base = g.git(wt, "merge-base", commit, fetch_main(p))
        files, missing = g.changed(wt, base), []
        if dirty:
            missing.append("工作目录还有没提交的改动")
        if outside := sorted(files - g.changed(wt, base, *scope)):
            missing.append(f"改动超出范围：{'、'.join(outside[:5])}{f' 等 {len(outside)} 个文件' if len(outside) > 5 else ''}")
        if not tests:
            missing.append("没有测试代码")
        if not files and cfg["tests"] == "project":
            missing.append("没有任何改动")
        scan = admission.inspect_delivery(t, cfg, commit, tests)

    if missing:
        refuse(pid, task, "用例交接", [*missing, *scan.additions], admission.hint(actor, task, action="handoff") if scan.additions else None)

    high = g.changed(wt, base, *cfg["risk_high"]) if cfg.get("risk_high") else set()
    with hold_writes(), tx() as s:
        t = get(s, Task, task, "任务")
        check_writer(s, actor, t.project)
        if not dirty and (existing := _idempotent_match(t, commit, tests, cases_hash, seen, requirements_digest)):
            return _receipt(t, commit, len(files), tests or "", (t.delivery or {}).get("testCases", rows),
                            existing["requirementsDigest"], True, warnings=(t.delivery or {}).get("testWarnings"))
        if seen is not None and seen != task_admin.edit_digest(t):
            raise Refused("内容已被改过，请刷新后重试")
        if requirements_digest is not None and requirements_digest.strip() != content_digest(t):
            raise Refused("任务要求版本已变化，请核对当前要求后再执行用例交接", next=f"ap show {task}")
        ds = dispatches(s, task)
        target = _validate_state(s, t, ds)
        if t.base != old_base:
            raise Refused("用例交接检查期间基线有变，请重新执行")
        if t.criteria != scan.task.criteria or t.delivery != scan.task.delivery:
            raise Refused("用例交接检查期间验收标准或交付记录有变，请核对后重新执行")

        source_digest = task_admin.edit_digest(t)
        t.base = base
        admitted = admission.admit(s, t, actor, scan, rows, action="handoff")
        at = now()
        if high and t.risk != "high":
            t.risk = "high"
            log(s, pid, f"改动了高风险文件，风险等级自动调为高：{sorted(high)[0]}", task=task)
        final_req = content_digest(t)

        closed_n: int | None = None
        if target is not None:
            target.state = "finished"
            target.action = "用例交接完成"
            target.outcome = HANDOFF_OUTCOME
            target.last_beat = at
            target.finished_at = at
            target.problem = None
            target.settled = True
            target.ref = target.ref or f"handoff:{actor.session or actor.label}:D-{target.n}"
            claim(target, tokens, no_tokens or "主会话用例交接")
            closed_n = target.n

        t.test_review = t.verified = None
        previous_updated = t.updated_at
        t.status = "ready"
        t.updated_at = max(previous_updated + 1, at)
        handoff_meta = {
            "version": HANDOFF_VERSION,
            "commit": commit,
            "testsHash": tests,
            "requirementsDigest": final_req,
            "sourceDigest": source_digest,
            "taskDigest": task_admin.edit_digest(t),
            "casesCount": len(admitted["testCases"]),
            "casesDigest": cases_hash,
            "actor": actor.label,
            "session": actor.session,
            "dispatch": f"D-{closed_n}" if closed_n else None,
            "handedOffAt": at,
            "summary": summary_text,
        }
        t.delivery = {
            "branch": f"ap/{task}",
            "commit": commit,
            "files": len(files),
            "merged": False,
            "summary": summary_text,
            **admitted,
            "caseHandoff": handoff_meta,
        }
        log(
            s,
            pid,
            f"{HANDOFF_EVENT_PREFIX}提交 {commit[:7]}，登记 {len(admitted['testCases'])} 条清单用例（要求版本 {final_req[:12]}），移交实现",
            task=task,
            category="任务",
            source=actor.source,
            actor=actor.label,
        )
        return _receipt(t, commit, len(files), tests or "", admitted["testCases"], final_req, False, closed_n,
                        warnings=admitted.get("testWarnings"))
