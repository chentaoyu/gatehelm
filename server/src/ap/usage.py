"""从各工具自己的会话文件读取用量。只读，不采用 Agent 自述的数字。

只认同时满足两点的会话：开头的任务书里有这次派工的执行器编号；会话的工作目录是任务的工作目录（Antigravity 不记录目录，只核对编号）。
"""
import json
import os
import stat
import threading
import traceback
from collections.abc import Iterator
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path

HOME = Path(os.environ.get("AP_SESSIONS_HOME") or Path.home())
CODEX = HOME / ".codex/sessions"
CLAUDE = HOME / ".claude/projects"
AGY = HOME / "Library/Application Support/orca/agy-sessions"
HEAD = 400_000  # 任务书一定出现在会话开头，之后出现的编号可能来自命令输出


def client_session() -> str | None:
    """只用客户端传给子进程的当前会话编号，不能用 Orca 的编号找会话文件。"""
    keys = {"claude": "CLAUDE_CODE_SESSION_ID", "codex": "CODEX_THREAD_ID", "antigravity": "ANTIGRAVITY_CONVERSATION_ID"}
    found = [f"{tool}-{sid}" for tool, key in keys.items() if (sid := os.getenv(key))]
    return found[0] if len(found) == 1 else None


@dataclass
class Usage:
    input: int = 0  # 没有命中缓存的输入，含写入缓存的部分
    cached: int = 0
    output: int = 0
    calls: int = 0
    models: list[str] = field(default_factory=list)
    active_at: int = 0  # 会话文件最后写入时间，毫秒

    @property
    def total(self) -> int:
        return self.input + self.cached + self.output


def parse_row(line: str | bytes) -> dict | None:
    try:
        row = json.loads(line)
        return row if isinstance(row, dict) else None
    except (ValueError, RecursionError):
        return None


def rows(path: Path) -> Iterator[dict]:
    """正在写入的文件，最后一行可能不完整，跳过。"""
    with path.open(encoding="utf-8", errors="replace") as f:
        for line in f:
            if (r := parse_row(line)) is not None:
                yield r


def head_has(path: Path, ref: str) -> bool:
    with path.open("rb") as f:
        return ref.encode() in f.read(HEAD)


def _is_dir_checked(p: Path, *, follow_symlinks: bool = True) -> tuple[bool, bool]:
    """返回 (是否为目录, 是否因权限/IO错误无法判断)。路径不存在不是错误。"""
    try:
        st = p.stat() if follow_symlinks else p.lstat()
        return stat.S_ISDIR(st.st_mode), False
    except (FileNotFoundError, NotADirectoryError):
        return False, False
    except OSError:
        traceback.print_exc()
        return False, True


def _recent_with_status(paths, since: int) -> tuple[list[Path], bool]:
    out = []
    incomplete = False
    for p in paths:
        try:
            if p.stat().st_mtime * 1000 >= since:
                out.append(p)
        except OSError:
            traceback.print_exc()
            incomplete = True
    return out, incomplete


def recent(paths, since: int) -> list[Path]:
    out, _ = _recent_with_status(paths, since)
    return out


def _int(d: dict, key: str) -> int:
    v = d.get(key)
    return v if isinstance(v, int) else 0


def tokens(tool: str, x: dict) -> tuple[int, int, int]:
    """不含缓存命中的输入（含写缓存）、缓存读取、输出。Codex 传入累计值。"""
    inp, out = _int(x, "input_tokens"), _int(x, "output_tokens")
    if tool == "claude":
        return inp + _int(x, "cache_creation_input_tokens"), _int(x, "cache_read_input_tokens"), out
    if tool == "codex":
        cached = _int(x, "cached_input_tokens")
        return inp - cached, cached, out
    return inp, _int(x, "cache_read_tokens"), out


def _add(u: Usage, tool: str, x: dict) -> None:
    inp, cached, out = tokens(tool, x)
    u.input += inp
    u.cached += cached
    u.output += out


def _claude_parts_with_status(p: Path) -> tuple[list[Path], bool]:
    sub = p.parent / p.stem / "subagents"
    is_dir, incomplete = _is_dir_checked(sub)
    if not is_dir:
        return [p], incomplete
    found: list[Path] = []
    stack = [sub]
    while stack:
        cur = stack.pop()
        try:
            with os.scandir(cur) as entries:
                names = sorted(e.name for e in entries)
        except OSError:
            traceback.print_exc()
            incomplete = True
            continue
        for name in names:
            child = cur / name
            child_is_dir, err = _is_dir_checked(child, follow_symlinks=False)
            incomplete = incomplete or err
            if child_is_dir:
                stack.append(child)
            elif not err and name.endswith(".jsonl"):
                found.append(child)
    return [p, *sorted(found)], incomplete


def claude_parts(p: Path) -> list[Path]:
    return _claude_parts_with_status(p)[0]


def claude_reply(r: dict) -> tuple[str, dict] | None:
    m = r.get("message")
    if r.get("type") == "assistant" and isinstance(m, dict) and m.get("usage"):
        return m.get("id") or r.get("uuid"), m
    return None


def _codex_candidates(cwd: str, since: int) -> tuple[list[Path], bool]:
    ok, incomplete = _is_dir_checked(CODEX)
    if not ok:
        return [], incomplete
    day, last = datetime.fromtimestamp(since / 1000).date() - timedelta(days=1), datetime.now().date()
    found: list[Path] = []
    while day <= last:
        d = CODEX / f"{day:%Y/%m/%d}"
        is_dir, err = _is_dir_checked(d)
        incomplete = incomplete or err
        if is_dir:
            try:
                with os.scandir(d) as entries:
                    for entry in entries:
                        if entry.name.startswith("rollout-") and entry.name.endswith(".jsonl"):
                            found.append(d / entry.name)
            except OSError:
                traceback.print_exc()
                incomplete = True
        day += timedelta(days=1)
    out, stat_err = _recent_with_status(found, since)
    return sorted(out), incomplete or stat_err


def _codex(ref: str, cwd: str, since: int, candidates: list[Path] | None = None) -> tuple[list[Path], Usage, bool]:
    if candidates is None:
        paths, incomplete = _codex_candidates(cwd, since)
    else:
        paths, incomplete = candidates, False
    u, used = Usage(), []
    for p in paths:
        try:
            if not head_has(p, ref):
                continue
            final, seen, models, ok = {}, set(), [], False
            for r in rows(p):
                body = r.get("payload") or {}
                if r.get("type") == "session_meta":
                    ok = body.get("cwd") == cwd
                elif r.get("type") == "turn_context":
                    models.append(body.get("model"))
                elif body.get("type") == "token_count" and (total := (body.get("info") or {}).get("total_token_usage")):
                    final = total  # 是整个会话的累计值，只取最后一次
                    seen.add(total.get("total_tokens"))
        except OSError:
            traceback.print_exc()
            incomplete = True
            continue
        if ok:
            used.append(p)
            _add(u, "codex", final)
            u.calls += len(seen)
            u.models += models
    return used, u, incomplete


def _claude_candidates(cwd: str, since: int) -> tuple[list[Path], bool]:
    ok, incomplete = _is_dir_checked(CLAUDE)
    if not ok:
        return [], incomplete
    needle = Path(cwd).name
    try:
        with os.scandir(CLAUDE) as proj_entries:
            proj_dirs = [CLAUDE / e.name for e in proj_entries if needle in e.name]
    except OSError:
        traceback.print_exc()
        return [], True
    found: list[Path] = []
    for pd in proj_dirs:
        is_dir, err = _is_dir_checked(pd)
        incomplete = incomplete or err
        if not is_dir:
            continue
        try:
            with os.scandir(pd) as entries:
                for entry in entries:
                    if entry.name.endswith(".jsonl"):
                        found.append(pd / entry.name)
        except OSError:
            traceback.print_exc()
            incomplete = True
    out, stat_err = _recent_with_status(found, since)
    return sorted(out), incomplete or stat_err


def _claude(ref: str, cwd: str, since: int, candidates: list[Path] | None = None) -> tuple[list[Path], Usage, bool]:
    if candidates is None:
        paths, incomplete = _claude_candidates(cwd, since)
    else:
        paths, incomplete = candidates, False
    u, used, seen = Usage(), [], {}
    for p in paths:
        try:
            if not head_has(p, ref) or not any(r.get("cwd") == cwd for r in rows(p)):
                continue
            parts, parts_err = _claude_parts_with_status(p)
            if parts_err:
                incomplete = True
        except OSError:
            traceback.print_exc()
            incomplete = True
            continue
        for f in parts:
            try:
                file_seen: dict[str, dict] = {}
                for r in rows(f):
                    if reply := claude_reply(r):
                        file_seen[reply[0]] = reply[1]  # 同一条回复会分多行重复写入，后写的为准
            except OSError:
                traceback.print_exc()
                incomplete = True
                continue
            used.append(f)
            seen.update(file_seen)
    for m in seen.values():
        _add(u, "claude", m["usage"])
        u.models.append(m.get("model"))
    u.calls = len(seen)
    return used, u, incomplete


def _antigravity_candidates(cwd: str, since: int) -> tuple[list[Path], bool]:
    ok, incomplete = _is_dir_checked(AGY)
    if not ok:
        return [], incomplete
    try:
        with os.scandir(AGY) as root_entries:
            session_dirs = [AGY / e.name for e in root_entries]
    except OSError:
        traceback.print_exc()
        return [], True
    found: list[Path] = []
    for sd in session_dirs:
        brain = sd / "brain"
        is_dir, err = _is_dir_checked(brain)
        incomplete = incomplete or err
        if not is_dir:
            continue
        try:
            with os.scandir(brain) as brain_entries:
                conv_dirs = [brain / e.name for e in brain_entries]
        except OSError:
            traceback.print_exc()
            incomplete = True
            continue
        for cd in conv_dirs:
            t = cd / ".system_generated/logs/transcript_full.jsonl"
            try:
                st = t.stat()
            except (FileNotFoundError, NotADirectoryError):
                continue
            except OSError:
                traceback.print_exc()
                incomplete = True
                continue
            if st.st_mtime * 1000 >= since:
                found.append(t)
    return sorted(found), incomplete


def _antigravity(ref: str, cwd: str, since: int, candidates: list[Path] | None = None) -> tuple[list[Path], Usage, bool]:
    if candidates is None:
        paths, incomplete = _antigravity_candidates(cwd, since)
    else:
        paths, incomplete = candidates, False
    u, used, seen = Usage(), [], {}
    for p in paths:
        try:
            if ref not in json.dumps(next(rows(p), {}), ensure_ascii=False):
                continue
            file_seen: dict[str, dict] = {}
            for i, r in enumerate(rows(p)):
                if r.get("output_tokens") is not None or r.get("input_tokens") is not None:
                    file_seen[r.get("response_id") or f"{p}:{i}"] = r
        except OSError:
            traceback.print_exc()
            incomplete = True
            continue
        used.append(p)
        seen.update(file_seen)
    for r in seen.values():
        _add(u, "antigravity", r)
        u.models.append(r.get("model"))
    u.calls = len(seen)
    return used, u, incomplete


READERS = {"codex": _codex, "claude": _claude, "antigravity": _antigravity}
CANDIDATES = {"codex": _codex_candidates, "claude": _claude_candidates, "antigravity": _antigravity_candidates}
_CACHE_LOCK = threading.Lock()
_CACHE: dict[tuple[str, str, str, str], tuple[list[Path], int, tuple, Usage]] = {}
_CACHE_MAX = 256


def _root_of(tool: str) -> Path:
    return {"codex": CODEX, "claude": CLAUDE, "antigravity": AGY}[tool]


def _stat_sig(paths: list[Path]) -> tuple | None:
    sig = []
    try:
        for p in paths:
            st = p.stat()
            sig.append((str(p), st.st_dev, st.st_ino, st.st_mode, st.st_size, st.st_mtime_ns, st.st_ctime_ns))
    except OSError:
        return None
    return tuple(sig)


def _copy_usage(u: Usage) -> Usage:
    return Usage(input=u.input, cached=u.cached, output=u.output, calls=u.calls, models=list(u.models), active_at=u.active_at)


def forget(ref: str | None) -> None:
    """派工结算或停采后清理对应的路径缓存。"""
    if not ref:
        return
    with _CACHE_LOCK:
        for key in [k for k in _CACHE if k[2] == ref]:
            _CACHE.pop(key, None)


def _collect_with_status(tool: str, ref: str, cwd: str, since: int, *, fresh: bool = False) -> tuple[Usage | None, bool]:
    tool_l = tool.lower()
    reader = READERS.get(tool_l)
    if not reader:
        return None, False
    candidates, cand_incomplete = CANDIDATES[tool_l](cwd, since)
    cache_key = (str(_root_of(tool_l)), tool_l, ref, cwd)
    if not fresh and not cand_incomplete:
        with _CACHE_LOCK:
            cached = _CACHE.get(cache_key)
        if cached:
            primary, prev_since, prev_sig, prev_u = cached
            if prev_since == since and all(p in candidates for p in primary):
                parts_err = False
                if tool_l == "claude":
                    all_parts: set[Path] = set(candidates)
                    for p in primary:
                        p_parts, err = _claude_parts_with_status(p)
                        parts_err = parts_err or err
                        all_parts.update(p_parts)
                    parts = sorted(all_parts)
                else:
                    parts = candidates
                if not parts_err and parts and _stat_sig(parts) == prev_sig and prev_u.active_at >= since:
                    return _copy_usage(prev_u), False
    files, u, read_incomplete = reader(ref, cwd, since, candidates)
    incomplete = cand_incomplete or read_incomplete
    if not files:
        with _CACHE_LOCK:
            _CACHE.pop(cache_key, None)
        return None, incomplete
    u.models = sorted({m for m in u.models if m and m != "<synthetic>"})
    mtimes: list[float] = []
    for p in files:
        try:
            mtimes.append(p.stat().st_mtime)
        except OSError:
            traceback.print_exc()
            incomplete = True
    if not mtimes:
        with _CACHE_LOCK:
            _CACHE.pop(cache_key, None)
        return None, True
    u.active_at = int(max(mtimes) * 1000)
    if incomplete:
        with _CACHE_LOCK:
            _CACHE.pop(cache_key, None)
        return u, True
    candidate_set = set(candidates)
    primary = [p for p in files if p in candidate_set] if tool_l == "claude" else list(files)
    sig_paths = sorted({*candidates, *files})
    if sig := _stat_sig(sig_paths):
        with _CACHE_LOCK:
            if len(_CACHE) >= _CACHE_MAX and cache_key not in _CACHE:
                _CACHE.pop(next(iter(_CACHE)))
            _CACHE[cache_key] = (primary or list(files), since, sig, _copy_usage(u))
    return u, False


def collect(tool: str, ref: str, cwd: str, since: int, *, fresh: bool = False) -> Usage | None:
    """找不到会话时返回 None。找到但还没有调用记录时，calls 为 0。"""
    u, _ = _collect_with_status(tool, ref, cwd, since, fresh=fresh)
    return u


_COLLECT_IMPL = collect


def collect_with_status(tool: str, ref: str, cwd: str, since: int, *, fresh: bool = False) -> tuple[Usage | None, bool]:
    """返回 (用量, 是否存在不可读候选文件)。外部替换 collect 时沿用替换后的实现。"""
    if collect is _COLLECT_IMPL:
        return _collect_with_status(tool, ref, cwd, since, fresh=fresh)
    return collect(tool, ref, cwd, since, fresh=fresh), False
