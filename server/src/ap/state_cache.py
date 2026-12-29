"""同一事件循环的看板连接共用下一次版本检查，不缓存已读版本或状态正文。"""
import asyncio

from .db import version


class VersionTick:
    def __init__(self):
        self.task = asyncio.create_task(self._sample())
        self.waiters = 0

    async def _sample(self) -> str:
        await asyncio.sleep(1)
        # 读库开始后新来的连接不能加入本批，否则重连首读后可能收到旧版本。
        _pending.pop(asyncio.get_running_loop(), None)
        return await asyncio.to_thread(version)

    async def wait(self) -> str:
        self.waiters += 1
        try:
            return await asyncio.shield(self.task)
        finally:
            self.waiters -= 1
            if not self.waiters and not self.task.done():
                loop = asyncio.get_running_loop()
                if _pending.get(loop) is self:
                    del _pending[loop]
                self.task.cancel()


_pending: dict[asyncio.AbstractEventLoop, VersionTick] = {}


async def next_version() -> str:
    loop = asyncio.get_running_loop()
    if loop not in _pending:
        _pending[loop] = VersionTick()
    return await _pending[loop].wait()
