"""Clean up host sandbox processes via ProcRegistry."""
from __future__ import annotations

import logging
from collections.abc import Iterable

from megent.hostrun.procs import ProcRegistry

log = logging.getLogger("megent.hostrun")


class HostJanitor:
    """Stops lingering task processes across boots or for specific tasks."""

    def __init__(self, registry: ProcRegistry) -> None:
        self.registry = registry

    async def cleanup_all(self) -> bool:
        """Stop all remaining task processes from any boot and confirm none remain."""
        return await self.registry.stop()

    async def cleanup_other_boots(self, boot_id: str) -> bool:
        """Stop processes started by earlier control service instances."""
        if boot_id == self.registry.boot_id:
            return await self.registry.stop(other_boots=True)
        return await self.registry.stop()

    async def cleanup_tasks(self, task_ids: Iterable[str]) -> bool:
        """Stop processes belonging only to the specified task IDs."""
        ok = True
        for tid in set(task_ids):
            if not await self.registry.stop(task_id=tid):
                ok = False
        return ok
