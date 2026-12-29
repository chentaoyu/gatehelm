"""按进程组确认部署退出。只有仍可确认身份的组长才能授权清理。"""
import os
import signal
import subprocess
from collections import defaultdict
from dataclasses import dataclass

LIVE = "旧部署进程仍在运行"
ORPHANED = "旧部署组长已退出，等待同组进程退出"
UNKNOWN = "无法确认旧部署进程组，自动复查"
DONE = ""


@dataclass(frozen=True)
class Process:
    pid: int
    group: int
    state: str
    started: str


def _ps(scope: list[str]) -> list[Process] | None:
    try:
        out = subprocess.run(
            ["/bin/ps", *scope, "-o", "pid=,pgid=,stat=,lstart="],
            check=True, capture_output=True, text=True, timeout=1,
        ).stdout
        rows = []
        for line in out.splitlines():
            pid, group, state, started = line.split(maxsplit=3)
            rows.append(Process(int(pid), int(group), state, " ".join(started.split())))
        return rows or None
    except (OSError, subprocess.SubprocessError, UnicodeError, ValueError):
        return None


class Groups:
    def __init__(self):
        rows = _ps(["-ax"])
        self.available = rows is not None
        self.members = defaultdict(list)
        self.processes = {}
        for row in rows or ():
            self.members[row.group].append(row)
            self.processes[row.pid] = row

    def status(self, mark: str) -> tuple[str, Process | None]:
        pid_text, _, started = mark.strip().partition(" ")
        if (not self.available or len(pid_text) > 10 or not pid_text.isascii()
                or not pid_text.isdecimal() or not started.strip()):
            return UNKNOWN, None
        # 平台写入的是独立会话的组长；保留旧版 PID + lstart 标记。
        pid = int(pid_text)
        if not 1 < pid <= 2**31 - 1 or len(started.split()) != 5:
            return UNKNOWN, None
        leader = self.processes.get(pid)
        started = " ".join(started.split())
        if leader and leader.started == started and leader.group != pid:
            return UNKNOWN, None
        if leader and leader.started != started and leader.group == pid:
            return DONE, None  # 同一 PGID 已由新组长占用
        members = self.members.get(pid)
        if not members:
            return (DONE if empty(pid) else UNKNOWN), None
        if not any(not p.state.startswith("Z") for p in members):
            return DONE, None
        if leader and leader.group == pid and not leader.state.startswith("Z"):
            return LIVE, leader
        return ORPHANED, None


def stop(leader: Process) -> bool:
    """再次核对组长与组归属。组长变化、退出或无权发信号时交由下一轮确认。"""
    pid = leader.pid
    if pid == os.getpgrp():
        return False
    rows = _ps(["-p", str(pid)])
    if not rows or not any(
        p.pid == p.group == pid and p.started == leader.started and not p.state.startswith("Z") for p in rows
    ):
        return False
    try:
        if os.getpgid(pid) != pid:
            return False
        os.killpg(pid, signal.SIGKILL)
    except OSError:
        return False
    return True


def empty(pgid: int) -> bool:
    try:
        os.killpg(pgid, 0)
    except ProcessLookupError:
        return True
    except OSError:
        pass
    return False
