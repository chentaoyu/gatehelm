"""测试公用部分：真实服务进程、临时 Git 仓库、假的 Orca。"""
import fcntl
import json
import os
import signal
import socket
import sqlite3
import subprocess
import sys
import tempfile
import time
import weakref
from contextlib import closing
from pathlib import Path

import httpx
import pytest
import yaml

SH = {"GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.com", "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@example.com"}

# 20000-21999 避开 macOS（49152-65535）与 Linux（32768-60999）系统临时端口段，
# 配合跨进程文件锁避免测试实例启动前或重启窗口内发生动态端口抢占。
PORT_RANGE = range(20000, 22000)


def _port_lock_dir() -> Path:
    custom = os.environ.get("AP_TEST_PORT_LOCK_DIR")
    if custom:
        return Path(custom)
    base = Path("/tmp") if Path("/tmp").is_dir() else Path(tempfile.gettempdir())
    return base / f"gatehelm-test-ports-{os.getuid()}"


def _close_fd(fd: int) -> None:
    try:
        os.close(fd)
    except OSError:
        pass


class PortLease:
    """跨进程端口租约：持锁期间防止同一主机上的其他测试实例抢占该端口。"""

    def __init__(self, port: int, fd: int):
        self.port = port
        self._fd: int | None = fd
        self._finalizer = weakref.finalize(self, _close_fd, fd)

    def release(self) -> None:
        if self._fd is not None:
            self._fd = None
            self._finalizer()

    def __enter__(self) -> int:
        return self.port

    def __exit__(self, *_exc) -> None:
        self.release()


def _next_port_offset(lock_dir: Path, size: int) -> int:
    fd = os.open(lock_dir / "cursor", os.O_CREAT | os.O_RDWR, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        raw = os.pread(fd, 32, 0).decode(errors="ignore").strip()
        offset = int(raw) % size if raw.isdigit() else 0
        os.ftruncate(fd, 0)
        os.pwrite(fd, f"{(offset + 1) % size}\n".encode(), 0)
        return offset
    finally:
        os.close(fd)


def reserve_port(lock_dir: Path | None = None) -> PortLease:
    """分配一个未被占用且受跨进程 flock 保护的回环端口。"""
    directory = lock_dir or _port_lock_dir()
    directory.mkdir(parents=True, exist_ok=True)
    size = len(PORT_RANGE)
    start_offset = _next_port_offset(directory, size)
    for step in range(size):
        port = PORT_RANGE[(start_offset + step) % size]
        fd = os.open(directory / f"port-{port}.lock", os.O_CREAT | os.O_RDWR, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            os.close(fd)
            continue
        try:
            with socket.socket() as s:
                s.bind(("127.0.0.1", port))
        except OSError:
            os.close(fd)
            continue
        return PortLease(port, fd)
    raise RuntimeError(f"端口池 {PORT_RANGE.start}-{PORT_RANGE.stop - 1} 已无可用端口")


def git(cwd, *a):
    return subprocess.run(["git", "-C", str(cwd), *a], check=True, capture_output=True, text=True, env=os.environ | SH).stdout.strip()


class Platform:
    def __init__(self, home: Path):
        self.home = home
        self._port_lease = reserve_port()
        self.port = self._port_lease.port
        self.env = os.environ | SH | {"AP_HOME": str(home), "AP_PORT": str(self.port), "FAKE_API_TOKEN": "should-not-leak-1234"}
        home.mkdir()
        fake = home / "orca"
        fake.write_text(FAKE_ORCA)
        fake.chmod(0o755)
        self.env |= {"ORCA_CLI_COMMAND": str(fake), "FAKE_LOG": str(home / "orca.log"), "AP_SESSIONS_HOME": str(home / "sessions"), "AP_CHECK_SECONDS": "1", "AP_START_RETRY_SECONDS": "0"}
        self.quota()
        self.url = f"http://127.0.0.1:{self.port}"
        self.http = httpx.Client(base_url=self.url, trust_env=False, timeout=90)

    def close(self):
        self.http.close()
        self._port_lease.release()

    def ap(self, *a, code=0) -> dict:
        p = subprocess.run([sys.executable, "-m", "ap", *map(str, a)], capture_output=True, text=True, env=self.env)
        assert p.returncode == code, (a, p.returncode, p.stdout, p.stderr)
        return json.loads(p.stdout)

    def worker(self, dispatch, *a, code=0) -> dict:
        """以 Worker 身份运行平台给它的专用命令。"""
        r = subprocess.run([self.home / "data/workers" / dispatch / "ap", *map(str, a)], capture_output=True, text=True, env={"PATH": os.environ["PATH"]})
        assert r.returncode == code, (a, r.returncode, r.stdout, r.stderr)
        return json.loads(r.stdout)

    def launch(self, *a, code=0, agent="antigravity", fail="") -> dict:
        self.env["FAKE_FAIL"] = fail
        return self.ap("dispatch", *a, "--agent", agent, code=code)

    def review(self, t, *a, agent="claude", code=0):
        return self.worker(self.launch(t, "--review", agent=agent)["dispatch"], "review", t, *a, code=code)

    def quota(self, claude=10, codex=10, gemini=10, other=10):
        self.env["FAKE_QUOTA"] = json.dumps({"ok": True, "result": {"rateLimits": {
            "claude": {"status": "ok", "session": {"usedPercent": 1}, "weekly": {"usedPercent": claude}},
            "codex": {"status": "ok", "session": None, "weekly": {"usedPercent": codex}},
            "antigravity": {"status": "ok", "buckets": [{"id": "gemini-weekly", "usedPercent": gemini}, {"id": "3p-weekly", "usedPercent": other},
                                                        {"id": "3p-5h", "usedPercent": 5}]}}}})

    def show(self, **result):
        """Orca 里的 Worker 状态。"""
        (self.home / "show.json").write_text(json.dumps({"ok": True, "result": result}))

    def session(self, path, *rows, broken=False):
        f = self.home / "sessions" / path
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_text("".join(json.dumps(r, ensure_ascii=False) + "\n" for r in rows) + ('{"type": "assist' if broken else ""))
        return f

    def until(self, get, seconds=8):
        end = time.time() + seconds
        while time.time() < end:
            if x := get():
                return x
            time.sleep(0.05)
        raise AssertionError("等待超时")

    def pid(self):
        return int((self.home / "data/server.pid").read_text())

    def kill(self):
        os.kill(self.pid(), signal.SIGKILL)
        for _ in range(50):
            try:
                httpx.get(self.url + "/api/health", timeout=1, trust_env=False)
            except httpx.HTTPError:
                return
            time.sleep(0.1)

    def web(self, name, /, **args):
        """以看板的身份调用。看板只读，写请求都应被拒绝。"""
        return self.http.post(f"/api/do/{name}", json=args, headers={"X-AP-Web": "1", "Origin": self.url})

    def post(self, name, token="", session="", /, **args):
        """不启动命令行，直接以主会话或 Worker（给出派工编号）的身份调用。"""
        path = self.home / "data" / (f"workers/{token}/token" if token else "token")
        head = {"Authorization": f"Bearer {path.read_text()}", "X-AP-Session": session} | ({"X-AP-Worker": "1"} if token else {})
        return self.http.post(f"/api/do/{name}", json=args, headers=head)

    def do(self, name, token="", session="", /, **args) -> dict:
        r = self.post(name, token, session, **args)
        assert r.status_code == 200, (name, args, r.text)
        return r.json()

    def no(self, name, token="", session="", /, **args) -> str:
        """确认被业务规则拒绝，返回全部原因。"""
        r = self.post(name, token, session, **args)
        assert r.status_code == 409, (name, args, r.status_code, r.text)
        x = r.json()
        return "；".join([x["error"], *x.get("missing", [])])

    def sql(self, q, *a):
        with closing(sqlite3.connect(self.home / "data/platform.sqlite", timeout=10)) as c, c:
            return c.execute(q, a).fetchall()

    def state(self):
        return self.http.get("/api/state").json()

    def config(self, pid, **change):
        path = self.home / "projects" / pid / "project.yaml"
        path.write_text(yaml.safe_dump(yaml.safe_load(path.read_text()) | change, allow_unicode=True))

    def tests(self, pid, name, body):
        path = self.home / "projects" / pid / "tests" / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(body)


@pytest.fixture
def repo(tmp_path):
    r = tmp_path / "demo-app"
    r.mkdir()
    git(r, "init", "-q", "-b", "main")
    (r / "calc.py").write_text("def add(a, b):\n    return a - b\n")
    (r / "deploy").mkdir()
    (r / "deploy/run.sh").write_text("echo\n")
    git(r, "add", ".")
    git(r, "commit", "-qm", "init")
    return r


@pytest.fixture
def p(tmp_path):
    x = Platform(tmp_path / "home")
    try:
        x.ap("up")
        yield x
    finally:
        try:
            os.killpg(x.pid(), signal.SIGKILL)
        except (ProcessLookupError, FileNotFoundError):
            pass
        x.close()


FAKE_ORCA = """#!/bin/sh
echo "$@" >> "$FAKE_LOG"
case "$*" in
  *"account list"*--environment*) echo '{"ok":false,"error":{"message":"invalid_argument"}}'; exit 1;;
  *"account list"*) echo "$FAKE_QUOTA";;
  *"agent models"*) [ -n "$FAKE_MODELS" ] && echo "$FAKE_MODELS" || echo '{"ok":true,"result":[]}';;
  *"repo list"*) echo '{"ok":true,"result":{"repos":[]}}';;
  *worker-start*) [ -n "$FAKE_FAIL" ] && [ "$(grep -c worker-start "$FAKE_LOG")" -le "${FAKE_FAIL_UNTIL:-999}" ] && { echo "$FAKE_FAIL"; exit 1; }; echo '{"ok":true,"result":{"dispatchId":"orca-1"}}';;
  *worker-show*) cat "$(dirname "$FAKE_LOG")/show.json" 2>/dev/null || { echo '{"ok":false,"error":{"code":"dispatch_not_found"}}'; exit 1; };;
  *) echo '{"ok":true,"result":{}}';;
esac
"""

GOOD = "from calc import add\ndef test_add():\n    assert add(1, 2) == 3\n"


def start(p, repo, risk="low", scope="calc.py"):
    p.ap("import", repo)
    p.tests("demo-app", "unit/test_calc.py", GOOD)
    p.ap("trust", "demo-app", "--reason", "可以")
    return p.ap("add", "demo-app", "修正加法", "--goal", "加法正确", "--non-goals", "不改接口", "--scope", scope, "--accept", "1+2=3", "--risk", risk, "--standalone")["task"]


def fix(p, t, body="def add(a, b):\n    return a + b\n"):
    wt = Path(p.ap("dispatch", t, "--agent", "codex", "--manual")["path"])
    (wt / "calc.py").write_text(body)
    git(wt, "commit", "-qam", "fix")
    return wt


# ---------- 走流程的捷径，直接调接口 ----------

def setup(p, repo, *, approve="agent", prod=None, extra=None, **cfg):
    """部署就是把版本号写进 live-<环境> 文件，返回读取函数。"""
    if not p.sql("select 1 from project"):
        p.do("project_add", path=str(repo))
    p.tests("demo-app", "unit/test_x.py", "def test_ok():\n    pass\n")
    base = git(repo, "rev-parse", "HEAD")

    def env(name, **more):
        f = p.home / f"live-{name}"
        return {"use": "command", "baseline": base, "health": {"cmd": ["sh", "-c", f"test -s {f}"]},
                "deploy": [{"name": "写入", "cmd": ["sh", "-c", f"echo $AP_VERSION > {f}"]}],
                "rollback": [{"name": "恢复", "cmd": ["sh", "-c", f"echo old > {f}"]}]} | more
    envs = {k: env(k, **v) for k, v in (extra or {}).items()} | {"prod": env("prod", production=True, approve=approve, **(prod or {}))}
    p.config("demo-app", **({"verify": [{"name": "单测", "cmd": ["true"]}], "environments": envs} | cfg))
    p.do("trust", project="demo-app", reason="可以")
    return lambda name="prod": (p.home / f"live-{name}").exists()


def tool(p, name, body):
    """让平台用这个脚本代替同名命令。"""
    folder = p.home / "bin"
    folder.mkdir(exist_ok=True)
    (folder / name).write_text(body)
    (folder / name).chmod(0o755)
    p.env["PATH"] = f"{folder}:{p.env['PATH']}"
    p.kill()
    p.ap("up")


def topic(p, name="主题", *a):
    env = a[a.index("--target-env") + 1] if "--target-env" in a else None
    return p.do("topic_add", project="demo-app", name=name, goal="g", auto_deploy="--no-auto-deploy" not in a, target_env=env)["topic"]


def add(p, tid, scope, risk="low", **more):
    return p.do("task_add", project="demo-app", title=f"改 {scope}", goal="g", non_goals="n", scope=[scope], accept=["ok"], risk=risk,
                **({"topic": tid} if tid else {"standalone": True}), **more)["task"]


def work(p, t):
    return p.home / "data/worktrees" / t


def write(p, t, files):
    for name, body in files.items():
        (work(p, t) / name).parent.mkdir(parents=True, exist_ok=True)
        (work(p, t) / name).write_text(body)
    git(work(p, t), "add", "-f", ".")
    git(work(p, t), "commit", "-qm", f"impl {t}")


def deliver(p, t, files, before=lambda: True):
    """由 gpt 家族实现并交付。before 在执行中、交付前核对。"""
    p.do("dispatch", task=t, tool="Codex", model="gpt-6.3-astra", family="gpt")
    assert before()
    write(p, t, files)
    return p.do("submit", task=t, summary="s", tokens=1)


def reviewer(p, t, tool="Claude", model="claude-opus-5-6", family="claude"):
    """派出独立审查 Worker，返回派工编号，用它的身份登记结果。"""
    d = p.do("dispatch_review", task=t, tool=tool, model=model, family=family)["dispatch"]
    p.do("prepare_worker", dispatch=d)
    return d


def ended(p, run, seconds=30):
    """等这次运行结束，返回回执。"""
    return p.until(lambda: (x := p.do("run_status", run=run))["status"] != "运行中" and x, seconds)


def formal(p, t):
    return ended(p, p.do("test", task=t)["run"])


def finish(p, t, files, risk="low"):
    """做完并关闭，返回自动触发的集成。"""
    deliver(p, t, files)
    if risk == "low":
        p.do("review", task=t, verdict="pass", exempt="单行改动")
    else:
        p.do("review", reviewer(p, t), task=t, verdict="pass")
    p.do("accept", task=t, item=1, run=formal(p, t)["run"])
    return p.do("close", task=t, risk_left="无").get("integration")


def one(p, tid, scope="b.txt", risk="low"):
    """加一个任务并做完。"""
    t = add(p, tid, scope, risk)
    finish(p, t, {scope: f"{scope}\n"}, risk)
    return t


def integ(p, tid):
    return p.do("topic_show", topic=tid).get("integration") or {}


def reach(p, tid, status="待合入"):
    p.until(lambda: integ(p, tid).get("status") == status, 25)


STOPPED = ("待批准", "已上线", "准备失败", "部署失败", "已回退", "退回失败")


def settled(p, r):
    """部署停下来时的状态。"""
    return p.until(lambda: (x := p.do("release_status", release=r["release"])["status"]) in STOPPED and x, 30)


def agent(p, name, session="", /, **args):
    return p.post(name, "", session, **args)
