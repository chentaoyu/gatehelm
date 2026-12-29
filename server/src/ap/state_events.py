"""进程内状态与更新事件总线。提交后或 db.bump() 通知订阅者，空闲时不查库。"""
import asyncio
import threading
from dataclasses import dataclass


@dataclass(frozen=True)
class Snapshot:
    state_rev: int
    update_rev: int
    update_event: dict | None


_lock = threading.Lock()
_state_rev = 0
_update_rev = 0
_update_event: dict | None = None
_waiters: dict[asyncio.AbstractEventLoop, list[asyncio.Future[None]]] = {}


def snapshot() -> Snapshot:
    with _lock:
        return Snapshot(_state_rev, _update_rev, dict(_update_event) if _update_event else None)


def _wake_locked() -> None:
    items = list(_waiters.items())
    _waiters.clear()
    for loop, futures in items:
        if loop.is_closed():
            continue

        def _resolve(fs=futures):
            for f in fs:
                if not f.done():
                    f.set_result(None)

        try:
            loop.call_soon_threadsafe(_resolve)
        except RuntimeError:
            pass


def notify_state() -> int:
    """数据库写入提交后或 db.bump() 后调用，唤醒所有等待中的订阅者。"""
    global _state_rev
    with _lock:
        _state_rev += 1
        rev = _state_rev
        _wake_locked()
    return rev


def notify_update(reason: str, **fields) -> dict:
    """发布完成、主动检查或实际更新状态变化时调用，通过现有 SSE 推送 update 事件。"""
    global _update_rev, _update_event
    with _lock:
        _update_rev += 1
        payload = {"seq": _update_rev, "reason": reason, **{k: v for k, v in fields.items() if v is not None}}
        _update_event = payload
        _wake_locked()
    return dict(payload)


async def wait_after(state_rev: int, update_rev: int) -> Snapshot:
    """等待 state_rev 或 update_rev 任一推进；如已推进则立即返回。"""
    loop = asyncio.get_running_loop()
    with _lock:
        if _state_rev != state_rev or _update_rev != update_rev:
            return Snapshot(_state_rev, _update_rev, dict(_update_event) if _update_event else None)
        fut: asyncio.Future[None] = loop.create_future()
        _waiters.setdefault(loop, []).append(fut)
    try:
        await fut
    finally:
        with _lock:
            bucket = _waiters.get(loop)
            if bucket:
                try:
                    bucket.remove(fut)
                except ValueError:
                    pass
                if not bucket:
                    _waiters.pop(loop, None)
    return snapshot()
