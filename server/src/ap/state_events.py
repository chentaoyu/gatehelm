"""进程内状态与更新事件总线。提交后或 db.bump() 通知订阅者，空闲时不查库。"""
import asyncio
import threading
from collections.abc import Iterable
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
_target_subs: dict[str, set["TargetSubscription"]] = {}
_all_target_subs: set["TargetSubscription"] = set()


def _schedule_resolve(loop: asyncio.AbstractEventLoop, fut: asyncio.Future, value) -> None:
    if loop.is_closed():
        return

    def _resolve():
        if not fut.done():
            fut.set_result(value)

    try:
        loop.call_soon_threadsafe(_resolve)
    except RuntimeError:
        pass


class TargetSubscription:
    """按目标键注册的事件订阅。先订阅再读状态，读期间提交不丢失，退出即清理。"""

    def __init__(self, keys: Iterable[str], loop: asyncio.AbstractEventLoop):
        self._loop = loop
        self._keys: frozenset[str] = frozenset(keys)
        self._dirty = False
        self._shutdown = False
        self._closed = False
        self._fut: asyncio.Future[str] | None = None

    def arm(self) -> None:
        """在读状态前调用，清除旧的脏标记。"""
        with _lock:
            self._dirty = False

    def set_keys(self, keys: Iterable[str]) -> None:
        """动态调整订阅键（例如运行离队后收敛为仅监听自身）；不丢失已置位的脏标记。"""
        new_keys = frozenset(keys)
        with _lock:
            if self._closed or new_keys == self._keys:
                return
            for k in self._keys - new_keys:
                bucket = _target_subs.get(k)
                if bucket is not None:
                    bucket.discard(self)
                    if not bucket:
                        _target_subs.pop(k, None)
            for k in new_keys - self._keys:
                _target_subs.setdefault(k, set()).add(self)
            self._keys = new_keys

    async def wait(self, timeout: float) -> str:
        """一次性截止等待：返回 'changed'、'timeout' 或 'shutdown'。"""
        with _lock:
            if self._shutdown:
                return "shutdown"
            if self._dirty:
                self._dirty = False
                return "changed"
            if timeout <= 0 or self._closed:
                return "timeout"
            fut: asyncio.Future[str] = self._loop.create_future()
            self._fut = fut
        try:
            return await asyncio.wait_for(fut, timeout=timeout)
        except TimeoutError:
            return "timeout"
        finally:
            with _lock:
                if self._fut is fut:
                    self._fut = None

    def close(self) -> None:
        with _lock:
            if self._closed:
                return
            self._closed = True
            for k in self._keys:
                bucket = _target_subs.get(k)
                if bucket is not None:
                    bucket.discard(self)
                    if not bucket:
                        _target_subs.pop(k, None)
            _all_target_subs.discard(self)
            self._fut = None

    def __enter__(self) -> "TargetSubscription":
        return self

    def __exit__(self, *_exc) -> None:
        self.close()


def subscribe_targets(keys: Iterable[str]) -> TargetSubscription:
    """在当前事件循环上注册目标订阅。须配合 with 使用，确保退出无残留监听。"""
    sub = TargetSubscription(keys, asyncio.get_running_loop())
    with _lock:
        for k in sub._keys:
            _target_subs.setdefault(k, set()).add(sub)
        _all_target_subs.add(sub)
    return sub


def notify_targets(keys: Iterable[str]) -> int:
    """仅唤醒订阅了匹配目标键的等待者，无关项目或无关对象的提交不触发重查。"""
    key_set = set(keys)
    if not key_set:
        return 0
    to_wake: list[tuple[asyncio.AbstractEventLoop, asyncio.Future[str], str]] = []
    matched = 0
    with _lock:
        seen: set[TargetSubscription] = set()
        for k in key_set:
            bucket = _target_subs.get(k)
            if bucket:
                seen.update(bucket)
        matched = len(seen)
        for sub in seen:
            if sub._fut is not None and not sub._fut.done():
                fut = sub._fut
                sub._fut = None
                to_wake.append((sub._loop, fut, "changed"))
            else:
                sub._dirty = True
    for loop, fut, value in to_wake:
        _schedule_resolve(loop, fut, value)
    return matched


def notify_shutdown() -> None:
    """服务停机时唤醒所有等待中的订阅者，让长连接立即收尾退出。"""
    to_wake: list[tuple[asyncio.AbstractEventLoop, asyncio.Future[str], str]] = []
    with _lock:
        for sub in list(_all_target_subs):
            sub._shutdown = True
            if sub._fut is not None and not sub._fut.done():
                fut = sub._fut
                sub._fut = None
                to_wake.append((sub._loop, fut, "shutdown"))
        _wake_locked()
    for loop, fut, value in to_wake:
        _schedule_resolve(loop, fut, value)


def active_target_waiters() -> int:
    """返回当前活跃的目标等待订阅数（供状态核对与验证使用）。"""
    with _lock:
        return len(_all_target_subs)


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
