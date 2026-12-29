"""macOS 安装版的按需采样。只缓存数字和可用性，不保存命令输出或 Docker 连接信息。"""
import http.client
import os
import re
import shutil
import socket
import subprocess
import threading
import time
from dataclasses import dataclass
from pathlib import Path

from .config import DATA
from .db import now

INTERVAL = 30


def _sysctl(name: str) -> str:
    try:
        return subprocess.check_output(["/usr/sbin/sysctl", "-n", name], text=True,
                                       stderr=subprocess.DEVNULL, timeout=1).strip()
    except (OSError, subprocess.SubprocessError, UnicodeError):
        return ""


def _swap_mb() -> float | None:
    match = re.search(r"used\s*=\s*(\d+(?:\.\d+)?)\s*([KMG])", _sysctl("vm.swapusage"))
    if match:
        return float(match[1]) * {"K": 1 / 1024, "M": 1, "G": 1024}[match[2]]
    return None


def _docker() -> bool | None:
    try:
        # 不探测其他主机，不枚举容器。只检查本机 Docker Desktop 的 Unix socket。
        path = next((p for p in (Path.home() / ".docker/run/docker.sock", Path("/var/run/docker.sock"))
                     if p.is_socket()), None)
        if path is None:
            return None
        with socket.socket(socket.AF_UNIX) as sock:
            sock.settimeout(0.5)
            sock.connect(str(path))
            sock.sendall(b"GET /_ping HTTP/1.0\r\nHost: localhost\r\n\r\n")
            with http.client.HTTPResponse(sock) as response:
                response.begin()
                return response.status == 200
    except (OSError, http.client.HTTPException):
        return False


@dataclass(frozen=True)
class Sample:
    at: int = 0
    memory: int | None = None
    swap_mb: float | None = None
    swap_delta_mb: float | None = None
    disk_gb: float | None = None
    cpu_load: float | None = None
    docker: bool | None = None
    pressure: str = "未知"
    recovering: bool = False


def probe(previous: Sample) -> Sample:
    level = _sysctl("kern.memorystatus_vm_pressure_level")
    memory = int(level) if level in ("1", "2", "4") else None
    swap = _swap_mb()
    delta = None if swap is None or previous.swap_mb is None else round(swap - previous.swap_mb, 1)
    disk = cpu = None
    try:
        disk = round(shutil.disk_usage(DATA).free / 1e9, 2)
    except OSError:
        pass
    try:
        if cores := os.cpu_count():
            cpu = round(os.getloadavg()[0] / cores, 2)
    except OSError:
        pass
    reason = ""
    if memory in (2, 4):
        reason = "内存压力"
    elif disk is not None and disk < 3:
        reason = "磁盘余量"
    elif delta is not None and delta >= 256:
        reason = "交换增长"
    elif cpu is not None and cpu >= 0.95:
        reason = "CPU 负载"
    elif None in (memory, delta, disk, cpu):
        reason = "未知"
    # 高压后连续两次越过恢复水位才重新开放。缺读数不能清除高压。
    recovering = False
    if previous.pressure not in ("正常", "未知") and reason in ("", "未知"):
        safe = not reason and disk >= 5 and delta < 64 and cpu < 0.75
        if not safe or not previous.recovering:
            reason, recovering = "等待压力回落", safe
    return Sample(now(), memory, swap, delta, disk, cpu, _docker(), reason or "正常", recovering)


class Sampler:
    def __init__(self):
        self._lock = threading.Lock()
        self._next = 0.0
        self._last = Sample()

    def _refresh(self):
        try:
            self._last = probe(self._last)
        except Exception:
            # 采样不可靠时只能收紧容量，不能跳过准入。
            self._last = Sample(at=now(), pressure="未知" if self._last.pressure in ("正常", "未知") else "等待压力回落")
        finally:
            self._next = time.monotonic() + INTERVAL
            self._lock.release()

    def sample(self, *, background: bool = False) -> Sample:
        if time.monotonic() >= self._next and self._lock.acquire(blocking=not background):
            if time.monotonic() < self._next:
                self._lock.release()
            elif background:
                try:
                    threading.Thread(target=self._refresh, name="host-sample", daemon=True).start()
                except RuntimeError:
                    self._lock.release()
            else:
                self._refresh()
        return self._last


sampler = Sampler()
