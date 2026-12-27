"""启动 Worker。服务负责检查、令牌和任务书；真正启动由命令行在主会话的环境里调用 Orca，完成后 Orca 才能唤醒主会话。"""
import json
import os
import re
import shlex
import subprocess
import sys
from pathlib import Path
from typing import Literal

from sqlalchemy import select

from . import git as g
from . import limits, test_admission
from .config import DATA, PROJECTS, Refused, digest, scope_matches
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

# Worker 能做的事。令牌只对一次派工有效，结束后失效
COMMON = {"show", "progress", "test", "run_status", "excerpt", "ask"}
ALLOWED = {"实现": COMMON | {"submit"}, "返修": COMMON | {"submit"}, "审查": COMMON | {"review"}}


STARTING = "正在启动"


def folder(n: int) -> Path:
    return DATA / "workers" / f"D-{n}"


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
            task = get(s, Run, number(str(args.get("run")), "RUN"), "运行").task
        elif name == "excerpt":
            task = get(s, Run, get(s, Artifact, number(str(args.get("artifact")), "A"), "文件").run, "运行").task
        if task != d.task:
            raise Refused(f"只能操作自己的任务 {d.task}")
    if name == "test" and not args.get("trial"):
        raise Refused("正式测试由主会话启动", next="加 --trial 试跑")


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
    lines = [
        f"# {t.id} {t.title}（{d.kind}，D-{d.n}）", "",
        f"工作目录：{g.worktree(t.id)}", f"测试代码：{tests}",
        *([f"先读：{'、'.join(read_list)}"] if read_list else []),
        "", f"目标：{t.goal}", f"不做：{t.non_goals}", f"允许修改：{'、'.join(t.scope)}", "",
        *([] if not rule_notes else ["## 范围规范", *[f"- {n}" for n in rule_notes], ""]),
        "验收标准：", *[f"{i}. {c['text']}" for i, c in enumerate(t.criteria, 1)], "",
        *([] if not revisions else ["## 要求修订（按时间先后）", "", *revisions, ""]),
        *([] if not decided else ["## 主会话裁决", "", "按时间先后排列。", "", *[f"{i}. {x}" for i, x in enumerate(decided, 1)], ""]),
        *([] if d.kind != "审查" or not summary else ["## 交付说明", "", "实现者自述，须核实，不是裁决。", "", fence, summary, fence, ""]),
        *([] if not t.findings else ["之前提出的问题：", *[f"{i}. {f['text']}{'（已处理）' if f.get('resolution') else ''}" for i, f in enumerate(t.findings, 1)], ""]),
        "## 平台命令", "", f"只用这个命令，它带有你的身份：`{ap}`",
        f"- 报告进展：`{ap} note {t.id} '正在…'`",
        f"- 试跑测试：先 `git commit` 再运行 `{ap} test {t.id} --trial --wait`（流水线只测试已提交的 HEAD）。不要自己跑全量测试",
        f"- 看日志片段：`{ap} excerpt A-编号 --grep 关键字`。不要读取截图、录像和完整日志",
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
                  "在工作目录里完成修改并提交（不要推送），试跑通过后：", f"`{ap} submit {t.id} --summary-file {text_file('summary.md')}`", "",
                  f"交付说明写明改了什么，最多 {limits.SUMMARY} 字。{how}，不要提交进仓库。"]
    return "\n".join([*lines, "", "登记成功后，再按 Orca 的要求报告完成。报告只写结论，不要粘贴日志。"]) + "\n"


@command
def prepare_worker(actor: Actor, dispatch: str, quota_waived: str | None = None) -> dict:
    """生成令牌、专用命令和任务书。令牌只写在权限为 600 的文件里，不出现在任务书中。"""
    import secrets
    with tx() as s:
        d = get(s, Dispatch, number(dispatch, "D"), "派工")
        t = get(s, Task, d.task, "任务")
        if d.state != "running" or d.ref:
            raise Refused("这次派工已经启动或结束")
        if quota_waived is not None:
            if not quota_waived.strip():
                raise Refused("跳过额度检查须写明原因")
            log(s, t.project, f"D-{d.n} 未做额度检查，原因：{quota_waived.strip()[:200]}", task=t.id, source=actor.source, actor=actor.label)
        token = secrets.token_urlsafe(32)
        d.token_hash, d.action = digest(token.encode()), STARTING
        home = folder(d.n)
        home.mkdir(parents=True, exist_ok=True, mode=0o700)
        (home / "token").touch(mode=0o600)
        (home / "token").write_text(token)
        script = home / "ap"
        script.write_text(f"#!/bin/sh\nexport AP_TOKEN_FILE={shlex.quote(str(home / 'token'))} AP_HOME={shlex.quote(str(DATA.parent))} "
                          f"AP_PORT={os.environ.get('AP_PORT', '7430')}\nexec {shlex.quote(sys.executable)} -m ap \"$@\"\n")
        script.chmod(0o700)
        (home / "brief.md").write_text(brief(s, d, t))
        return {"dispatch": dispatch, "brief": str(home / "brief.md"), "title": f"{t.id} {d.kind}：{t.title}"[:80], "path": str(g.worktree(t.id)),
                "repo": str(g.repo(t.project))}


@command
def worker_started(actor: Actor, dispatch: str, result: Literal["started", "failed", "unknown"], ref: str | None = None, detail: str = "") -> dict:
    """登记启动结果。确认没启动才退回；结果不明时保留，不自动重派，避免两个 Worker 同时修改。"""
    with tx() as s:
        d = get(s, Dispatch, number(dispatch, "D"), "派工")
        t = get(s, Task, d.task, "任务")
        d.last_beat = now()
        if d.state != "running":  # Worker 可能在登记前就已经完成
            d.ref = d.ref or ref
            return {"dispatch": dispatch, "state": d.state}
        if result == "failed":
            d.state, d.action, d.outcome, d.finished_at, d.token_hash, d.tokens_missing = "finished", "没有启动", "未启动", now(), None, "没有启动"
            if d.kind != "审查":
                t.status, t.updated_at = "ready", now()
            log(s, t.project, f"D-{d.n} 启动失败：{detail[:300]}", task=t.id, category="Worker")
        else:
            d.ref = ref
            d.action = "已启动" if result == "started" else "启动结果不明，需要核实"
            d.problem = None if result == "started" else "启动结果不明"
            log(s, t.project, f"D-{d.n} {d.action}，执行器编号 {ref or '未知'}", task=t.id, category="Worker")
        return {"dispatch": dispatch, "state": d.action}


@command
def worker_ended(actor: Actor, dispatch: str, reason: str) -> dict:
    """Worker 已确认停止但没有交付时，由主会话登记。"""
    if actor.kind == "worker":
        raise Refused("由主会话登记")
    from .monitor import ensure_stopped
    n = number(dispatch, "D")
    with read() as s:
        if get(s, Dispatch, n, "派工").state != "running":
            raise Refused("这次派工已经结束")
    ensure_stopped(n)
    with tx() as s:
        d = get(s, Dispatch, number(dispatch, "D"), "派工")
        if d.state != "running":
            raise Refused("这次派工已经结束")
        t = get(s, Task, d.task, "任务")
        d.state, d.outcome, d.action, d.finished_at, d.token_hash, d.problem = "finished", "未交付", reason[:200], now(), None, None
        if d.tokens is None:
            d.tokens_missing = PENDING if d.ref else "没有交付"
        if d.kind != "审查":
            t.status, t.updated_at = "ready", now()
        log(s, t.project, f"D-{d.n} 未交付就结束：{reason}", task=t.id, category="Worker", source=actor.source, actor=actor.label)
        return {"dispatch": dispatch, "task": t.id, "status": LABEL[t.status]}


@command
def dispatch_review(actor: Actor, task: str, tool: str, model: str = "未提供", family: str = "",
                    pool: str = "", effort: str = "", role: str = "qa", route_reason: str = "") -> dict:
    """派出独立审查者。"""
    from .routing import pool_of, validate_model_guard

    with tx(bounded=True) as s:
        t = get(s, Task, task, "任务")
        if t.status not in ("review", "accept"):
            raise Refused(f"任务是“{LABEL[t.status]}”，交付后才能审查")
        ds = dispatches(s, task)
        old = next((d for d in ds if d.kind == "审查" and d.state == "running"), None)
        if old:
            if old.n <= task_admin.evidence_floor(s, task)[0]:
                raise Refused(f"审查 D-{old.n} 派出后要求已修订，请核实旧审查是否结束", next=f"ap worker D-{old.n}")
            return {"task": task, "dispatch": f"D-{old.n}", "existing": True}
        validate_model_guard(None if model in ("", "默认", "未提供") else model, t.risk, s)
        family = family or model_family(tool.lower(), model)
        test_admission.check_family(t, ds, family)
        require_active(s.get(Project, t.project))
        trusted_config(s.get(Project, t.project))
        eff_pool = pool or pool_of(tool.lower(), "" if model in ("默认", "未提供") else model)
        d = Dispatch(task=task, kind="审查", tool=tool, model=model, family=family,
                     pool=eff_pool, effort=effort or None, role=role or "qa", route_reason=route_reason[:300] if route_reason else None,
                     state="running", action="准备审查", started_at=now(), last_beat=now(), tests_hash=current_tests(s, t))
        s.add(d)
        s.flush()
        log(s, t.project, f"派工 D-{d.n}：{tool} 独立审查", task=task, category="Worker", source=actor.source, actor=actor.label)
        return {"task": task, "dispatch": f"D-{d.n}", "path": str(g.worktree(task))}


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


QUOTA_LIMIT = 95


def pools() -> list[dict]:
    """各额度池在每个时间窗口的已用百分比和重置时间。查不到的池不返回。"""
    _, r = orca("account", "list")
    limits = ((r.get("result") or {}).get("rateLimits") or {}) if isinstance(r.get("result"), dict) else {}

    def windows(items: list) -> list[dict]:
        return [{"name": "5 小时" if x.get("windowMinutes") == 300 else "本周", "used": x["usedPercent"], "resetsAt": x.get("resetsAt")}
                for x in items if isinstance(x, dict) and isinstance(x.get("usedPercent"), (int, float))]

    def part(name: str) -> dict:
        x = limits.get(name) or {}
        return x if x.get("status") == "ok" else {}
    buckets = part("antigravity").get("buckets") or []
    found = {"claude": windows([part("claude").get("session"), part("claude").get("weekly")]),
             "codex": windows([part("codex").get("session"), part("codex").get("weekly")]),
             "antigravity:gemini": windows([b for b in buckets if str(b.get("id")).startswith("gemini")]),
             "antigravity:claude/gpt": windows([b for b in buckets if str(b.get("id")).startswith("3p")])}
    return [{"name": k, "windows": v} for k, v in found.items() if v]


def quota_problem(agent: str, model: str) -> tuple[str, list[str]] | None:
    """额度不足或查不到时返回原因和仍可用的额度池。"""
    pool = agent if agent != "antigravity" else f"antigravity:{'gemini' if model_family(agent, model) == 'gemini' else 'claude/gpt'}"
    q = {p["name"]: max(w["used"] for w in p["windows"]) for p in pools()}  # 取各时间窗口中最高的
    used = q.get(pool)
    if used is not None and used <= QUOTA_LIMIT:
        return None
    left = [f"{k} 已用 {v:g}%" for k, v in q.items() if v <= QUOTA_LIMIT]
    return (f"查不到 {pool} 的额度" if used is None else f"{pool} 的额度已用 {used:g}%"), left


def launch(info: dict, agent: str, model: str | None, effort: str | None) -> tuple[str, str | None, str]:
    """调用 Orca 启动。返回 (结果, Orca 派工编号, 说明)。"""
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
    ref = find(r, "dispatchId", "dispatch_id")
    if code == 0:
        return "started", str(ref) if ref else None, ""
    detail = str(find(r, "message", "failedStage") or "未知原因")
    unknown = "outcome_unknown" in json.dumps(r) or (ref and not find(r, "failedStage"))
    return ("unknown" if unknown else "failed"), str(ref) if ref else None, detail
