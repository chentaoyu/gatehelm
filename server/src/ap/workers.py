"""启动 Worker。服务负责检查、令牌和任务书；真正启动由命令行在主会话的环境里调用 Orca，完成后 Orca 才能唤醒主会话。"""
import json
import os
import re
import shlex
import subprocess
import sys
import time
from pathlib import Path
from typing import Literal

import typer
from sqlalchemy import select

from . import git as g
from . import handoff, limits, monitor_events, proofs, review_policy, worker_space
from .clients import UPDATE_GUARD
from .config import DATA, PORT, PROJECTS, Refused, digest, install_mode, scope_matches
from .core import (
    LABEL,
    PENDING,
    Actor,
    command,
    current_tests,
    dispatches,
    get,
    number,
    require_active,
    task_admin,
    trusted_config,
)
from .db import Artifact, Dispatch, Event, Project, Run, Task, log, now, read, tx
from .worker_space import folder

# Worker 能做的事。令牌只对一次派工有效，结束后失效
COMMON = {"show", "progress", "test", "run_status", "excerpt", "ask"}
ALLOWED = {"实现": COMMON | {"submit"}, "返修": COMMON | {"submit"}, "审查": COMMON | {"review"}}


STARTING = "正在启动"
START_UNKNOWN = "启动结果不明，需要核实"
PREPARE_FAILED = "没有准备好任务书"


def worker_actor(token: str) -> Actor | None:
    with read() as s:
        d = s.scalar(select(Dispatch).where(Dispatch.token_hash == digest(token.encode()), Dispatch.state == "running"))
        return Actor("worker", f"Worker D-{d.n}", d.n) if d else None


def check_worker(actor: Actor, name: str, args: dict) -> None:
    """Worker 只能操作自己的任务，而且只能做自己角色的事。"""
    with read() as s:
        d = s.get(Dispatch, actor.dispatch)
        if name not in ALLOWED[d.kind]:
            raise Refused(f"{d.kind} Worker 不能执行这个操作", next="需要时用 ap ask 交给主会话决定")
        task = args.get("task")
        if name == "run_status":
            reference = str(args.get("reference") or args.get("run") or "")
            task = get(s, Run, number(reference, "RUN"), "运行").task if reference.startswith("RUN-") else reference
        elif name == "excerpt":
            task = get(s, Run, get(s, Artifact, number(str(args.get("artifact")), "A"), "文件").run, "运行").task
        if task != d.task:
            raise Refused(f"只能操作自己的任务 {d.task}")
    if name == "test" and not args.get("trial"):
        raise Refused("正式测试由主会话启动", next="加 --trial 试跑")
    if actor.dispatch:
        if name in ("submit", "review"):
            monitor_events.dispatch_finishing(actor.dispatch)
        else:
            monitor_events.dispatch_activity(actor.dispatch)


def match_rules(cfg: dict, scope: list[str]) -> tuple[list[str], list[str]]:
    """按任务允许修改范围切片命中项目规则，避免全量规范塞爆 Worker 上下文。"""
    read_files: list[str] = []
    notes: list[str] = []
    seen_files, seen_notes = set(), set()
    for rule in cfg.get("rules") or []:
        pats = rule.get("match") or []
        if not any(scope_matches(sc, pat) for sc in scope for pat in pats):
            continue
        for f in rule.get("read") or []:
            if f not in seen_files and len(read_files) < 6:
                seen_files.add(f)
                read_files.append(f)
        for n in rule.get("notes") or []:
            text = n.strip()[:160]
            if text and text not in seen_notes and len(notes) < 8:
                seen_notes.add(text)
                notes.append(text)
    return read_files, notes


def brief(s, d: Dispatch, t: Task) -> str:
    """任务书。只写目标、边界、裁决和命令，内容由 Worker 自己到文件里读。"""
    from .lease import rulings  # lease 经 routing 间接依赖本模块

    cfg = trusted_config(s.get(Project, t.project))
    ap = shlex.quote(str(folder(d.n) / "ap"))
    text_file = lambda name: shlex.quote(str(folder(d.n) / name))  # noqa: E731
    how = f"正文先写进文件再传入，反引号、引号和换行都会原样保存；文件名写 `-` 则从标准输入读取。文件放在工作目录之外，例如 `{folder(d.n)}` 目录里"
    decided = rulings(s, t.id)
    summary = (t.delivery or {}).get("summary") or ""
    fence = "`" * max(3, 1 + max(map(len, re.findall("`+", summary)), default=0))  # 比正文里的反引号都长，正文不能冒充任务书的其他章节
    tests = str(PROJECTS / t.project / "tests") if cfg["tests"] == "platform" else "项目内：" + "、".join(cfg["test_files"])
    extra_reads, rule_notes = match_rules(cfg, t.scope)
    read_list = list(dict.fromkeys([*(cfg.get("instructions") or []), *extra_reads]))
    revisions = list(s.scalars(select(Event.text).where(Event.task == t.id, Event.category == "要求修订").order_by(Event.seq))) if d.kind == "审查" else []
    attachments, proof_args = proofs.brief(t, d.kind == "审查", folder(d.n))
    exception = "（上述验收附件除外）" if attachments and d.kind == "审查" else ""
    lines = [
        f"# {t.id} {t.title}（{d.kind}，D-{d.n}）", "",
        f"工作目录：{g.worktree(t.id)}", f"测试代码：{tests}",
        *([f"先读：{'、'.join(read_list)}"] if read_list else []),
        "", f"目标：{t.goal}", f"不做：{t.non_goals}", f"允许修改：{'、'.join(t.scope)}", "",
        *([] if not rule_notes else ["## 范围规范", *[f"- {n}" for n in rule_notes], ""]),
        "验收标准：", *[f"{i}. {c['text']}" for i, c in enumerate(t.criteria, 1)], "",
        *([] if not revisions else ["## 要求修订（按时间先后）", "", *revisions, ""]),
        *([] if not decided else ["## 主会话裁决", "", "按时间先后排列。", "", *[f"{i}. {x}" for i, x in enumerate(decided, 1)], ""]),
        *handoff.brief_lines(t, d.kind == "审查"),
        *([] if d.kind != "审查" or not summary else ["## 交付说明", "", "实现者自述，须核实，不是裁决。", "", fence, summary, fence, ""]),
        *([] if not t.findings else ["之前提出的问题：", *[f"{i}. {f['text']}{'（已处理）' if f.get('resolution') else ''}" for i, f in enumerate(t.findings, 1)], ""]),
        *attachments,
        "## 验证临时目录", "",
        f"可再生验证输出只放在 `{folder(d.n) / 'scratch'}`，每次派工软预算 {worker_space.BUDGET_BYTES // 1024**2} MiB。",
        f"正式验收附件、交付摘要、审查意见和复现脚本等持久文件放在 `{folder(d.n)}` 下，留在 scratch 之外。",
        "按流比较新旧数据，只保留汇总、差异样本和复现命令。超预算先收缩可再生输出。平台核对预算时不会删除文件或阻止交付。任务合入满 24 小时后，平台才会自动回收 scratch 中可识别的可再生文件。", "",
        "## 平台命令", "", f"只用这个命令，它带有你的身份：`{ap}`",
        f"- 自查本次派工用量：`{ap} show {t.id}`，查看 scratch 字段。提交或登记审查时也会核对一次。",
        f"- 报告进展：`{ap} note {t.id} '正在…'`",
        f"- 试跑测试：先 `git commit` 再运行 `{ap} test {t.id} --trial --wait`（流水线只测试已提交的 HEAD）。不要自己跑全量测试",
        f"- 看日志片段：`{ap} excerpt A-编号 --grep 关键字`。不要读取截图、录像和完整日志{exception}",
        f"- 需要主会话决定：`{ap} ask {t.id} '问题' --option 甲 --option 乙`", "", "## 交付", "",
    ]
    if d.kind == "审查":
        lines += [
            "你是独立审查者。**不要修改任何文件，也不要提交代码。**",
            "核对实现、临时验证及反向验证。功能不符合验收标准、原有测试失效或清单外新增用例须返修。缺少测试只写建议，不作为返修理由。",
            "逐项核对主会话交付的清单和代码，人工检查动态写法、旧用例内的新场景、改名、移动、合并、删除及数据替换。",
            *[f"交付清单：{json.dumps(row, ensure_ascii=False)}" for row in (t.delivery or {}).get("testCases", [])],
            *(t.delivery or {}).get("testWarnings", []),
            f"{how}。工作目录里有新文件时，审查会被拒绝登记。", "",
            f"- 通过：`{ap} review {t.id} --verdict pass --note-file {text_file('note.md')}`，写明依据和看了哪些文件，最多 {limits.REVIEW_NOTE} 字",
            *(["  先逐条核实“之前提出的问题”，确认已处理的加 `--resolved 序号`（可写多次）。没处理的不能通过"] if any(not f.get("resolution") for f in t.findings) else []),
            f"- 需要返修：`{ap} review {t.id} --verdict changes --finding-file {text_file('finding-1.md')}`，写明文件、行号、问题和后果；一个文件是一条，可写多次，每条最多 {limits.FINDING} 字",
        ]
    else:
        lines += ["不增加测试用例，包括新函数、测试块、参数组、子测试数据及旧用例里的新场景。只有主会话能设计和写入新用例，交付时附清单，由另一家模型审查。",
                  "用工作目录外的临时脚本验证，必须有反向验证。交付说明列出命令、结果和建议长期保留的检查，旧断言不适用时写明哪一条及原因。",
                  "在工作目录里完成修改并提交（不要推送），试跑通过后：", f"`{ap} submit {t.id} --summary-file {text_file('summary.md')}{proof_args}`", "",
                  f"交付说明写明改了什么，最多 {limits.SUMMARY} 字。{how}，不要提交进仓库。"]
    return "\n".join([*lines, "", "登记成功后，再按 Orca 的要求报告完成。报告只写结论，不要粘贴日志。"]) + "\n"


@command
def prepare_worker(actor: Actor, dispatch: str, quota_waived: str | None = None) -> dict:
    """生成令牌、专用命令和任务书。令牌只写在权限为 600 的文件里，不出现在任务书中。"""
    from . import dispatch_quota
    from .dispatch_decision import check_start

    prepared: tuple[int, int] | None = None
    info: dict | None = None
    with dispatch_quota.skip_model_sync(), tx() as s:
        d = get(s, Dispatch, number(dispatch, "D"), "派工")
        t = get(s, Task, d.task, "任务")
        refusal = check_start(s, t, d, quota_waived)
        if refusal is None:
            if d.token_hash:
                return {**_brief_info(t, d, dispatch), "existing": True}
            info = _issue_worker(s, actor, t, d, dispatch, quota_waived)
            prepared = (d.n, d.last_beat)
    if prepared is not None and info is not None:
        from .monitor import unregistered_deadline

        monitor_events.dispatch_prepared(prepared[0], unregistered_deadline(prepared[1]))
        return info
    raise refusal


def _brief_info(t, d, dispatch):
    return {"dispatch": dispatch, "brief": str(folder(d.n) / "brief.md"), "title": f"{t.id} {d.kind}：{t.title}"[:80],
            "path": str(g.worktree(t.id)), "repo": str(g.repo(t.project))}


def _issue_worker(s, actor, t, d, dispatch, quota_waived):
    import secrets

    from .dispatch_decision import clean

    task_brief = brief(s, d, t)
    if quota_waived is not None:
        log(s, t.project, f"D-{d.n} 未做额度检查，原因：{clean(quota_waived)}", task=t.id, source=actor.source, actor=actor.label)
    token = secrets.token_urlsafe(32)
    d.token_hash, d.action = digest(token.encode()), STARTING
    home = folder(d.n)
    worker_space.prepare(d.n)
    (home / "token").touch(mode=0o600)
    (home / "token").write_text(token)
    script = home / "ap"
    # 流水线可能复用装有旧版 ap 的解释器。专用命令要与生成任务书的服务同版，也不要从任务目录导入同名模块。
    modules = shlex.quote(str(Path(__file__).resolve().parents[1]))
    guard = UPDATE_GUARD if install_mode() == "installed" else ""
    script.write_text(f"#!/bin/sh\nexport AP_TOKEN_FILE={shlex.quote(str(home / 'token'))} AP_HOME={shlex.quote(str(DATA.parent))} "
                      f"AP_PORT={PORT} PYTHONPATH={modules}\n"
                      'export PYTHONPYCACHEPREFIX="$AP_HOME/pycache"\n'
                      f"{guard}exec {shlex.quote(sys.executable)} -P -m ap \"$@\"\n")
    script.chmod(0o700)
    (home / "brief.md").write_text(task_brief)
    return _brief_info(t, d, dispatch)


@command
def worker_started(actor: Actor, dispatch: str, result: Literal["started", "failed", "unknown"], ref: str | None = None, detail: str = "",
                   undelivered: bool = False) -> dict:
    """登记启动结果。确认没启动才退回；结果不明时保留，不自动重派，避免两个 Worker 同时修改。"""
    notify: tuple[str, int, int | bool] | None = None
    with tx() as s:
        d = get(s, Dispatch, number(dispatch, "D"), "派工")
        t = get(s, Task, d.task, "任务")
        from .dispatch_decision import clean, launched, prepare_rejected
        ref = clean(ref, 128)
        prepare_failed = result == "failed" and detail == PREPARE_FAILED and not (ref or undelivered)
        # CLI 只知道本次没能拿到任务书，不能据此撤销早先的发放或启动回执。
        preserve = (prepare_failed and (d.state != "running" or d.token_hash or d.ref or d.action == START_UNKNOWN)
                    or d.action == START_UNKNOWN and d.ref and ref and d.ref != ref)
        if preserve or not launched(t, d, result, ref, undelivered):
            return {"dispatch": dispatch, "state": d.action if d.state == "running" else d.state}
        d.last_beat = now()
        if d.state != "running":  # Worker 可能在登记前就已经完成
            d.ref = (ref or d.ref) if result == "started" else (d.ref or ref)
            if d.ref:
                notify = ("ended", d.n, False)
            else:
                notify = ("failed", d.n, False)
            out = {"dispatch": dispatch, "state": d.state}
        elif result == "failed":
            recorded = prepare_failed and prepare_rejected(t, d)
            d.state, d.action, d.outcome, d.finished_at, d.token_hash, d.tokens_missing = "finished", "没有启动", "未启动", now(), None, "没有启动"
            d.problem = None
            if d.kind != "审查":
                t.status, t.updated_at = "ready", now()
            message = "发放前核验拒绝后结束" if recorded else f"启动失败：{clean(detail, 300) or '未提供原因'}"
            log(s, t.project, f"D-{d.n} {message}", task=t.id, category="Worker")
            notify = ("failed", d.n, False)
            out = {"dispatch": dispatch, "state": d.action}
        else:
            d.ref = ref or d.ref
            d.action = "已启动" if result == "started" else START_UNKNOWN
            d.problem = None if result == "started" else "启动结果不明"
            log(s, t.project, f"D-{d.n} {d.action}，执行器编号 {d.ref or '未知'}", task=t.id, category="Worker")
            if d.ref:
                notify = ("started", d.n, True)
            elif d.token_hash is not None and d.problem is None:
                notify = ("prepared", d.n, d.last_beat)
            else:
                notify = ("failed", d.n, False)
            out = {"dispatch": dispatch, "state": d.action}
    if notify:
        kind, dn, extra = notify
        if kind == "started":
            monitor_events.dispatch_started(dn, registered=bool(extra), started_live=True)
        elif kind == "prepared":
            from .monitor import unregistered_deadline

            monitor_events.dispatch_prepared(dn, unregistered_deadline(int(extra)))
        elif kind == "ended":
            monitor_events.dispatch_ended(dn)
        else:
            monitor_events.dispatch_failed(dn)
    return out


@command
def worker_ended(actor: Actor, dispatch: str, reason: str) -> dict:
    """Worker 已确认停止但没有交付时，由主会话登记。"""
    if actor.kind == "worker":
        raise Refused("由主会话登记")
    from .monitor import ensure_stopped
    from .report import _clean
    n = number(dispatch, "D")
    with read() as s:
        if get(s, Dispatch, n, "派工").state != "running":
            raise Refused("这次派工已经结束")
    ensure_stopped(n)
    has_ref = False
    with tx() as s:
        d = get(s, Dispatch, number(dispatch, "D"), "派工")
        if d.state != "running":
            raise Refused("这次派工已经结束")
        t = get(s, Task, d.task, "任务")
        reason = _clean(reason)
        d.state, d.outcome, d.action, d.finished_at, d.token_hash, d.problem = "finished", "未交付", reason[:200], now(), None, None
        has_ref = bool(d.ref)
        if d.tokens is None:
            d.tokens_missing = PENDING if d.ref else "没有交付"
        if d.kind != "审查":
            t.status, t.updated_at = "ready", now()
        log(s, t.project, f"D-{d.n} 未交付就结束：{reason}", task=t.id, category="Worker", source=actor.source, actor=actor.label)
        out = {"dispatch": dispatch, "task": t.id, "status": LABEL[t.status]}
    if has_ref:
        monitor_events.dispatch_ended(n)
    else:
        monitor_events.dispatch_failed(n)
    return out


def fetch_main(p: Project) -> str:
    """从登记的原仓库读取主线提交号并按号取回对象，不依赖副本的 origin，也不与并发同步争写共享引用。"""
    try:
        head = g.git(p.path, "show-ref", "--verify", "--hash", f"refs/heads/{p.branch}")
        g.git(g.repo(p.id), "fetch", "--quiet", "--no-tags", "--no-write-fetch-head", p.path, head)
    except (Refused, OSError, subprocess.TimeoutExpired) as e:
        raise Refused(f"无法从原仓库获取主线 {p.branch}", [str(e)]) from e
    return head


def prepare_worktree(pid: str, task: str, head: str) -> Path:
    wt, repo = g.worktree(task), g.repo(pid)
    if not wt.exists():
        wt.parent.mkdir(parents=True, exist_ok=True)
        g.git(repo, "worktree", "prune")
        exists = g.git(repo, "branch", "--list", f"ap/{task}")
        g.git(repo, "worktree", "add", "--quiet", str(wt), *([f"ap/{task}"] if exists else ["-b", f"ap/{task}", head]))
    return wt


def check_retry(ds: list[Dispatch], retry_of: str) -> None:
    """等待重试时即使别人已派出又结束，也不能再派一次。"""
    if not ds or f"D-{ds[-1].n}" != retry_of:
        raise Refused(f"{retry_of} 之后已有其他派工，停止重试")
    if ds[-1].state != "finished" or ds[-1].outcome != "未启动":
        raise Refused(f"{retry_of} 未确认为没有启动，停止重试")


@command
def dispatch_review(actor: Actor, task: str, tool: str, model: str = "未提供", family: str = "",
                    pool: str = "", effort: str = "", role: str = "qa", route_reason: str = "", retry_of: str | None = None,
                    auto: bool = False, reason: str | None = None, quota_waived: str | None = None,
                    quota_pools: list[dict] | None = None, quota_at: int | None = None, quota_failed: bool = False) -> dict:
    from .dispatch_decision import Request

    req = Request(tool, model, family, pool, effort, role, route_reason, retry_of, auto, False, reason, quota_waived, True)
    return req.perform(_dispatch_review, actor, task, quota_pools, quota_at, quota_failed)


def _dispatch_review(actor, task, req):
    with tx(bounded=True) as s:
        t = get(s, Task, task, "任务")
        if t.status not in ("review", "accept"):
            raise Refused(f"任务是“{LABEL[t.status]}”，交付后才能审查")
        ds = dispatches(s, task)
        if req.retry_of:
            check_retry(ds, req.retry_of)
        p = s.get(Project, t.project)
        rule = review_policy.rule_for(p, t)
        old = next((d for d in ds if d.kind == "审查" and d.state == "running"), None)
        if old:
            if old.n <= task_admin.evidence_floor(s, task)[0]:
                raise Refused(f"审查 D-{old.n} 派出后要求已修订，请核实旧审查是否结束", next=f"ap worker D-{old.n}")
            if rule:
                review_policy.check_reviewer(rule, t, ds, old)
            return {"task": task, "dispatch": f"D-{old.n}", "existing": True}
        require_active(p)
        trusted_config(p)
        d = Dispatch(task=task, kind="审查", **req.choose(s, t),
                     state="running", action="准备审查", started_at=now(), last_beat=now(), tests_hash=current_tests(s, t))
        s.add(d)
        s.flush()
        req.record(t, d)
        log(s, t.project, f"派工 D-{d.n}：{d.tool} 独立审查{f'，{rule}' if rule else ''}", task=task, category="Worker", source=actor.source, actor=actor.label)
        return {"task": task, "dispatch": f"D-{d.n}", **req.receipt(d), "path": str(g.worktree(task))}


# ---------- 以下在命令行进程里执行 ----------

def model_family(agent: str, model: str) -> str:
    """按模型而不是工具判断家族。Antigravity 里也能运行 Claude。"""
    m = re.match(r"(claude|gpt|gemini|deepseek|grok)", model)
    return m[1] if m else {"codex": "gpt", "claude": "claude", "antigravity": "gemini"}.get(agent, agent)


def orca(*args: str, timeout: int = 60) -> tuple[int, dict]:
    where = [] if args[0] in ("account", "agent") else ["--environment", "local"]  # 账户与模型目录命令只查本机，不接受这个参数
    p = subprocess.run([os.environ.get("ORCA_CLI_COMMAND") or "orca", *args, *where, "--json"], check=False, capture_output=True, text=True,
                       timeout=timeout)
    try:
        return p.returncode, json.loads(p.stdout)
    except ValueError:
        return p.returncode or 1, {"error": {"message": (p.stderr or p.stdout).strip()[-300:]}}


def find(data, *names: str):
    """在返回内容里按字段名查找，兼容 Orca 不同版本的层级。"""
    if isinstance(data, dict):
        for k in names:
            if isinstance(data.get(k), (str, int)) and data[k] != "":
                return data[k]
        data = list(data.values())
    if isinstance(data, list):
        for x in data:
            if (r := find(x, *names)) is not None:
                return r
    return None


def pools() -> list[dict]:
    """各额度池在每个时间窗口的已用百分比和重置时间。查不到的池不返回。"""
    code, r = orca("account", "list")
    if code or not isinstance(r, dict) or r.get("ok") is False:
        return []
    limits = ((r.get("result") or {}).get("rateLimits") or {}) if isinstance(r.get("result"), dict) else {}

    def windows(items: list, *, paired=False) -> list[dict]:
        rows = []
        for index, item in enumerate(items):
            if item is None:
                continue
            if not isinstance(item, dict) or type(item.get("usedPercent")) not in (float, int) or not 0 <= item["usedPercent"] <= 100:
                return []  # 不得漏掉坏窗口后只按余量充足的另一个窗口派工
            short = item.get("windowMinutes") == 300 or (paired and index == 0) or str(item.get("id")).endswith("-5h")
            rows.append({"name": "5 小时" if short else "本周", "used": item["usedPercent"], "resetsAt": item.get("resetsAt")})
        return rows

    def part(name: str) -> dict:
        x = limits.get(name) or {}
        return x if x.get("status") == "ok" else {}
    buckets = part("antigravity").get("buckets") or []
    found = {"claude": windows([part("claude").get("session"), part("claude").get("weekly")], paired=True),
             "codex": windows([part("codex").get("session"), part("codex").get("weekly")], paired=True),
             "antigravity:gemini": windows([b for b in buckets if str(b.get("id")).startswith("gemini")]),
             "antigravity:claude/gpt": windows([b for b in buckets if str(b.get("id")).startswith("3p")])}
    return [{"name": k, "windows": v} for k, v in found.items() if v]


def live_quota() -> dict:
    """刷新失败也交给服务端按同一条派工路径记录，绝不隐式回落到缓存。"""
    try:
        live = pools()
    except (OSError, subprocess.TimeoutExpired, TypeError, AttributeError, ValueError):
        live = []
    return {"quota_pools": live, "quota_at": now(), "quota_failed": not live}


def launch(info: dict, agent: str, model: str | None, effort: str | None) -> tuple[str, str | None, str]:
    """返回 (结果, Orca 派工编号, 说明)。仅明确未送达的失败标记为 undelivered。"""
    home = Path(info["brief"]).parent
    try:
        code, repos = orca("repo", "list")
        if code:
            return "failed", None, f"Orca 不可用：{find(repos, 'message') or ''}"
        if info["repo"] not in {r.get("path") for r in (repos.get("result") or {}).get("repos", [])}:
            code, added = orca("repo", "add", "--path", info["repo"])
            if code:
                return "failed", None, f"无法在 Orca 登记项目副本：{find(added, 'message') or ''}"
    except (OSError, subprocess.TimeoutExpired) as e:  # 还没有让 Orca 启动 Worker
        return "failed", None, f"Orca 不可用：{type(e).__name__}"
    extra = [*(["--model", model] if model else []), *(["--effort", effort] if model and effort else [])]
    try:
        code, r = orca("orchestration", "worker-start", "--spec-file", info["brief"], "--task-title", info["title"], "--worktree", f"path:{info['path']}",
                       "--agent", agent, *extra, timeout=300)
    except subprocess.TimeoutExpired:
        return "unknown", None, "等待 Orca 超时"
    (home / "start.json").write_text(json.dumps(r, ensure_ascii=False, indent=1))
    if not isinstance(r, dict):
        return "unknown", None, "无法识别 Orca 启动结果"
    ref = find(r, "dispatchId", "dispatch_id")
    ref = str(ref) if ref else None
    result = r.get("result")
    state = result.get("state") if isinstance(result, dict) else None
    detail = str(find(r, "lastError", "message", "failedStage") or "未知原因")
    if "outcome_unknown" in json.dumps(r):
        return "unknown", ref, detail
    if code == 0 and r.get("ok") is not False and state != "failed":
        return "started", ref, ""
    stage = find(r, "failedStage")
    if stage == "dispatch_input":
        if r.get("ok") is False and state == "failed" and result.get("failedStage") == stage:
            return "undelivered", ref, detail
        return "unknown", ref, detail
    if state not in (None, "failed") or (not stage and (ref or r.get("ok") is not False)):
        return "unknown", ref, detail
    return "failed", ref, detail


def _dispatch_error(data, code):
    from .cli import out

    if data.get("error", "").startswith("没有派工："):
        data["available"] = data.pop("missing", [])
    out(data, code)


def _release(ref: str) -> None:
    try:
        orca("orchestration", "worker-release", "--dispatch", ref)
    except (OSError, subprocess.TimeoutExpired):
        pass  # 任务未送达且令牌已失效，清理残留失败不阻止重试


def dispatch_cli(task: str, agent: str | None, model: str | None, effort: str | None, auto: bool, role: str,
                 review: bool, manual: bool, skip_quota: str | None, reason: str | None = None) -> None:
    """仅对 Orca 确认未送达的启动重试一次。每次从原始选项重新选池、检查派工条件。"""
    from .cli import call, out

    requested = dict(tool=agent or "", model=model or "默认", effort=effort or "", role=role, auto=auto,
                     reason=reason, quota_waived=skip_quota)
    if not review:
        requested["manual"] = manual
    retry_of = None
    for attempt in range(2):
        live = {} if (manual and not auto) or skip_quota else live_quota()
        r = call("dispatch_review" if review else "dispatch", task=task, retry_of=retry_of, fail=_dispatch_error,
                 **requested, **live)
        if manual or r.get("existing"):
            if retry_of:
                out({**r, "retry_of": retry_of, "state": "等待期间任务已被派出，停止重试"})
            out(r)
        dispatch = r["dispatch"]
        try:
            info = call("prepare_worker", dispatch=dispatch, quota_waived=skip_quota)
        except typer.Exit:  # 补记本次准备失败，服务端核对是否曾发放任务书
            call("worker_started", dispatch=dispatch, result="failed", detail=PREPARE_FAILED)
            raise
        if info.get("existing"):
            out({**r, "existing": True, "state": "已发放任务书，先核实启动结果", "next": f"ap worker {dispatch}"})
        result, ref, detail = launch(info, r["agent"], r.get("model"), r.get("effort"))
        undelivered = result == "undelivered"
        if undelivered:
            result = "failed"
        saved = call("worker_started", dispatch=dispatch, result=result, ref=ref, detail=detail, undelivered=undelivered)
        if undelivered and saved["state"] == "没有启动":
            if ref:
                _release(ref)
            if attempt == 0:
                retry_of = dispatch
                delay = max(0, float(os.environ.get("AP_START_RETRY_SECONDS", "45")))
                print(f"{dispatch} 任务未送达，{delay:g} 秒后重新检查条件并重试一次", file=sys.stderr)
                time.sleep(delay)
                continue
        previous = {"retry_of": retry_of, "attempts": 2} if retry_of else {}
        if result == "failed":
            error = "Worker 尝试两次仍没有启动" if retry_of else "Worker 没有启动"
            out({"error": error, "dispatch": dispatch, "detail": detail[:300], **previous}, 1)
        out({"task": task, "dispatch": dispatch, "orca": ref, **previous,
             **{k: r.get(k) for k in ("agent", "model", "effort", "pool", "route_reason")},
             "state": "已启动" if result == "started" else "启动结果不明，先核实，不要重派",
             "next": f"结束本轮，完成后 Orca 会唤醒你；需要时用 ap worker {dispatch} 查看"})
