"""控制服务这边回答 agent 进程的两个问题（第 7.1、7.4 节）：每一轮推理之前"有没有新东西给我"，
一次回复结束之后"继续还是退出"。这一步只有最简单的回答，后面的任务通过钩子往里填。"""
from __future__ import annotations

import inspect
import re
from dataclasses import dataclass, field

from megent.rpc.protocol import PARKED, RpcError
from megent.settings import Settings
from megent.tasks.store import Lease, TaskConfig, TaskStore


HARNESS2_GROUPS = ["files_and_shell", "memory", "plan", "ask", "deliver", "notes", "install", "jobs"]
FAST_DROPPED_GROUPS = frozenset({"plan", "ask", "deliver", "notes"})   # 极速任务不给这些"走流程"的工具

_STAGE_RE = re.compile(r"stage(\d+)-\d+")
_prompt_book = None


def use_prompt_book(book) -> None:
    global _prompt_book
    _prompt_book = book


def prompt_base(prompt_version: str) -> str:
    if _prompt_book is not None:
        try:
            return _prompt_book.set_base(prompt_version)
        except KeyError:
            pass
    return prompt_version.split(".u", 1)[0]


def stage_of(base: str) -> int:
    m = _STAGE_RE.fullmatch(base)
    return int(m.group(1)) if m else 3


def is_harness2(prompt_version: str) -> bool:
    return stage_of(prompt_base(prompt_version)) >= 2


def is_harness3(prompt_version: str) -> bool:
    return stage_of(prompt_base(prompt_version)) >= 3


def is_harness4(prompt_version: str) -> bool:
    return stage_of(prompt_base(prompt_version)) >= 4


def is_harness5(prompt_version: str) -> bool:
    return stage_of(prompt_base(prompt_version)) >= 5


def current_mode(settings: Settings) -> str:
    """新任务按现在的开关定 normal / fast。"""
    return "fast" if settings.get("tasks.fast_mode") else "normal"


def current_controls(settings: Settings) -> dict[str, str | None]:
    """新任务按发送框现在的选择定思考、强度、记忆搜索和模型（所选服务商已经不在了就记空 = 跟随干活模型）。"""
    pick = settings.get("tasks.model")
    known = {p["id"] for p in settings.get("models.providers") or ()}
    if not pick or pick.get("provider") not in known:
        pick = None
    return {
        "thinking": settings.get("tasks.thinking"),
        "effort": settings.get("tasks.effort"),
        "memory_search": settings.get("tasks.memory_search"),
        "chosen_provider": pick["provider"] if pick else None,
        "chosen_model": pick["model"] if pick else None,
    }


def followup_groups(settings: Settings, cfg: TaskConfig, mode: str) -> list[str]:
    """追问沿用原任务的工具组；模式变了就按新模式重新算（不然极速→普通的追问没有 Deliver，永远交不了）。"""
    if mode == cfg.mode:
        return list(cfg.open_groups)
    return task_groups(settings, cfg.prompt_version, str(cfg.drawer), mode=mode)


def task_groups(settings: Settings, prompt_version: str, drawer: str, *, mode: str = "normal") -> list[str]:
    groups = _task_groups(settings, prompt_version, drawer)
    if mode == "fast":
        groups = [g for g in groups if g not in FAST_DROPPED_GROUPS]
    return groups


def _task_groups(settings: Settings, prompt_version: str, drawer: str) -> list[str]:
    if not is_harness2(prompt_version):
        return ["files_and_shell", "memory"]
    groups = HARNESS2_GROUPS.copy()
    has_mail = any(account.get("drawer", "personal") == drawer for account in settings.get("mail.accounts"))
    if has_mail:
        groups.append("mail")
    if is_harness3(prompt_version):
        if has_mail:
            groups.append("mail_out")
        groups.append("connectors")
    if any(f.get("drawer") == drawer and f.get("access") == "write" for f in (settings.get("files.folders") or ())):
        groups.append("files_out")
    if is_harness4(prompt_version):
        from megent.models.vision import work_can_see
        if settings.get("computer.enabled") and work_can_see(settings):
            groups.append("computer")
    if is_harness5(prompt_version):
        groups.append("skills")
    return groups


class Parked(Exception):
    """任务要停放（暂停等）：转成 RpcError(PARKED)，agent 进程收到后以 EXIT_PARKED 退出。"""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


@dataclass
class StepAdd:
    inputs: list[dict] = field(default_factory=list)      # {"entry_id", "text", "files"}
    notes: list[str] = field(default_factory=list)


async def _call(fn, *args):
    r = fn(*args)
    if inspect.isawaitable(r):
        r = await r
    return r


class TurnControl:
    def __init__(self, tasks: TaskStore, history) -> None:
        self._tasks = tasks
        self._history = history
        self._step_hooks: list = []
        self._end_hooks: list = []

    def add_step_hook(self, fn) -> None:
        self._step_hooks.append(fn)

    def add_end_hook(self, fn) -> None:
        self._end_hooks.append(fn)

    async def before_reasoning(self, lease: Lease) -> dict:
        self._tasks.validate(lease)
        cfg = self._tasks.config(lease.task_id)
        inputs: list[dict] = []
        notes: list[str] = []
        try:
            for fn in list(self._step_hooks):
                add = await _call(fn, lease, cfg)
                if add is not None:
                    inputs.extend(add.inputs)
                    notes.extend(add.notes)
        except Parked as p:
            raise RpcError(PARKED, p.reason) from None
        return {"inputs": inputs, "notes": notes}

    async def reply_ended(self, lease: Lease, final_text: str) -> dict:
        self._tasks.validate(lease)
        cfg = self._tasks.config(lease.task_id)
        try:
            for fn in list(self._end_hooks):
                r = await _call(fn, lease, cfg, final_text)
                if r is not None:
                    return r
        except Parked as p:
            raise RpcError(PARKED, p.reason) from None
        self._tasks.set_final_text(lease.task_id, final_text)
        return {"action": "exit"}
