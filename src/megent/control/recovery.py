"""启动后的补做（第 2.5 节"恢复"；Review Focus #16）。

要调模型的收尾（上次没做完的路由操作、"看完了"之后的几步）不在启动路上等：客户端和飞书先起来，
这里在后台按顺序做一轮全部步骤；有一步出错就记下、隔 retry_s 秒再做一轮，全部成功后停。
待办本来就存在库里（routed_ops、drafts.status='closing'），出错只是留到下一轮。日志只记步骤名和错误类名。
"""
from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable

from megent.logs import log_event

log = logging.getLogger("megent.recovery")

RETRY_S = 300.0


class Recovery:
    def __init__(self, steps: list[tuple[str, Callable[[], Awaitable[int]]]], retry_s: float = RETRY_S) -> None:
        self._steps = list(steps)
        self.retry_s = retry_s
        self._errors: dict[str, str] = {}
        self._wakeup = asyncio.Event()

    def request(self) -> None:
        self._wakeup.set()

    async def watch(self) -> None:
        while True:
            self._wakeup.clear()
            await self.run_forever()
            await self._wakeup.wait()

    async def run_forever(self) -> None:
        while True:
            for name, step in self._steps:
                try:
                    n = await step()
                except Exception as e:      # CancelledError 不是 Exception：关服务时照常往外抛
                    self._errors[name] = type(e).__name__
                    log_event(log, "recovery.step_failed", step=name, error_type=type(e).__name__)
                    continue
                self._errors.pop(name, None)
                if n:
                    log_event(log, "recovery.step_done", step=name, count=n)
            if not self._errors:
                return
            await asyncio.sleep(self.retry_s)

    def errors(self) -> dict[str, str]:
        return dict(self._errors)
