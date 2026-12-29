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
import threading
import time
import weakref
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from xml.etree import ElementTree

from dbos import DBOS
from pydantic import StrictInt
from sqlalchemy import select

from . import core, queue_limits, run_manifest, step_admission
from . import git as g
from . import verification_scope as vs
from .config import DATA, PROJECTS, TOOLKITS, URL, Refused, digest
from .core import LABEL, Actor, blob, command, config_hash, get, number, trusted_config
from .db import Artifact, Project, Run, Step, Task, bump, log, now, read, tx
from .failure_verification import classify
from .verification_artifacts import clean_expired as clean_expired
from .verification_artifacts import collect, junit
from .verification_plan import _default_steps, guard_runtime, plan, profile_hash, select_profile  # noqa: F401  集成和发布从这里取用

RECEIPT_LIMIT, EXCERPT_LIMIT = 1024, 2048
# 只把这些环境变量传给项目代码，平台和 Agent 的密钥不会传入
PASS_ENV = ("PATH", "HOME", "USER", "LANG", "LC_ALL", "TMPDIR", "SHELL")
from .redact import SECRET, redact  # noqa: E402, F401, I001
RUNNING: dict[int | tuple[int, str], subprocess.Popen] = {}
_worktrees = weakref.WeakValueDictionary()
_guard = threading.Lock()


def _worktree_lock(n: int):
    with _guard:
        return _worktrees.setdefault(n, threading.Lock())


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

# 门闩子进程：先占好新会话与 PID，等父进程把 pid+启动时间落库并通过管道下发命令与环境后才 exec。
# 若父进程在落库前被杀或写库失败，管道写端关闭（EOF），门闩直接退出，真实命令永不执行，也不留残留进程。
_STEP_GATE = """
import errno, json, os, signal, sys
fd = int(sys.argv[1])
chunks = []
try:
    while data := os.read(fd, 65536):
        chunks.append(data)
finally:
    os.close(fd)
if not chunks:
    os._exit(125)
try:
    payload = json.loads(b"".join(chunks))
    cmd, env = payload["cmd"], payload["env"]
except (ValueError, KeyError, TypeError):
    os._exit(125)
if not cmd:
    os.write(2, "无法启动：空命令\\n".encode())
    os._exit(127)
for name in ("SIGPIPE", "SIGXFZ", "SIGXFSZ"):
    sig = getattr(signal, name, None)
    if sig is not None:
        signal.signal(sig, signal.SIG_DFL)
prog = cmd[0]
try:
    if os.path.dirname(prog):
        os.execve(prog, cmd, env)
    saved = None
    for d in os.get_exec_path(env):
        try:
            os.execve(os.path.join(d or ".", prog), cmd, env)
        except OSError as e:
            if e.errno not in (errno.ENOENT, errno.ENOTDIR) and saved is None:
                saved = e
    if saved is not None:
        raise OSError(saved.errno, saved.strerror, prog)
    raise FileNotFoundError(errno.ENOENT, os.strerror(errno.ENOENT), prog)
except OSError as e:
    os.write(2, f"无法启动：{e}\\n".encode())
    os._exit(127)
""".strip()


def born(pid: int) -> str:
    """进程的启动时间，和进程号一起才能唯一确定一个进程。"""
    return subprocess.run(["ps", "-o", "lstart=", "-p", str(pid)], check=False, capture_output=True, text=True).stdout.strip()


def _kill_group(pid: int) -> None:
    try:
        os.killpg(pid, signal.SIGKILL)
    except (ProcessLookupError, PermissionError):
        pass


def stop_group(mark: str | None) -> None:
    """结束上次中断留下的进程组。启动时间不一致说明进程号已被别的程序使用，不处理。"""
    pid_text, _, started = (mark or "").strip().partition(" ")
    if pid_text.isdigit() and (pid := int(pid_text)) > 0 and started and " ".join(born(pid).split()) == " ".join(started.split()):
        try:
            if os.getpgid(pid) == pid:
                _kill_group(pid)
            elif pid != os.getpid():
                os.kill(pid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError):
            pass


def _stop_verification(n: int | None = None, *, recovered: set[tuple[int, int]] | None = None) -> None:
    """取消提交后再清标记。启动时先清所有中断的验证组，包括取消落库后、清理前停机的组。"""
    with tx() as s:
        q = select(Step).join(Run).where(Run.release.is_(None), Step.i > 0, Step.process.is_not(None))
        for step in s.scalars(q.where(Step.run == n) if n is not None else q):
            if (recovered and (step.run, step.i) in recovered) or step_admission.protected(step.run, step.i, cleanup=n is not None):
                continue
            stop_group(step.process)
            step.process = None
    from .precheck import cleanup_pending
    cleanup_pending(n)


def _release_step(fd: int, data: bytes) -> None:
    """向门闩子进程写入命令与环境并关闭写端，放行真实命令。"""
    try:
        view = memoryview(data)
        written = 0
        while written < len(view):
            written += os.write(fd, view[written:])
    except BrokenPipeError:
        pass
    finally:
        os.close(fd)


def step_environment(n: int, extra: dict) -> dict:
    return safe_env() | {"CI": "1", "AP_RUN_DIR": str(run_dir(n))} | {os.fspath(k): os.fspath(v) for k, v in extra.items()}


def execute(n: int, i: int, cmd: list[str], cwd: Path, extra: dict, timeout: int, append: bool = False,
            *, checking_out: bool = False, group: str | None = None) -> int:
    rd = run_dir(n)
    raw = rd / "out" / ("checkout.log" if checking_out else f"step-{i}.log")
    argv = [os.fspath(x) for x in cmd]
    env = step_environment(n, extra)
    payload = json.dumps({"cmd": argv, "env": env}).encode()
    with raw.open("ab" if append else "wb") as f:
        f.write(f"$ {' '.join(argv)}\n".encode())
        f.flush()
        r_fd, w_fd = os.pipe()
        try:
            p = subprocess.Popen([sys.executable, "-I", "-S", "-c", _STEP_GATE, str(r_fd)], cwd=cwd, env=safe_env(),
                                 stdin=subprocess.DEVNULL, stdout=f, stderr=subprocess.STDOUT, start_new_session=True, pass_fds=(r_fd,))
        except OSError as e:
            os.close(r_fd)
            os.close(w_fd)
            f.write(f"无法启动：{e}\n".encode())
            return 127
        except BaseException:
            os.close(r_fd)
            os.close(w_fd)
            raise
        os.close(r_fd)
        key = (n, group) if group else n
        if not checking_out:  # 检出由工作目录锁保护，在线取消等 Git 完成再删除。
            with _guard:
                RUNNING[key] = p
        mark = None
        try:
            started = born(p.pid)
            if not started:
                raise OSError(f"无法获取步骤进程启动时间（pid={p.pid}）")
            with tx() as s:
                step = s.get(Step, (n, i))
                if getattr(step, "state", None) == "skipped":  # 取消可能先于门闩进程登记
                    return 125
                mark = step.process = f"{p.pid} {started}"
            gate_fd, w_fd = w_fd, -1
            _release_step(gate_fd, payload)
            try:
                code = p.wait(timeout)
            except subprocess.TimeoutExpired:
                code = 124
                f.write(f"\n超过 {timeout} 秒，已停止\n".encode())
        finally:
            if w_fd >= 0:
                os.close(w_fd)
            with _guard:
                RUNNING.pop(key, None)
            exclusive = mark and step_admission.exclusive(n, i)
            if not exclusive or p.returncode is None:
                _kill_group(p.pid)  # 超时时仍由当前线程持有未回收的组长
            p.wait()
            if exclusive:
                step_admission.drain(n, i, p.pid, mark)
    return code


def checkout_command(r: Run) -> list[str]:
    return ["git", "-c", "core.hooksPath=/dev/null", "-c", "core.quotePath=false", "-C", str(g.repo(r.project)),
            "worktree", "add", "--quiet", "--detach", str(run_dir(r.n) / "src"), r.commit]


def checkout(r: Run, cfg_tests: str) -> None:
    rd, repo = run_dir(r.n), g.repo(r.project)
    if rd.exists():
        clean_run(r.n, r.project)
    (rd / "out").mkdir(parents=True)
    if r.release:
        g.git(repo, "worktree", "add", "--quiet", "--detach", str(rd / "src"), r.commit)
    else:
        code = execute(r.n, 0, checkout_command(r), repo, {}, 300, checking_out=True)
        if code:
            detail = (rd / "out/checkout.log").read_text(errors="replace").strip().split("\n", 1)[-1]
            raise Refused(f"Git 检出失败（{code}）：{redact(detail[-300:])}")
    if cfg_tests == "platform":
        shutil.copytree(PROJECTS / r.project / "tests", rd / "tests", ignore=shutil.ignore_patterns("__pycache__", ".DS_Store"))
        if g.hash_dir(rd / "tests") != r.tests_hash:
            raise Refused("启动后测试代码又改了，请重新运行")
        (rd / "node_modules").symlink_to(TOOLKITS / "web/node_modules")


@DBOS.step()
def run_step(n: int, i: int) -> bool:
    return _run_step(n, i)


def _run_step(n: int, i: int) -> bool:
    """所有组和 DBOS 重放都经同一入口，等槽时间不计入命令超时。"""
    with step_admission.slot(n, i) as decision:
        if decision is None:
            with read() as s:
                return s.get(Run, n).status == "运行中" and vs.step_confirmed(s, s.get(Step, (n, i)))
        # 仅明确配置、已知终态的夹具或外部失败可在同一个槽位置换尝试序号。
        result = _execute_step(n, i, decision)
        if result is None:
            return bool(_execute_step(n, i, decision))
        return result


def _execute_step(n: int, i: int, decision: dict) -> bool | None:
    with tx() as s:
        x, r = s.get(Step, (n, i)), s.get(Run, n)
        if r.status != "运行中":
            return False
        if (not r.release or x.spec.get("scope")) and x.state in ("pass", "fail"):  # 业务库已提交，DBOS 尚未记下步骤返回值时中断
            return vs.step_confirmed(s, x)
        step_admission.record(s, n, i, decision)
        interrupted, process = x.state == "running", x.process
        if interrupted and x.spec["do"] != "checkout" and not decision.get("group_checked"):
            stop_group(process)
        if interrupted and x.spec.get("scope"):
            reconciled = vs.reconcile(x)
            vs.record(x, {"status": "unknown", "reservation": reconciled})
            x.state, x.process = "fail", None
            r.failures = [*r.failures, {"name": x.name, "message": "中断后的执行结果未知，已核对占用且停止重放",
                                        "category": "unknown", "step": i, "attempt": x.attempts}]
            return False
        if interrupted and x.spec.get("repeatable") is False:
            x.state, x.process = "fail", None
            r.failures = [*r.failures, {"name": x.name, "message": "上次执行时中断，且这一步不能重复执行，需要人工处理"}]
            return False
        x.state, x.attempts, x.process, x.started_at = "running", x.attempts + 1, None, now()
        spec, project, task = x.spec, r.project, r.task
        manifest = None
        if spec["do"] == "run" and task and not r.release and not r.phase and not spec.get("scope"):
            manifest = s.get(Step, (n, 0)).spec.get("manifest")
        s.flush()  # 必须先写入“执行中”，中断后才能识别
        s.expunge_all()
    bump()
    if i == 0 and not r.release:
        queue_limits.wake()
    if interrupted:
        with tx() as s:
            log(s, project, f"RUN-{n} 从中断的步骤继续：{spec['name']}", task=task, category="系统", actor="流水线")
    from .deploy_gates import passed_before
    began, code, counts, failures = time.monotonic(), 0, None, []
    rd = run_dir(n)
    source, scoped_manifest, reused_plan, scope_error, external = None, None, None, None, False

    def guarded(extra):
        nonlocal scoped_manifest
        if not spec.get("scope"):
            return extra
        cwd = rd / "src"
        delivery, scoped_manifest, execution_plan = vs.prepare(r, i, spec, x.attempts, cwd)
        final = extra | delivery
        vs.authorize(r, i, spec, cwd, step_environment(n, final), scoped_manifest, execution_plan)
        return final

    try:
        if spec.get("scope") and x.attempts > 1:
            out = rd / "out"
            for stem, suffix in ((f"step-{i}", "log"), (f"junit-{i}", "xml")):
                old = out / f"{stem}.{suffix}"
                if old.is_file():
                    old.rename(out / f"{stem}-attempt-{x.attempts - 1}.{suffix}")
        if spec["do"] == "checkout":
            # 取消先落库，再在同一把锁下清理。不能在持有数据库写锁时等待 Git。
            with _worktree_lock(n):
                with read() as s:
                    if s.get(Run, n).status != "运行中":
                        return False
                checkout(r, spec["tests"])
        elif spec["do"] == "toolkit":
            if "pytest" in spec["uses"]:
                code = execute(n, i, ["uv", "sync", "--frozen", "--project", str(TOOLKITS / "python")], rd, {}, 600)
            if "playwright" in spec["uses"] and not code:
                code = execute(n, i, ["pnpm", "--dir", str(TOOLKITS / "web"), "install", "--frozen-lockfile"], rd, {}, 600)
        elif spec.get("reuse") and (source := passed_before(r, i)):
            scoped_manifest, reused_plan = vs.verify_reuse(r, i, spec, x.attempts, rd / "src")
            done = f"RUN-{source['run']}"
            (rd / "out" / f"step-{i}.log").write_text(f"同一提交已在 {done} 通过这些测试，没有重复运行\n")
        elif spec["do"] == "run":
            cmd, extra = expand(spec, rd, i)
            if manifest:
                extra |= run_manifest.provide(manifest, rd / "out")
            if r.release:
                from .deploy import step_env
                extra = step_env(r.release) | extra
            extra = guarded(extra)
            report = rd / "out" / f"junit-{i}.xml"
            report.unlink(missing_ok=True)
            code = execute(n, i, cmd, rd / "src", extra, int(spec.get("timeout_s", 600)), group=spec.get("group"))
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
        elif spec["do"] == "precheck":
            from .precheck import build
            code = build(r, i, spec, guarded)
        elif spec["do"] == "collect":
            with read() as s:
                steps = list(s.scalars(select(Step).where(Step.run == n, Step.i < i).order_by(Step.i)))
            collect(n, rd / "out", steps)
        else:
            from .deploy import act
            code = act(n, i, spec, r.release, guarded)
    except (Refused, OSError, ElementTree.ParseError, vs.ReservationStoreError) as e:
        scope_error = e
        code, failures = code or 1, [*failures, {"name": spec["name"], "message": str(getattr(e, "message", e))[:600]}]
    if code and spec["do"] in ("build", "precheck"):
        from .precheck import external_failure
        external = external_failure(rd, i)
    if code and not failures:
        failures = [{"name": spec["name"], "message": f"退出码 {code}，请看日志" if code != 124 else "超时，已停止"}]
    category = classify(spec, code, counts, scope_error, external)
    elapsed = time.monotonic() - began
    step_admission.completed(decision)
    with tx() as s:
        x, r = s.get(Step, (n, i)), s.get(Run, n)
        if r.status != "运行中":
            return False
        step_admission.record(s, n, i, decision)
        retry = bool(spec.get("scope") and spec.get("retry_once") and category in ("fixture", "external")
                     and x.attempts == 1 and code and scope_error is None)
        if spec.get("scope"):
            raw = {"status": "reused" if source and code == 0 else category, "exitCode": code, "tests": counts, "failures": failures}
            if source and code == 0:
                raw.update(source=source, manifest=scoped_manifest, plan=reused_plan)
            if scope_error and hasattr(scope_error, "to_dict"):
                raw["error"] = scope_error.to_dict()
            vs.record(x, raw)
        x.state = "retry" if retry else "fail" if code else "pass"
        x.exit_code, x.seconds, x.tests, x.process = code, elapsed, counts, None
        if failures:
            r.failures = [*r.failures, *(f | {"category": category, "step": i, "attempt": x.attempts} for f in failures)]
    bump()
    return None if retry else code == 0


def settle(s, r: Run, status: str) -> None:
    steps = list(s.scalars(select(Step).where(Step.run == r.n)))
    for x in steps:
        if x.state == "pending":
            x.state = "skipped"
    found = [x.tests for x in steps if x.tests]
    r.tests = {k: sum(t[k] for t in found) for k in ("total", "passed", "failed", "skipped")} if found else None
    r.status, r.finished_at = status, now()
    step_admission.stopped(r, steps)


def clean_run(n: int, project: str) -> None:
    src = run_dir(n) / "src"
    if not src.parent.exists():
        return
    if src.parent.is_symlink() or src.is_symlink():
        raise Refused(f"拒绝清理符号链接：{src}")
    repo = g.repo(project)
    if f"worktree {src.resolve()}" in g.git(repo, "worktree", "list", "--porcelain", "-z").split("\0"):
        g.git(repo, "worktree", "remove", "-f", "-f", str(src))
    shutil.rmtree(run_dir(n), ignore_errors=True)


@DBOS.step()
def finish(n: int, ok: bool) -> None:
    _finish(n, ok)


def _finish(n: int, ok: bool, abnormal: str | None = None) -> None:
    with tx() as s:
        r = s.get(Run, n)
        if r.status != "运行中":
            return
        if abnormal:
            active = list(s.scalars(select(Step).where(Step.run == n, Step.state == "running")))
            for step in active:
                if not step_admission.protected(step.run, step.i, cleanup=True):
                    stop_group(step.process)
                    step.process = None
                if step.spec.get("scope"):
                    vs.record(step, {"status": "unknown", "reservation": vs.reconcile(step)})
                step.state = "fail"
            r.failures = [*r.failures, {"name": active[0].name if active else "验证工作流",
                                        "message": f"DBOS 工作流已终止（{abnormal}），未完成验证"}]
        ok = vs.workflow_result(s, r, ok)
        settle(s, r, "通过" if ok else "失败")
        s.flush()
        t = s.get(Task, r.task) if r.task else None
        if t and ok and not r.trial and t.delivery and t.delivery["commit"] == r.commit and n > core.task_admin.evidence_floor(s, t.id)[1]:
            manifest = s.get(Step, (n, 0)).spec.get("manifest")
            if manifest and manifest["base"] == t.base and vs.fresh(s, r, vs.steps_for(s, r.n)):
                t.verified = {"run": f"RUN-{n}", "commit": r.commit, "hash": r.tests_hash}
                t.updated_at = now()
        if r.phase == "集成":
            from .integration import settle_integration
            settle_integration(s, n, ok, r.failures)
        told = f"，{r.tests['passed']}/{r.tests['total']} 项测试通过" if r.tests else ""
        tag = "（试跑）" if r.trial else ("（集成）" if r.phase == "集成" else "")
        log(s, r.project, f"RUN-{n}{tag} {r.status}{told}", task=r.task, actor="流水线")
        project = r.project
    step_admission.wake(project)
    queue_limits.wake()
    clean_run(n, project)


@DBOS.step()
def _run_groups(n: int, groups: dict[str | None, list[int]]) -> bool:
    """DBOS 只记录一次并发执行。各线程独立提交 Step，恢复时 _run_step 直接复用已提交的结果。"""
    def run_group(name):
        ok = True
        for i in groups[name]:
            if not _run_step(n, i):
                ok = False
                if name is not None:
                    break
        return ok

    with read() as s:
        maximum = s.get(Step, (n, 0)).spec.get("verification_parallel", len(groups))
    with ThreadPoolExecutor(max_workers=min(len(groups), maximum)) as pool:
        results = list(pool.map(run_group, groups))
        return all(results)


@DBOS.workflow()
def verify(n: int, kinds: list[str]) -> None:
    """只按入队时固化的计划分组，未分组的旧工作流保持 DBOS 调用序列不变。"""
    groups = {}
    with read() as s:
        for i, spec in s.execute(select(Step.i, Step.spec).where(Step.run == n).order_by(Step.i)):
            if spec["do"] == "run":
                groups.setdefault(spec.get("group"), []).append(i)
    ok = prepared = True
    for i, kind in enumerate(kinds):
        if kind == "precheck" and not ok:  # 测试或前一个服务失败后只收集结果
            continue
        if kind not in ("collect", "precheck") and not prepared:
            continue
        if kind == "run" and any(groups):
            ok = _run_groups(n, groups)
            prepared = False  # 整组测试已执行，继续后面的构建和收集
        elif not run_step(n, i):
            ok = False
            prepared = prepared and kind == "run"
    finish(n, ok)


def start_engine() -> None:
    step_admission.set_stopping(False)
    _stop_verification(recovered=step_admission.recover())
    queue_limits.recover_checkouts()
    DBOS(config={"name": "agent-platform", "system_database_url": f"sqlite:///{DATA / 'pipeline.sqlite'}", "log_level": "WARNING",
                 # 固定版本号，平台升级后仍能续跑升级前中断的流水线。改变步骤顺序或参数时必须加一
                 "application_version": "1", "executor_id": "local"})
    DBOS.listen_queues([queue_limits.READY, "release"])
    DBOS.launch()
    DBOS.register_queue(queue_limits.READY, polling_interval_sec=0.5)
    DBOS.register_queue("release", worker_concurrency=1, polling_interval_sec=0.5)  # 部署逐个执行


def stop_engine() -> None:
    queue_limits.stop()
    step_admission.set_stopping(True)
    DBOS.destroy()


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
        elif t.status != "accept":
            raise Refused(f"任务是“{LABEL[t.status]}”，查验通过后才能正式运行", next=f"开发中可用 ap test {task} --trial")
        if t.status == "running":
            wt = g.worktree(task)
            if g.git(wt, "status", "--porcelain"):
                raise Refused("工作目录有未提交改动，流水线只测试已提交的 HEAD", ["请先在工作目录 git commit，再运行 ap test --trial"])
            commit = g.git(wt, "rev-parse", "HEAD")
        else:
            commit = (t.delivery or {}).get("commit")
            if not commit:
                raise Refused("还没有提交代码")
        changed_files = g.changed_between(p.id, t.base, commit)
        tests = g.tests_hash(p.id, cfg, commit)
        missing = [] if tests else ["没有测试代码"]
        if not trial:
            missing = core.missing_for_verify(t, tests)
        if missing:
            raise Refused("不能运行测试", missing)
        if shutil.disk_usage(DATA).free < 1_000_000_000:
            raise Refused("磁盘剩余空间不足 1 GB，未启动")
        prof_name, selected_steps, prof_reason = select_profile(cfg, t.risk, changed_files, profile, trial=trial)
        cfg_h = config_hash(p) if prof_name == "default" else digest(f"{config_hash(p)}:{prof_name}".encode())
        selected_steps = vs.selection(p.id, cfg, t.base, commit, selected_steps)
        r = Run(project=p.id, task=task, commit=commit, tests_hash=tests, config_hash=cfg_h, trial=trial, trigger=actor.label, status="运行中",
                started_at=now(), failures=[])
        s.add(r)
        s.flush()
        steps = plan(cfg, selected_steps, base=t.base)
        steps[0].update(tests=cfg["tests"])
        previous = s.scalar(select(Run).where(Run.task == task, Run.n < r.n, Run.trial.is_(trial)).order_by(Run.n.desc()).limit(1))
        previous_step = s.get(Step, (previous.n, 0)) if previous else None
        prior = (previous_step.spec.get("verification") or previous_step.spec.get("manifest") or {}) if previous_step else {}
        vs.freeze(r, steps, cfg, base=t.base, phase="task", purpose="trial" if trial else "formal",
                  risk=t.risk, profile=prof_name, reason=prof_reason,
                  history={"previousRun": f"RUN-{previous.n}" if previous else None, "previousBase": prior.get("base"),
                           "initialBase": prior.get("initialBase", prior.get("base", t.base))})
        old = vs.coverage_source(s, r, vs.keys(steps), pending=True, only_running=rerun, same_task=True, after=core.task_admin.evidence_floor(s, task)[1])
        if old and (not rerun or old.status == "运行中"):
            s.delete(r)
            log(s, p.id, f"输入覆盖一致，复用 RUN-{old.n}（档位 {prof_name}）", task=task, actor="流水线")
            if old.status == "通过" and not trial:
                t.verified = {"run": f"RUN-{old.n}", "commit": commit, "hash": tests}
            return {"run": f"RUN-{old.n}", "reuseSource": f"RUN-{old.n}", "reused": True, "status": old.status,
                    **run_manifest.summary(s.get(Step, (old.n, 0)).spec["manifest"])}
        vs.refuse_unknown(s, r, steps)
        manifest = {"base": t.base, "commit": commit, "files": sorted(changed_files), "trial": trial, "risk": t.risk,
                    "profile": prof_name, "profile_reason": prof_reason, "steps": [x["name"] for x in selected_steps]}
        steps[0]["manifest"] = manifest
        s.add_all(Step(run=r.n, i=i, name=x["name"], spec=x, state="pending", attempts=0) for i, x in enumerate(steps))
        log(s, p.id, f"启动 RUN-{r.n}{'（试跑）' if trial else ''}（档位 {prof_name}：{prof_reason}），提交 {commit[:7]}",
            task=task, source=actor.source, actor=actor.label)
        n = r.n
        replaced = []
        if trial:
            earlier = select(Run).where(Run.task == task, Run.n < n, Run.trial.is_(True), Run.commit != commit,
                                        Run.release.is_(None), Run.phase.is_(None), Run.status == "运行中")
            replaced = [_cancel(s, x, actor, f"被 RUN-{n} 取代") for x in s.scalars(earlier)]
    for cancelled in replaced:
        _cleanup_cancelled(*cancelled)
    queue_limits.wake()
    return {"run": f"RUN-{n}", "status": "运行中", **run_manifest.summary(manifest), "next": f"ap run RUN-{n} --wait"}


def relaunch_missing() -> None:
    """验证由调度器从业务库恢复。发布仍按原队列和编号补交。"""
    from .deploy import launch as launch_release
    from .integration import recover_interrupted
    recover_interrupted()
    with read() as s:
        todo = [(r.n, [x.spec["role"] for x in s.scalars(select(Step).where(Step.run == r.n).order_by(Step.i))])
                for r in s.scalars(select(Run).where(Run.status == "运行中", Run.release.is_not(None)))]
    for n, roles in todo:
        if DBOS.get_workflow_status(f"RUN-{n}") is None:
            launch_release(n, roles)
    queue_limits.start()


def _size(o) -> int:
    return len(json.dumps(o, ensure_ascii=False, separators=(",", ":")).encode())


def _clip(text: str, n: int) -> str:
    flat = re.sub(r"\s+", " ", re.sub(r"data:\S*", "[已省略内嵌内容]", re.sub(r"\x1b\[[0-9;]*m", "", text))).strip()
    return flat if len(flat) <= n else flat[:n] + "…"


def receipt(r: Run, steps: list[Step], arts: list[Artifact], previous=None, *, queue=None) -> dict:
    """返回给 Agent 的回执：结论、计数、最多 3 条失败摘要和链接，总长不超过 1 KB。"""
    kinds = Counter(a.type for a in arts)
    where = next((x for x in steps if x.state in ("running", "fail")), None)
    logs = [f"A-{a.n}" for a in arts if a.type == "日志" and where and a.step == where.i]
    base = {"run": f"RUN-{r.n}", "status": r.status, **({"trial": True} if r.trial else {}), "commit": r.commit[:7],
            **({"step": where.name[:40]} if where else {}), **({"tests": r.tests} if r.tests else {})}
    if r.task and not r.trial and r.finished_at and r.tests and "total" in r.tests:
        base.update({k: v["total"] - v.get("skipped", 0) for k, v in (("executed", r.tests), ("previousExecuted", previous)) if v and "total" in v})
    tail = {"artifacts": kinds, "url": f"{URL}/#/runs/RUN-{r.n}", **({"excerpt": f"ap excerpt {logs[0]} --grep 关键字"} if logs else {})}
    resource = step_admission.summary(r, steps, queue)
    if queue and resource:
        base.update(queue=queue, step=f"排队中（项目内第 {queue['position']} 位）")
    base.update(resource)
    manifest = steps[0].spec.get("manifest") if steps else None
    details = run_manifest.summary(manifest) if manifest else {}
    for count, length in ((3, 100), (3, 40), (1, 40), (0, 0)):
        some = [{"name": _clip(f["name"], 40), "message": _clip(f["message"], length)} for f in r.failures[:count]]
        more = len(r.failures) - count
        out = {**base, **({"failures": some} if some else {}), **({"more_failures": more} if more > 0 else {}), **tail}
        if details and _size(out | details) <= RECEIPT_LIMIT:
            out.update(details)
            preview = {"files_preview": [redact(f) for f in manifest["files"][:5]]}
            if _size(out | preview) <= RECEIPT_LIMIT:
                out.update(preview)
            return out
        if _size(out) <= RECEIPT_LIMIT:
            return out
    return {"run": f"RUN-{r.n}", "status": r.status, "url": tail["url"]}


@command
def run_status(actor: Actor, run: str = "", reference: str = "", preview: bool = False,
               step: StrictInt | None = None, attempt: StrictInt | None = None, expected: dict | None = None) -> dict:
    if reference:
        if run:
            raise Refused("run 与 reference 只能选一个")
        return vs.run_scope(actor, reference, preview, step, attempt, expected)
    with read() as s:
        r = get(s, Run, number(run, "RUN"), "运行")
        steps = list(s.scalars(select(Step).where(Step.run == r.n).order_by(Step.i)))
        previous = None
        if r.task and not r.trial and r.finished_at and r.tests:
            previous = s.scalar(select(Run.tests).where(Run.task == r.task, Run.n < r.n, Run.trial.is_(False),
                                Run.release.is_(None), Run.phase.is_(None), Run.finished_at.is_not(None)).order_by(Run.n.desc()).limit(1))
        queue = None
        if r.status == "运行中" and not r.release and steps and steps[0].state == "pending":
            queue = queue_limits.positions(s).get(r.n)
        arts = list(s.scalars(select(Artifact).where(Artifact.run == r.n).order_by(Artifact.n)))
        result = receipt(r, steps, arts, previous, queue=queue)
        if queue and "resource" not in result:
            # 原调度在裁剪回执之后追加队列信息，保持未参与项目的摘要和文件预览不变。
            result.update(queue=queue, step=f"排队中（项目内第 {queue['position']} 位）")
        return result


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
        cancelled = _cancel(s, r, actor, reason)
    _cleanup_cancelled(*cancelled)
    return {"run": f"RUN-{n}", "status": "已取消"}


def _cancel(s, r: Run, actor: Actor, reason: str) -> tuple[int, str]:
    n = r.n
    steps = list(s.scalars(select(Step).where(Step.run == n)))
    for x in steps:
        if x.state in ("pending", "running"):
            x.state = "skipped"
    r.status, r.finished_at = "已取消", now()
    step_admission.stopped(r, steps)
    if reason.strip():
        r.failures = [*r.failures, {"name": "已取消", "message": reason.strip()[:200]}]
    if r.phase == "集成":
        from .integration import cancel_integration
        cancel_integration(s, n, reason.strip())
    project, task = r.project, r.task
    log(s, project, f"取消 RUN-{n}" + (f"：{reason.strip()[:120]}" if reason.strip() else ""),
        task=task, category="系统", source=actor.source, actor=actor.label)
    return n, project


def _cleanup_cancelled(n: int, project: str) -> None:
    step_admission.wake(project)
    with _guard:
        for key, proc in RUNNING.items():
            if (key[0] if isinstance(key, tuple) else key) == n and proc.returncode is None:
                _kill_group(proc.pid)
    _stop_verification(n)
    try:
        DBOS.cancel_workflow(f"RUN-{n}")
    except Exception:
        pass
    queue_limits.wake()
    with _worktree_lock(n):
        clean_run(n, project)
    bump()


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
