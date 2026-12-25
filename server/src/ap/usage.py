"""从各工具自己的会话文件读取用量。只读，不采用 Agent 自述的数字。

只认同时满足两点的会话：开头的任务书里有这次派工的执行器编号；会话的工作目录是任务的工作目录（Antigravity 不记录目录，只核对编号）。
"""
import json
import os
from collections.abc import Iterator
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path

HOME = Path(os.environ.get("AP_SESSIONS_HOME") or Path.home())
CODEX = HOME / ".codex/sessions"
CLAUDE = HOME / ".claude/projects"
AGY = HOME / "Library/Application Support/orca/agy-sessions"
HEAD = 400_000  # 任务书一定出现在会话开头，之后出现的编号可能来自命令输出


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


def rows(path: Path) -> Iterator[dict]:
    """正在写入的文件，最后一行可能不完整，跳过。"""
    with path.open(encoding="utf-8", errors="replace") as f:
        for line in f:
            try:
                r = json.loads(line)
            except ValueError:
                continue
            if isinstance(r, dict):
                yield r


def head_has(path: Path, ref: str) -> bool:
    with path.open("rb") as f:
        return ref.encode() in f.read(HEAD)


def recent(paths, since: int) -> list[Path]:
    out = []
    for p in paths:
        try:
            if p.stat().st_mtime * 1000 >= since:
                out.append(p)
        except OSError:
            continue
    return out


def _int(d: dict, key: str) -> int:
    v = d.get(key)
    return v if isinstance(v, int) else 0


def _codex(ref: str, cwd: str, since: int) -> tuple[list[Path], Usage]:
    day, last, days = datetime.fromtimestamp(since / 1000).date() - timedelta(days=1), datetime.now().date(), []
    while day <= last:
        days.append(CODEX / f"{day:%Y/%m/%d}")
        day += timedelta(days=1)
    u, used = Usage(), []
    for p in recent((f for d in days for f in d.glob("rollout-*.jsonl")), since):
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
        if ok:
            used.append(p)
            u.cached += _int(final, "cached_input_tokens")
            u.input += _int(final, "input_tokens") - _int(final, "cached_input_tokens")
            u.output += _int(final, "output_tokens")
            u.calls += len(seen)
            u.models += models
    return used, u


def _claude(ref: str, cwd: str, since: int) -> tuple[list[Path], Usage]:
    u, used, seen = Usage(), [], {}
    for p in recent(CLAUDE.glob(f"*{Path(cwd).name}*/*.jsonl"), since):
        if not head_has(p, ref) or not any(r.get("cwd") == cwd for r in rows(p)):
            continue
        parts = [p, *(p.parent / p.stem).glob("subagents/**/*.jsonl")]
        used += parts
        for r in (r for f in parts for r in rows(f)):
            m = r.get("message") or {}
            if r.get("type") == "assistant" and m.get("usage"):
                seen[m.get("id") or r.get("uuid")] = m  # 同一条回复会分多行重复写入，后写的为准
    for m in seen.values():
        x = m["usage"]
        u.input += _int(x, "input_tokens") + _int(x, "cache_creation_input_tokens")
        u.cached += _int(x, "cache_read_input_tokens")
        u.output += _int(x, "output_tokens")
        u.models.append(m.get("model"))
    u.calls = len(seen)
    return used, u


def _antigravity(ref: str, cwd: str, since: int) -> tuple[list[Path], Usage]:
    u, used, seen = Usage(), [], {}
    for p in recent(AGY.glob("*/brain/*/.system_generated/logs/transcript_full.jsonl"), since):
        if ref not in json.dumps(next(rows(p), {}), ensure_ascii=False):
            continue
        used.append(p)
        for i, r in enumerate(rows(p)):
            if r.get("output_tokens") is not None or r.get("input_tokens") is not None:
                seen[r.get("response_id") or f"{p}:{i}"] = r
    for r in seen.values():
        u.input += _int(r, "input_tokens")  # 不含缓存部分
        u.cached += _int(r, "cache_read_tokens")
        u.output += _int(r, "output_tokens")
        u.models.append(r.get("model"))
    u.calls = len(seen)
    return used, u


READERS = {"codex": _codex, "claude": _claude, "antigravity": _antigravity}


def collect(tool: str, ref: str, cwd: str, since: int) -> Usage | None:
    """找不到会话时返回 None。找到但还没有调用记录时，calls 为 0。"""
    reader = READERS.get(tool.lower())
    if not reader:
        return None
    files, u = reader(ref, cwd, since)
    if not files:
        return None
    u.models = sorted({m for m in u.models if m and m != "<synthetic>"})
    u.active_at = int(max(p.stat().st_mtime for p in files) * 1000)
    return u
