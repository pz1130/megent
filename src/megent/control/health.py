"""首页"它正常吗"（第 3.1 节）：把各处的问题收成一张单子；单子变了就告诉客户端。"""
from __future__ import annotations

import asyncio
import json
import logging
import time
from collections.abc import Awaitable, Callable, Sequence

from megent.i18n import t
from megent.logs import log_event

log = logging.getLogger("megent.health")

FEISHU_DOWN_AFTER_S = 60.0


def _problem(text_key: str, params: dict) -> dict:
    return {"text_key": text_key, "params": params, "text": t(text_key, **params)}


class HealthView:
    def __init__(self, checks_getter: Callable[[], list], model_gw, outbox_store,
                 channels_getter: Callable[[], list],
                 stop_problem: Callable[[], dict | None] = lambda: None,
                 not_running: Callable[[], list[str]] = lambda: [], *,
                 extra: Sequence[Callable[[], list[dict]]] = (),
                 settings=None):
        self._checks, self._model_gw, self._outbox = checks_getter, model_gw, outbox_store
        self._channels, self._stop_problem, self._not_running = channels_getter, stop_problem, not_running
        self._last: list[tuple[str, str]] | None = None
        self._extra = extra
        self._settings = settings

    def problems(self) -> list[dict]:
        out: list[dict] = []
        # 每项按 .ok、.text_key、.params 读（自检结果的类型在 Task 32 才建）
        seen = set()
        for c in self._checks():
            if c.ok:
                continue
            params = dict(c.params or {})
            key = (c.text_key, json.dumps(params, sort_keys=True, ensure_ascii=False))
            if key not in seen:
                seen.add(key)
                out.append(_problem(c.text_key, params))
        p = self._model_gw.health_problem()
        if p is not None:
            out.append(_problem(p["text_key"], p["params"]))
        channels = list(self._channels())
        for ch in channels:
            p = self._outbox.channel_problem(ch.name)
            if p is not None:
                out.append(_problem(p["text_key"], p["params"]))
        now = time.monotonic()
        for ch in channels:
            since = getattr(ch, "disconnected_since", None)
            if not getattr(ch, "connected", True) and since is not None and now - since > FEISHU_DOWN_AFTER_S:
                out.append(_problem("health.feishu_down", {"reason": "disconnected"}))
        p = self._stop_problem()
        if p is not None:
            out.append(_problem(p["text_key"], p["params"]))
        for _name in self._not_running():
            out.append(_problem("health.feishu_down", {"reason": "not_started"}))
        if self._settings is not None:
            from megent.hostrun.folders import health_problems as folder_health_problems
            out.extend(_problem(p["text_key"], p["params"]) for p in folder_health_problems(self._settings))
        for collect in self._extra:
            out.extend(_problem(p.get("text_key") or p["message_key"], p["params"]) for p in collect())
        return out

    async def check_changed(self, push: Callable[[str, dict], Awaitable[None]]) -> bool:
        now = [(p["text_key"], json.dumps(p["params"], sort_keys=True, ensure_ascii=False)) for p in self.problems()]
        first, self._last, changed = self._last is None, now, now != self._last
        if first or not changed:
            return False
        await push("home.changed", {})
        return True

    async def watch(self, push: Callable[[str, dict], Awaitable[None]], interval_s: float = 5.0) -> None:
        while True:
            try:
                await self.check_changed(push)
            except Exception as e:   # 算一次出错不能让它停掉；CancelledError 照常往外抛
                log_event(log, "health.check_failed", error_type=type(e).__name__)
            await asyncio.sleep(interval_s)
