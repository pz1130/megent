"""提交以后顺手做一下的后台小任务一律用 spawn 起：持有引用不被回收，抛了异常记日志不静默丢掉。"""
import asyncio
import logging
from contextlib import contextmanager
from contextvars import ContextVar

from megent.logs import log_event

log = logging.getLogger("megent.aio")
_live: set[asyncio.Task] = set()
_scope: ContextVar["SpawnScope | None"] = ContextVar("megent_spawn_scope", default=None)


class SpawnScope:
    """Own post-commit background work for one control service lifetime."""

    def __init__(self) -> None:
        self.tasks: set[asyncio.Task] = set()
        self.closed = False

    @contextmanager
    def activate(self):
        token = _scope.set(self)
        try:
            yield
        finally:
            _scope.reset(token)

    async def close(self) -> None:
        self.closed = True
        tasks = list(self.tasks)
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)


def spawn(coro, *, what: str) -> asyncio.Task:
    scope = _scope.get()
    live = scope.tasks if scope is not None else _live
    task = asyncio.get_running_loop().create_task(coro, name=what)
    live.add(task)
    if scope is not None and scope.closed:
        task.cancel()

    def _done(t: asyncio.Task) -> None:
        live.discard(t)
        if not t.cancelled() and t.exception() is not None:
            log_event(log, "spawn.failed", what=what, error_type=type(t.exception()).__name__)

    task.add_done_callback(_done)
    return task
