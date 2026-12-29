"""同一事件循环的看板连接共用首读与事件唤醒后的版本，不再按秒查库轮询。"""
import asyncio

from . import state_events
from .db import cached_version as db_cached_version
from .db import version


class _InitialRead:
    def __init__(self):
        self.task = asyncio.create_task(self._sample())
        self.waiters = 0

    async def _sample(self) -> str:
        _initial.pop(asyncio.get_running_loop(), None)
        return await asyncio.to_thread(version)

    async def wait(self) -> str:
        self.waiters += 1
        try:
            return await asyncio.shield(self.task)
        finally:
            self.waiters -= 1
            if not self.waiters and not self.task.done():
                loop = asyncio.get_running_loop()
                if _initial.get(loop) is self:
                    del _initial[loop]
                self.task.cancel()


_initial: dict[asyncio.AbstractEventLoop, _InitialRead] = {}


async def initial_version() -> str:
    """连接建立时读取当前版本；同一事件循环并发首连共享同一次读库。"""
    loop = asyncio.get_running_loop()
    if loop not in _initial:
        _initial[loop] = _InitialRead()
    return await _initial[loop].wait()


def cached_version() -> str:
    return db_cached_version()


async def next_version() -> str:
    """等待进程内下一次状态提交或 db.bump()，空闲时不查库。"""
    snap = state_events.snapshot()
    while True:
        next_snap = await state_events.wait_after(snap.state_rev, snap.update_rev)
        if next_snap.state_rev != snap.state_rev:
            return db_cached_version()
        snap = next_snap
