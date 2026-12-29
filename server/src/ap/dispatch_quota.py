"""只接受额度窗口的数值和时间。失败、过期时保留可解释的快照，但不参与推荐。"""
import math
import threading
import traceback
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime

from .db import now

MAX_AGE_MS = 600_000  # 与运行中 Worker 的额度刷新周期一致
MAX_WINDOWS = 16
_sync_state = threading.local()


@contextmanager
def skip_model_sync():
    """在数据库写事务内复核既有派工快照时跳过按需目录同步。"""
    depth = getattr(_sync_state, "skip_models", 0)
    _sync_state.skip_models = depth + 1
    try:
        yield
    finally:
        _sync_state.skip_models = depth


def _ensure_models() -> None:
    if getattr(_sync_state, "skip_models", 0) > 0:
        return
    from . import db, monitor

    if db._engine is None:
        return
    try:
        monitor.ensure_models()
    except Exception:
        traceback.print_exc()


def _window(w):
    if not isinstance(w, dict):
        return None
    used = w.get("used")
    if type(used) not in (float, int) or not 0 <= used <= 100 or not math.isfinite(used):
        return None
    reset = w.get("resetsAt")
    if isinstance(reset, str):
        try:
            reset = datetime.fromisoformat(reset[:48]).isoformat()
        except ValueError:
            reset = None
    elif type(reset) not in (int, float) or not 0 < reset < 10**15:
        reset = None
    name = w.get("name")
    return {"name": name if name in ("5 小时", "本周") else "其他", "used": used,
            "remaining": round(100 - used, 2), "resetsAt": reset}


@dataclass
class Snapshot:
    source: str
    at: int | None
    pools: list[dict]
    error: str | None = None

    def __post_init__(self) -> None:
        # 手动建目录或跳过额度分支不经过 snapshot()，在构造免额快照（事务外）时按有效期同步模型目录。
        if self.source == "none" and self.at is None and not self.pools and self.error in ("waived", "directory"):
            _ensure_models()

    def status(self, when):
        if self.error:
            return self.error
        if not self.at or not 0 <= when - self.at <= MAX_AGE_MS:
            return "stale"
        return "fresh" if self.pools else "missing"

    def describe(self, when):
        return {"source": self.source, "at": self.at, "status": self.status(when), "maxAgeMs": MAX_AGE_MS}

    def evaluate(self, s, when):
        from .routing import evaluate_all

        evaluations = evaluate_all(s, self.pools, when)
        status = self.status(when)
        if status != "fresh":
            message = {"stale": "额度快照已过期或时间异常", "failed": "额度查询失败，查不到额度",
                       "missing": "查不到额度", "waived": "已明确跳过额度查询", "directory": "仅建立目录，未查询额度"}[status]
            for e in evaluations:
                if not e["paused"]:
                    e.update(available=False, reason=message)
        return evaluations


def snapshot(pools=None, at=None, failed=False, *, cache=False):
    from . import monitor, workers
    from .routing import POOLS

    _ensure_models()
    source = "client"
    if pools is None:
        if cache:
            data = monitor.ensure_quota()
            pools, at, failed = data["pools"], data["at"], bool(data["error"])
            source = "monitor"
        else:
            live = workers.live_quota()
            pools, at, failed = live["quota_pools"], live["quota_at"], live["quota_failed"]
            monitor.record_quota(pools, at, "没有查到额度" if failed else None)
            source = "server"
    # 旧版试算请求没有时间，标明仅知道收到时间。
    if at is None:
        source, at = "client-received", now()
    clean = []
    for name in POOLS:
        matches = [p for p in pools if isinstance(p, dict) and p.get("name") == name]
        if len(matches) != 1:
            continue
        wins = matches[0].get("windows")
        if not isinstance(wins, list) or not 0 < len(wins) <= MAX_WINDOWS:
            continue
        rows = [_window(w) for w in wins]
        if all(rows):
            clean.append({"name": name, "windows": rows})
    return Snapshot(source, at, clean, "failed" if failed else None)
