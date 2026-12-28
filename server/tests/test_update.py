"""安装版更新：模拟 App 和下载源，真实运行安装脚本、更新进程、服务和数据库。"""
import hashlib
import json
import os
import shutil
import signal
import subprocess
import sys
import tarfile
import threading
import time
from contextlib import suppress
from functools import partial
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import httpx
import pytest
from conftest import Platform, add, setup, start, write

from ap.config import APP_VERSION as OLD

SRC = Path(__file__).resolve().parents[2]
NEW = "99.0.0"
TARBALL = f"Gatehelm_{NEW}_universal.app.tar.gz"
PROXIED = "http://updates.example"  # 解析不到的域名，只有走代理才连得上
pytestmark = pytest.mark.skipif(sys.platform != "darwin", reason="只有 macOS 有安装版")


class Installed(Platform):
    """装好当前版本并已启动的平台。命令入口由平台自己的 install-cli 生成。"""

    def __init__(self, tmp: Path):
        super().__init__(tmp / "my home")
        self.app, self.mirror, self.shim = tmp / "my apps/Gatehelm.app", tmp / "mirror", tmp / "bin/ap"
        self.data, self.got, self.pass_download = self.home / "data", [], threading.Event()
        self.pass_download.set()
        self.proxied = []
        self.slow = 0  # 查询新版时先等几秒再返回
        self.stall = 0  # 接下来几次安装包下载只给一个字节就没有动静
        self.mirror.mkdir()
        owner = self

        class Mirror(SimpleHTTPRequestHandler):
            def do_GET(self):
                owner.got.append(self.path.rsplit("/", 1)[-1])
                if self.path.startswith(PROXIED):  # 当代理用时，请求行里是完整网址
                    self.path = self.path.removeprefix(PROXIED)
                    owner.proxied.append(self.path.rsplit("/", 1)[-1])
                if self.path.endswith("/latest.json"):
                    time.sleep(owner.slow)
                if self.path.endswith(".gz"):
                    owner.pass_download.wait(30)
                    if owner.stall:
                        owner.stall -= 1
                        self.send_response(200)
                        self.send_header("Content-Length", "99999")
                        self.end_headers()
                        self.wfile.write(b"x")
                        self.connection.settimeout(20)
                        with suppress(OSError):
                            self.connection.recv(1)  # 等下载方断开
                        return
                super().do_GET()

            def log_message(self, *_):
                pass

        self.web_server = ThreadingHTTPServer(("127.0.0.1", 0), partial(Mirror, directory=str(self.mirror)))
        threading.Thread(target=self.web_server.serve_forever, daemon=True).start()
        self.source_env = dict(self.env)
        self.env |= {"PYTHONPATH": str(self.app / "Contents/Resources/runtime/server/src"), "PYTHONDONTWRITEBYTECODE": "1", "TEST_PYTHON": sys.executable,
                     "GATEHELM_APP_DIR": str(self.app.parent), "GATEHELM_BASE_URL": f"http://127.0.0.1:{self.web_server.server_port}", "AP_SESSION_ID": "main",
                     "GATEHELM_STALL_SECONDS": "1"}
        self.bundle(self.app, OLD)
        subprocess.run([self.app / "Contents/MacOS/gatehelm", "--bootstrap"], env=self.env, check=True)
        self.ap("install-cli", "--bin-dir", self.shim.parent)
        self.run("up")

    def close(self):
        self.pass_download.set()
        for pid in (self.progress().get("pid") if (self.data / "update-active").exists() else None, self.pid()):
            with suppress(ProcessLookupError):
                if pid:
                    os.killpg(pid, signal.SIGKILL)
        self.web_server.shutdown()
        self.web_server.server_close()
        super().close()

    def run(self, *a, code=0, **env):
        r = subprocess.run([self.shim, *a], capture_output=True, text=True, env=self.env | env, timeout=60)
        assert r.returncode == code, (a, r.returncode, r.stdout, r.stderr)
        return json.loads(r.stdout)

    def bundle(self, app, version, boot="", migration=""):
        runtime = app / "Contents/Resources/runtime"
        shutil.copytree(SRC / "server/src", runtime / "server/src", ignore=shutil.ignore_patterns("__pycache__"))
        shutil.copy(SRC / "server/pyproject.toml", runtime / "server")
        config = runtime / "server/src/ap/config.py"
        config.write_text(config.read_text().replace(f'"Gatehelm", "{OLD}"', f'"Gatehelm", "{version}"'))
        assert f'"{version}"' in config.read_text()
        (runtime / "VERSION").write_text(version + "\n")
        (runtime / "scripts").mkdir()
        shutil.copy(SRC / "scripts/install.sh", runtime / "scripts")
        if migration:
            old = self.sql("select version_num from alembic_version")[0][0]
            (runtime / "server/src/ap/migrations/versions/9999_next.py").write_text(
                f"import json, os, signal\nfrom alembic import op\nrevision, down_revision = 'next', '{old}'\n\n\ndef upgrade():\n"
                f"    op.execute(\"UPDATE task SET title = '新版改写'\")\n    {migration}\n")
        main = app / "Contents/MacOS/gatehelm"
        main.parent.mkdir(parents=True)
        main.write_text('#!/bin/sh\nset -e\nmkdir -p "$AP_HOME/.venv/bin"\n'
                        "printf '#!/bin/sh\\nexec \"$TEST_PYTHON\" -P -m ap \"$@\"\\n' > \"$AP_HOME/.venv/bin/ap\"\n"
                        f'chmod +x "$AP_HOME/.venv/bin/ap"\n{boot}\n')
        main.chmod(0o755)

    def publish(self, tmp, *, version="", checksum="", tag=NEW, **fault):
        """发布标为 tag 的安装包。version 是包里程序实际自报的版本。"""
        tarball = TARBALL.replace(NEW, tag)
        shutil.rmtree(tmp, ignore_errors=True)
        self.bundle(tmp / "Gatehelm.app", version or tag, **fault)
        for folder in (f"download/v{tag}", "latest/download"):
            (self.mirror / folder).mkdir(parents=True, exist_ok=True)
            (self.mirror / folder / "latest.json").write_text(json.dumps({"version": tag, "tag": f"v{tag}", "arch": "universal", "assets": {"tarball": tarball}}))
        package = self.mirror / f"download/v{tag}" / tarball
        with tarfile.open(package, "w:gz") as t:
            t.add(tmp / "Gatehelm.app", arcname="Gatehelm.app")
        (self.mirror / f"download/v{tag}/SHA256SUMS.txt").write_text(f"{checksum or hashlib.sha256(package.read_bytes()).hexdigest()}  {tarball}\n")

    def progress(self):
        with suppress(FileNotFoundError):
            return json.loads((self.data / "update.json").read_text())
        return {}

    def ended(self):
        return self.until(lambda: (x := self.progress()) and (x["status"] == "manual" or not (self.data / "update-active").exists()) and x, 60)

    def version(self):
        with suppress(httpx.HTTPError):
            return self.http.get("/api/health").json()["version"]

    def kept(self):
        """更新前后必须一致的内容：任务、项目、结构版本和项目配置。"""
        return ([self.sql(f"select * from {t}") for t in ("task", "project", "alembic_version")], (self.home / "projects/demo-app/project.yaml").read_bytes())

    def leftovers(self):
        return [x.name for x in (*self.app.parent.iterdir(), *self.home.iterdir()) if x.name.startswith(".gatehelm-") or x.name == ".venv.before-update"]


@pytest.fixture
def old(tmp_path):
    x = Installed(tmp_path)
    try:
        yield x
    finally:
        x.close()


def test_failed_update_restores_the_old_version_and_data(old, repo, tmp_path):
    start(old, repo)
    before, pid = old.kept(), old.pid()
    (old.data / "backups").mkdir(exist_ok=True)
    (old.data / "backups" / f"{before[0][2][0][0]}-1.sqlite").write_text("以前升级留下的副本，不能拿来恢复")

    # 下载内容不对：旧服务一刻都没停
    old.publish(tmp_path / "new", checksum="0" * 64)
    old.run("update")
    x = old.ended()
    assert x["status"] == "failed" and "校验和不一致" in x["message"]
    assert old.version() == OLD and old.pid() == pid and old.kept() == before

    # 下载一直卡住：断开重试后放弃，不会一直等，旧服务也没停
    old.publish(tmp_path / "new")
    old.got.clear()
    old.stall = 99
    old.run("update")
    x = old.ended()
    assert x["status"] == "failed" and "下载失败" in x["message"] and old.got.count(TARBALL) > 1
    old.stall = 0
    assert old.version() == OLD and old.pid() == pid and old.kept() == before and not old.leftovers()

    # 新版启动并改写了数据，但版本不对：程序和数据一起退回
    old.publish(tmp_path / "new", version="98.0.0", migration="pass")
    old.run("update")
    x = old.ended()
    assert x["status"] == "failed" and f"应为 v{NEW}，实际为 98.0.0" in x["message"] and "已丢弃" in x["database"]
    assert old.version() == OLD and old.pid() != pid and old.kept() == before and not old.leftovers()

    old.publish(tmp_path / "new")
    old.stall = 1  # 只卡一次，重试后照常更新
    old.run("update")
    assert old.ended()["status"] == "success"
    assert old.version() == NEW and old.kept() == before and not old.leftovers()
    assert old.http.get("/api/update-status").json()["message"] == f"已更新到 v{NEW}"
    assert not old.run("update").get("hasUpdate") and not [x for x in old.got if x.endswith(".sh")]


@pytest.mark.parametrize("stage", ["初始化", "启动后"])
def test_killed_update_recovers_on_next_start(old, repo, tmp_path, stage):
    start(old, repo)
    before = old.kept()
    if stage == "初始化":  # App 已换成新版，旧服务已停
        old.publish(tmp_path / "new", boot='kill -9 "$(plutil -extract pid raw -o - "$AP_HOME/data/update.json")"')
        old.run("update")
        old.until(lambda: "正在初始化" in old.progress()["message"], 30)
    else:  # 新版已在运行，并且改写了数据
        old.publish(tmp_path / "new", migration="os.kill(json.load(open(os.environ['AP_HOME'] + '/data/update.json'))['pid'], signal.SIGKILL)")
        old.run("update")
        old.until(lambda: old.version() == NEW, 30)
        assert old.kept() != before
    old.until(lambda: subprocess.run([old.shim, "up"], capture_output=True, env=old.env, timeout=60).returncode == 0, 30)
    x = old.ended()
    assert x["status"] == "failed" and x["restored"] == OLD
    assert old.version() == OLD and old.kept() == before and not old.leftovers()


def test_update_waits_for_work_and_runs_once(old, repo, tmp_path):
    task = start(old, repo)
    old.publish(tmp_path / "new")
    pid = old.pid()

    # 源码运行、看板、Worker 都不能更新；有 Worker 在做事时主会话也不能
    r = subprocess.run([sys.executable, "-m", "ap", "update"], capture_output=True, text=True, env=old.source_env | {"PYTHONPATH": str(SRC / "server/src")})
    assert r.returncode == 2 and "源码运行" in r.stdout
    assert old.web("update").status_code == 403
    d = old.launch(task)["dispatch"]
    assert "Worker 不能执行更新" in old.run("update", code=2, AP_TOKEN_FILE=str(old.data / "workers" / d / "token"))["error"]
    assert "运行中的Worker" in old.run("update", code=2)["error"]
    old.ap("worker", d, "--ended", "已停")
    assert old.run("update", "--check")["hasUpdate"] and not old.progress() and TARBALL not in old.got

    # 下载期间照常工作；重复执行只返回进度，桌面 App 不会另起服务
    old.pass_download.clear()
    old.run("update", GATEHELM_STALL_SECONDS="60")  # 主动挂起的下载不算卡住，多一次请求就是重复更新
    old.until(lambda: TARBALL in old.got, 20)
    assert old.run("update")["status"] == "running"
    assert subprocess.run([old.data / "update-active", "guard"], capture_output=True).returncode == 2
    d = old.launch(task)["dispatch"]
    old.pass_download.set()
    x = old.ended()
    assert x["status"] == "failed" and "运行中的Worker" in x["message"]
    assert old.pid() == pid and old.version() == OLD and old.got.count(TARBALL) == 1

    # 复查之后、停服之前到达的命令被拒绝，不会随旧服务一起丢掉
    old.ap("worker", d, "--ended", "已停")
    (old.data / "update-active").touch()
    (old.data / "update.json").write_text(json.dumps(x | {"status": "running", "frozen": True}))
    assert old.post("pause", project="demo-app").status_code == 409
    (old.data / "update-active").unlink()
    assert old.post("pause", project="demo-app").status_code == 200


def test_app_updates_itself_when_idle_and_workers_carry_on(old, repo, tmp_path):
    gate, go = tmp_path / "gate", tmp_path / "go"
    setup(old, repo, verify=[{"name": "单测", "cmd": ["sh", "-c", f"while [ ! -e '{gate}' ]; do sleep 0.1; done"]}])
    task = add(old, None, "a.txt")
    d = old.launch(task)["dispatch"]
    write(old, task, {"a.txt": "1\n"})
    old.do("claim_lease", "", "other", project="demo-app")  # 别的主会话正在用
    auto = lambda: old.run("update", "--auto")  # noqa: E731
    old.publish(tmp_path / "new", tag=OLD)
    assert auto()["status"] == "latest"

    # 流水线在跑就等，不下载；空了再更新。手动更新仍然要求全部停下
    old.publish(tmp_path / "new", version="98.0.0")
    run = old.worker(d, "test", task, "--trial")["run"]
    x = auto()
    assert x["status"] == "waiting" and "流水线" in x["message"] and TARBALL not in old.got and not old.progress()
    assert old.run("update", "--status")["lastCheck"]["status"] == "waiting"
    gate.touch()
    old.until(lambda: old.do("run_status", run=run)["status"] == "通过", 20)
    assert "运行中的Worker" in old.run("update", code=2)["error"]

    # 坏版本退回后不再反复下载，出了更新的版本才再试
    assert auto()["status"] == "running"
    assert old.ended()["status"] == "failed" and old.version() == OLD
    seen = old.got.count(TARBALL)
    assert auto()["status"] == "skipped" and old.got.count(TARBALL) == seen and old.version() == OLD

    # 停服期间 Worker 和主会话的命令等着，更新完接着成功
    old.publish(tmp_path / "new", tag="99.0.1", boot=f"for i in $(seq 600); do [ ! -e '{go}' ] || break; sleep 0.1; done")
    assert auto()["status"] == "running"
    old.until(lambda: "正在初始化" in old.progress()["message"], 30)
    script = old.data / "workers" / d / "ap"
    calls = [subprocess.Popen(c, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, env=e) for c, e in (
        ([script, "note", task, "更新时写的进展"], {"PATH": os.environ["PATH"]}), ([old.shim, "show", task], old.env))]
    time.sleep(1.5)  # 证明没有立刻报错退出
    assert [c.poll() for c in calls] == [None, None]
    go.touch()
    assert old.ended()["status"] == "success" and old.version() == "99.0.1"
    for c in calls:
        out = c.communicate(timeout=30)[0]
        assert c.returncode == 0, out
    assert "更新时写的进展" in json.dumps(old.do("history", task=task), ensure_ascii=False)
    old.worker(d, "submit", task, "--summary", "s")
    assert auto()["status"] == "latest"


def test_slow_or_failed_check_for_updates_leaves_a_record(old, tmp_path):
    old.publish(tmp_path / "new", tag=OLD)
    last = lambda: old.run("update", "--status")["lastCheck"]  # noqa: E731
    began, old.slow = time.time() * 1000, 8
    assert old.run("update", "--auto")["status"] == "latest"  # 慢，但查得到
    first = last()
    assert first["status"] == "latest" and first["at"] >= began

    x = old.run("update", "--auto", GATEHELM_BASE_URL="http://127.0.0.1:9")  # 连不上
    then = last()
    assert x["status"] == then["status"] == "unavailable" and x["message"] and then["message"] == x["message"] and then["at"] > first["at"]
    assert old.version() == OLD and not old.progress()


def test_interrupted_download_is_retried_but_a_bad_package_is_not(old, tmp_path):
    auto = lambda: old.run("update", "--auto")["status"]  # noqa: E731
    pid = old.pid()
    old.publish(tmp_path / "new", checksum="0" * 64)
    assert auto() == "running"
    assert old.ended()["status"] == "failed" and auto() == "skipped" and old.got.count(TARBALL) == 1  # 包有问题，等更高版本

    # 网络卡到重试用完，下次检查接着试
    package = TARBALL.replace(NEW, "99.0.1")
    old.publish(tmp_path / "new", tag="99.0.1")
    old.stall = 3
    assert auto() == "running"
    x = old.ended()
    assert x["status"] == "failed" and "自动重试" in x["message"] and old.stall == 0

    # 下载到一半更新进程被杀，恢复后也接着试
    seen = old.got.count(package)
    old.pass_download.clear()
    assert auto() == "running"
    old.until(lambda: old.got.count(package) > seen, 20)
    os.killpg(old.progress()["pid"], signal.SIGKILL)
    old.pass_download.set()
    old.until(lambda: subprocess.run([old.data / "update-active", "guard"], capture_output=True).returncode == 0, 30)
    assert old.ended()["status"] == "failed" and old.pid() == pid and old.version() == OLD  # 旧服务一直没停

    assert auto() == "running"
    assert old.ended()["status"] == "success" and old.version() == "99.0.1" and not old.leftovers()


def test_app_updates_through_the_saved_proxy_only_for_downloads(old, tmp_path):
    for key in [k for k in old.env if k.lower().endswith("_proxy")]:
        del old.env[key]  # App 从访达启动时没有这些变量
    mirror, direct = f"http://127.0.0.1:{old.web_server.server_port}", old.env["GATEHELM_BASE_URL"]
    auto = lambda **env: old.run("update", "--auto", **env)["status"]  # noqa: E731
    saved = lambda: old.run("update", "--status").get("proxy")  # noqa: E731
    old.publish(tmp_path / "new")
    assert auto(GATEHELM_BASE_URL=PROXIED) == "unavailable" and not saved()

    old.run("update", "--proxy", mirror)
    for bad in ("socks5://127.0.0.1:1080", "http://me:secret@127.0.0.1:8080", "127.0.0.1", "http://127.0.0.1:99999"):
        assert "secret" not in json.dumps(old.run("update", "--proxy", bad, code=2)) and saved() == mirror  # 不合格的不保存，也不丢掉原来的
    assert auto(GATEHELM_BASE_URL=PROXIED) == "running"
    assert old.ended()["status"] == "success" and old.version() == NEW and {"latest.json", TARBALL, "SHA256SUMS.txt"} <= set(old.proxied)
    service = subprocess.run(["ps", "eww", "-p", str(old.pid())], capture_output=True, text=True, check=True).stdout
    assert "AP_HOME=" in service and "_proxy=" not in service.lower()  # 平台服务和它启动的 Worker 不走这个代理

    # 代理没开就直连，清除后不再用
    old.run("update", "--proxy", "http://127.0.0.1:9")
    old.publish(tmp_path / "new", tag="99.0.1")
    seen = len(old.proxied)
    assert auto(GATEHELM_BASE_URL=direct) == "running"
    assert old.ended()["status"] == "success" and old.version() == "99.0.1" and len(old.proxied) == seen
    old.run("update", "--proxy", mirror)
    old.run("update", "--proxy", "")
    assert not saved() and auto(GATEHELM_BASE_URL=PROXIED) == "unavailable" and len(old.proxied) == seen

    # 终端里已有的代理照旧能用，带账号密码、同时设了 SOCKS 的 all_proxy 也行，密码不留在更新记录里
    old.publish(tmp_path / "new", tag="99.0.2")
    assert auto(GATEHELM_BASE_URL=PROXIED, http_proxy=mirror.replace("//", "//me:secret@"), all_proxy="socks5://127.0.0.1:9") == "running"
    assert old.ended()["status"] == "success" and old.version() == "99.0.2" and len(old.proxied) >= seen + 3 and not saved()
    assert not any(b"secret" in f.read_bytes() for f in old.data.glob("update*") if f.is_file())
