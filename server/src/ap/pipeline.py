"""验证流水线：固定提交、逐步执行、保存结果。步骤由 DBOS 记录，服务重启后从未完成的步骤继续。"""
import json
import os
import re
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from xml.etree import ElementTree

from dbos import DBOS, SetWorkflowID
from sqlalchemy import select

from . import git as g
from .config import DATA, PROJECTS, TOOLKITS, URL, Refused, digest, file_matches
from .core import (
    LABEL,
    Actor,
    blob,
    command,
    config_hash,
    current_tests,
    get,
    missing_for_verify,
    number,
    trusted_config,
)
from .db import Artifact, Project, Run, Step, Task, bump, log, now, read, tx

DAY = 86_400_000
KEEP = {"日志": 30, "图片": 30, "视频": 14, "报告": None}
MEDIA = {".png": "图片", ".jpg": "图片", ".jpeg": "图片", ".webm": "视频", ".mp4": "视频"}
MAX_FILES, MAX_BYTES = 60, 200_000_000
RECEIPT_LIMIT, EXCERPT_LIMIT = 1024, 2048
# 只把这些环境变量传给项目代码，平台和 Agent 的密钥不会传入
PASS_ENV = ("PATH", "HOME", "USER", "LANG", "LC_ALL", "TMPDIR", "SHELL")
from .redact import SECRET, redact  # noqa: E402, F401, I001
RUNNING: dict[int, subprocess.Popen] = {}


def run_dir(n: int) -> Path:
    return DATA / "runs" / f"RUN-{n}"


def safe_tmpdir(value: str | None) -> str:
    """value 是现存且可读写的绝对目录时原样返回，否则回退到稳定目录（调用方的一次性 TMPDIR 可能已被删除）。"""
    def usable(d: str) -> bool:
        return os.path.isabs(d) and Path(d).is_dir() and os.access(d, os.R_OK | os.W_OK | os.X_OK)

    if value and usable(value):
        return value
    return "/tmp" if usable("/tmp") else tempfile.gettempdir()  # noqa: S108


def safe_env(environ=None) -> dict[str, str]:
    """子进程的基础环境：只含 PASS_ENV，且 TMPDIR 一定可用。"""
    environ = os.environ if environ is None else environ
    env = {k: environ[k] for k in PASS_ENV if k in environ}
    env["TMPDIR"] = safe_tmpdir(env.get("TMPDIR"))
    return env


# ---------- 计划 ----------

def _default_steps(cfg: dict) -> list[dict]:
    """全量默认档位：若 verify_profiles.full 已声明则按其去重选步，否则运行 verify 全部步骤。"""
    prof = (cfg.get("verify_profiles") or {}).get("full")
    if not prof:
        return cfg["verify"]
    wanted = set(prof["steps"])
    return [s for s in cfg["verify"] if s["name"] in wanted]


def select_profile(cfg: dict, task_risk: str, changed_files: set[str], requested: str | None = None) -> tuple[str, list[dict], str]:
    """按风险等级与实际改动路径选择验证档位：高风险强制全量，跨模块自动升档，只升不降。"""
    profiles = cfg.get("verify_profiles") or {}
    full = _default_steps(cfg)
    if requested == "default":
        return "default", full, "显式要求全量默认档位"
    if task_risk == "high":
        if requested:
            raise Refused("高风险任务禁止降档，只能执行全量 default 档位", next="去掉 --profile 或改用 --profile default")
        return "default", full, "高风险任务强制全量默认档位"
    if requested:
        prof = profiles.get(requested)
        if not prof:
            raise Refused(f"项目未定义验证档位：{requested}", next=f"可选：default{('、' + '、'.join(profiles)) if profiles else ''}")
        if changed_files:
            outside = sorted(f for f in changed_files if not any(file_matches(f, pat) for pat in prof["match"]))
            if outside:
                raise Refused(f"改动超出档位 {requested} 允许范围，禁止降档", outside[:5], "改用 --profile default 运行全量验证")
        wanted = set(prof["steps"])
        return requested, [s for s in cfg["verify"] if s["name"] in wanted], f"显式选择档位 {requested}"
    if profiles and changed_files:
        for name, prof in profiles.items():
            if name == "full":
                continue
            if all(any(file_matches(f, pat) for pat in prof["match"]) for f in changed_files):
                wanted = set(prof["steps"])
                return name, [s for s in cfg["verify"] if s["name"] in wanted], f"改动全部命中 {name}"
    return "default", full, "全量默认档位"


def release_verify_steps(cfg: dict, project: str, base: str | None, sha: str, has_migrations: bool) -> list[dict]:
    """发布准备阶段按基线改动范围自动选档：含高风险路径或 SQL 迁移走全量默认档，纯局部改动匹配 verify_profiles。"""
    from .deploy_gates import touched
    changed = set(g.git(g.repo(project), "diff", "--no-renames", "--name-only", base, sha).splitlines()) if (base and base != sha) else set()
    if not changed or has_migrations or touched(project, base, sha, cfg.get("risk_high") or []):
        return _default_steps(cfg)
    return guard_runtime(cfg, project, base, sha, select_profile(cfg, "medium", changed)[1])


def guard_runtime(cfg: dict, project: str, base: str, sha: str, steps: list[dict]) -> list[dict]:
    """改动会进入某个服务的镜像时，只有卫生检查的档位不够，升回全量默认档。没写 paths 的服务视为包含全部文件。"""
    from .deploy_gates import touched
    if any(x.get("use") != "hygiene" for x in steps):
        return steps
    paths = [y for x in (cfg.get("services") or {}).values() for y in x.get("paths") or ["**"]]
    return _default_steps(cfg) if touched(project, base, sha, paths) else steps


def profile_hash(whole: str, cfg: dict, steps: list[dict]) -> str:
    """运行记录的配置摘要。全量档位沿用整份配置的摘要，其他档位带上实际步骤，两者不会相同。"""
    names = [x["name"] for x in steps]
    return whole if names == [x["name"] for x in _default_steps(cfg)] else digest(f"{whole}:{'|'.join(names)}".encode())


def plan(cfg: dict, verify_steps: list[dict] | None = None, base: str | None = None) -> list[dict]:
    selected = verify_steps if verify_steps is not None else cfg["verify"]
    uses = [s["use"] for s in selected if s.get("use") in ("pytest", "playwright")]
    steps = [{"name": "取出指定提交", "do": "checkout"}]
    if uses:
        steps.append({"name": "准备测试框架", "do": "toolkit", "uses": sorted(set(uses))})
    for s in selected:
        item = {**s, "do": "run", "test": bool(s.get("use") or s.get("report"))}
        if s.get("use") == "hygiene" and base:
            item["base"] = base
        steps.append(item)
    return [*steps, {"name": "保存结果", "do": "collect"}]


def port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def expand(spec: dict, rd: Path, i: int) -> tuple[list[str], dict]:
    """把 use 展开成平台自带测试框架的命令。"""
    src, out, tests = rd / "src", rd / "out", rd / "tests"
    junit = out / f"junit-{i}.xml"
    if spec.get("use") == "pytest":
        extra = ["--with-requirements", str(src / spec["requirements"])] if spec.get("requirements") else []
        return (["uv", "run", "--frozen", "--project", str(TOOLKITS / "python"), *extra, "python", "-m", "pytest", str(tests / spec.get("path", "")),
                 "--rootdir", str(tests), "-p", "no:cacheprovider", "-q", f"--junitxml={junit}"],
                {"PYTHONPATH": str(src), "PYTHONDONTWRITEBYTECODE": "1", "VIRTUAL_ENV": ""})
    if spec.get("use") == "playwright":
        return ([str(TOOLKITS / "web/node_modules/.bin/playwright"), "test", "--config", str(TOOLKITS / "web/playwright.config.ts")],
                {"AP_TESTS": str(tests / spec.get("path", "")), "AP_OUT": str(out / f"browser-{i}"), "AP_JUNIT": str(junit),
                 "AP_SERVE": str(src / spec.get("serve", ".")), "AP_WEB_PORT": str(port())})  # 部署后的冒烟测试改用 AP_BASE_URL
    if spec.get("use") == "hygiene":
        cmd = [sys.executable, "-m", "ap.hygiene", "--src", str(src), "--junit", str(junit),
               "--max-py-lines", str(spec.get("max_py_lines", 800)),
               "--max-ui-lines", str(spec.get("max_ui_lines", 600))]
        if spec.get("base"):
            cmd += ["--base", str(spec["base"])]
        if spec.get("check_links") is False:
            cmd.append("--no-links")
        if spec.get("check_diff") is False:
            cmd.append("--no-diff")
        return cmd, {"PYTHONPATH": str(Path(__file__).resolve().parents[1]), "PYTHONDONTWRITEBYTECODE": "1"}
    return spec["cmd"], {}


# ---------- 执行 ----------

def born(pid: int) -> str:
    """进程的启动时间，和进程号一起才能唯一确定一个进程。"""
    return subprocess.run(["ps", "-o", "lstart=", "-p", str(pid)], check=False, capture_output=True, text=True).stdout.strip()


def stop_group(mark: str | None) -> None:
    """结束上次中断留下的进程组。启动时间不一致说明进程号已被别的程序使用，不处理。"""
    pid, _, started = (mark or "").partition(" ")
    if pid and started and born(int(pid)) == started:
        try:
            os.killpg(int(pid), signal.SIGKILL)
        except (ProcessLookupError, PermissionError):
            pass


def execute(n: int, i: int, cmd: list[str], cwd: Path, extra: dict, timeout: int, append: bool = False) -> int:
    rd = run_dir(n)
    raw = rd / "out" / f"step-{i}.log"
    env = safe_env() | {"CI": "1", "AP_RUN_DIR": str(rd)} | extra
    with raw.open("ab" if append else "wb") as f:
        f.write(f"$ {' '.join(cmd)}\n".encode())
        f.flush()
        try:
            p = subprocess.Popen(cmd, cwd=cwd, env=env, stdin=subprocess.DEVNULL, stdout=f, stderr=subprocess.STDOUT, start_new_session=True)
        except OSError as e:
            f.write(f"无法启动：{e}\n".encode())
            return 127
        RUNNING[n] = p
        with tx() as s:
            s.get(Step, (n, i)).process = f"{p.pid} {born(p.pid)}"
        try:
            code = p.wait(timeout)
        except subprocess.TimeoutExpired:
            code = 124
            f.write(f"\n超过 {timeout} 秒，已停止\n".encode())
        finally:
            RUNNING.pop(n, None)
            try:
                os.killpg(p.pid, signal.SIGKILL)  # 清理测试留下的子进程
            except (ProcessLookupError, PermissionError):
                pass
            p.wait()
    return code


def checkout(r: Run, cfg_tests: str) -> None:
    rd, repo = run_dir(r.n), g.repo(r.project)
    src = rd / "src"
    if src.exists():
        g.git(repo, "worktree", "remove", "--force", str(src))
    if rd.exists():
        shutil.rmtree(rd)
    (rd / "out").mkdir(parents=True)
    g.git(repo, "worktree", "prune")
    g.git(repo, "worktree", "add", "--quiet", "--detach", str(src), r.commit)
    if cfg_tests == "platform":
        shutil.copytree(PROJECTS / r.project / "tests", rd / "tests", ignore=shutil.ignore_patterns("__pycache__", ".DS_Store"))
        if g.hash_dir(rd / "tests") != r.tests_hash:
            raise Refused("启动后测试代码又改了，请重新运行")
        (rd / "node_modules").symlink_to(TOOLKITS / "web/node_modules")


def junit(path: Path) -> tuple[dict, list[dict]]:
    counts, failures = {"total": 0, "passed": 0, "failed": 0, "skipped": 0}, []
    for case in ElementTree.parse(path).iter("testcase"):
        bad = case.find("failure") if case.find("failure") is not None else case.find("error")
        kind = "failed" if bad is not None else "skipped" if case.find("skipped") is not None else "passed"
        counts["total"] += 1
        counts[kind] += 1
        if bad is not None:
            failures.append({"name": redact(case.get("name", ""))[:200], "message": redact(bad.get("message") or bad.text or "")[:600]})
    return counts, failures


def save(s, n: int, i: int, name: str, kind: str, data: bytes, suffix: str) -> None:
    sha = digest(data)
    path = blob(sha)
    if not path.exists():
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".tmp")
        tmp.write_bytes(data)
        tmp.replace(path)
    days = KEEP[kind]
    s.add(Artifact(run=n, step=i, name=name[:120], type=kind, suffix=suffix, bytes=len(data), sha=sha, expires_at=now() + days * DAY if days else None))


def collect(n: int, steps: list[Step]) -> None:
    out, total, count = run_dir(n) / "out", 0, 0
    with tx() as s:
        for a in s.scalars(select(Artifact).where(Artifact.run == n)):
            s.delete(a)
        s.flush()
        for x in steps:
            for path, kind, name in ((out / f"step-{x.i}.log", "日志", f"{x.name}日志"), (out / f"junit-{x.i}.xml", "报告", f"{x.name}报告")):
                if path.exists():
                    save(s, n, x.i, name, kind, redact(path.read_text(errors="replace")).encode(), path.suffix)
            folder = out / f"browser-{x.i}"
            media = sorted(p for p in folder.rglob("*") if p.suffix in MEDIA and p.is_file() and not p.is_symlink()) if folder.is_dir() else []
            for p in media:
                size = p.stat().st_size
                if count >= MAX_FILES or total + size > MAX_BYTES:
                    log(s, get(s, Run, n, "运行").project, f"RUN-{n} 的截图和录像超过上限，只保存前 {count} 份", category="系统")
                    break
                count, total = count + 1, total + size
                kind = MEDIA[p.suffix]
                save(s, n, x.i, f"{'截图' if kind == '图片' else '录像'} {p.parent.name}", kind, p.read_bytes(), p.suffix)


@DBOS.step()
def run_step(n: int, i: int) -> bool:
    """执行一步，返回是否成功。"""
    with tx() as s:
        x, r = s.get(Step, (n, i)), s.get(Run, n)
        if r.status != "运行中":
            return False
        interrupted, process = x.state == "running", x.process
        if interrupted and x.spec.get("repeatable") is False:
            stop_group(process)
            x.state = "fail"
            r.failures = [*r.failures, {"name": x.name, "message": "上次执行时中断，且这一步不能重复执行，需要人工处理"}]
            return False
        x.state, x.attempts, x.process, x.started_at = "running", x.attempts + 1, None, now()
        spec, project, task = x.spec, r.project, r.task
        s.flush()  # 必须先写入“执行中”，中断后才能识别
        s.expunge_all()
    bump()
    if interrupted:
        stop_group(process)
        with tx() as s:
            log(s, project, f"RUN-{n} 从中断的步骤继续：{spec['name']}", task=task, category="系统", actor="流水线")
    from .deploy_gates import passed_before
    began, code, counts, failures = time.monotonic(), 0, None, []
    rd = run_dir(n)
    try:
        if spec["do"] == "checkout":
            checkout(r, spec["tests"])
        elif spec["do"] == "toolkit":
            if "pytest" in spec["uses"]:
                code = execute(n, i, ["uv", "sync", "--frozen", "--project", str(TOOLKITS / "python")], rd, {}, 600)
            if "playwright" in spec["uses"] and not code:
                code = execute(n, i, ["pnpm", "--dir", str(TOOLKITS / "web"), "install", "--frozen-lockfile"], rd, {}, 600)
        elif spec.get("reuse") and (done := passed_before(r)):
            (rd / "out" / f"step-{i}.log").write_text(f"同一提交已在 {done} 通过这些测试，没有重复运行\n")
        elif spec["do"] == "run":
            cmd, extra = expand(spec, rd, i)
            if r.release:
                from .deploy import step_env
                extra = step_env(r.release) | extra
            report = rd / "out" / f"junit-{i}.xml"
            report.unlink(missing_ok=True)
            code = execute(n, i, cmd, rd / "src", extra, int(spec.get("timeout_s", 600)))
            if spec.get("report") and (rd / "src" / spec["report"]).is_file():
                shutil.copyfile(rd / "src" / spec["report"], report)
            if spec["test"]:
                if report.exists():
                    counts, failures = junit(report)
                if not counts or not counts["total"]:
                    code = code or 1
                    failures.append({"name": spec["name"], "message": "没有产生测试结果，可能没有找到测试或框架启动失败，请看日志"})
                elif counts["passed"] + counts["failed"] == 0:
                    code = code or 1
                    failures.append({"name": spec["name"], "message": "所有测试都被跳过"})
        elif spec["do"] == "collect":
            with read() as s:
                steps = list(s.scalars(select(Step).where(Step.run == n, Step.i < i).order_by(Step.i)))
            collect(n, steps)
        else:
            from .deploy import act
            code = act(n, i, spec, r.release)
    except (Refused, OSError, ElementTree.ParseError) as e:
        code, failures = code or 1, [*failures, {"name": spec["name"], "message": str(getattr(e, "message", e))[:600]}]
    if code and not failures:
        failures = [{"name": spec["name"], "message": f"退出码 {code}，请看日志" if code != 124 else "超时，已停止"}]
    with tx() as s:
        x, r = s.get(Step, (n, i)), s.get(Run, n)
        if r.status != "运行中":
            return False
        x.state, x.exit_code, x.seconds, x.tests, x.process = "fail" if code else "pass", code, time.monotonic() - began, counts, None
        if failures:
            r.failures = [*r.failures, *failures]
    bump()
    return code == 0


def settle(s, r: Run, status: str) -> None:
    steps = list(s.scalars(select(Step).where(Step.run == r.n)))
    for x in steps:
        if x.state == "pending":
            x.state = "skipped"
    found = [x.tests for x in steps if x.tests]
    r.tests = {k: sum(t[k] for t in found) for k in ("total", "passed", "failed", "skipped")} if found else None
    r.status, r.finished_at = status, now()


def clean_run(n: int, project: str) -> None:
    src = run_dir(n) / "src"
    if src.exists():
        g.git(g.repo(project), "worktree", "remove", "--force", str(src))
    shutil.rmtree(run_dir(n), ignore_errors=True)


@DBOS.step()
def finish(n: int, ok: bool) -> None:
    with tx() as s:
        r = s.get(Run, n)
        if r.status != "运行中":
            return
        settle(s, r, "通过" if ok else "失败")
        t = s.get(Task, r.task) if r.task else None
        if t and ok and not r.trial and t.delivery and t.delivery["commit"] == r.commit:
            t.verified = {"run": f"RUN-{n}", "commit": r.commit, "hash": r.tests_hash}
            t.updated_at = now()
        if r.phase == "集成":
            from .integration import settle_integration
            settle_integration(s, n, ok, r.failures)
        told = f"，{r.tests['passed']}/{r.tests['total']} 项测试通过" if r.tests else ""
        tag = "（试跑）" if r.trial else ("（集成）" if r.phase == "集成" else "")
        log(s, r.project, f"RUN-{n}{tag} {r.status}{told}", task=r.task, actor="流水线")
        project = r.project
    clean_run(n, project)


@DBOS.workflow()
def verify(n: int, kinds: list[str]) -> None:
    """准备步骤失败就停止。测试步骤失败仍继续，一次运行就能看到全部失败。结果总会保存。"""
    ok = prepared = True
    for i, kind in enumerate(kinds):
        if kind != "collect" and not prepared:
            continue
        if not run_step(n, i):
            ok = False
            prepared = prepared and kind == "run"
    finish(n, ok)


def start_engine() -> None:
    DBOS(config={"name": "agent-platform", "system_database_url": f"sqlite:///{DATA / 'pipeline.sqlite'}", "log_level": "WARNING",
                 # 固定版本号，平台升级后仍能续跑升级前中断的流水线。改变步骤顺序或参数时必须加一
                 "application_version": "1", "executor_id": "local"})
    DBOS.launch()
    DBOS.register_queue("verify", worker_concurrency=2, polling_interval_sec=0.5)
    DBOS.register_queue("release", worker_concurrency=1, polling_interval_sec=0.5)  # 部署逐个执行


def stop_engine() -> None:
    DBOS.destroy()


def clean_expired() -> int:
    """删除到期的文件。相同内容仍被其他运行引用时保留。"""
    gone = 0
    with tx() as s:
        old = list(s.scalars(select(Artifact).where(Artifact.expires_at < now())))
        for a in old:
            s.delete(a)
        s.flush()
        for sha in {a.sha for a in old}:
            if not s.scalar(select(Artifact.n).where(Artifact.sha == sha).limit(1)):
                blob(sha).unlink(missing_ok=True)
                gone += 1
    return gone


# ---------- 命令 ----------

@command
def test(actor: Actor, task: str, trial: bool = False, rerun: bool = False, profile: str | None = None) -> dict:
    """运行验证流水线。试跑用于开发和查验，结果会保存，但不能用来关闭任务。"""
    with tx() as s:
        t = get(s, Task, task, "任务")
        p = s.get(Project, t.project)
        cfg = trusted_config(p)
        if trial:
            if t.status not in ("running", "review", "accept"):
                raise Refused(f"任务是“{LABEL[t.status]}”，不能试跑")
            if t.status == "running" and g.worktree(task).exists() and g.git(g.worktree(task), "status", "--porcelain"):
                raise Refused("工作目录有未提交改动，流水线只测试已提交的 HEAD", ["请先在工作目录 git commit，再运行 ap test --trial"])
            commit = t.delivery["commit"] if t.delivery and t.status != "running" else g.git(g.worktree(task), "rev-parse", "HEAD")
            tests = g.tests_hash(p.id, cfg, commit)
            missing = [] if tests else ["没有测试代码"]
        else:
            if t.status != "accept":
                raise Refused(f"任务是“{LABEL[t.status]}”，查验通过后才能正式运行", next=f"开发中可用 ap test {task} --trial")
            tests, commit = current_tests(s, t), t.delivery["commit"]
            missing = missing_for_verify(t, tests)
        if missing:
            raise Refused("不能运行测试", missing)
        if shutil.disk_usage(DATA).free < 1_000_000_000:
            raise Refused("磁盘剩余空间不足 1 GB，未启动")
        changed_files = g.changed(g.worktree(task), t.base) if t.base and g.worktree(task).exists() else set()
        prof_name, selected_steps, prof_reason = select_profile(cfg, t.risk, changed_files, profile)
        cfg_h = config_hash(p) if prof_name == "default" else digest(f"{config_hash(p)}:{prof_name}".encode())
        same = select(Run).where(Run.task == task, Run.commit == commit, Run.tests_hash == tests, Run.config_hash == cfg_h, Run.trial.is_(trial))
        old = s.scalar(same.where(Run.status.in_(("运行中",) if rerun else ("运行中", "通过"))).order_by(Run.n.desc()))
        if old:
            log(s, p.id, f"提交和测试都没有变化，复用 RUN-{old.n}（档位 {prof_name}）", task=task, actor="流水线")
            if old.status == "通过" and not trial:
                t.verified = {"run": f"RUN-{old.n}", "commit": commit, "hash": tests}
            return {"run": f"RUN-{old.n}", "reused": True, "status": old.status, "profile": prof_name}
        r = Run(project=p.id, task=task, commit=commit, tests_hash=tests, config_hash=cfg_h, trial=trial, trigger=actor.label, status="运行中",
                started_at=now(), failures=[])
        s.add(r)
        s.flush()
        steps = plan(cfg, selected_steps, base=t.base)
        steps[0]["tests"] = cfg["tests"]
        s.add_all(Step(run=r.n, i=i, name=x["name"], spec=x, state="pending", attempts=0) for i, x in enumerate(steps))
        log(s, p.id, f"启动 RUN-{r.n}{'（试跑）' if trial else ''}（档位 {prof_name}：{prof_reason}），提交 {commit[:7]}",
            task=task, source=actor.source, actor=actor.label)
        n, kinds = r.n, [x["do"] for x in steps]
    launch(n, kinds)
    return {"run": f"RUN-{n}", "status": "运行中", "profile": prof_name, "profile_reason": prof_reason, "next": f"ap run RUN-{n} --wait"}


def launch(n: int, kinds: list[str]) -> None:
    with SetWorkflowID(f"RUN-{n}"):
        DBOS.enqueue_workflow("verify", verify, n, kinds)


def relaunch_missing() -> None:
    """服务在“写入运行记录”和“交给 DBOS”之间中断时，这里补交。编号相同，不会重复执行。"""
    from .integration import recover_interrupted
    recover_interrupted()
    with read() as s:
        todo = [(r.n, r.release, [x.spec for x in s.scalars(select(Step).where(Step.run == r.n).order_by(Step.i))])
                for r in s.scalars(select(Run).where(Run.status == "运行中"))]
    for n, release, specs in todo:
        if DBOS.get_workflow_status(f"RUN-{n}") is None:
            if release:
                from .deploy import launch as launch_release
                launch_release(n, [x["role"] for x in specs])
            else:
                launch(n, [x["do"] for x in specs])


def _size(o) -> int:
    return len(json.dumps(o, ensure_ascii=False, separators=(",", ":")).encode())


def _clip(text: str, n: int) -> str:
    flat = re.sub(r"\s+", " ", re.sub(r"data:\S*", "[已省略内嵌内容]", re.sub(r"\x1b\[[0-9;]*m", "", text))).strip()
    return flat if len(flat) <= n else flat[:n] + "…"


def receipt(r: Run, steps: list[Step], arts: list[Artifact]) -> dict:
    """返回给 Agent 的回执：结论、计数、最多 3 条失败摘要和链接，总长不超过 1 KB。"""
    kinds: dict[str, int] = {}
    for a in arts:
        kinds[a.type] = kinds.get(a.type, 0) + 1
    where = next((x for x in steps if x.state in ("running", "fail")), None)
    logs = [f"A-{a.n}" for a in arts if a.type == "日志" and where and a.step == where.i]
    base = {"run": f"RUN-{r.n}", "status": r.status, **({"trial": True} if r.trial else {}), "commit": r.commit[:7],
            **({"step": where.name[:40]} if where else {}), **({"tests": r.tests} if r.tests else {})}
    tail = {"artifacts": kinds, "url": f"{URL}/#/runs/RUN-{r.n}", **({"excerpt": f"ap excerpt {logs[0]} --grep 关键字"} if logs else {})}
    for count, length in ((3, 100), (3, 40), (1, 40), (0, 0)):
        some = [{"name": _clip(f["name"], 40), "message": _clip(f["message"], length)} for f in r.failures[:count]]
        more = len(r.failures) - count
        out = {**base, **({"failures": some} if some else {}), **({"more_failures": more} if more > 0 else {}), **tail}
        if _size(out) <= RECEIPT_LIMIT:
            return out
    return {"run": f"RUN-{r.n}", "status": r.status, "url": tail["url"]}


@command
def run_status(actor: Actor, run: str) -> dict:
    with read() as s:
        r = get(s, Run, number(run, "RUN"), "运行")
        return receipt(r, list(s.scalars(select(Step).where(Step.run == r.n).order_by(Step.i))),
                       list(s.scalars(select(Artifact).where(Artifact.run == r.n).order_by(Artifact.n))))


@command
def run_cancel(actor: Actor, run: str, reason: str = "") -> dict:
    """取消运行中或排队的验证流水线，终止子进程组并释放并发槽位。"""
    n = number(run, "RUN")
    with tx() as s:
        r = get(s, Run, n, "运行")
        if r.release:
            raise Refused("发布流水线请使用 ap cancel 取消")
        if r.status != "运行中":
            return {"run": f"RUN-{n}", "status": r.status, "existing": True}
        steps = list(s.scalars(select(Step).where(Step.run == n)))
        marks = [x.process for x in steps if x.process]
        for x in steps:
            if x.state in ("pending", "running"):
                x.state = "skipped"
                x.process = None
        r.status, r.finished_at = "已取消", now()
        if reason.strip():
            r.failures = [*r.failures, {"name": "已取消", "message": reason.strip()[:200]}]
        if r.phase == "集成":
            from .integration import cancel_integration
            cancel_integration(s, n, reason.strip())
        project, task = r.project, r.task
        log(s, project, f"取消 RUN-{n}" + (f"：{reason.strip()[:120]}" if reason.strip() else ""),
            task=task, category="系统", source=actor.source, actor=actor.label)
    if proc := RUNNING.pop(n, None):
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError):
            pass
    for m in marks:
        stop_group(m)
    try:
        DBOS.cancel_workflow(f"RUN-{n}")
    except Exception:
        pass
    clean_run(n, project)
    bump()
    return {"run": f"RUN-{n}", "status": "已取消"}


@command
def excerpt(actor: Actor, artifact: str, grep: str = "", tail: bool = False) -> dict:
    """按关键字取一小段文字，最多 2 KB。图片和视频只给链接。"""
    with read() as s:
        a = get(s, Artifact, number(artifact, "A"), "文件")
        kind, sha, n = a.type, a.sha, a.run
    if kind in ("图片", "视频"):
        raise Refused("图片和视频不进入 Agent 的上下文", next=f"请用户查看 {URL}/#/runs/RUN-{n}")
    lines = blob(sha).read_text(errors="replace").splitlines()
    if grep:
        hits = {j for i, x in enumerate(lines) if grep.lower() in x.lower() for j in range(i - 1, i + 3) if 0 <= j < len(lines)}
        picked = [f"{j + 1}: {lines[j]}" for j in sorted(hits)]
    else:
        picked = [f"{j + 1}: {x}" for j, x in enumerate(lines)]
        picked = picked[-40:] if tail or not grep else picked
    text, used = [], 0
    for x in picked:
        x = _clip(x, 300)
        used += len(x.encode()) + 1
        if used > EXCERPT_LIMIT - 200:
            break
        text.append(x)
    return {"artifact": artifact, "lines": len(lines), "shown": len(text), "text": "\n".join(text), **({"cut": len(picked) - len(text)} if len(picked) > len(text) else {})}
