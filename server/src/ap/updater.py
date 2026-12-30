"""安装版的更新事务。独立进程从数据目录执行这个文件，只能依赖标准库。"""
import contextlib
import ctypes
import http.client
import ipaddress
import json
import os
import re
import select
import shlex
import shutil
import signal
import socket
import sqlite3
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from urllib.parse import quote, urlsplit


def _valid_proxy(value: str) -> bool:
    # 完整匹配原文，避免 URL 解析器忽略空白、空查询串等不属于地址的内容。
    match = re.fullmatch(r"http://(\[[0-9a-fA-F:]+\]|[a-zA-Z0-9.-]+):([0-9]{1,5})", value)
    if not match or not 1 <= int(match[2]) <= 65535:
        return False
    host = match[1]
    if host.startswith("[") or re.fullmatch(r"[0-9.]+", host):
        try:
            ipaddress.ip_address(host.strip("[]"))
            return True
        except ValueError:
            return False
    return len(host) <= 253 and all(re.fullmatch(r"(?!-)[a-zA-Z0-9-]{1,63}(?<!-)", part) for part in host.split("."))


def saved_proxy(data: Path) -> str:
    with contextlib.suppress(OSError, UnicodeError):
        value = (data / "update-proxy").read_text()
        if _valid_proxy(value):
            return value
    return ""


def _set_proxy(data: Path, value: str) -> dict:
    path = data / "update-proxy"
    if not value:
        path.unlink(missing_ok=True)
        return {"message": "已清除更新代理"}
    if not _valid_proxy(value):
        raise ValueError("更新代理只接受 http://主机:端口，端口为 1 到 65535，不能带账号、密码或路径")
    data.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=data, prefix=".update-proxy.")
    try:
        with os.fdopen(fd, "w") as f:
            f.write(value)
        os.replace(tmp, path)
    finally:
        Path(tmp).unlink(missing_ok=True)
    return {"message": "已保存更新代理", "proxy": value}


def update_proxies(url: str, saved: str) -> tuple[str | None, str | None]:
    """分别返回环境代理和可用的保存地址。最多选一个，只有后者能传给 curl 命令行。"""
    from urllib.request import getproxies_environment, proxy_bypass_environment
    target = urlsplit(url)
    proxies = getproxies_environment()
    if target.hostname in ("localhost", "127.0.0.1", "::1") or proxy_bypass_environment(target.netloc, proxies):
        return None, None
    if env := proxies.get(target.scheme) or proxies.get("all"):
        return env, None
    # saved_proxy 已校验过地址。仅保存的代理端口打不开时允许本次直连。
    if saved:
        proxy = urlsplit(saved)
        try:
            with socket.create_connection((proxy.hostname, proxy.port), timeout=2):
                return None, saved
        except OSError:
            pass
    return None, None


def _without_proxy(env: dict) -> dict:
    return {k: v for k, v in env.items() if k.lower() not in ("http_proxy", "https_proxy", "all_proxy", "no_proxy")}


def _lock(file) -> bool:
    import fcntl
    try:
        fcntl.flock(file, fcntl.LOCK_EX | fcntl.LOCK_NB)
        return True
    except BlockingIOError:
        return False


def _read(data: Path) -> dict:
    try:
        return json.loads((data / "update.json").read_text())
    except FileNotFoundError:
        return {}


def _save(data: Path, state: dict, *, retry: bool = False, **changes):
    state.update(changes, retry=retry, updatedAt=int(time.time() * 1000))
    tmp = data / "update.json.tmp"
    with tmp.open("w") as f:
        json.dump(state, f, ensure_ascii=False)
        f.flush()
        os.fsync(f.fileno())
    tmp.replace(data / "update.json")


def _notify_server(data: Path, port: int, reason: str, **fields) -> None:
    """尽最大努力向运行中的平台服务发送更新事件，失败不影响更新事务。"""
    with contextlib.suppress(OSError, ValueError, http.client.HTTPException):
        token_path = data / "token"
        if not token_path.is_file():
            return
        body = json.dumps({"reason": reason, **{k: v for k, v in fields.items() if v is not None}}, ensure_ascii=False).encode()
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=1)
        try:
            conn.request("POST", "/api/update-event", body=body, headers={
                "Authorization": "Bearer " + token_path.read_text(),
                "Content-Type": "application/json",
            })
            conn.getresponse().read()
        finally:
            conn.close()


def status(data: Path) -> dict:
    state = _read(data)
    fields = ("status", "message", "current", "target", "updatedAt", "pid", "restored", "database", "retry")
    return {k: state[k] for k in fields if k in state}


def frozen(data: Path) -> bool:
    return (data / "update-active").exists() and _read(data).get("frozen", False)


class Busy(RuntimeError):
    """工作尚未结束，稍后可重试同一个版本。"""


class BadPackage(RuntimeError):
    """安装包或版本信息有问题，自动更新需等更高版本。"""


FROZEN_ERROR = "更新中，暂不接受新操作"


_WAIT_TIMEOUT = 900.0


def _same_inode(a: os.stat_result, b: os.stat_result) -> bool:
    return a.st_dev == b.st_dev and a.st_ino == b.st_ino


def _wait_unfrozen_kqueue(data: Path, deadline: float) -> bool:
    marker_path = data / "update-active"
    state_path = data / "update.json"
    open_flags = getattr(os, "O_EVTONLY", os.O_RDONLY) | getattr(os, "O_CLOEXEC", 0)
    marker_events = (
        select.KQ_NOTE_DELETE
        | select.KQ_NOTE_LINK
        | select.KQ_NOTE_RENAME
        | select.KQ_NOTE_REVOKE
    )
    state_events = marker_events | select.KQ_NOTE_WRITE | select.KQ_NOTE_EXTEND

    waited = False
    kq = None
    try:
        while True:
            fd_marker = -1
            fd_state = -1
            try:
                try:
                    fd_marker = os.open(marker_path, open_flags)
                    fd_state = os.open(state_path, open_flags)
                except FileNotFoundError:
                    return waited

                if kq is None:
                    kq = select.kqueue()
                kq.control(
                    [
                        select.kevent(
                            fd_marker,
                            filter=select.KQ_FILTER_VNODE,
                            flags=select.KQ_EV_ADD | select.KQ_EV_CLEAR,
                            fflags=marker_events,
                        ),
                        select.kevent(
                            fd_state,
                            filter=select.KQ_FILTER_VNODE,
                            flags=select.KQ_EV_ADD | select.KQ_EV_CLEAR,
                            fflags=state_events,
                        ),
                    ],
                    0,
                    0,
                )

                try:
                    marker_stat = os.stat(marker_path)
                    state_stat = os.stat(state_path)
                except FileNotFoundError:
                    return waited

                if not _same_inode(marker_stat, os.fstat(fd_marker)) or not _same_inode(state_stat, os.fstat(fd_state)):
                    if time.monotonic() >= deadline:
                        raise RuntimeError("等待更新超时，请运行 ap update --status")
                    continue

                state = _read(data)
                if state.get("status") == "manual":
                    raise RuntimeError("更新需要手工恢复，请运行 ap update --status")
                if not state.get("frozen"):
                    return waited

                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise RuntimeError("等待更新超时，请运行 ap update --status")

                waited = True
                while True:
                    if kq.control(None, 4, remaining):
                        break
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        raise RuntimeError("等待更新超时，请运行 ap update --status")
            finally:
                if fd_state >= 0:
                    os.close(fd_state)
                if fd_marker >= 0:
                    os.close(fd_marker)
    finally:
        if kq is not None:
            kq.close()


def wait_unfrozen(data: Path) -> bool:
    """由独立入口和已启动的 CLI 共用。下载时仍可执行命令。"""
    deadline = time.monotonic() + _WAIT_TIMEOUT
    if hasattr(select, "kqueue"):
        return _wait_unfrozen_kqueue(data, deadline)
    waited = False
    while (data / "update-active").exists():
        state = _read(data)
        if state.get("status") == "manual":
            raise RuntimeError("更新需要手工恢复，请运行 ap update --status")
        if not state.get("frozen"):
            break
        if time.monotonic() >= deadline:
            raise RuntimeError("等待更新超时，请运行 ap update --status")
        waited = True
        time.sleep(0.25)
    return waited


def wait_for_retry(data: Path, started: int) -> bool:
    from .config import Refused, install_mode
    if install_mode() != "installed":
        return False
    try:
        if wait_unfrozen(data):
            return True
        # 在收到拒绝和读取标记之间也可能恰好解冻。
        with contextlib.suppress(FileNotFoundError):
            if (data / "update.json").stat().st_mtime_ns >= started:
                return _read(data).get("status") in ("success", "failed", "waiting")
        return False
    except RuntimeError as e:
        raise Refused(str(e)) from e


def ready(session: str, auto: bool = False) -> dict:
    """由当前服务检查全平台，不能只检查发起会话所在的项目。"""
    from sqlalchemy import and_, or_, select

    from .config import APP_VERSION, DATA, Refused, install_mode
    from .db import Dispatch, Integration, Lease, Release, Run, now, read
    if install_mode() != "installed":
        raise Refused("源码运行时不支持安装版更新")
    with read() as s:
        checks = [
            ("部署", select(Release.project).where(Release.status.in_(("准备中", "部署中", "退回中")))),
            ("流水线", select(Run.project).where(Run.status == "运行中")),
            ("集成", select(Integration.project).where(or_(
                Integration.status.in_(("合并中", "验证中")),
                and_(Integration.status == "待合入", Integration.merged_by.is_not(None), Integration.merged_at.is_(None)),
            ))),
        ]
        if not auto:
            checks.insert(0, ("Worker", select(Dispatch.task).where(Dispatch.state == "running")))
            checks.append(("其他主会话", select(Lease.project).where(Lease.expires_at > now(), Lease.session_id != session)))
        for label, query in checks:
            if key := s.scalar(query.limit(1)):
                raise Refused(f"{key} 有运行中的{label}，请等工作结束后再更新")
    return {"home": str(DATA.parent), "version": APP_VERSION, "pid": os.getpid()}


def service_guard(data: Path):
    """在打开数据库前持锁，进程退出时释放。恢复时即使健康接口尚未就绪也能等它退出。"""
    launch = os.environ.pop("GATEHELM_UPDATE_START", None)
    if launch:
        # 父进程必须先把 PID 落盘。否则一次恰好在 Popen 后的中断会留下无法辨认的子进程。
        for _ in range(100):
            state = _read(data)
            if launch != state.get("launch") or state.get("started") == os.getpid():
                break
            time.sleep(0.05)
    file = (data / "service.lock").open("a+")
    if not _lock(file):
        raise RuntimeError("已有服务正在使用数据目录")
    file.seek(0)
    file.truncate()
    file.write(str(os.getpid()))
    file.flush()
    # 启动器被杀后迟到的子进程不能在恢复过程中打开数据库。
    if launch or (data / "update-active").exists():
        state = _read(data)
        if not launch or launch != state.get("launch") or state.get("started") != os.getpid():
            raise RuntimeError("更新中，请稍后启动")
    return file


def update(status: bool = False, check: bool = False, auto: bool = False, proxy: str | None = None):
    """更新 macOS 安装版。--auto 供 App 空闲时自动更新，--check 只查新版，--status 查看进度和上次结果。
    --proxy http://主机:端口 保存更新代理，传空串清除。"""
    from .cli import out
    from .config import DATA, Refused
    try:
        result = _update(status, check, auto, proxy)
    except Refused as e:
        if auto and proxy is None:
            _record_check(DATA, {"status": "error", "message": e.message})
        raise
    if auto:
        _record_check(DATA, result)
    out(result)


def _update(status: bool, check: bool, auto: bool, proxy: str | None) -> dict:
    from .cli import _session_id
    from .config import APP_VERSION, DATA, PORT, Refused, install_mode, pkg_root
    if "AP_TOKEN_FILE" in os.environ:
        raise Refused("Worker 不能执行更新")
    if install_mode() != "installed":
        raise Refused("源码运行时不支持更新，请在源码仓库管理版本")
    if sys.platform != "darwin":
        raise Refused("仅 macOS 安装版支持更新")
    if proxy is not None:
        if status or check or auto:
            raise Refused("--proxy 不能与 --check、--status 或 --auto 同时使用")
        try:
            return _set_proxy(DATA, proxy)
        except (OSError, ValueError) as e:
            raise Refused(f"设置更新代理失败：{e}") from e
    if auto and (check or status):
        raise Refused("--auto 不能与 --check 或 --status 同时使用")
    if check and status:
        raise Refused("--check 和 --status 不能同时使用")
    if status:
        return _progress(DATA, include_check=True)
    if not check and (DATA / "update-active").exists():
        return _guard(DATA, "update")
    from . import clients
    latest = clients.check_latest_version(force=True, auto=auto)
    if latest["error"]:
        if auto:
            return {"status": "unavailable", "message": latest["error"]}
        raise Refused(latest["error"])
    if auto and not latest["hasUpdate"]:
        return {"status": "latest", "current": APP_VERSION, "message": "当前已是最新版本"}
    if check or not latest["hasUpdate"]:
        if check and latest["hasUpdate"]:
            _notify_server(DATA, PORT, "check", target=latest["latest"])
        return {k: latest[k] for k in ("current", "latest", "hasUpdate")} | {
            "message": "发现新版" if latest["hasUpdate"] else "当前已是最新版本"}
    app = pkg_root.parent.parent.parent
    if app.name != "Gatehelm.app" or pkg_root != app / "Contents/Resources/runtime" or not (pkg_root / "VERSION").is_file():
        raise Refused("找不到当前安装的 Gatehelm.app")
    if os.environ.get("GATEHELM_APP_DIR") and Path(os.environ["GATEHELM_APP_DIR"]).resolve() != app.parent:
        raise Refused("安装目录与当前运行的 App 不一致")
    result = None
    try:
        with (DATA / "update.lock").open("a") as lock:
            if _lock(lock) and not (DATA / "update-active").exists():
                previous = _read(DATA) if auto else {}
                if (previous.get("status") == "failed" and previous.get("retry") is not True
                        and clients.semver(previous["target"]) >= clients.semver(latest["latest"])):
                    result = {"status": "skipped", "target": previous["target"], "message": "上次更新失败，等待更新的版本"}
                else:
                    state = dict(auto=auto, current=APP_VERSION, target=latest["latest"], port=PORT, session=_session_id()[:80],
                                 app=str(app), inode=app.stat().st_ino, status="running", message="正在准备更新")
                    job = Job(DATA, state, lock.fileno())
                    try:
                        job.check()
                        job.launch(pkg_root / "scripts/install.sh")
                    except Busy as e:
                        return {"status": "waiting", "message": str(e)}
                    except (OSError, RuntimeError, ValueError, http.client.HTTPException) as e:
                        # 初次检查空间等失败时还没有独立进程。恢复入口一旦就绪，交给 guard 处理。
                        if auto and not job.runner.exists():
                            job.save(f"更新未开始：{e}。稍后自动重试", status="failed", retry=True)
                            _notify_server(DATA, PORT, "failed", status="failed", target=latest["latest"], frozen=False)
                        raise
            elif auto and not (DATA / "update-active").exists():
                result = {"status": "waiting", "message": "其他更新正在准备中"}
    except (OSError, RuntimeError, ValueError, http.client.HTTPException) as e:
        raise Refused(f"更新未开始：{e}", next="确认已安装完整版、服务已启动且目录可写") from e
    return result or _progress(DATA)


def _record_check(data: Path, result: dict):
    # 检查记录独立于更新事务。写入失败也要让 App 拿到本次结果。
    record = {"at": int(time.time() * 1000), "status": result.get("status", "error"), "message": result["message"]}
    with contextlib.suppress(OSError):
        data.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=data, prefix=".update-check.")
        try:
            with os.fdopen(fd, "w") as f:
                json.dump(record, f, ensure_ascii=False)
            os.replace(tmp, data / "update-check.json")
        finally:
            Path(tmp).unlink(missing_ok=True)


def _progress(data: Path, *, include_check: bool = False) -> dict:
    result = {"progress": str(data / "update.json"), **(status(data) or {"message": "暂无更新记录"})}
    if include_check:
        if proxy := saved_proxy(data):
            result["proxy"] = proxy
        with contextlib.suppress(OSError, ValueError):
            record = json.loads((data / "update-check.json").read_text())
            if isinstance(record, dict) and {"at", "status", "message"} <= record.keys():
                result["lastCheck"] = record
    return result


def _swap(app: Path, staged: Path):
    # macOS renamex_np(RENAME_SWAP)，两侧目录在同一文件系统。路径始终可启动。
    libc = ctypes.CDLL(None, use_errno=True)
    if libc.renamex_np(os.fsencode(app), os.fsencode(staged), 2):
        code = ctypes.get_errno()
        raise OSError(code, os.strerror(code))


class Job:
    def __init__(self, data: Path, state: dict, fd: int):
        self.data, self.state, self.fd = data, state, fd
        self.app = Path(state["app"])
        self.home = data.parent
        self.venv = self.home / ".venv"
        self.previous = self.home / ".venv.before-update"
        self.runner = data / "update-active"
        self.db = data / "platform.sqlite"

    @property
    def tmp(self):
        return Path(self.state["tmp"])

    @property
    def staged(self):
        return self.tmp / "unpacked/Gatehelm.app"

    def save(self, message, **changes):
        _save(self.data, self.state, message=message, **changes)

    def request(self, path):
        conn = http.client.HTTPConnection("127.0.0.1", self.state["port"], timeout=2)
        try:
            headers = {}
            auto_check = path == "update-ready" and self.state.get("auto")
            if path == "update-ready":
                headers = {"Authorization": "Bearer " + (self.data / "token").read_text(), "X-AP-Session": quote(self.state["session"])}
                if auto_check:
                    path += "?auto=true"
            conn.request("GET", f"/api/{path}", headers=headers)
            response = conn.getresponse()
            body = json.loads(response.read())
            if auto_check and response.status == 409 and body.get("busy"):
                raise Busy(body["error"])
            if response.status != 200 or body.get("home") != str(self.home):
                raise RuntimeError(body.get("error") or "端口被其他服务占用")
            return body
        finally:
            conn.close()

    def check(self):
        info = self.request("update-ready")
        if info["version"] != self.state["current"] or info["pid"] != self.state.setdefault("oldPid", info["pid"]):
            raise RuntimeError("服务版本或进程已变化")
        if self.service_pid() != info["pid"]:
            raise RuntimeError("无法核对旧服务的进程锁")
        if self.previous.exists() or not (self.venv / "bin/ap").is_file():
            raise RuntimeError("请先检查旧版虚拟环境和未完成的恢复")
        if not os.access(self.app.parent, os.W_OK | os.X_OK):
            raise RuntimeError(f"安装目录不可写：{self.app.parent}")
        # 给压缩包、解包、依赖和升级前副本预留空间。同卷时合并预算。
        bundle = max(512 << 20, 2 * sum(p.stat().st_size for p in self.app.rglob("*") if p.is_file()))
        runtime = (512 << 20) + self.db.stat().st_size * 2
        if self.home.stat().st_dev == self.app.stat().st_dev:
            runtime += bundle
        for folder, need in ((self.app.parent, bundle), (self.home, runtime)):
            if shutil.disk_usage(folder).free < need:
                raise RuntimeError(f"{folder} 磁盘空间不足，至少需要 {need >> 20} MiB")

    def launch(self, installer: Path):
        # 保留可独立执行的恢复入口，哪怕 App 已被替换、虚拟环境只建了一半。
        script = self.data / "update-worker.py"
        if Path(sys.executable).resolve().is_relative_to(self.venv):
            raise RuntimeError("无法独立于旧虚拟环境执行更新")
        shutil.copyfile(__file__, script)
        shutil.copyfile(installer, self.data / "update-install.sh")
        command = [str(Path(sys.executable).resolve()), "-I", "-S", str(script)]
        launcher = self.runner.with_suffix(".tmp")
        launcher.write_text('#!/bin/sh\nexec ' + shlex.join(command) + ' "$@"\n')
        launcher.chmod(0o700)
        self.state["tmp"] = tempfile.mkdtemp(prefix=".gatehelm-", dir=self.app.parent)
        _save(self.data, self.state)
        launcher.replace(self.runner)
        with (self.data / "update.log").open("wb") as log:
            subprocess.Popen([*command, "run", str(self.fd)], cwd=self.home, stdin=subprocess.DEVNULL, stdout=log, stderr=log,
                             start_new_session=True, pass_fds=(self.fd,))

    def install(self, phase):
        env = dict(os.environ, GATEHELM_APP_DIR=str(self.app.parent), GATEHELM_VERSION="v" + self.state["target"],
                   GATEHELM_UPDATE_PHASE=phase, GATEHELM_UPDATE_DIR=str(self.tmp), GATEHELM_UPDATE_RUNNER=str(self.runner),
                   AP_HOME=str(self.home), AP_PORT=str(self.state["port"]))
        if phase != "prepare":
            env = _without_proxy(env)
        # bash 继承锁，父进程被杀也不会在交换或 bootstrap 还没结束时并发恢复。
        with subprocess.Popen(["/bin/bash", str(self.data / "update-install.sh"), "--no-launch"], env=env,
                              stdout=subprocess.PIPE, stderr=subprocess.STDOUT, pass_fds=(self.fd,), start_new_session=True) as child:
            try:
                output = child.communicate(timeout=1200)[0].decode(errors="replace")
            except subprocess.TimeoutExpired:
                os.killpg(child.pid, signal.SIGKILL)
                raise RuntimeError("下载安装或初始化超时") from None
        print(output, flush=True)
        if child.returncode:
            problem = next((line for line in output.splitlines() if line.startswith("错误：")), "")
            if "初始化失败" in problem:
                problem = "新版初始化失败，请查看数据目录的 update.log"
            # 负数表示脚本被信号中断，没有正常退出。下载失败的专用退出码为 75。
            error = BadPackage if phase == "prepare" and child.returncode > 0 and child.returncode != 75 else RuntimeError
            raise error((problem or output.strip())[-400:].rstrip("。") or f"安装脚本退出码 {child.returncode}")

    def service_pid(self):
        with (self.data / "service.lock").open("a+") as file:
            if _lock(file):
                return None
            file.seek(0)
            return int(file.read() or 0)

    def stop(self):
        for i in range(300):
            pid = self.service_pid()
            if pid is None:
                return
            if pid and pid not in (self.state["oldPid"], self.state.get("started")):
                raise RuntimeError("数据目录被其他服务占用")
            if pid and i in (0, 10, 200):
                with contextlib.suppress(ProcessLookupError):
                    os.kill(pid, signal.SIGKILL if i == 200 else signal.SIGTERM)
            time.sleep(0.1)
        raise RuntimeError("服务没有停止")

    def verify(self, version, pid):
        info = self.request("health")
        if not info.get("ok") or info.get("pid") != pid or info.get("version") != version:
            raise RuntimeError(f"健康检查失败，应为 v{version}，实际为 {info.get('version')}")

    def start(self, version):
        self.save(f"正在启动并核对 v{version}", launch=os.urandom(16).hex(), started=None)
        env = dict(_without_proxy(os.environ), AP_HOME=str(self.home), AP_PORT=str(self.state["port"]),
                   AP_WEB=str(self.app / "Contents/Resources/runtime/web"), AP_TOOLKITS=str(self.home / "toolkits"),
                   PYTHONPYCACHEPREFIX=str(self.home / "pycache"), GATEHELM_UPDATE_START=self.state["launch"])
        if (self.data / "path").exists():
            env["PATH"] = (self.data / "path").read_text()
        for key in ("TMPDIR", "TEMP", "TMP"):
            env.pop(key, None)
        with (self.data / "server.log").open("ab") as log:
            child = subprocess.Popen([self.venv / "bin/ap", "serve"], env=env, cwd=self.home, stdin=subprocess.DEVNULL,
                                     stdout=log, stderr=log, start_new_session=True)
        _save(self.data, self.state, started=child.pid)
        for _ in range(300):
            if child.poll() is not None:
                raise RuntimeError(f"v{version} 启动失败，退出码 {child.returncode}")
            try:
                self.verify(version, child.pid)
            except (OSError, http.client.HTTPException):
                time.sleep(0.1)
                continue
            (self.data / "server.pid").write_text(str(child.pid))
            (self.data / "stopped").unlink(missing_ok=True)
            return
        raise RuntimeError(f"v{version} 启动超时")

    def backups(self):
        return {p.name for p in (self.data / "backups").glob("*.sqlite")}

    def restore_database(self):
        if "before" not in self.state:
            return
        revision = self.state["revision"]
        names = [name for name in self.backups().difference(self.state["before"]) if name.startswith(revision + "-")]
        if not names:
            with contextlib.closing(sqlite3.connect(self.db.as_uri() + "?mode=ro", uri=True)) as db:
                if db.execute("SELECT version_num FROM alembic_version").fetchall() != [(revision,)]:
                    raise RuntimeError("结构版本已更改但缺少本次升级前副本")
            return
        if len(names) != 1:
            raise RuntimeError("无法唯一确定本次结构升级的副本")
        backup = self.data / "backups" / names[0]
        with contextlib.closing(sqlite3.connect(backup.as_uri() + "?mode=ro", uri=True)) as src:
            if src.execute("PRAGMA quick_check").fetchone() != ("ok",) or src.execute("SELECT version_num FROM alembic_version").fetchall() != [(revision,)]:
                raise RuntimeError("升级前数据库副本损坏或结构版本不符")
            with contextlib.closing(sqlite3.connect(self.db)) as dst:
                src.backup(dst)
        _save(self.data, self.state, database=f"已恢复 {backup.name}，新版启动后的写入已丢弃")

    def finish(self, message, status, **changes):
        self.save(message, status=status, frozen=False, launch=None, **changes)
        self.clean()
        _notify_server(self.data, self.state["port"], status, status=status, target=self.state.get("target"), frozen=False)

    def clean(self):
        shutil.rmtree(self.tmp, ignore_errors=True)
        if self.state["status"] == "success":
            shutil.rmtree(self.previous, ignore_errors=True)
        # 先落盘最终结果，最后才移除恢复入口。清理失败不能在删掉旧版后再次回退。
        with contextlib.suppress(OSError):
            self.runner.unlink(missing_ok=True)

    def recover(self, reason):
        version = self.state["current"]
        try:
            self.save("正在恢复旧版", reason=reason, launch=None, pid=os.getpid())
            if self.state.get("stopping"):
                self.stop()
                if self.app.stat().st_ino != self.state["inode"]:
                    if self.staged.stat().st_ino != self.state["inode"]:
                        raise RuntimeError("无法确认旧版 App")
                    _swap(self.app, self.staged)
                if self.previous.exists():
                    if self.venv.exists():
                        shutil.rmtree(self.venv)
                    self.previous.rename(self.venv)
                tools = self.app / "Contents/Resources/runtime/toolkits"
                if tools.is_dir():
                    shutil.copytree(tools, self.home / "toolkits", dirs_exist_ok=True)
                self.restore_database()
                self.start(version)
            else:
                # 下载、复查阶段不触碰仍在工作的旧服务。断电重启则重新启动。
                if self.service_pid() is None:
                    self.start(version)
                else:
                    self.verify(version, self.state["oldPid"])
            retry = not self.state.get("stopping") and not self.state.get("badPackage")
            message = f"{reason}。已恢复到 v{version}"
            if retry:
                message += "，稍后自动重试"
            self.finish(message, "failed", restored=version, retry=retry)
        except Exception as e:
            if self.state.get("stopping"):
                with contextlib.suppress(Exception):
                    self.stop()
            old = self.app if self.app.exists() and self.app.stat().st_ino == self.state["inode"] else self.staged
            self.save(f"{reason}。恢复失败：{e}。旧版位于 {old}。请停止服务，保留现场，将旧版放回 {self.app}，"
                      f"若存在 {self.previous} 则用它还原 {self.venv}，核对 {self.data / 'backups'} 的本次升级前副本，"
                      f"排除故障后运行 {shlex.quote(str(self.runner))} retry 重新恢复并验版。",
                      status="manual", frozen=True, launch=None)
            _notify_server(self.data, self.state["port"], "manual", status="manual", target=self.state.get("target"), frozen=True)

    def run(self):
        try:
            self.save("正在检查更新条件", pid=os.getpid())
            self.check()
            self.save("正在下载、校验并解包")
            _notify_server(self.data, self.state["port"], "running", status="running", target=self.state.get("target"), frozen=False)
            self.install("prepare")
            runtime = self.staged / "Contents/Resources/runtime"
            if not (runtime / "VERSION").is_file() or not (runtime / "server/src/ap/cli.py").is_file():
                raise BadPackage("安装包内容不完整，缺少运行时")
            self.save("正在复查运行中的工作", frozen=True)
            _notify_server(self.data, self.state["port"], "running", status="running", target=self.state.get("target"), frozen=True)
            self.check()
            self.save("正在停止旧版服务", stopping=True)
            self.stop()
            self.save("正在替换 App")
            self.venv.rename(self.previous)
            self.install("apply")
            with contextlib.closing(sqlite3.connect(self.db.as_uri() + "?mode=ro", uri=True)) as db:
                revision = db.execute("SELECT version_num FROM alembic_version").fetchone()[0]
            self.save("正在检查数据库结构", revision=revision, before=sorted(self.backups()))
            self.start(self.state["target"])
            self.finish(f"已更新到 v{self.state['target']}", "success")
        except Busy as e:
            # 只可能在停服前发生。旧服务仍在工作，解除冻结后下次继续。
            self.finish(str(e), "waiting")
        except Exception as e:
            # 恢复中途也可能被中断，guard 接手时仍须保留安装包的判定。
            self.state["badPackage"] = isinstance(e, BadPackage)
            self.recover(f"更新失败：{e}")


def guard_start(data: Path):
    from .config import Refused, install_mode
    if install_mode() == "source":
        return
    result = subprocess.run([data / "update-active", "guard"], capture_output=True, text=True)
    if result.returncode:
        raise Refused("更新中或需要手工恢复，请运行 ap update --status")


def _guard(data: Path, command: str) -> dict:
    if "AP_TOKEN_FILE" in os.environ:
        print(json.dumps({"error": "Worker 不能执行更新"}, ensure_ascii=False))
        sys.exit(2)
    busy = False
    if command != "status":
        with (data / "update.lock").open("a") as lock:
            busy = not _lock(lock)
            if not busy and (data / "update-active").exists():
                state = _read(data)
                job = Job(data, state, lock.fileno())
                if state["status"] == "running" or command == "retry":
                    job.recover(state.get("reason", "更新进程中断"))
                elif state["status"] != "manual":
                    job.clean()
    result = _progress(data, include_check=command == "status")
    if command in ("up", "serve", "guard", "retry") and (busy or result.get("status") == "manual"):
        print(json.dumps(result, ensure_ascii=False))
        sys.exit(2)
    return result


if __name__ == "__main__":
    data = Path(__file__).parent
    action = sys.argv[1]
    if action == "update" and any(arg.split("=", 1)[0] == "--proxy" for arg in sys.argv[2:]):
        # 全局入口在更新中绕过 Typer，不能把设置命令误当成查询或恢复。
        if "AP_TOKEN_FILE" in os.environ:
            print(json.dumps({"error": "Worker 不能执行更新"}, ensure_ascii=False))
            sys.exit(2)
        try:
            match sys.argv[2:]:
                case ["--proxy", value] if not value.startswith("--"):
                    pass
                case [option] if option.startswith("--proxy="):
                    value = option.split("=", 1)[1]
                case _:
                    raise ValueError("--proxy 需要单独使用并指定地址，传空串清除")
            print(json.dumps(_set_proxy(data, value), ensure_ascii=False))
        except (OSError, ValueError) as e:
            print(json.dumps({"error": f"设置更新代理失败：{e}"}, ensure_ascii=False))
            sys.exit(2)
        sys.exit(0)
    if action == "update" and "--check" in sys.argv and "AP_TOKEN_FILE" not in os.environ:
        record = _read(data)
        print(json.dumps({"current": record["current"], "latest": record["target"], "hasUpdate": True}))
        sys.exit(0)
    if action == "update" and "--status" in sys.argv:
        action = "status"
    if action == "wait":
        try:
            wait_unfrozen(data)
        except RuntimeError as e:
            print(json.dumps({"error": str(e)}, ensure_ascii=False))
            sys.exit(2)
    elif action == "run":
        Job(data, _read(data), int(sys.argv[2])).run()
    elif action == "download-proxy":
        _, saved = update_proxies(sys.argv[2], saved_proxy(data))
        print(saved or "")
    elif action == "swap":
        _swap(Path(sys.argv[2]), Path(sys.argv[3]))
    elif action == "bootstrap":
        _save(data, _read(data), message="正在初始化新版运行环境")
    else:
        result = _guard(data, action)
        if action == "update" and "--auto" in sys.argv:
            _record_check(data, result)
        print(json.dumps(result, ensure_ascii=False))
