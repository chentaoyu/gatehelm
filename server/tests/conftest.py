"""测试公用部分：真实服务进程、临时 Git 仓库、假的 Orca。"""
import json
import os
import signal
import socket
import subprocess
import sys
import time
from pathlib import Path

import httpx
import pytest
import yaml

SH = {"GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.com", "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@example.com"}


def git(cwd, *a):
    return subprocess.run(["git", "-C", str(cwd), *a], check=True, capture_output=True, text=True, env=os.environ | SH).stdout.strip()


class Platform:
    def __init__(self, home: Path):
        self.home = home
        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            self.port = s.getsockname()[1]
        self.env = os.environ | SH | {"AP_HOME": str(home), "AP_PORT": str(self.port), "FAKE_API_TOKEN": "should-not-leak-1234"}
        home.mkdir()
        fake = home / "orca"
        fake.write_text(FAKE_ORCA)
        fake.chmod(0o755)
        self.env |= {"ORCA_CLI_COMMAND": str(fake), "FAKE_LOG": str(home / "orca.log"), "AP_SESSIONS_HOME": str(home / "sessions"), "AP_CHECK_SECONDS": "1"}
        self.quota()
        self.url = f"http://127.0.0.1:{self.port}"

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
            time.sleep(0.2)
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

    def web(self, name, **args):
        return httpx.post(f"{self.url}/api/do/{name}", json=args, headers={"X-AP-Web": "1", "Origin": self.url}, trust_env=False)

    def state(self):
        return httpx.get(self.url + "/api/state", trust_env=False).json()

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
    x.ap("up")
    yield x
    try:
        os.killpg(x.pid(), signal.SIGKILL)
    except ProcessLookupError:
        pass


FAKE_ORCA = """#!/bin/sh
echo "$@" >> "$FAKE_LOG"
case "$*" in
  *"account list"*--environment*) echo '{"ok":false,"error":{"message":"invalid_argument"}}'; exit 1;;
  *"account list"*) echo "$FAKE_QUOTA";;
  *"agent models"*) [ -n "$FAKE_MODELS" ] && echo "$FAKE_MODELS" || echo '{"ok":true,"result":[]}';;
  *"repo list"*) echo '{"ok":true,"result":{"repos":[]}}';;
  *worker-start*) [ -n "$FAKE_FAIL" ] && { echo "$FAKE_FAIL"; exit 1; }; echo '{"ok":true,"result":{"dispatchId":"orca-1"}}';;
  *worker-show*) cat "$(dirname "$FAKE_LOG")/show.json" 2>/dev/null || { echo '{"ok":false,"error":{"code":"dispatch_not_found"}}'; exit 1; };;
  *) echo '{"ok":true,"result":{}}';;
esac
"""

GOOD = "from calc import add\ndef test_add():\n    assert add(1, 2) == 3\n"


def start(p, repo, risk="low", scope="calc.py"):
    p.ap("import", repo)
    p.tests("demo-app", "unit/test_calc.py", GOOD)
    p.ap("trust", "demo-app", "--quote", "可以")
    return p.ap("add", "demo-app", "修正加法", "--goal", "加法正确", "--non-goals", "不改接口", "--scope", scope, "--accept", "1+2=3", "--risk", risk, "--standalone")["task"]


def fix(p, t, body="def add(a, b):\n    return a + b\n"):
    wt = Path(p.ap("dispatch", t, "--agent", "codex", "--manual")["path"])
    (wt / "calc.py").write_text(body)
    git(wt, "commit", "-qam", "fix")
    return wt
