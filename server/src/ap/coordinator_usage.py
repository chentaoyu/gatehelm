"""主会话归属与用量。请求只追加操作，后台独占游标和回复缓存，看板只读已发布的快照。"""
import hashlib
import json
import os
import re
import threading
import traceback
from bisect import bisect_left, bisect_right
from collections import defaultdict
from datetime import datetime
from pathlib import Path

from sqlalchemy import select

from . import db, lease, monitor_events, usage
from .config import DATA, Refused, digest
from .core import number
from .db import Artifact, Checkpoint, Grant, Lease, Project, Run

ROOT = DATA / "coordinator"
OPS = ROOT / "operations.jsonl"
CLIENT = re.compile(r"(claude|codex|antigravity)-([a-zA-Z0-9_][a-zA-Z0-9_-]{0,127})")
ANCHOR_BYTES = 96
# 只读命令也改变“最近操作的项目”。沿用写命令的目标解析规则。
TARGETS = {"task": "task_edit", "topic": "topic_edit", "dispatch": "prepare_worker",
           "release": "deploy", "run": "run_cancel", "target": "restore"}
_scan = threading.Lock()
_flight = monitor_events.SingleFlight()
_gen_lock = threading.Lock()
_dirty_gen = 0
_clean_gen = -1
_last_check_ms = 0
_last_error_ms = 0
COALESCE_MS = 2000
ERROR_COOLDOWN_MS = 2000
# 各项目按时间排序的累计值。未知会话只记录各项目最后一次操作时间和原因。
_snapshot: tuple[dict, list] = ({}, [])
_inputs: bytes | None = None


def mark_dirty() -> None:
    global _dirty_gen
    with _gen_lock:
        _dirty_gen += 1
    monitor_events.coordinator_dirty()


def is_dirty() -> bool:
    with _gen_lock:
        return _clean_gen != _dirty_gen


def last_error_at() -> int:
    with _gen_lock:
        return _last_error_ms


def validate(client: str) -> None:
    if client and not CLIENT.fullmatch(client):
        raise Refused("客户端会话编号格式不正确")


def _platform(session: str) -> str:
    # 自定义平台标识可能包含本机路径，保留稳定的关联键即可。
    return session if re.fullmatch(r"[\w:-]{1,80}", session) else digest(session.encode())


def _project(s, name, args):
    if pid := args.get("project"):
        return pid if s.get(Project, pid) else None
    if artifact := args.get("artifact"):
        a = s.get(Artifact, number(artifact, "A"))
        return s.get(Run, a.run).project if a else None
    target = next((cmd for key, cmd in TARGETS.items() if args.get(key)), name)
    return lease.resolve_project(s, target, args)


def record(session: str, client: str, name: str, args: dict, at: int) -> None:
    """只在已认证的主会话操作成功后调用。采集失败不能把已提交的业务操作报成失败。"""
    monitor_events.on_command(name, args)
    if not session:
        return
    validate(client)
    wrote = False
    try:
        with db.hold_writes(), db.read() as s:
            if not (pid := _project(s, name, args)):
                return
            ROOT.mkdir(exist_ok=True)
            op = {"sid": _platform(session), "client": client, "project": pid, "at": at}
            with OPS.open("ab+") as f:
                # 隔开进程意外中断可能留下的半行。
                if f.tell() and os.pread(f.fileno(), 1, f.tell() - 1) != b"\n":
                    f.write(b"\n")
                f.write(json.dumps(op).encode() + b"\n")
            wrote = True
    except (OSError, Refused):
        traceback.print_exc()
    if wrote:
        mark_dirty()


def _history():
    """只投影会话、项目和操作时间，不取检查点正文或授权原话。"""
    with db.read() as s:
        yield from s.execute(select(Checkpoint.session_id, Checkpoint.project, Checkpoint.created_at))
        for sid, pid, start, end in s.execute(select(Lease.session_id, Lease.project, Lease.acquired_at, Lease.last_seen_at)):
            yield sid, pid, start
            yield sid, pid, end
        for sid, pid, at, uses in s.execute(select(Grant.session, Grant.project, Grant.created_at, Grant.uses)):
            yield sid, pid, at
            for u in uses:
                yield u.get("session"), pid, u.get("at")


def _timelines() -> dict:
    # 同一客户端可能换过平台标识，合在一起读一次。历史记录只补首次登记之前的部分。
    timelines, first = defaultdict(list), {}
    if OPS.exists():
        for op in usage.rows(OPS):
            sid, at = op["sid"], op["at"]
            first[sid] = min(at, first.get(sid, at))
            client = op["client"] or (sid if sid.startswith("claude-") else "")
            timelines[client or "unknown-" + sid].append((at, op["project"]))
    for sid, pid, at in _history():
        if not sid or sid.startswith("user:") or not at:
            continue
        platform = _platform(sid)
        if platform in first and at >= first[platform]:
            continue
        key = sid if sid.startswith("claude-") else "unknown-" + platform
        timelines[key].append((at, pid))
    return timelines


def _files(tool: str, ids: set[str]) -> dict[str, list[Path]]:
    """一次扫描收齐同一工具的会话。先匹配已登记的编号，再访问文件或子会话。"""
    prefix = "rollout-????-??-??T??-??-??-"
    root, pattern = {
        "claude": (usage.CLAUDE, "*/*.jsonl"),
        "codex": (usage.CODEX, f"*/*/*/{prefix}*.jsonl"),
        "antigravity": (usage.AGY, "*/brain"),
    }[tool]
    if not root.is_dir():
        return {}
    base = root.resolve()
    paths = defaultdict(list)
    matches = root.glob(pattern)
    if tool == "antigravity":
        candidates = ((session.name, session / ".system_generated/logs/transcript_full.jsonl")
                      for brain in matches for session in brain.glob("*") if session.name in ids)
    else:
        candidates = ((p.stem[len(prefix):] if tool == "codex" else p.stem, p) for p in matches)
    for sid, p in candidates:
        if sid not in ids or not p.resolve().is_relative_to(base):
            continue
        for part in usage.claude_parts(p) if tool == "claude" else [p]:
            if part.resolve().is_relative_to(base) and part.is_file():
                paths[f"{tool}-{sid}"].append(part)
    return paths


def _sources(timelines: dict) -> dict:
    groups = defaultdict(set)
    for client in timelines:
        if match := CLIENT.fullmatch(client):
            groups[match[1]].add(match[2])
    paths = {}
    for tool, ids in groups.items():
        try:
            paths.update(_files(tool, ids))
        except (OSError, RuntimeError):
            # 一个目录读取失败不能丢掉同类的其他会话。
            for sid in ids:
                try:
                    paths.update(_files(tool, {sid}))
                except (OSError, RuntimeError):
                    paths[f"{tool}-{sid}"] = None
    return paths


def _signature(timelines: dict, sources: dict) -> bytes | None:
    """只保留一个摘要。每轮重新发现路径，换代、追加、删除、用量缓存或归属变化均重算。"""
    key = hashlib.sha256()
    try:
        for client, ops in timelines.items():
            key.update(repr((client, ops)).encode())
            paths = sources.get(client, [])
            if paths is None:
                return None
            if paths:
                for p in [*paths, ROOT / f"{client}.json"]:
                    st = p.stat()
                    key.update(repr((p, st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns)).encode())
    except OSError:
        return None
    return key.digest()


def _timestamp(value) -> int:
    try:
        if isinstance(value, str):
            return int(datetime.fromisoformat(value).timestamp() * 1000)
        if isinstance(value, (int, float)):
            return int(value * 1000 if value < 10**11 else value)
    except (ValueError, OverflowError, OSError):
        pass
    return 0


def _reply(tool: str, r: dict, calls: dict) -> None:
    """同一回复保留首次时间、末次用量。编号只存摘要，不能把原始消息带入缓存。"""
    if tool == "claude":
        if not (reply := usage.claude_reply(r)):
            return
        key, data = reply[0], reply[1]["usage"]
    elif tool == "antigravity":
        key, data = r.get("response_id") or r.get("step_index"), r
    else:
        body = r.get("payload")
        if not isinstance(body, dict) or body.get("type") != "token_count":
            return
        info = body.get("info")
        data = info.get("total_token_usage") if isinstance(info, dict) else None
        key = data.get("total_tokens") if isinstance(data, dict) else None
        if not isinstance(key, int) or key <= 0:
            return
    if not isinstance(key, (str, int)) or key == "" or not isinstance(data, dict):
        return
    if not any(isinstance(data.get(k), int) for k in ("input_tokens", "output_tokens")):
        return
    at = _timestamp(r.get("timestamp") or r.get("created_at"))
    if at <= 0:
        return
    k = str(key) if tool == "codex" else digest(str(key).encode())
    calls[k] = [calls[k][0] if k in calls else at, *usage.tokens(tool, data)]


def _advance(path: Path, tool: str, cache: dict) -> bool:
    """按字节保存最后一条完整行的末端。文件换代或截短后重读，跨代仍按回复编号去重。"""
    with path.open("rb") as f:
        stat = os.fstat(f.fileno())
        fid = f"{stat.st_dev}-{stat.st_ino}"
        cursors = cache["files"]
        offset, previous_size, modified, anchor, mark = cursors.get(fid, [0, 0, 0, 0, ""])
        if stat.st_size == previous_size and stat.st_mtime_ns == modified:
            return False
        # 同一 inode 截短后可能已经重新长过旧游标，核对末条完整行开头（含时间和编号）。
        size = min(offset - anchor, ANCHOR_BYTES)
        if offset and (stat.st_size <= offset or digest(os.pread(f.fileno(), size, anchor)) != mark):
            offset = anchor = 0
            mark = ""
        f.seek(offset)
        last = b""
        while offset < stat.st_size:
            line = f.readline(stat.st_size - offset)
            if not line.endswith(b"\n"):
                break
            if row := usage.parse_row(line):
                _reply(tool, row, cache["calls"])
            anchor, last = offset, line[:ANCHOR_BYTES]
            offset += len(line)
        if last:
            mark = digest(last)
        cursors[fid] = [offset, stat.st_size, stat.st_mtime_ns, anchor, mark]
        return True


def _collect(client: str, paths: list[Path] | None) -> tuple[list, str]:
    if client.startswith("unknown-"):
        return [], "客户端不支持或未提供会话编号"
    if not (match := CLIENT.fullmatch(client)):
        return [], "会话编号格式不正确"
    tool = match[1]
    if paths is None:
        raise OSError("会话路径不可读")
    if not paths:
        return [], "未找到会话文件"
    path = ROOT / f"{client}.json"
    cache = json.loads(path.read_bytes()) if path.exists() else {"files": {}, "calls": {}}
    changed = False
    for p in paths:
        changed |= _advance(p, tool, cache)
    if changed:
        # 游标、去重索引和数字一同发布。服务中途停止时仍能从上次完整快照重放。
        ROOT.mkdir(exist_ok=True)
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(cache, separators=(",", ":")))
        tmp.replace(path)
    calls = cache["calls"]
    if not calls:
        return [], "会话尚无可用的调用记录"
    if tool != "codex":
        return list(calls.values()), ""
    # 与 Worker 同样按累计 total_tokens 去重，按相邻差值拆开，便于按时间归属。
    result = []
    previous = [0, 0, 0]
    for key in sorted(calls, key=int):
        at, *total = calls[key]
        result.append([at, *(x - y for x, y in zip(total, previous, strict=True))])
        previous = total
    return result, ""


def _refresh_locked() -> None:
    global _snapshot, _inputs, _clean_gen, _last_check_ms, _last_error_ms
    with _scan:
        try:
            with _gen_lock:
                target_gen = _dirty_gen
            timelines = _timelines()
            sources = _sources(timelines)
            signature = _signature(timelines, sources)
            if signature is not None and signature == _inputs:
                with _gen_lock:
                    _clean_gen = target_gen
                    _last_check_ms = db.now()
                    _last_error_ms = 0
                return
            measured, missing = defaultdict(list), []
            had_error = False
            for client, ops in timelines.items():
                ops.sort(key=lambda op: op[0])
                try:
                    calls, reason = _collect(client, sources.get(client, []))
                except (OSError, ValueError, RuntimeError):
                    had_error = True
                    signature = None
                    calls, reason = [], "无法读取会话或用量缓存"
                if reason:
                    missing.append(({pid: at for at, pid in ops}, reason))
                    continue
                times = [at for at, _ in ops]
                for call in calls:
                    pos = max(0, bisect_right(times, call[0]) - 1)
                    measured[ops[pos][1]].append(call)
            # 首次写出缓存文件后补算摘要，避免下次再重算同一批输入。
            if signature is None and not had_error:
                signature = _signature(timelines, sources)
            # 在后台构造前缀和，绩效页按天筛选只需每个项目二分查找一次。
            for rows in measured.values():
                rows.sort()
                inp = cached = out = 0
                for i, (at, x, c, y) in enumerate(rows):
                    inp += x
                    cached += c
                    out += y
                    rows[i] = (at, inp, cached, out)
            if _snapshot != (measured, missing):
                _snapshot = measured, missing
                db.bump()
            _inputs = signature
            with _gen_lock:
                _clean_gen = target_gen
                _last_check_ms = db.now()
                _last_error_ms = 0
        except Exception:
            with _gen_lock:
                _last_error_ms = db.now()
            raise


def _refresh_soft() -> None:
    try:
        _refresh_locked()
    except Exception:
        traceback.print_exc()


def refresh() -> None:
    """有且仅有一个后台写者。大文件 I/O 不持数据库锁，并发请求合并为一次扫描。"""
    _flight.run(_refresh_locked)


def ensure_fresh(coalesce_ms: int = COALESCE_MS) -> None:
    """按需刷新主会话用量，同批短窗口内不重复扫描；采集失败时写日志并沿用上次快照。"""
    global _last_error_ms
    if db._engine is None:
        return
    t = db.now()
    with _gen_lock:
        if _last_error_ms and 0 <= t - _last_error_ms < ERROR_COOLDOWN_MS:
            return
        if _clean_gen == _dirty_gen and 0 <= t - _last_check_ms < coalesce_ms:
            return
    try:
        _flight.run(_refresh_soft)
    except Exception:
        with _gen_lock:
            if not _last_error_ms:
                _last_error_ms = db.now()


def summary(project: str | None, cutoff: int, worker_net: int) -> dict:
    ensure_fresh()
    measured, missing = _snapshot
    inp = cached = out = count = 0
    for pid, rows in measured.items():
        if project and pid != project:
            continue
        i = bisect_left(rows, (cutoff,))
        _, x, c, y = rows[i - 1] if i else (0, 0, 0, 0)
        inp += rows[-1][1] - x
        cached += rows[-1][2] - c
        out += rows[-1][3] - y
        count += len(rows) - i
    reasons = [reason for latest, reason in missing
               if any(at >= cutoff and (not project or pid == project) for pid, at in latest.items())]
    net = inp + out
    return {
        "netTokens": net if count else None,
        "cachedTokens": cached if count else None,
        "calls": count or None,
        "avgContext": round((inp + cached) / count) if count else None,
        "netShare": round(net / (net + worker_net), 4) if count and net + worker_net else None,
        "unknownSessions": len(reasons),
        "reason": "、".join(sorted(set(reasons))) or (None if count else "没有符合条件的主会话用量记录"),
    }
