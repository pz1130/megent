"""client.sock 的方法（附录 E；第 3.1、3.2 节）。所有给人看的文字已按当前界面语言翻译好，不出现内部状态名。"""
from __future__ import annotations

import asyncio
import base64
import json
import logging
import re
import shutil
import sqlite3
import time
from collections.abc import Awaitable, Callable
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from megent.aio import spawn
from megent.computer.api import HelperError
from megent.computer.check import PERM_KEYS
from megent.drawers import TASK_DRAWERS, Drawer
from megent.hostrun import folders as host_folders
from megent.hostrun.profile import expand
from megent.paths import Paths
from megent.cards import FREE_TEXT, CardOption, CardService
from megent.chat_items import inbox_item, outgoing_item, user_item
from megent.connectors.oauth import NeedsClient
from megent.connectors.paste import PasteBook, parse_paste, resolve_versions
from megent.connectors.store import display_state, missing_secrets
from megent.connectors.tiers import floor_tier, is_payment
from megent.files.writeback import undo as writeback_undo
from megent.control.conversations import (CONVERSATION_SCHEDULE_STATUSES, GENERAL_ENTRY, GENERAL_OUTGOING,
                                           ROUTED_LINE, Conversations, conversation_of, routed_item, with_conversation)
from megent.control.api_plugins import PLUGIN_METHODS, PluginAPI
from megent.control.api_skills import SKILL_METHODS, SkillAPI
from megent.control.health import HealthView
from megent.control.intake import InboundMessage, Intake, is_stop, owned_path, place_inside, safe_file_name
from megent.db import now_iso, transaction
from dataclasses import asdict
from megent.prompts import catalog
from megent.prompts.book import BadParts, SaveConflict
from megent.prompts.status import prompt_detail, prompt_list
from megent.distill.inventory import Inventory, Selection, normalize_excludes
from megent.distill.pipeline import ImportBusy
from megent.harness.budget import Budget
from megent.harness.status import card_waiting_text, waiting_text
from megent.history.store import EntryKind, HistoryStore
from megent.i18n import available_langs, set_default_lang, t
from megent.keychain import KeychainLocked, KeychainPending, KnownSecrets
from megent.logs import log_event
from megent.notes.store import Note, NoteRefused, UserNoteRefused
from megent.outbox import Notifier, OutgoingKind
from megent.personas import DEFAULT_PERSONA, PersonaError, PersonaStore
from megent.rpc.protocol import INTERNAL, INVALID_PARAMS, UNAUTHORIZED, RpcError
from megent.schedules import rules as schedule_rules
from megent.settings import CLIENT_WRITABLE_KEYS, InvalidSetting, Settings
from megent.tasks.store import TERMINAL, TaskState, TaskStore

log = logging.getLogger("megent.client_api")

API_VERSION = 14
SECRET_NAME = re.compile(r"^(model:[a-z0-9_-]{1,32}|feishu:app_secret|mail:[a-z0-9_-]{1,32})$")
def _note_row(n: Note) -> dict:
    return {
        "id": n.id, "drawer": n.drawer, "topic": n.topic, "content": n.content, "status": n.status,
        "basis": n.basis, "last_used_at": n.last_used_at, "author": n.author, "version": n.version,
    }


CLIENT_METHODS = frozenset({
    *SKILL_METHODS,
    *PLUGIN_METHODS,
    "home.get", "chat.send", "chat.list", "card.answer", "card.image", "settings.get", "settings.set",
    "models.discover",
    "secret.set", "secret.delete", "feishu.begin_binding", "stop.all", "debug.card_test",
    # 第 2 版（阶段 1，附录 E）
    "copyme.start", "copyme.end", "profile.export", "import.inventory", "import.confirm", "import.findings",
    "file.path",
    # 第 3 版（阶段 2，附录 E.2）
    "task.get", "task.pause", "task.resume", "task.stop", "task.undo",
    "pause.all", "continue.all",
    "notes.list", "notes.void", "notes.delete", "notes.create", "notes.update", "notes.restore",
    "schedules.list", "schedules.pause", "schedules.resume", "schedules.delete",
    "conv.list",
    # 第 13 版：从列表里删掉会话（归档）、恢复；存储用量与清理
    "conv.delete", "conv.deleted", "conv.restore", "storage.usage", "storage.clean",
    # 第 14 版：导入页自己加要读的文件夹
    "import.set_folders",
    "prompts.list", "prompts.get", "prompts.save", "prompts.use", "prompts.set_use",
    "prompts.discard", "prompts.retest",
    # 第 5 版（阶段 2.5，本机文件夹）
    "folders.list", "folders.set", "folders.check",
    # 第 6 版（阶段 3，第二档与放手）
    "action.detail", "ledger.list", "writeback.undo",
    "letgo.list", "letgo.revoke",
    "connectors.list", "connectors.set_secret", "connectors.set_tier", "connectors.remove",
    "weekly.last", "weekly.undo",
    # 第 7 版（阶段 4，agent 的电脑）
    "computer.takeover", "computer.handback", "computer.status",
    "computer.enable", "computer.set_browser", "computer.policy_commands", "computer.permissions",
    # 第 10 版：独立浏览器 / 已打开窗口的任务授权。
    "computer.set_browser_mode", "computer.browser_windows", "computer.share_browser",
    # 第 8 版（阶段 5，连接器）
    "connectors.events", "connectors.registry_search", "connectors.add_registry",
    "connectors.paste_parse", "connectors.paste_add", "connectors.remote_add",
    "connectors.reprobe", "connectors.confirm_tiers", "connectors.set_enabled",
    "connectors.set_function_enabled", "connectors.login", "connectors.logout",
    # 第 11 版：多人格
    "persona.list", "persona.create", "persona.update", "persona.move", "persona.delete",
})
CLIENT_ALLOWED = {"client": CLIENT_METHODS}
RECENT_TASKS = 10
CHAT_LIST_MAX = 200
_BEFORE_ID = re.compile(r"^(it|you|inbox|route):(\d{1,18})$")
_CONVERSATION = re.compile(r"general|[ts]:[A-Za-z0-9_-]{1,64}|copyme:[A-Za-z0-9_-]{1,64}")
CHAT_FILES_MAX = 10
NAME_MAX_CHARS = 50
INCOMING_CLIENT = "incoming-client"      # <数据目录>/incoming-client/<client_msg_id>/：客户端拖进来的文件的副本

# 时间线：它说的（outgoing，不含改卡片）、你说的（entries 里的 user_message）、你对正在做的任务说了
# 还没被读的（task_inbox 里 unread 的；读过以后它就在对话历史里了）合在一起；
# 综合对话（conversation == "general"）里再并入归属行（route_log）。
# 排序键 (created_at, side, id)：你说的=0、没读的插话=0.5、它说的=1、归属行=2，同一毫秒里也有确定的先后。
_TIMELINE = ("SELECT * FROM ("
             " SELECT 'it' AS who, id, created_at, 1 AS side FROM outgoing WHERE kind != 'card_update'"
             " UNION ALL"
             " SELECT 'you' AS who, id, created_at, 0 AS side FROM entries WHERE kind = ?"
             " UNION ALL"
             " SELECT 'inbox' AS who, id, created_at, 0.5 AS side FROM task_inbox WHERE status = 'unread')")


async def _nothing(method: str, params: dict) -> None:
    pass


def _str(params: dict, key: str, allow_empty: bool = True) -> str:
    v = params.get(key)
    if not isinstance(v, str) or (not allow_empty and not v):
        raise RpcError(INVALID_PARAMS, f"{key} must be a {'non-empty ' if not allow_empty else ''}string")
    return v


def _int_list(params: dict, key: str) -> list[int]:
    v = params.get(key)
    if not isinstance(v, list) or not all(isinstance(x, int) and not isinstance(x, bool) for x in v):
        raise RpcError(INVALID_PARAMS, f"{key} must be a list of integers")
    return list(v)


def _str_list(params: dict, key: str) -> list[str]:
    v = params.get(key)
    if not isinstance(v, list) or not all(isinstance(x, str) for x in v):
        raise RpcError(INVALID_PARAMS, f"{key} must be a list of strings")
    return list(v)


def _int(params: dict, key: str) -> int:
    v = params.get(key)
    if not isinstance(v, int) or isinstance(v, bool):
        raise RpcError(INVALID_PARAMS, f"{key} must be an integer")
    return v


def _drawer_opt(params: dict) -> str | None:
    drawer = params.get("drawer")
    if drawer is not None and drawer not in ("work", "personal"):
        raise RpcError(INVALID_PARAMS, "drawer must be work, personal, or null")
    return drawer


def _busy(e: ImportBusy) -> RpcError:
    return RpcError(INVALID_PARAMS, "import busy", {"run_id": e.run_id, "state": e.state})


def _iso(ts: float) -> str:
    return datetime.fromtimestamp(ts, timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


class ClientApi(SkillAPI, PluginAPI):
    def __init__(self, conn: sqlite3.Connection, settings: Settings, keychain, cards: CardService,
                 notifier: Notifier, intake: Intake, stop_all: Callable[..., Awaitable[Any]], health: HealthView,
                 binding_getter: Callable[[], Any], on_channel_change: Callable[[str, str], Awaitable[None]],
                 known_secrets: KnownSecrets, push: Callable[[str, dict], Awaitable[None]] = _nothing,
                 recheck: Callable[[], None] = lambda: None, *, copyme=None, profile=None, pipeline=None,
                 budget: Budget | None = None, model_switch=None, pause=None, snapshots=None, notes=None,
                 schedules=None, plans=None, calls=None,
                 stop_task: Callable[[str, str], Awaitable[Any]] | None = None,
                 tasks: TaskStore | None = None, prompts=None, rollouts=None,
                 approvals=None, ledger_view=None, letgo=None, connectors=None,
                 connector_cards=None, installer=None, weekly=None, tidy_changes=None,
                 paths: Paths | None = None, computer=None,
                 connector_admin=None, oauth=None, pastes: PasteBook | None = None,
                 registry=None, fetch=None, skills=None, skill_importer=None, skill_exporter=None,
                 plugins=None, plugin_importer=None, plugin_admin=None,
                 memory=None, materials=None, thinking_prober=None):
        self.memory, self.materials = memory, materials
        self.thinking_prober = thinking_prober
        self.skills, self.skill_importer, self.skill_exporter = skills, skill_importer, skill_exporter
        self.plugins, self.plugin_importer, self.plugin_admin = plugins, plugin_importer, plugin_admin
        self.conn, self.settings, self.keychain, self.cards = conn, settings, keychain, cards
        self.notifier, self.intake, self.stop_all, self.health = notifier, intake, stop_all, health
        self.binding_getter, self.on_channel_change, self.known = binding_getter, on_channel_change, known_secrets
        self.push, self.recheck = push, recheck
        self.prompts, self.rollouts = prompts, rollouts
        self.budget = budget
        self.model_switch = model_switch
        self.pause, self.snapshots, self.notes = pause, snapshots, notes
        self.schedules, self.plans, self.calls = schedules, plans, calls
        self.stop_task = stop_task
        self.approvals, self.ledger_view, self.letgo = approvals, ledger_view, letgo
        self.connectors, self.connector_cards, self.installer = connectors, connector_cards, installer
        self.connector_admin = connector_admin
        self.oauth = oauth
        self.pastes = pastes if pastes is not None else PasteBook()
        self.registry = registry
        self.fetch = fetch
        self.weekly, self.tidy_changes = weekly, tidy_changes
        self._paths = paths if paths is not None else (intake.paths if intake is not None else None)
        self.tasks = tasks if tasks is not None else intake._tasks if intake is not None else TaskStore(conn)
        self.conversations = Conversations(conn, self.tasks, waiting_text)
        self._model_settings_lock = asyncio.Lock()
        # 阶段 1 的三个组件；为 None 时对应的方法回 -32602 "not available"（阶段 0 的构造方式照旧能用）
        self.copyme, self.profile, self.pipeline = copyme, profile, pipeline
        self.takeover = getattr(computer, "takeover", None) if computer is not None else None
        self.computer_hold = getattr(computer, "hold", None) if computer is not None else None
        self.computer_check = getattr(computer, "check", None) if computer is not None else None
        self.computer_browser = getattr(computer, "browser", None) if computer is not None else None
        self._card_png = getattr(computer, "card_png", None) if computer is not None else None
        self._inventories: dict[str, Inventory] = {}     # 这次运行里盘点过的清单：import.confirm 核对编号用

    def handlers(self) -> dict:
        h = {
            "home.get": self.home_get, "chat.send": self.chat_send, "chat.list": self.chat_list,
            "card.image": self.card_image, "card.answer": self.card_answer, "settings.get": self.settings_get, "settings.set": self.settings_set,
            "models.discover": self.models_discover,
            "secret.set": self.secret_set, "secret.delete": self.secret_delete,
            "feishu.begin_binding": self.begin_binding, "stop.all": self.stop, "debug.card_test": self.card_test,
            "copyme.start": self.copyme_start, "copyme.end": self.copyme_end, "profile.export": self.profile_export,
            "import.inventory": self.import_inventory, "import.confirm": self.import_confirm,
            "import.findings": self.import_findings, "import.set_folders": self.import_set_folders,
            "file.path": self.file_path,
            "task.get": self.task_get, "task.pause": self.task_pause, "task.resume": self.task_resume,
            "task.stop": self.task_stop, "task.undo": self.task_undo,
            "pause.all": self.pause_all, "continue.all": self.continue_all,
            "notes.list": self.notes_list, "notes.void": self.notes_void, "notes.delete": self.notes_delete,
            "notes.create": self.notes_create, "notes.update": self.notes_update,
            "notes.restore": self.notes_restore,
            "schedules.list": self.schedules_list, "schedules.pause": self.schedules_pause,
            "schedules.resume": self.schedules_resume, "schedules.delete": self.schedules_delete,
            "conv.list": self.conv_list,
            "conv.delete": self.conv_delete, "conv.deleted": self.conv_deleted, "conv.restore": self.conv_restore,
            "storage.usage": self.storage_usage, "storage.clean": self.storage_clean,
            "prompts.list": self.prompts_list, "prompts.get": self.prompts_get,
            "prompts.save": self.prompts_save, "prompts.use": self.prompts_use,
            "prompts.set_use": self.prompts_set_use, "prompts.discard": self.prompts_discard,
            "prompts.retest": self.prompts_retest,
            "folders.list": self.folders_list, "folders.set": self.folders_set, "folders.check": self.folders_check,
            "action.detail": self.action_detail, "ledger.list": self.ledger_list,
            "writeback.undo": self.writeback_undo_rpc,
            "letgo.list": self.letgo_list, "letgo.revoke": self.letgo_revoke,
            "connectors.list": self.connectors_list, "connectors.set_secret": self.connectors_set_secret,
            "connectors.set_tier": self.connectors_set_tier, "connectors.remove": self.connectors_remove,
            "weekly.last": self.weekly_last, "weekly.undo": self.weekly_undo,
            "computer.takeover": self.computer_takeover,
            "computer.handback": self.computer_handback,
            "computer.status": self.computer_status,
            "computer.enable": self.computer_enable,
            "computer.permissions": self.computer_permissions,
            "computer.set_browser": self.computer_set_browser,
            "computer.policy_commands": self.computer_policy_commands,
            "computer.set_browser_mode": self.computer_set_browser_mode,
            "computer.browser_windows": self.computer_browser_windows,
            "computer.share_browser": self.computer_share_browser,
            "connectors.events": self.connectors_events,
            "connectors.registry_search": self.connectors_registry_search,
            "connectors.add_registry": self.connectors_add_registry,
            "connectors.paste_parse": self.connectors_paste_parse,
            "connectors.paste_add": self.connectors_paste_add,
            "connectors.remote_add": self.connectors_remote_add,
            "connectors.reprobe": self.connectors_reprobe,
            "connectors.confirm_tiers": self.connectors_confirm_tiers,
            "connectors.set_enabled": self.connectors_set_enabled,
            "connectors.set_function_enabled": self.connectors_set_function_enabled,
            "connectors.login": self.connectors_login,
            "connectors.logout": self.connectors_logout,
            "persona.list": self.persona_list,
            "persona.create": self.persona_create,
            "persona.update": self.persona_update,
            "persona.move": self.persona_move,
            "persona.delete": self.persona_delete,
        }
        h.update({method: getattr(self, attr) for method, attr in SKILL_METHODS.items()})
        h.update({method: getattr(self, attr) for method, attr in PLUGIN_METHODS.items()})
        assert set(h) == CLIENT_METHODS
        return h

    async def call(self, method: str, params: dict | None = None) -> Any:
        """直接调某个方法的处理函数（测试和命令行用；经 client.sock 的调用不走这里）。"""
        return await self.handlers()[method](None, params or {})

    def _need(self, part):
        if part is None:
            raise RpcError(INVALID_PARAMS, "not available")
        return part

    def _not_quarantined(self) -> None:
        if self.settings.get("system.quarantine"):
            raise RpcError(INVALID_PARAMS, "quarantine")

    # ---- 首页 ----

    def _home_tasks(self) -> list[dict]:
        terminal = tuple(s.value for s in TERMINAL)
        tph = ",".join("?" * len(terminal))
        active_ids = [r[0] for r in self.conn.execute(
            f"SELECT id FROM tasks WHERE state NOT IN ({tph}) ORDER BY created_at DESC, rowid DESC", terminal)]
        ended_ids = [r[0] for r in self.conn.execute(
            f"SELECT id FROM tasks WHERE state IN ({tph}) ORDER BY updated_at DESC, rowid DESC LIMIT ?",
            (*terminal, RECENT_TASKS))]
        ps = PersonaStore(self.conn)
        rows = []
        for tid in active_ids + ended_ids:
            tk = self.tasks.get(tid)
            rows.append({
                "task_id": tk.id,
                "title": ps.display_title(tk.persona_id, tk.title),
                "state_text": t(f"task.status.{tk.state.value}"),
                "waiting": waiting_text(self.conn, tk),
                "drawer": str(tk.drawer),
                "origin": str(tk.origin),
            })
        return rows

    async def home_get(self, principal, params: dict) -> dict:
        problems = self.health.problems()
        if self.settings.get("system.quarantine"):
            problems = [*problems, {"text_key": "health.quarantine", "params": {},
                                    "text": t("health.quarantine")}]
            return {"api_version": API_VERSION, "needs_you": [], "needs_you_count": 0, "recent": [],
                    "tasks": [], "budget": None,
                    "health": {"ok": False, "problems": problems}, "copyme": {"active": False, "persona_id": None}, "import": None,
                    "import_prompt": False}
        task_rows = self._home_tasks()
        needs_you: list[dict] = []
        card_tasks: set[str] = set()
        for c in self.cards.open_cards():
            view = self.cards.client_view(c.id)
            if view is None:
                continue
            waiting = None
            if c.task_id:
                card_tasks.add(c.task_id)
                try:
                    waiting = waiting_text(self.conn, self.tasks.get(c.task_id))
                except KeyError:
                    waiting = None
            view["waiting"] = waiting if waiting is not None else card_waiting_text(c.prompt)
            needs_you.append(view)
        for row in task_rows:
            if row["waiting"] is not None and row["task_id"] not in card_tasks:
                needs_you.append({"kind": "task", "task_id": row["task_id"], "waiting": row["waiting"]})
        ps = PersonaStore(self.conn)
        recent = [{"task_id": r[0], "title": ps.display_title(r[3], r[1]), "status": t(f"task.status.{r[2]}")}
                  for r in self.conn.execute(
                      "SELECT id, title, state, persona_id FROM tasks ORDER BY created_at DESC, rowid DESC LIMIT ?",
                      (RECENT_TASKS,))]
        return {"api_version": API_VERSION, "needs_you": needs_you, "needs_you_count": len(needs_you),
                "health": {"ok": not problems, "problems": problems}, "recent": recent,
                "tasks": task_rows, "budget": self.budget.status() if self.budget is not None else None,
                "copyme": self._copyme_home_status(),
                "import": self.pipeline.status() if self.pipeline is not None else None,
                "import_prompt": self._import_prompt()}

    def _import_prompt(self) -> bool:
        """主聊天顶部的"去导入"提示：没点过忽略、也从没为默认人格完整做完过一次导入。"""
        if self.settings.get("import.prompt_dismissed"):
            return False
        return self.conn.execute(
            "SELECT 1 FROM import_runs WHERE state='done' AND persona_id=? LIMIT 1", (DEFAULT_PERSONA,)
        ).fetchone() is None

    def _copyme_home_status(self) -> dict:
        if self.copyme is None or not self.copyme.active():
            return {"active": False, "persona_id": None}
        active_persona = getattr(self.copyme, "active_persona", None)
        pid = active_persona() if callable(active_persona) else DEFAULT_PERSONA
        return {"active": True, "persona_id": pid}

    # ---- 对话 ----

    async def chat_send(self, principal, params: dict) -> dict:
        msg_id = _str(params, "client_msg_id", allow_empty=False)
        text = _str(params, "text")
        task_id = params.get("task_id")
        if task_id is not None and (not isinstance(task_id, str) or not task_id):
            raise RpcError(INVALID_PARAMS, "task_id must be a non-empty string")
        reply_to = params.get("reply_to")
        if reply_to is not None and (not isinstance(reply_to, int) or isinstance(reply_to, bool)):
            raise RpcError(INVALID_PARAMS, "reply_to must be an integer")
        new_conv = params.get("new_conversation", False)
        if not isinstance(new_conv, bool):
            raise RpcError(INVALID_PARAMS, "new_conversation must be a boolean")
        copyme_persona = params.get("copyme")
        if copyme_persona is not None:
            if not isinstance(copyme_persona, str) or not copyme_persona:
                raise RpcError(INVALID_PARAMS, "copyme must be a non-empty string")
            if new_conv or task_id is not None or params.get("persona_id") is not None:
                raise RpcError(INVALID_PARAMS, "copyme cannot be combined with new_conversation, task_id, or persona_id")
            if self.copyme is None or not self.copyme.active() or self.copyme.active_persona() != copyme_persona:
                raise RpcError(INVALID_PARAMS, "copyme not active for persona")
        persona_id = params.get("persona_id")
        if persona_id is not None:
            if not isinstance(persona_id, str) or not persona_id:
                raise RpcError(INVALID_PARAMS, "persona_id must be a non-empty string")
            if not new_conv:
                raise RpcError(INVALID_PARAMS, "persona_id requires new_conversation")
            try:
                persona = PersonaStore(self.conn).get(persona_id)
            except PersonaError:
                raise RpcError(INVALID_PARAMS, "unknown persona") from None
            if persona.deleted:
                raise RpcError(INVALID_PARAMS, "unknown persona")
        elif new_conv:
            persona_id = PersonaStore(self.conn).first_id()
        if not is_stop(text):
            self._not_quarantined()
        files = self._chat_files(params)
        copies: list[Path] = []
        folder = None
        if files:
            # 原件不动：先复制一份，Intake 用完（放进任务目录或交给路由）会删掉副本
            folder = self.intake.paths.home / INCOMING_CLIENT / safe_file_name(msg_id)
            try:
                owned_path(self.intake.paths.home, folder)
            except ValueError:
                raise RpcError(INVALID_PARAMS, "invalid attachment staging directory") from None
            shutil.rmtree(folder, ignore_errors=True)
            folder.mkdir(parents=True)
            try:
                for f in files:
                    dest = place_inside(folder, safe_file_name(f.name))
                    shutil.copy2(f, dest)
                    copies.append(dest)
            except (OSError, ValueError) as e:
                shutil.rmtree(folder, ignore_errors=True)
                log_event(log, "client.file_copy_failed", error_type=type(e).__name__)
                raise RpcError(INVALID_PARAMS, "file not readable") from None
        try:
            r = await self.intake.handle(InboundMessage(
                "client", msg_id, text, time.time(), copies, reply_to,
                page_task=task_id, force_new=new_conv,
                orig_files=[f.name for f in files],
                persona_id=persona_id,
                to_copyme=copyme_persona,
            ))
        finally:
            if folder is not None:
                shutil.rmtree(folder, ignore_errors=True)
        if copyme_persona is not None:
            return {"duplicate": r.duplicate, "task_id": None, "stopped": r.stopped,
                    "conversation": f"copyme:{copyme_persona}"}
        tid = r.task_id
        if r.duplicate and new_conv and tid is None:
            existing = self.conn.execute("SELECT task_id FROM inbound_seen WHERE channel='client' AND external_id=?",
                                         (msg_id,)).fetchone()
            tid = existing[0] if existing else None
        conv = conversation_of(self.conn, tid) if tid is not None else None
        if conv is None and new_conv and not r.duplicate:
            conv = "general"                    # 新对话里说的是定时任务或命令：确认卡、回话都在综合里
        return {"duplicate": r.duplicate, "task_id": tid, "stopped": r.stopped, "conversation": conv}

    @staticmethod
    def _chat_files(params: dict) -> list[Path]:
        raw = params.get("files", [])
        if not isinstance(raw, list) or not all(isinstance(x, str) for x in raw):
            raise RpcError(INVALID_PARAMS, "files must be a list of strings")
        if len(raw) > CHAT_FILES_MAX:
            raise RpcError(INVALID_PARAMS, f"at most {CHAT_FILES_MAX} files")
        out = []
        for s in raw:
            p = Path(s)
            if not p.is_absolute() or p.is_symlink() or not p.is_file():
                raise RpcError(INVALID_PARAMS, "files must be absolute paths of regular files")
            out.append(p)
        return out

    def _timeline_sql(self, conv: str | None) -> tuple[str, list]:
        if conv is None:
            return _TIMELINE, [EntryKind.USER_MESSAGE.value]
        if conv == "general":
            # 主聊天：不属于任何事的话 + 在主聊天、飞书里开的事（它们不单开对话）的全部来往；
            # "已归到"行只留给归到了单独对话（点"＋ 新对话"开的）的那些。
            tids = self.conversations.task_ids_of("general")
            ph = ",".join("?" * len(tids))   # SQLite accepts an empty IN ()
            sql = (
                "SELECT * FROM ("
                " SELECT 'it' AS who, id, created_at, 1 AS side FROM outgoing"
                f"  WHERE kind != 'card_update' AND ({GENERAL_OUTGOING} OR task_id IN ({ph}))"
                " UNION ALL"
                " SELECT 'you' AS who, e.id AS id, e.created_at AS created_at, 0 AS side"
                "  FROM entries e JOIN sessions s ON s.id = e.session_id LEFT JOIN tasks t ON t.session_id = s.id"
                f"  WHERE e.kind = ? AND ({GENERAL_ENTRY}"
                f"   OR COALESCE(t.id, CASE WHEN s.kind = 'task' THEN s.task_id END) IN ({ph}))"
                " UNION ALL"
                f" SELECT 'inbox' AS who, id, created_at, 0.5 AS side FROM task_inbox"
                f"  WHERE status = 'unread' AND task_id IN ({ph})"
                " UNION ALL"
                f" SELECT 'route' AS who, id, at AS created_at, 2 AS side FROM route_log"
                f"  WHERE {ROUTED_LINE} AND task_id NOT IN ({ph}))"
            )
            return sql, [*tids, EntryKind.USER_MESSAGE.value, *tids, *tids, *tids]
        if conv.startswith("copyme:"):
            pid = conv[len("copyme:"):]
            owners = [r[0] for r in self.conn.execute(
                "SELECT owner FROM copyme_sessions WHERE persona_id=?", (pid,)
            ).fetchall()]
            if not owners:
                return "SELECT * FROM (SELECT 'it' AS who, 0 AS id, '' AS created_at, 1 AS side WHERE 0)", []
            ph = ",".join("?" * len(owners))
            sql = (
                "SELECT * FROM ("
                f" SELECT 'it' AS who, id, created_at, 1 AS side FROM outgoing"
                f"  WHERE kind != 'card_update' AND task_id IN ({ph})"
                " UNION ALL"
                f" SELECT 'you' AS who, e.id AS id, e.created_at AS created_at, 0 AS side"
                f"  FROM entries e JOIN sessions s ON s.id = e.session_id"
                f"  WHERE e.kind = ? AND s.kind = 'copy_me' AND s.task_id IN ({ph}))"
            )
            return sql, [*owners, EntryKind.USER_MESSAGE.value, *owners]
        tids = self.conversations.task_ids_of(conv)
        sid = conv[2:] if conv.startswith("s:") else None
        if not tids and conv.startswith("t:"):
            tids = [conv[2:]]
        branches: list[str] = []
        args: list = []
        if tids and sid:
            ph = ",".join("?" * len(tids))
            branches.append(
                f"SELECT 'it' AS who, id, created_at, 1 AS side FROM outgoing"
                f" WHERE kind != 'card_update' AND (task_id IN ({ph}) OR schedule_id = ?)"
            )
            args.extend([*tids, sid])
        elif tids:
            ph = ",".join("?" * len(tids))
            branches.append(
                f"SELECT 'it' AS who, id, created_at, 1 AS side FROM outgoing"
                f" WHERE kind != 'card_update' AND task_id IN ({ph})"
            )
            args.extend(tids)
        elif sid:
            branches.append(
                "SELECT 'it' AS who, id, created_at, 1 AS side FROM outgoing"
                " WHERE kind != 'card_update' AND schedule_id = ?"
            )
            args.append(sid)
        if tids:
            ph = ",".join("?" * len(tids))
            branches.append(
                f"SELECT 'you' AS who, e.id AS id, e.created_at AS created_at, 0 AS side"
                f" FROM entries e JOIN sessions s ON s.id = e.session_id LEFT JOIN tasks t ON t.session_id = s.id"
                f" WHERE e.kind = ? AND COALESCE(t.id, CASE WHEN s.kind = 'task' THEN s.task_id END) IN ({ph})"
            )
            args.extend([EntryKind.USER_MESSAGE.value, *tids])
            branches.append(
                f"SELECT 'inbox' AS who, id, created_at, 0.5 AS side FROM task_inbox"
                f" WHERE status = 'unread' AND task_id IN ({ph})"
            )
            args.extend(tids)
        if not branches:
            return "SELECT * FROM (SELECT 'it' AS who, 0 AS id, '' AS created_at, 1 AS side WHERE 0)", []
        return "SELECT * FROM (" + " UNION ALL ".join(branches) + ")", args

    async def chat_list(self, principal, params: dict) -> list[dict]:
        self._not_quarantined()
        limit = params.get("limit", 50)
        if not isinstance(limit, int) or isinstance(limit, bool) or not 1 <= limit <= CHAT_LIST_MAX:
            raise RpcError(INVALID_PARAMS, f"limit must be 1..{CHAT_LIST_MAX}")
        conv = params.get("conversation")
        if conv is not None and (not isinstance(conv, str) or _CONVERSATION.fullmatch(conv) is None):
            raise RpcError(INVALID_PARAMS, "conversation must be 'general', 't:<task id>', 's:<schedule id>' or 'copyme:<persona id>'")
        if conv is not None and conv.startswith("copyme:"):
            pid = conv[len("copyme:"):]
            try:
                PersonaStore(self.conn).get(pid)
            except PersonaError:
                raise RpcError(INVALID_PARAMS, "unknown persona") from None
        before = params.get("before_id")
        base_sql, base_args = self._timeline_sql(conv)
        sql, args = base_sql, list(base_args)
        if before is not None:
            m = _BEFORE_ID.fullmatch(before) if isinstance(before, str) else None
            if m is None:
                raise RpcError(INVALID_PARAMS, "bad before_id")
            row = self.conn.execute(
                f"{base_sql} WHERE who = ? AND id = ?",
                (*base_args, m[1], int(m[2])),
            ).fetchone()
            if row is None:
                raise RpcError(INVALID_PARAMS, "unknown before_id")
            sql += " WHERE (created_at, side, id) < (?, ?, ?)"
            args += [row[2], row[3], row[1]]
        sql += " ORDER BY created_at DESC, side DESC, id DESC LIMIT ?"
        args.append(limit)
        items = []
        for who, oid, _created, _side in self.conn.execute(sql, args).fetchall():
            if who == "it":
                item = self._it_item(oid)
            elif who == "inbox":
                item = self._inbox_item(oid)
            elif who == "route":
                item = routed_item(self.conn, oid)
            else:
                item = self._you_item(oid)
            if item is not None:
                items.append(with_conversation(self.conn, item))
        return items

    def _it_item(self, oid: int) -> dict | None:
        r = self.conn.execute("SELECT id, task_id, kind, body, created_at FROM outgoing WHERE id = ?", (oid,)).fetchone()
        return outgoing_item({"id": r[0], "task_id": r[1], "kind": r[2], "body": json.loads(r[3]),
                              "created_at": r[4]}, self.cards.client_view)

    def _inbox_item(self, iid: int) -> dict | None:
        r = self.conn.execute("SELECT id, task_id, text, files, created_at FROM task_inbox WHERE id = ?",
                              (iid,)).fetchone()
        return inbox_item({"id": r[0], "task_id": r[1], "text": r[2], "files": json.loads(r[3]),
                           "created_at": r[4]}) if r else None

    def _you_item(self, eid: int) -> dict:
        entry = HistoryStore(self.conn, self.notifier.redactor).get(eid)
        r = self.conn.execute(
            "SELECT COALESCE(t.id, CASE WHEN s.kind IN ('task', 'copy_me') THEN s.task_id END) "
            "FROM sessions s LEFT JOIN tasks t ON t.session_id = s.id WHERE s.id = ?",
            (entry.session_id,),
        ).fetchone()
        return user_item(entry, r[0] if r else None)

    async def card_image(self, principal, params: dict) -> dict:
        from megent.harness.payloads import PayloadMissing

        try:
            card = self.cards.get(_str(params, "card_id", allow_empty=False))
            if card.status == "open" and card.kind in ("computer_act", "computer_upload") and self.approvals:
                png = self.approvals._payloads.read_file(card.data["action_id"], "shot.png")
                return {"png": base64.b64encode(png).decode("ascii")}
        except (KeyError, PayloadMissing):
            pass
        return {"png": None}

    async def card_answer(self, principal, params: dict) -> dict:
        self._not_quarantined()
        card_id, option_id = _str(params, "card_id", False), _str(params, "option_id", False)
        text = None
        if option_id == FREE_TEXT:
            text = _str(params, "text", False)
            if not text.strip():
                raise RpcError(INVALID_PARAMS, "text must be a non-empty string")
        elif "text" in params and params["text"] is not None:
            text = _str(params, "text")
        try:
            r = await self.cards.answer(card_id, option_id, via="client", text=text)
        except KeyError:
            raise RpcError(INVALID_PARAMS, "unknown card") from None
        except ValueError:
            raise RpcError(INVALID_PARAMS, "unknown option") from None
        return {"accepted": r.accepted, "already_via": r.already_via}

    # ---- 设置 ----

    async def settings_get(self, principal, params: dict) -> dict:
        from megent.models.thinking import work_thinking_caps
        snap = self.settings.snapshot()
        names = snap.pop("secrets.names", [])
        snap["secrets_present"] = {n: True for n in names}
        # 语言选择器按翻译目录里有的语言来列（Task 29：语言从文件发现）
        snap["languages_available"] = [{"id": lang, "name": t("lang.name", lang)} for lang in available_langs()]
        caps = work_thinking_caps(self.settings)
        if caps is not None and caps.get("checking") and self.thinking_prober is not None:
            self.thinking_prober.schedule()
        snap["models.work_thinking_caps"] = caps
        return snap

    async def settings_set(self, principal, params: dict) -> dict:
        key = _str(params, "key", False)
        if key not in CLIENT_WRITABLE_KEYS:
            raise RpcError(UNAUTHORIZED, "setting not writable from client")
        if "value" not in params:
            raise RpcError(INVALID_PARAMS, "value is required")
        value = params["value"]
        try:
            if key == "budget.monthly" and self.budget is not None:
                with transaction(self.conn):
                    self.budget.check_currency_change(value)
                    version = self.settings.set(key, value)
            elif key == "models.slots" and self.model_switch is not None:
                async with self._model_settings_lock:
                    version = await self.model_switch.save_slots(value)
                spawn(self.model_switch.start(), what="model_switch")
            elif key == "mail.accounts" and self.approvals is not None:
                with transaction(self.conn):
                    version = self.settings.set(key, value)
                    self.approvals.bump_epoch_in_txn()
            else:
                version = self.settings.set(key, value)
        except InvalidSetting as e:
            raise RpcError(INVALID_PARAMS, str(e)) from None
        if key == "ui.language":
            set_default_lang(value)
        elif key == "channels.feishu.enabled":
            await self.on_channel_change("feishu", "enabled")
        elif key == "channels.feishu.app_id":
            await self.on_channel_change("feishu", "app_id")
        elif key in ("tasks.fast_mode", "tasks.thinking", "tasks.effort", "tasks.memory_search", "tasks.model"):
            if key == "tasks.model" and self.thinking_prober is not None:
                self.thinking_prober.schedule()         # 新选的模型还没检测过：后台去测
            await self.push("settings.changed", {})     # 侧栏开关与发送框下拉靠它重读设置，才显示新状态
        elif key in ("models.slots", "models.providers"):
            if self.thinking_prober is not None:
                self.thinking_prober.schedule()
            if key == "models.providers" or self.model_switch is None:
                await self.push("settings.changed", {})
        self.recheck()
        return {"version": version}

    async def models_discover(self, principal, params: dict) -> dict:
        from megent.models.catalog import ProviderKind
        from megent.models.discover import discover_models
        from megent.secrets.redact import Redactor

        kind_raw = _str(params, "kind", False)
        try:
            kind = ProviderKind(kind_raw)
        except ValueError:
            raise RpcError(INVALID_PARAMS, f"unknown provider kind: {kind_raw}") from None

        base_url = params.get("base_url")
        if base_url is not None and not isinstance(base_url, str):
            raise RpcError(INVALID_PARAMS, "base_url must be a string or null")
        provider_id = params.get("provider_id")
        if provider_id is not None and not isinstance(provider_id, str):
            raise RpcError(INVALID_PARAMS, "provider_id must be a string or null")
        api_key = params.get("api_key")
        if api_key is not None and not isinstance(api_key, str):
            raise RpcError(INVALID_PARAMS, "api_key must be a string or null")

        key = (api_key or "").strip()
        if key:
            self.known.add(key)
        elif provider_id and provider_id.strip():
            secret_name = f"model:{provider_id.strip()}"
            if not SECRET_NAME.fullmatch(secret_name):
                return {"models": [], "error": "供应商名字格式不正确"}
            try:
                saved = await self.keychain.get(secret_name)
            except KeychainPending:
                return {"models": [], "error": "钥匙串正在等待授权，请稍后再试"}
            except KeychainLocked:
                return {"models": [], "error": "钥匙串未解锁，请先允许访问后再探测"}
            key = (saved or "").strip()
            if key:
                self.known.add(key)

        if not key:
            return {"models": [], "error": "请先填写 API key"}

        redactor = Redactor(self.known.values)
        try:
            discovered = await discover_models(
                kind, key, base_url,
                settings=self.settings,
                provider_id=(provider_id or "").strip() or None,
                redactor=redactor,
            )
        except (ValueError, RuntimeError) as exc:
            return {"models": [], "error": redactor.redact(str(exc)).text}
        return {"models": [m.to_dict() for m in discovered], "error": None}

    # ---- 钥匙串（值不进任何日志、任何返回值） ----

    def _secret_name(self, params: dict) -> str:
        name = params.get("name")
        if not isinstance(name, str) or not SECRET_NAME.fullmatch(name):
            raise RpcError(INVALID_PARAMS, "bad secret name")
        return name

    async def _keychain(self, op: str, *args) -> None:
        try:
            await getattr(self.keychain, op)(*args)
        except KeychainPending:
            raise RpcError(INTERNAL, "keychain pending") from None
        except KeychainLocked:
            raise RpcError(INTERNAL, "keychain locked") from None

    async def secret_set(self, principal, params: dict) -> dict:
        name = self._secret_name(params)
        value = params.get("value")
        if not isinstance(value, str) or not value:
            raise RpcError(INVALID_PARAMS, "value must be a non-empty string")
        self.known.add(value)            # 从这一刻起就脱敏，写入结果还不知道时也一样（附录 G）
        await self._keychain("set", name, value)
        await self.finish_secret_change("set", name)
        return {}

    async def secret_delete(self, principal, params: dict) -> dict:
        name = self._secret_name(params)
        await self._keychain("delete", name)
        await self.finish_secret_change("delete", name)
        return {}

    async def finish_secret_change(self, op: str, name: str) -> None:
        if op == "set":
            self.settings.mark_secret(name)
        else:
            self.settings.unmark_secret(name)   # 脱敏清单不动：删掉的值留到重启（Task 4）
        if name == "feishu:app_secret":
            await self.on_channel_change("feishu", "app_secret")
        elif op == "set" and name.startswith("model:") and self.thinking_prober is not None:
            self.thinking_prober.schedule()
        self.recheck()
        await self.push("settings.changed", {})

    async def on_keychain_late(self, op: str, name: str, ok: bool) -> None:
        if op not in ("set", "delete"):
            return
        if (name or "").startswith("connector:"):
            parts = name.split(":", 2)
            if len(parts) != 3 or not ok:
                log_event(log, "secret.late_result", op=op, name=name, ok=str(ok).lower())
                return
            _, cid, var_name = parts
            if op == "set":
                await self._finish_connector_secret(cid, var_name)
                log_event(log, "secret.late_result", op=op, name=name, ok="true")
            return
        if not SECRET_NAME.fullmatch(name or ""):
            return
        if not ok:
            log_event(log, "secret.late_result", op=op, name=name, ok="false")
            return
        await self.finish_secret_change(op, name)
        log_event(log, "secret.late_result", op=op, name=name, ok="true")

    # ---- 飞书、停、测试卡 ----

    async def begin_binding(self, principal, params: dict) -> dict:
        if not self.settings.get("channels.feishu.enabled"):
            raise RpcError(INVALID_PARAMS, "feishu disabled")
        binding = self.binding_getter()
        if binding is None:
            raise RpcError(INVALID_PARAMS, "feishu not started")
        return {"expires_at": _iso(await binding.begin())}

    async def stop(self, principal, params: dict) -> dict:
        report = await self.stop_all("client")
        return {"task_ids": list(getattr(report, "task_ids", None) or [])}

    async def card_test(self, principal, params: dict) -> dict:
        cid = await self.cards.create(None, "test", {"text_key": "card.test.prompt", "params": {}},
                                      [CardOption("a", label_key="card.test.option_a"),
                                       CardOption("b", label_key="card.test.option_b")])
        return {"card_id": cid}

    # ---- 阶段 1："复制我"、我的档案、首次导入、文件（附录 E 第 2 版） ----

    async def copyme_start(self, principal, params: dict) -> dict:
        copyme = self._need(self.copyme)
        self._not_quarantined()
        persona_id = params.get("persona_id")
        if persona_id is None:
            persona_id = DEFAULT_PERSONA
        else:
            if not isinstance(persona_id, str) or not persona_id:
                raise RpcError(INVALID_PARAMS, "persona_id must be a non-empty string")
            try:
                persona = PersonaStore(self.conn).get(persona_id)
            except PersonaError:
                raise RpcError(INVALID_PARAMS, "unknown persona") from None
            if persona.deleted:
                raise RpcError(INVALID_PARAMS, "unknown persona")
        await copyme.start("client", persona_id=persona_id)
        return {}

    async def copyme_end(self, principal, params: dict) -> dict:
        self._not_quarantined()
        await self._need(self.copyme).end("user")
        return {}

    # ---- 第 11 版：人格管理 ----

    def _persona_view(self, persona, first_id: str) -> dict:
        mem_count = self.conn.execute(
            "SELECT count(*) FROM memory_records WHERE persona_id=? "
            "AND status IN ('active','guess','disputed') AND type<>'habit'",
            (persona.id,),
        ).fetchone()[0]
        habit_count = self.conn.execute(
            "SELECT count(*) FROM habits h JOIN memory_records m ON m.id=h.record_id "
            "WHERE h.persona_id=? AND m.status='active'",
            (persona.id,),
        ).fetchone()[0]
        return {
            "id": persona.id,
            "name": persona.name,
            "about": persona.about,
            "position": persona.position,
            "share_work": persona.share_work,
            "is_me": persona.id == DEFAULT_PERSONA,
            "first": persona.id == first_id,
            "counts": {"memory": int(mem_count), "habits": int(habit_count)},
        }

    def _persona_list_payload(self) -> dict:
        ps = PersonaStore(self.conn)
        first = ps.first_id()
        return {"personas": [self._persona_view(p, first) for p in ps.list()]}

    async def persona_list(self, principal, params: dict) -> dict:
        return self._persona_list_payload()

    async def persona_create(self, principal, params: dict) -> dict:
        self._not_quarantined()
        name = _str(params, "name")
        about = params.get("about", "")
        if not isinstance(about, str):
            raise RpcError(INVALID_PARAMS, "bad_about")
        ps = PersonaStore(self.conn)
        try:
            created = ps.create(name, about)
        except PersonaError as e:
            raise RpcError(INVALID_PARAMS, e.code) from None
        await self.push("personas.changed", {})
        return self._persona_view(created, ps.first_id())

    async def persona_update(self, principal, params: dict) -> dict:
        self._not_quarantined()
        pid = _str(params, "id", allow_empty=False)
        name = params.get("name")
        if name is not None and not isinstance(name, str):
            raise RpcError(INVALID_PARAMS, "bad_name")
        about = params.get("about")
        if about is not None and not isinstance(about, str):
            raise RpcError(INVALID_PARAMS, "bad_about")
        share_work = params.get("share_work")
        if share_work is not None and not isinstance(share_work, bool):
            raise RpcError(INVALID_PARAMS, "share_work must be a boolean")
        ps = PersonaStore(self.conn)
        try:
            updated = ps.update(pid, name=name, about=about, share_work=share_work)
        except PersonaError as e:
            raise RpcError(INVALID_PARAMS, e.code) from None
        await self.push("personas.changed", {})
        if name is not None:
            await self.push("home.changed", {})
        return self._persona_view(updated, ps.first_id())

    async def persona_move(self, principal, params: dict) -> dict:
        self._not_quarantined()
        pid = _str(params, "id", allow_empty=False)
        delta = _int(params, "delta")
        if delta not in (-1, 1):
            raise RpcError(INVALID_PARAMS, "delta must be -1 or 1")
        ps = PersonaStore(self.conn)
        try:
            ps.move(pid, delta)
        except PersonaError as e:
            raise RpcError(INVALID_PARAMS, e.code) from None
        await self.push("personas.changed", {})
        return self._persona_list_payload()

    async def persona_delete(self, principal, params: dict) -> dict:
        self._not_quarantined()
        pid = _str(params, "id", allow_empty=False)
        ps = PersonaStore(self.conn)
        try:
            current = ps.get(pid)
            if current.deleted:
                raise PersonaError("deleted")
            if pid == DEFAULT_PERSONA or pid == ps.first_id():
                raise PersonaError("default")
        except PersonaError as e:
            raise RpcError(INVALID_PARAMS, e.code) from None
        if self.copyme is not None and self.copyme.active() and self.copyme.active_persona() == pid:
            await self.copyme.end("deleted")
        from megent.harness.calls import ToolCallLog
        from megent.materials.store import MaterialStore
        from megent.memory.store import MemoryStore
        from megent.notes.store import NoteStore
        from megent.personas_forget import forget_persona

        mem = self.memory if self.memory is not None else MemoryStore(self.conn)
        mats = self.materials if self.materials is not None else MaterialStore(self.conn, self.notifier.redactor)
        notes = self.notes if self.notes is not None else NoteStore(self.conn, self.notifier.redactor, ToolCallLog(self.conn))
        try:
            counts = forget_persona(self.conn, pid, mem, mats, notes)
        except PersonaError as e:
            raise RpcError(INVALID_PARAMS, e.code) from None
        await self.push("personas.changed", {})
        await self.push("home.changed", {})
        return {"deleted": counts}

    async def profile_export(self, principal, params: dict) -> dict:
        self._not_quarantined()
        return {"outgoing_id": await self._need(self.profile).export()}

    async def import_inventory(self, principal, params: dict) -> dict:
        pipeline = self._need(self.pipeline)
        self._not_quarantined()
        try:
            run_id, inv = pipeline.new_run()
        except ImportBusy as e:
            raise _busy(e) from None
        self._inventories[run_id] = inv
        out = inv.to_json(self.settings)
        out.pop("_full", None)
        out["run_id"] = run_id
        out["python"] = host_folders.python_path()
        return out

    def _inventory(self, run_id: str) -> Inventory:
        inv = self._inventories.get(run_id)
        if inv is not None:
            return inv
        r = self.conn.execute("SELECT inventory FROM import_runs WHERE id=?", (run_id,)).fetchone()
        if r is None:
            raise RpcError(INVALID_PARAMS, "unknown run")
        return Inventory.from_json(json.loads(r[0]))

    async def import_confirm(self, principal, params: dict) -> dict:
        pipeline = self._need(self.pipeline)
        self._not_quarantined()
        run_id = _str(params, "run_id", allow_empty=False)
        selected, mine = _int_list(params, "selected"), _int_list(params, "mine")
        names, excludes = _str_list(params, "names"), _str_list(params, "extra_excludes")
        raw_drawers = params.get("drawers")
        if not isinstance(raw_drawers, dict):
            raise RpcError(INVALID_PARAMS, "drawers must be an object")
        known = {s.no for s in self._inventory(run_id).sources}
        drawers: dict[int, str] = {}
        for k, v in raw_drawers.items():
            if not (isinstance(k, str) and k.isdigit()) or v not in ("work", "personal"):
                raise RpcError(INVALID_PARAMS, "drawers must map source numbers to bank or personal")
            drawers[int(k)] = v
        if not set(selected) | set(mine) | set(drawers) <= known:
            raise RpcError(INVALID_PARAMS, "source number not in this inventory")
        if not all(n.strip() and len(n) <= NAME_MAX_CHARS for n in names):
            raise RpcError(INVALID_PARAMS, f"names must be non-empty and at most {NAME_MAX_CHARS} characters")
        persona_id = params.get("persona_id")
        if persona_id is None:
            persona_id = DEFAULT_PERSONA
        else:
            if not isinstance(persona_id, str) or not persona_id:
                raise RpcError(INVALID_PARAMS, "persona_id must be a non-empty string")
            try:
                persona = PersonaStore(self.conn).get(persona_id)
            except PersonaError:
                raise RpcError(INVALID_PARAMS, "unknown persona") from None
            if persona.deleted:
                raise RpcError(INVALID_PARAMS, "unknown persona")
        paths = self.intake.paths if self.intake is not None else Paths.from_env()
        excludes = normalize_excludes(excludes, self._inventory(run_id).roots, paths.import_dir, Path.home())
        sel = Selection(selected=selected, mine=mine, drawers=drawers, names=names, extra_excludes=excludes)
        try:
            try:
                await pipeline.confirm(run_id, sel, persona_id=persona_id)
            except TypeError:
                await pipeline.confirm(run_id, sel)
        except ImportBusy as e:
            raise _busy(e) from None
        except KeyError:
            raise RpcError(INVALID_PARAMS, "unknown run") from None
        except InvalidSetting as e:          # 名字合起来超过 profile.names 的上限
            raise RpcError(INVALID_PARAMS, str(e)) from None
        return {}

    async def import_set_folders(self, principal, params: dict) -> dict:
        """导入页"要读的文件夹"整张表一起存；有问题就一个不改，把问题列回去。存好以后客户端重新盘点。"""
        self._not_quarantined()
        raw = _str_list(params, "paths")
        if not all(x.startswith("/") or x.startswith("~/") for x in raw):
            raise RpcError(INVALID_PARAMS, "paths must be absolute")
        paths = self.intake.paths if self.intake is not None else Paths.from_env()
        cleaned, problems = host_folders.validate_import(raw, paths, Path.home())
        if problems:
            return {"ok": False, "problems": [
                {"key": p["key"], "params": p["params"], "text": t(p["key"], **p["params"])} for p in problems]}
        self.settings.set("import.folders", list(dict.fromkeys(cleaned)))
        await self.push("settings.changed", {})
        return {"ok": True}

    async def import_findings(self, principal, params: dict) -> list[dict]:
        self._not_quarantined()
        return self._need(self.pipeline).findings(_str(params, "run_id", allow_empty=False))

    async def file_path(self, principal, params: dict) -> dict:
        self._not_quarantined()
        oid = params.get("outgoing_id")
        if not isinstance(oid, int) or isinstance(oid, bool):
            raise RpcError(INVALID_PARAMS, "outgoing_id must be an integer")
        r = self.conn.execute("SELECT kind, body FROM outgoing WHERE id=?", (oid,)).fetchone()
        path = json.loads(r[1]).get("path") if r is not None and r[0] == str(OutgoingKind.FILE) else None
        if (not isinstance(path, str) or not Path(path).is_file()
                or self.conn.execute("SELECT 1 FROM forgotten_exports WHERE path=?", (path,)).fetchone()):
            raise RpcError(INVALID_PARAMS, "no such file")
        return {"path": path}

    # ---- 阶段 2：任务详情、控制、笔记、定时任务、对话列表（附录 E.2 第 3 版） ----

    def _task_or_error(self, params: dict):
        task_id = _str(params, "task_id", allow_empty=False)
        try:
            return self.tasks.get(task_id)
        except KeyError:
            raise RpcError(INVALID_PARAMS, "unknown task") from None

    async def task_get(self, principal, params: dict) -> dict:
        self._not_quarantined()
        task = self._task_or_error(params)
        sched_text = None
        if task.schedule_id:
            r = self.conn.execute("SELECT text FROM schedules WHERE id=?", (task.schedule_id,)).fetchone()
            if r and r[0]:
                sched_text = r[0]
        words: list[str] = []
        for ch, raw in self.conn.execute(
            "SELECT channel, content FROM entries WHERE session_id=? AND kind=? AND deleted=0 ORDER BY id",
            (task.session_id, EntryKind.USER_MESSAGE.value),
        ).fetchall():
            text = json.loads(raw).get("text", "")
            words.append(sched_text if ch == "schedule" and sched_text is not None else text)
        plan_obj = self.plans.get(task.id) if self.plans is not None else None
        plan = {"version": plan_obj.version, "steps": plan_obj.steps} if plan_obj is not None else None
        steps = [
            {"id": r[0], "tool": r[1], "outcome": r[2], "at": r[3]}
            for r in self.conn.execute(
                "SELECT id, tool, outcome, ended_at FROM tool_calls WHERE task_id=? AND outcome != 'running' ORDER BY id",
                (task.id,),
            ).fetchall()
        ]
        messages = []
        for r in self.conn.execute(
            "SELECT id, task_id, kind, body, created_at FROM outgoing WHERE task_id=? AND kind != 'card_update' ORDER BY id",
            (task.id,),
        ).fetchall():
            item = outgoing_item(
                {"id": r[0], "task_id": r[1], "kind": r[2], "body": json.loads(r[3]), "created_at": r[4]},
                self.cards.client_view,
            )
            if item is not None:
                messages.append(with_conversation(self.conn, item))
        drow = self.conn.execute(
            "SELECT verified, unverified, not_done, files, nothing_to_do FROM deliveries WHERE task_id=?",
            (task.id,),
        ).fetchone()
        delivery = None
        if drow is not None:
            raw_files = json.loads(drow[3])
            filenames = [
                (f.get("name") or Path(f["path"]).name) if isinstance(f, dict) else str(f)
                for f in raw_files
            ]
            delivery = {
                "verified": json.loads(drow[0]),
                "unverified": json.loads(drow[1]),
                "not_done": json.loads(drow[2]),
                "files": filenames,
                "nothing_to_do": drow[4],
            }
        installs = [
            {"source": r[0], "spec": r[1], "reason": r[2]}
            for r in self.conn.execute(
                "SELECT source, spec, reason FROM task_installs WHERE task_id=? AND ok=1 ORDER BY id",
                (task.id,),
            ).fetchall()
        ]
        can_undo = False
        if self.snapshots is not None:
            try:
                can_undo = bool(self.snapshots.can_undo(task.id))
            except OSError:
                can_undo = False
        ps = PersonaStore(self.conn)
        return {
            "task_id": task.id,
            "title": ps.display_title(task.persona_id, task.title),
            "state": task.state.value,
            "state_text": t(f"task.status.{task.state.value}"),
            "run_seconds": max(0, self.tasks.run_seconds(task.id)),
            "drawer": str(task.drawer),
            "origin": str(task.origin),
            "mode": task.mode,
            "thinking": task.thinking,
            "effort": task.effort,
            "memory_search": task.memory_search,
            "chosen_model": (f"{task.chosen_provider}/{task.chosen_model}"
                             if task.chosen_provider and task.chosen_model else None),
            "words": words,
            "plan": plan,
            "steps": steps,
            "messages": messages,
            "delivery": delivery,
            "installs": installs,
            "can_undo": can_undo,
        }

    async def task_pause(self, principal, params: dict) -> dict:
        self._not_quarantined()
        task = self._task_or_error(params)
        if self.pause is None:
            return {"ok": False}
        ok = bool(await self.pause.pause_task(task.id))
        if ok:
            await self.push("home.changed", {})
        return {"ok": ok}

    async def task_resume(self, principal, params: dict) -> dict:
        self._not_quarantined()
        task = self._task_or_error(params)
        if self.pause is None:
            return {"ok": False}
        ok = bool(await self.pause.continue_task(task.id))
        if ok:
            await self.push("home.changed", {})
        return {"ok": ok}

    async def task_stop(self, principal, params: dict) -> dict:
        self._not_quarantined()
        task = self._task_or_error(params)
        if self.stop_task is None:
            return {"ok": False}
        report = await self.stop_task(task.id, "client")
        ok = bool(report.task_ids) or getattr(report, "voided_actions", 0) > 0
        if ok:
            await self.push("home.changed", {})
        return {"ok": ok}

    async def task_undo(self, principal, params: dict) -> dict:
        self._not_quarantined()
        task = self._task_or_error(params)
        redo = params.get("redo", False)
        if not isinstance(redo, bool):
            raise RpcError(INVALID_PARAMS, "redo must be a boolean")
        if self.snapshots is None:
            return {"ok": False, "reason_key": None}
        if task.state is TaskState.RUNNING:
            return {"ok": False, "reason_key": "undo.running"}
        if self.tasks.has_open_run(task.id) or task.id in self.snapshots.restoring:
            return {"ok": False, "reason_key": "undo.finishing"}
        self.snapshots.restoring.add(task.id)
        try:
            ok = self.snapshots.redo(task.id) if redo else self.snapshots.undo(task.id)
        finally:
            self.snapshots.restoring.discard(task.id)
        if not ok:
            return {"ok": False, "reason_key": "undo.nothing"}
        return {"ok": True, "reason_key": None}

    async def pause_all(self, principal, params: dict) -> dict:
        self._not_quarantined()
        if self.pause is None:
            return {"ok": False, "reason_key": None}
        await self.pause.pause_all()
        await self.push("home.changed", {})
        return {"ok": True, "reason_key": None}

    async def continue_all(self, principal, params: dict) -> dict:
        self._not_quarantined()
        if self.pause is None:
            return {"ok": False, "reason_key": None}
        key = await self.pause.continue_all()
        ok = key == "task.continued.all"
        if ok:
            await self.push("home.changed", {})
        return {"ok": ok, "reason_key": key}

    async def notes_list(self, principal, params: dict) -> dict:
        self._not_quarantined()
        drawer = params.get("drawer")
        if drawer is not None and drawer not in ("work", "personal"):
            raise RpcError(INVALID_PARAMS, "drawer must be bank, personal, or null")
        if self.notes is None:
            return {"notes": []}
        return {"notes": [_note_row(n) for n in self.notes.list(drawer)]}

    async def notes_create(self, principal, params: dict) -> dict:
        self._not_quarantined()
        drawer = _str(params, "drawer", allow_empty=False)
        topic = _str(params, "topic")
        content = _str(params, "content")
        if self.notes is None:
            return {"ok": False, "reason_key": "notes.err.unavailable"}
        try:
            note = self.notes.user_write(drawer, topic, content)
        except UserNoteRefused as exc:
            return {"ok": False, "reason_key": f"notes.err.{exc.code}"}
        await self._announce_skill_guard()
        return {"ok": True, "note": _note_row(note)}

    async def notes_update(self, principal, params: dict) -> dict:
        self._not_quarantined()
        note_id = _str(params, "note_id", allow_empty=False)
        topic = _str(params, "topic")
        content = _str(params, "content")
        base_version = _int(params, "base_version")
        if self.notes is None:
            return {"ok": False, "reason_key": "notes.err.unavailable"}
        try:
            note = self.notes.user_update(note_id, topic, content, base_version)
        except UserNoteRefused as exc:
            return {"ok": False, "reason_key": f"notes.err.{exc.code}"}
        await self._announce_skill_guard()
        return {"ok": True, "note": _note_row(note)}

    async def notes_void(self, principal, params: dict) -> dict:
        self._not_quarantined()
        note_id = _str(params, "note_id", allow_empty=False)
        if self.notes is None:
            return {"ok": False}
        try:
            self.notes.void(note_id)
            await self._announce_skill_guard()
        except NoteRefused:
            return {"ok": False}
        return {"ok": True}

    async def notes_delete(self, principal, params: dict) -> dict:
        self._not_quarantined()
        note_id = _str(params, "note_id", allow_empty=False)
        if self.notes is None:
            return {"ok": False}
        try:
            if self.notes.get(note_id).status == "deleted":
                return {"ok": False}
        except KeyError:
            return {"ok": False}
        self.notes.delete(note_id)
        await self._announce_skill_guard()
        return {"ok": True}

    async def notes_restore(self, principal, params: dict) -> dict:
        self._not_quarantined()
        note_id = _str(params, "note_id", allow_empty=False)
        base_version = _int(params, "base_version")
        if self.notes is None:
            return {"ok": False, "reason_key": "notes.err.unavailable"}
        try:
            note = self.notes.user_restore(note_id, base_version)
        except UserNoteRefused as exc:
            return {"ok": False, "reason_key": f"notes.err.{exc.code}"}
        await self._announce_skill_guard()
        return {"ok": True, "note": _note_row(note)}

    async def schedules_list(self, principal, params: dict) -> dict:
        self._not_quarantined()
        if self.schedules is None:
            return {"schedules": []}
        if "schedule_id" in params:
            sid = _str(params, "schedule_id", allow_empty=False)
            schedule = self.schedules.get(sid)
            rows = ([schedule] if schedule is not None and schedule["status"] in CONVERSATION_SCHEDULE_STATUSES
                    else [])
        else:
            rows = self.schedules.list_active()
        out = []
        for row in rows:
            try:
                when = schedule_rules.describe(row["rule"]) if row["rule"] else ""
            except (KeyError, ValueError, TypeError):
                when = ""
            if row["est_run"] is not None:
                est = Budget._money(row["est_run"], row["est_currency"] or "CNY")
                if row["est_estimated"]:
                    est += t("budget.estimated")
            else:
                est = ""
            out.append({
                "id": row["id"],
                "text": row["text"],
                "when": when,
                "drawer": row["drawer"],
                "kind": row["kind"],
                "status": row["status"],
                "next_due_at": row["next_due_at"],
                "est": est,
            })
        return {"schedules": out}

    async def schedules_pause(self, principal, params: dict) -> dict:
        self._not_quarantined()
        sid = _str(params, "schedule_id", allow_empty=False)
        if self.schedules is None:
            return {"ok": False}
        row = self.schedules.get(sid)
        if row is None or row["status"] != "active":
            return {"ok": False}
        with transaction(self.conn):
            self.schedules.pause(sid)
        await self.push("home.changed", {})
        return {"ok": True}

    async def schedules_resume(self, principal, params: dict) -> dict:
        self._not_quarantined()
        sid = _str(params, "schedule_id", allow_empty=False)
        if self.schedules is None:
            return {"ok": False}
        row = self.schedules.get(sid)
        if row is None or row["status"] != "paused":
            return {"ok": False}
        status = self.schedules.resume(sid)
        await self.push("home.changed", {})
        return {"ok": status == "active"}

    async def schedules_delete(self, principal, params: dict) -> dict:
        self._not_quarantined()
        sid = _str(params, "schedule_id", allow_empty=False)
        if self.schedules is None:
            return {"ok": False}
        row = self.schedules.get(sid)
        if row is None or row["status"] not in ("active", "paused"):    # 和"删掉第 N 个定时任务"一样
            return {"ok": False}
        await self.schedules.delete(sid)
        await self.push("home.changed", {})
        return {"ok": True}

    async def conv_list(self, principal, params: dict) -> dict:
        self._not_quarantined()
        return {"conversations": self.conversations.list()}

    async def conv_delete(self, principal, params: dict) -> dict:
        """从列表里删掉一个或几个会话（归档，数据都在）。里面还在做的事先停下。"""
        self._not_quarantined()
        ids = _str_list(params, "conv_ids")
        if not ids or len(ids) > 500:
            raise RpcError(INVALID_PARAMS, "conv_ids must list 1..500 conversations")
        try:
            rows, running = self.conversations.deletable(list(dict.fromkeys(ids)))
        except ValueError as e:
            return {"ok": False, "reason_key": str(e)}
        stopped = 0
        for tid in running:
            if self.stop_task is not None:
                report = await self.stop_task(tid, "client")
                stopped += len(report.task_ids)
        self.conversations.hide(rows)
        await self.push("home.changed", {})
        return {"ok": True, "deleted": len(rows), "stopped": stopped}

    async def conv_deleted(self, principal, params: dict) -> dict:
        self._not_quarantined()
        return {"conversations": self.conversations.deleted()}

    async def conv_restore(self, principal, params: dict) -> dict:
        self._not_quarantined()
        ok = self.conversations.restore(_str(params, "conv_id", allow_empty=False))
        if ok:
            await self.push("home.changed", {})
        return {"ok": ok}

    async def storage_usage(self, principal, params: dict) -> dict:
        from megent import storage
        paths = self._need(self._paths)
        groups = self.conversations.groups()
        hidden = set(self.conversations.hidden_ids())
        cleanable = storage.cleanable_tasks(self.conn, paths, groups, hidden)
        return {"usage": await asyncio.to_thread(storage.usage, paths), "cleanable_tasks": len(cleanable),
                "clean_days": storage.STORAGE_CLEAN_DAYS, "backup_keep": storage.BACKUP_KEEP}

    async def storage_clean(self, principal, params: dict) -> dict:
        self._not_quarantined()
        from megent import storage
        paths = self._need(self._paths)
        groups = self.conversations.groups()
        hidden = set(self.conversations.hidden_ids())
        task_ids = storage.cleanable_tasks(self.conn, paths, groups, hidden)
        result = await asyncio.to_thread(storage.clean, paths, task_ids)
        log_event(log, "storage.cleaned", **result)
        return result


    async def _prompts_changed(self):
        rollouts = self._need(self.rollouts)
        ids = rollouts.supersede_stale()
        await self.cards.announce_void(ids)
        self.recheck()
        await self.push("prompts.changed", {})

    def _prompt_id(self, params):
        self._need(self.prompts)
        item_id = _str(params, "item_id", allow_empty=False)
        try:
            catalog.item(item_id)
        except KeyError:
            raise RpcError(INVALID_PARAMS, "unknown item") from None
        return item_id

    async def prompts_list(self, principal, params):
        return prompt_list(self.conn, self._need(self.prompts))

    async def prompts_get(self, principal, params):
        item_id = self._prompt_id(params)
        version = _str(params, "version") if "version" in params else None
        try:
            return prompt_detail(self.prompts, item_id, version)
        except KeyError:
            raise RpcError(INVALID_PARAMS, "unknown version") from None

    async def prompts_save(self, principal, params):
        item_id = self._prompt_id(params)
        base = _str(params, "base_version", allow_empty=False)
        parts = params.get("parts")
        if not isinstance(parts, dict) or not all(isinstance(k, str) and isinstance(v, str) for k, v in parts.items()):
            raise RpcError(INVALID_PARAMS, "parts must contain strings")
        try:
            version = self.prompts.save(item_id, parts, base)
        except SaveConflict:
            return {"ok": False, "reason_key": "prompts.conflict"}
        except BadParts as e:
            return {"ok": False, "errors": [{**asdict(error), "missing": list(error.missing), "extra": list(error.extra)} for error in e.errors]}
        except ValueError:
            raise RpcError(INVALID_PARAMS, "invalid parts") from None
        await self._prompts_changed()
        return {"ok": True, "version": version}

    async def prompts_use(self, principal, params):
        item_id = self._prompt_id(params)
        version = _str(params, "version", allow_empty=False)
        try:
            version = self.prompts.use(item_id, version)
        except KeyError:
            raise RpcError(INVALID_PARAMS, "unknown version") from None
        await self._prompts_changed()
        return {"ok": True, "version": version}

    async def prompts_set_use(self, principal, params):
        self._need(self.prompts)
        self._not_quarantined()
        version = _str(params, "version", allow_empty=False)
        try:
            self.prompts.set_latest(version)
        except KeyError:
            raise RpcError(INVALID_PARAMS, "unknown version") from None
        await self._prompts_changed()
        return {"ok": True}

    async def prompts_discard(self, principal, params):
        self._need(self.prompts)
        self._not_quarantined()
        ok = self._need(self.rollouts).discard_pending()
        if ok:
            await self._prompts_changed()
        return {"ok": ok}

    async def prompts_retest(self, principal, params):
        self._need(self.prompts)
        self._not_quarantined()
        ok = self._need(self.rollouts).retest()
        if ok:
            await self._prompts_changed()
        return {"ok": ok}

    # ---- 本机文件夹（阶段 2.5） ----

    async def folders_list(self, principal, params: dict) -> dict:
        py = host_folders.python_path()
        user_home = Path.home()
        items = []
        for raw in self.settings.get("files.folders") or ():
            raw_path = str(raw.get("path") or "")
            drawer = Drawer.parse(str(raw.get("drawer") or "")).value
            access = str(raw.get("access") or "read")
            prob = host_folders.readable(expand(raw_path, user_home)) if raw_path else "missing"
            items.append({
                "path": raw_path,
                "drawer": drawer,
                "access": access,
                "problem": prob,
                "python": py,
            })
        return {"items": items}

    async def folders_set(self, principal, params: dict) -> dict:
        raw_items = params.get("items")
        if not isinstance(raw_items, list):
            raise RpcError(INVALID_PARAMS, "items must be a list")
        cleaned: list[dict] = []
        for raw in raw_items:
            if not isinstance(raw, dict):
                raise RpcError(INVALID_PARAMS, "each folder item must be a dict")
            path = raw.get("path")
            drawer_raw = raw.get("drawer")
            access = raw.get("access")
            if not isinstance(path, str) or not path:
                raise RpcError(INVALID_PARAMS, "folder path must be a non-empty string")
            if not isinstance(drawer_raw, str):
                raise RpcError(INVALID_PARAMS, "folder drawer must be a string")
            try:
                drawer = Drawer.parse(drawer_raw)
            except ValueError:
                raise RpcError(INVALID_PARAMS, f"invalid drawer: {drawer_raw!r}") from None
            if drawer not in TASK_DRAWERS:
                raise RpcError(INVALID_PARAMS, f"invalid drawer: {drawer_raw!r}")
            if access not in ("read", "write"):
                raise RpcError(INVALID_PARAMS, f"invalid access: {access!r}")
            cleaned.append({"path": path, "drawer": drawer.value, "access": access})

        paths = self.intake.paths if self.intake is not None else Paths.from_env()
        problems = host_folders.validate(cleaned, paths, Path.home())
        if problems:
            return {
                "ok": False,
                "problems": [
                    {"key": p["key"], "params": p["params"], "text": t(p["key"], **p["params"])}
                    for p in problems
                ],
            }
        self.settings.set("files.folders", cleaned)
        self.recheck()
        await self.push("settings.changed", {})
        return {"ok": True}

    async def folders_check(self, principal, params: dict) -> dict:
        raw_path = _str(params, "path", allow_empty=False)
        return {"problem": host_folders.readable(expand(raw_path, Path.home()))}

    # ---- 阶段 3：账本详情、写回撤销、放手、连接器、每周汇总（附录 E，第 6 版） ----

    async def _finish_connector_secret(self, cid: str, var_name: str) -> str | None:
        self.settings.mark_secret(f"connector:{cid}:{var_name}")
        with transaction(self.conn):
            row = self.conn.execute("SELECT env FROM connectors WHERE id=?", (cid,)).fetchone()
            if row is not None:
                env_list = json.loads(row[0] or "[]")
                updated = [
                    ({**v, "filled": True} if isinstance(v, dict) and v.get("name") == var_name else v)
                    for v in env_list
                ]
                self.conn.execute(
                    "UPDATE connectors SET env=? WHERE id=?",
                    (json.dumps(updated, ensure_ascii=False), cid),
                )
        auth_card = None
        if self.connector_cards is not None:
            auth_card = await self.connector_cards.secret_saved(cid)
        self.recheck()
        await self.push("home.changed", {})
        await self.push("settings.changed", {})
        return auth_card

    async def action_detail(self, principal, params: dict) -> dict:
        self._not_quarantined()
        lv = self._need(self.ledger_view)
        aid = _int(params, "action_id")
        try:
            return lv.detail(aid)
        except KeyError:
            raise RpcError(INVALID_PARAMS, "unknown action") from None

    async def ledger_list(self, principal, params: dict) -> dict:
        self._not_quarantined()
        lv = self._need(self.ledger_view)
        since = _iso(time.time() - 30 * 86400) if params.get("since") is None else _str(params, "since", False)
        drawer = _drawer_opt(params)
        raw_limit = params.get("limit", 100)
        if not isinstance(raw_limit, int) or isinstance(raw_limit, bool) or not 1 <= raw_limit <= 500:
            raise RpcError(INVALID_PARAMS, "limit must be 1..500")
        return {"items": lv.list(since, drawer, limit=raw_limit)}

    async def writeback_undo_rpc(self, principal, params: dict) -> dict:
        self._not_quarantined()
        aid = _int(params, "action_id")
        paths = self._need(self._paths)
        try:
            return writeback_undo(self.conn, paths, aid)
        except (KeyError, ValueError) as exc:
            raise RpcError(INVALID_PARAMS, str(exc)) from None

    async def letgo_list(self, principal, params: dict) -> dict:
        self._not_quarantined()
        lg = self._need(self.letgo)
        drawer = _drawer_opt(params)
        rows = [r for r in lg.list(drawer=drawer) if r["status"] == "active"]
        return {
            "items": [
                {
                    "id": r["id"],
                    "drawer": r["drawer"],
                    "scene": r["scene"],
                    "status": r["status"],
                    "decided_at": r["decided_at"],
                }
                for r in rows
            ]
        }

    async def letgo_revoke(self, principal, params: dict) -> dict:
        self._not_quarantined()
        lg = self._need(self.letgo)
        lg_id = _str(params, "id", allow_empty=False)
        ok = bool(lg.revoke(lg_id))
        if ok:
            await self.push("home.changed", {})
        return {"ok": ok}

    async def connectors_list(self, principal, params: dict) -> dict:
        self._not_quarantined()
        store = self._need(self.connectors)
        drawer = _drawer_opt(params)
        host = getattr(self.connector_admin, "_host", None) if self.connector_admin is not None else None
        items: list[dict[str, Any]] = []
        for c in store.all_non_removed(drawer=drawer):
            env_list = json.loads(c.get("env") or "[]")
            secrets_view = [
                {
                    "name": str(v["name"]),
                    "description": str(v.get("description") or ""),
                    "required": bool(v.get("required")),
                    "filled": bool(v.get("filled")),
                }
                for v in env_list
                if isinstance(v, dict) and v.get("name")
            ]
            raw_headers = c.get("headers")
            hdr_list = json.loads(raw_headers) if isinstance(raw_headers, str) and raw_headers else (raw_headers if isinstance(raw_headers, list) else [])
            headers_view = [
                {
                    "name": str(h["name"]),
                    "required": bool(h.get("required", True)),
                    "filled": bool(h.get("filled")),
                }
                for h in hdr_list
                if isinstance(h, dict) and h.get("name")
            ]
            funcs_view = [
                {
                    "name": f["name"],
                    "description": f["description"],
                    "suggested_tier": int(f["suggested_tier"]),
                    "tier": int(f["tier"]) if f["tier"] is not None else None,
                    "floor": int(floor_tier(f["name"], f["description"])),
                    "enabled": bool(f.get("enabled", True)),
                    "payment": bool(is_payment(f["name"], f["description"])),
                }
                for f in store.functions(c["id"])
            ]
            paste_raw = c.get("paste_view")
            paste_view = json.loads(paste_raw) if isinstance(paste_raw, str) and paste_raw else paste_raw
            is_running = bool(host.is_running(c["id"])) if (host is not None and hasattr(host, "is_running")) else False
            items.append({
                "id": c["id"],
                "title": c["title"],
                "name": c["name"],
                "source": c["source"],
                "package": c["package"],
                "version": c["version"],
                "drawer": c["drawer"],
                "status": c["status"],
                "secrets": secrets_view,
                "functions": funcs_view,
                "kind": c.get("kind") or "local",
                "added_by": c.get("added_by") or "agent",
                "task_id": c.get("installed_by_task"),
                "origin": c.get("origin") or "registry",
                "url": c.get("url"),
                "auth": c.get("auth") or "none",
                "enabled": bool(c.get("enabled", 1)),
                "own_enabled": bool(c.get("own_enabled", c.get("enabled", 1))),
                "plugins": [{"id": pid, "name": name} for pid, name in self.conn.execute(
                    "SELECT p.id, p.name FROM plugin_connectors pc JOIN plugins p ON p.id=pc.plugin_id WHERE pc.connector_id=?",
                    (c["id"],),
                ).fetchall()],
                "state": display_state(c, missing_secrets(c)),
                "running": is_running,
                "last_called_at": c.get("last_called_at"),
                "last_error": c.get("last_error"),
                "paste_view": paste_view,
                "headers": headers_view,
                "unofficial": (c.get("origin") or "registry") != "registry",
            })
        return {"items": items}

    async def connectors_set_secret(self, principal, params: dict) -> dict:
        self._not_quarantined()
        store = self._need(self.connectors)
        cid = _str(params, "id", allow_empty=False)
        name = _str(params, "name", allow_empty=False)
        value = _str(params, "value", allow_empty=False)
        try:
            row = store.get(cid)
        except KeyError:
            raise RpcError(INVALID_PARAMS, "unknown connector") from None
        if row["status"] == "removed":
            raise RpcError(INVALID_PARAMS, "connector removed")
        env_list = json.loads(row.get("env") or "[]")
        raw_headers = row.get("headers")
        hdr_list = json.loads(raw_headers) if isinstance(raw_headers, str) and raw_headers else (raw_headers if isinstance(raw_headers, list) else [])
        in_env = any(isinstance(v, dict) and v.get("name") == name for v in env_list)
        in_hdr = any(isinstance(h, dict) and h.get("name") == name for h in hdr_list)
        if not in_env and in_hdr and self.connector_admin is not None:
            self.known.add(value)
            await self.connector_admin.set_header(cid, name, value)
            self.recheck()
            await self.push("home.changed", {})
            await self.push("settings.changed", {})
            return {"ok": True, "authorize_card": None}
        if not in_env:
            raise RpcError(INVALID_PARAMS, "unknown secret variable")
        self.known.add(value)
        await self._keychain("set", f"connector:{cid}:{name}", value)
        auth_card = await self._finish_connector_secret(cid, name)
        return {"ok": True, "authorize_card": auth_card}

    async def connectors_set_tier(self, principal, params: dict) -> dict:
        self._not_quarantined()
        store = self._need(self.connectors)
        cid = _str(params, "id", allow_empty=False)
        function = _str(params, "function", allow_empty=False)
        tier = _int(params, "tier")
        try:
            row = store.get(cid)
        except KeyError:
            raise RpcError(INVALID_PARAMS, "unknown connector") from None
        if row["status"] == "removed":
            raise RpcError(INVALID_PARAMS, "connector removed")
        try:
            if self.connector_admin is not None:
                await self.connector_admin.set_tier(cid, function, tier)
            else:
                cc = self._need(self.connector_cards)
                await cc.set_tier(cid, function, tier)
        except (KeyError, ValueError) as exc:
            raise RpcError(INVALID_PARAMS, str(exc)) from None
        await self.push("home.changed", {})
        return {"ok": True}

    async def connectors_remove(self, principal, params: dict) -> dict:
        self._not_quarantined()
        store = self._need(self.connectors)
        cid = _str(params, "id", allow_empty=False)
        try:
            row = store.get(cid)
        except KeyError:
            return {"ok": False}
        if row["status"] == "removed":
            return {"ok": False}
        if self.plugin_admin is not None:
            with transaction(self.conn):
                self.plugin_admin.note_connector_removed_in_txn(cid)
        if self.connector_admin is not None:
            await self.connector_admin.remove(cid)
        elif self.installer is not None:
            await self.installer.remove(cid)
        elif self.connector_cards is not None and getattr(self.connector_cards, "_on_remove", None) is not None:
            await self.connector_cards._on_remove(cid)
        else:
            for var in json.loads(row.get("env") or "[]"):
                vname = str(var.get("name") or "") if isinstance(var, dict) else ""
                if not vname:
                    continue
                skey = f"connector:{cid}:{vname}"
                if self.keychain is not None:
                    await self._keychain("delete", skey)
                self.settings.unmark_secret(skey)
            voided_cids: list[str] = []
            with transaction(self.conn):
                store.set_status_in_txn(cid, "removed")
                ap_rows = self.conn.execute(
                    "SELECT ap.id, ap.card_id, ap.action_id FROM approvals ap"
                    " JOIN actions a ON a.id = ap.action_id"
                    " WHERE a.kind='connector_call' AND a.account=? AND ap.status IN ('pending', 'approved')",
                    (cid,),
                ).fetchall()
                if self.approvals is not None:
                    for apid, _, _ in ap_rows:
                        voided_cids.extend(self.approvals.void_in_txn(int(apid), "connector_removed"))
                conn_cards = [
                    r[0]
                    for r in self.conn.execute(
                        "SELECT id FROM cards WHERE kind IN ('connector_installed', 'connector_authorize')"
                        " AND status='open' AND json_extract(data, '$.connector_id')=?",
                        (cid,),
                    ).fetchall()
                ]
                voided_cids = list(dict.fromkeys([*voided_cids, *conn_cards]))
                if voided_cids:
                    voided_cids = self.cards.void_ids_in_txn(voided_cids)
                if self.approvals is not None:
                    self.approvals.bump_epoch_in_txn()
            if voided_cids:
                await self.cards.announce_void(voided_cids)
        self.recheck()
        await self.push("home.changed", {})
        return {"ok": True}

    async def connectors_events(self, principal, params: dict) -> dict:
        self._not_quarantined()
        admin = self._need(self.connector_admin)
        cid = _str(params, "id", allow_empty=False)
        return {"items": admin.events(cid)}

    async def connectors_registry_search(self, principal, params: dict) -> dict:
        self._not_quarantined()
        reg = self._need(self.registry)
        query = _str(params, "query", allow_empty=True)
        entries = await reg.search(query)
        return {
            "items": [
                {
                    "name": e.name,
                    "title": e.title,
                    "description": e.description,
                    "version": e.version,
                    "source": e.source,
                    "package": e.package,
                    "remote_url": e.remote_url,
                }
                for e in entries
            ]
        }

    async def connectors_add_registry(self, principal, params: dict) -> dict:
        self._not_quarantined()
        admin = self._need(self.connector_admin)
        name = _str(params, "name", allow_empty=False)
        version = params.get("version")
        if version is not None and not isinstance(version, str):
            raise RpcError(INVALID_PARAMS, "version must be string or null")
        drawer = _drawer_opt(params)
        if drawer is None:
            raise RpcError(INVALID_PARAMS, "drawer is required")
        try:
            row = await admin.add_from_registry(name, version, drawer=drawer)
        except (KeyError, ValueError) as exc:
            raise RpcError(INVALID_PARAMS, str(exc)) from None
        await self.push("home.changed", {})
        return {"id": row["id"]}

    async def connectors_paste_parse(self, principal, params: dict) -> dict:
        self._not_quarantined()
        text = _str(params, "text", allow_empty=False)
        try:
            items = parse_paste(text)
        except ValueError as exc:
            raise RpcError(INVALID_PARAMS, str(exc)) from None
        fetch = self.fetch or getattr(self.connector_admin, "_fetch", None)
        if fetch is not None:
            await resolve_versions(items, fetch)
        pid = self.pastes.put(items)
        return {"paste_id": pid, "items": [it.view() for it in items]}

    async def connectors_paste_add(self, principal, params: dict) -> dict:
        self._not_quarantined()
        admin = self._need(self.connector_admin)
        pid = _str(params, "paste_id", allow_empty=False)
        idx = _int(params, "index")
        drawer = _drawer_opt(params)
        if drawer is None:
            raise RpcError(INVALID_PARAMS, "drawer is required")
        mark_args = _int_list(params, "mark_args") if "mark_args" in params and params["mark_args"] is not None else []
        unmark = _str_list(params, "unmark") if "unmark" in params and params["unmark"] is not None else []
        try:
            items = self.pastes.get(pid)
        except KeyError:
            raise RpcError(INVALID_PARAMS, "paste expired or unknown") from None
        if not (0 <= idx < len(items)):
            raise RpcError(INVALID_PARAMS, "index out of range")
        item = items[idx]
        if item.refused is not None:
            raise RpcError(INVALID_PARAMS, f"refused: {item.refused[0]}")
        try:
            row = await admin.add_pasted(item, drawer=drawer, mark_args=mark_args, unmark=unmark)
        except ValueError as exc:
            raise RpcError(INVALID_PARAMS, str(exc)) from None
        await self.push("home.changed", {})
        return {"id": row["id"]}

    async def connectors_remote_add(self, principal, params: dict) -> dict:
        self._not_quarantined()
        admin = self._need(self.connector_admin)
        url = _str(params, "url", allow_empty=False)
        name = params.get("name")
        if name is not None and not isinstance(name, str):
            raise RpcError(INVALID_PARAMS, "name must be string or null")
        drawer = _drawer_opt(params)
        if drawer is None:
            raise RpcError(INVALID_PARAMS, "drawer is required")
        try:
            row = await admin.add_remote(url, drawer=drawer, by="user", name=name)
        except ValueError as exc:
            raise RpcError(INVALID_PARAMS, str(exc)) from None
        await self.push("home.changed", {})
        return {"id": row["id"], "state": display_state(row, missing_secrets(row))}

    async def connectors_reprobe(self, principal, params: dict) -> dict:
        self._not_quarantined()
        admin = self._need(self.connector_admin)
        cid = _str(params, "id", allow_empty=False)
        try:
            row = await admin.reprobe(cid)
        except KeyError:
            raise RpcError(INVALID_PARAMS, "unknown connector") from None
        await self.push("home.changed", {})
        return {"state": display_state(row, missing_secrets(row))}

    async def connectors_confirm_tiers(self, principal, params: dict) -> dict:
        self._not_quarantined()
        admin = self._need(self.connector_admin)
        cid = _str(params, "id", allow_empty=False)
        raw_tiers = params.get("tiers")
        if not isinstance(raw_tiers, dict):
            raise RpcError(INVALID_PARAMS, "tiers must be an object")
        tiers: dict[str, int] = {}
        for k, v in raw_tiers.items():
            if not isinstance(k, str) or not isinstance(v, int) or isinstance(v, bool):
                raise RpcError(INVALID_PARAMS, "tiers values must be integers")
            tiers[k] = v
        try:
            await admin.confirm_tiers(cid, tiers)
        except (KeyError, ValueError) as exc:
            raise RpcError(INVALID_PARAMS, str(exc)) from None
        return {"ok": True}

    async def connectors_set_enabled(self, principal, params: dict) -> dict:
        self._not_quarantined()
        admin = self._need(self.connector_admin)
        cid = _str(params, "id", allow_empty=False)
        enabled = params.get("enabled")
        if not isinstance(enabled, bool):
            raise RpcError(INVALID_PARAMS, "enabled must be a boolean")
        try:
            await admin.set_enabled(cid, enabled)
        except KeyError:
            raise RpcError(INVALID_PARAMS, "unknown connector") from None
        return {"ok": True}

    async def connectors_set_function_enabled(self, principal, params: dict) -> dict:
        self._not_quarantined()
        admin = self._need(self.connector_admin)
        cid = _str(params, "id", allow_empty=False)
        function = _str(params, "function", allow_empty=False)
        enabled = params.get("enabled")
        if not isinstance(enabled, bool):
            raise RpcError(INVALID_PARAMS, "enabled must be a boolean")
        try:
            await admin.set_function_enabled(cid, function, enabled)
        except KeyError:
            raise RpcError(INVALID_PARAMS, "unknown connector or function") from None
        return {"ok": True}

    async def connectors_login(self, principal, params: dict) -> dict:
        self._not_quarantined()
        admin = self._need(self.connector_admin)
        cid = _str(params, "id", allow_empty=False)
        local = params.get("local")
        if not isinstance(local, bool):
            raise RpcError(INVALID_PARAMS, "local must be a boolean")
        if not local:
            return {"elsewhere": True}
        client_id = params.get("client_id")
        client_secret = params.get("client_secret")
        if client_id is not None and not isinstance(client_id, str):
            raise RpcError(INVALID_PARAMS, "client_id must be string or null")
        if client_secret is not None and not isinstance(client_secret, str):
            raise RpcError(INVALID_PARAMS, "client_secret must be string or null")
        if client_secret:
            self.known.add(client_secret)
        try:
            start = await admin.login(cid, client_id=client_id, client_secret=client_secret)
        except NeedsClient:
            return {"needs_client": True}
        except (KeyError, ValueError) as exc:
            raise RpcError(INVALID_PARAMS, str(exc)) from None
        return {"url": start.url, "host": start.host}

    async def connectors_logout(self, principal, params: dict) -> dict:
        self._not_quarantined()
        admin = self._need(self.connector_admin)
        cid = _str(params, "id", allow_empty=False)
        try:
            await admin.logout(cid)
        except KeyError:
            raise RpcError(INVALID_PARAMS, "unknown connector") from None
        await self.push("home.changed", {})
        return {"ok": True}

    async def weekly_last(self, principal, params: dict) -> dict:
        self._not_quarantined()
        tc = self._need(self.tidy_changes)
        drawer = _drawer_opt(params)
        drawers = (drawer,) if drawer is not None else ("work", "personal")
        runs: list[dict[str, Any]] = []
        changes: list[dict[str, Any]] = []
        for d in drawers:
            r = self.conn.execute(
                "SELECT drawer, week, status, counts, finished_at FROM weekly_runs"
                " WHERE drawer=? ORDER BY COALESCE(finished_at, started_at) DESC, id DESC LIMIT 1",
                (d,),
            ).fetchone()
            if r is not None:
                runs.append({
                    "drawer": r[0],
                    "week": r[1],
                    "status": r[2],
                    "counts": json.loads(r[3]) if r[3] else {},
                    "finished_at": r[4],
                })
            rid = tc.latest_run(d)
            if rid is not None:
                for c in tc.for_run(rid):
                    changes.append({
                        "id": int(c["id"]),
                        "n": len(changes) + 1,
                        "text": tc.describe(c),
                        "undone": c["undone_at"] is not None,
                    })
        weekly_cards: list[dict[str, Any]] = []
        for c in self.cards.open_cards():
            if c.kind != "weekly":
                continue
            if drawer is not None and c.data.get("drawer") != drawer:
                continue
            view = self.cards.client_view(c.id)
            if view is not None:
                weekly_cards.append(view)
        return {"runs": runs, "changes": changes, "cards": weekly_cards}

    async def weekly_undo(self, principal, params: dict) -> dict:
        self._not_quarantined()
        tc = self._need(self.tidy_changes)
        change_id = _int(params, "change_id")
        try:
            result = tc.undo(change_id)
        except KeyError:
            raise RpcError(INVALID_PARAMS, "unknown change") from None
        if result == "undone":
            await self.push("home.changed", {})
        return {"result": result}

    # ---- 阶段 4：agent 的电脑 ----

    async def computer_takeover(self, principal, params: dict) -> dict:
        self._not_quarantined()
        tk = self._need(self.takeover)
        tid = params.get("task_id")
        if tid is not None and not isinstance(tid, str):
            raise RpcError(INVALID_PARAMS, "task_id must be a string")
        key = await tk.takeover(tid, "user")
        await self.push("home.changed", {})
        return {"key": key}

    async def computer_handback(self, principal, params: dict) -> dict:
        self._not_quarantined()
        tk = self._need(self.takeover)
        tid = params.get("task_id")
        if tid is not None and not isinstance(tid, str):
            raise RpcError(INVALID_PARAMS, "task_id must be a string")
        key = await tk.handback(tid)
        await self.push("home.changed", {})
        return {"key": key}

    async def computer_status(self, principal, params: dict) -> dict:
        from megent.computer.rules import NEVER_APPS
        enabled = bool(self.settings.get("computer.enabled"))
        never = sorted(NEVER_APPS)
        if self.computer_hold is None:
            return {"enabled": enabled, "state": "free", "task_id": None, "task_title": None,
                    "pending_card": False, "never": never, "browser_mode": self.settings.get("computer.browser_mode")}
        row = self.computer_hold.row()
        task = self.tasks.get(row.task_id) if row.task_id else None
        return {
            "enabled": enabled,
            "browser_mode": self.settings.get("computer.browser_mode"),
            "state": row.state,
            "task_id": row.task_id,
            "task_title": task.title if task is not None else None,
            "pending_card": bool(row.task_id and self.computer_hold.pending_card(row.task_id)),
            "never": never,
        }

    async def computer_enable(self, principal, params: dict) -> dict:
        browser = self._need(self.computer_browser)
        async with browser.selection_lock:
            return await self._computer_enable(principal, params)

    async def _computer_enable(self, principal, params: dict) -> dict:
        self._not_quarantined()
        on = params.get("on")
        if not isinstance(on, bool):
            raise RpcError(INVALID_PARAMS, "on must be a boolean")
        if on:
            check = self._need(self.computer_check)
            problems = await check.full()
            if problems:
                if any(p.key in PERM_KEYS for p in problems):
                    # 系统弹出询问框，并把助手放进各权限列表，用户只要去打开开关。
                    await check.request_permissions()
                raise RpcError(INVALID_PARAMS, "；".join(p.what for p in problems),
                               data={"problems": [{"key": p.key, "what": p.what} for p in problems]})
        self.settings.set("computer.enabled", on)
        if not on and self.computer_hold is not None:
            await self.computer_hold.force_release()
        self.recheck()
        await self.push("home.changed", {})
        return {"ok": True, "enabled": on}

    async def computer_permissions(self, principal, params: dict) -> dict:
        """设置页轮询用：三项权限是否都给了。助手没在运行时 available=False。"""
        check = self._need(self.computer_check)
        perms = await check.permissions()
        if perms is None:
            return {"available": False}
        return {"available": True, **perms}

    async def computer_set_browser(self, principal, params: dict) -> dict:
        browser = self._need(self.computer_browser)
        async with browser.selection_lock:
            return await self._computer_set_browser(principal, params)

    async def _computer_set_browser(self, principal, params: dict) -> dict:
        self._not_quarantined()
        bundle_id = _str(params, "bundle_id", allow_empty=False)
        if bundle_id not in ("com.google.Chrome", "com.google.Chrome.beta"):
            raise RpcError(INVALID_PARAMS, "unsupported browser")
        if self.settings.get("computer.browser") == bundle_id:
            return {"ok": True}
        was_enabled = await self._reset_computer_scope()
        self.computer_browser.clear_shared()
        self.settings.set("computer.browser", bundle_id)
        if was_enabled and self.computer_check is not None:
            problems = await self.computer_check.full()
            if problems:
                what = "；".join(p.what for p in problems)
                self.settings.set("computer.enabled", False)
                with transaction(self.conn):
                    oid = self.notifier.enqueue(
                        None, OutgoingKind.TEXT,
                        {"text_key": "computer.check_failed", "params": {"what": what}},
                        purpose="notice",
                    )
                await self.notifier.announce(oid)
                self.recheck()
                await self.push("home.changed", {})
                return {"ok": False, "problems": [p.what for p in problems]}
        if was_enabled:
            self.settings.set("computer.enabled", True)
        self.recheck()
        await self.push("home.changed", {})
        return {"ok": True}

    async def _reset_computer_scope(self):
        was_enabled = bool(self.settings.get("computer.enabled"))
        # Disable before awaits: no task can acquire a new token during the change.
        self.settings.set("computer.enabled", False)
        if self.computer_hold is not None:
            await self.computer_hold.force_release()
        # Browser, mode, or grant changes invalidate every pending desktop approval.
        rows = self.conn.execute(
            "SELECT ap.id, ap.action_id, ap.card_id FROM approvals ap "
            "JOIN actions ac ON ac.id = ap.action_id "
            "WHERE ac.kind IN ('computer_act', 'computer_upload') AND ap.status IN ('pending', 'approved')"
        ).fetchall()
        if rows:
            with transaction(self.conn):
                for ap_id, aid, _ in rows:
                    self.conn.execute(
                        "UPDATE approvals SET status='void', void_reason='computer_browser_changed' WHERE id=?",
                        (ap_id,),
                    )
                    self.conn.execute(
                        "UPDATE actions SET status='void', updated_at=? WHERE id=? AND status IN ('prepared','approved')",
                        (now_iso(), aid),
                    )
                voided_cids = self.cards.void_ids_in_txn([cid for _, _, cid in rows])
            if self.approvals is not None:
                for _, aid, _ in rows:
                    self.approvals._payloads.drop(aid)
            if voided_cids:
                await self.cards.announce_void(voided_cids)
        return was_enabled

    async def computer_set_browser_mode(self, principal, params):
        self._not_quarantined()
        mode = params.get("mode")
        if mode not in ("isolated", "existing"):
            raise RpcError(INVALID_PARAMS, "invalid browser mode")
        browser = self._need(self.computer_browser)
        async with browser.selection_lock:
            if self.settings.get("computer.browser_mode") != mode:
                await self._reset_computer_scope()
                browser.clear_shared()
                self.settings.set("computer.browser_mode", mode)
        self.recheck()
        await self.push("home.changed", {})
        return {"ok": True, "enabled": bool(self.settings.get("computer.enabled"))}

    async def computer_browser_windows(self, principal, params):
        """已打开窗口模式：能选的窗口，以及现在给 agent 用的那个窗口（所有任务共用）。"""
        self._not_quarantined()
        browser = self._need(self.computer_browser)
        if not browser.existing:
            return {"windows": [], "shared": None}
        try:
            choices = await browser.window_choices()
            windows = await browser._api.windows()
        except HelperError as exc:
            raise RpcError(INVALID_PARAMS, t("computer.helper_down")) from exc
        current = browser.shared_window(windows)
        grant = browser.grant
        shared = None
        if grant is not None:
            shared = {"title": current.title if current is not None else grant.get("title", ""),
                      "visible": current is not None}
        return {"windows": choices, "shared": shared}

    async def computer_share_browser(self, principal, params):
        """选定（selection_id）或解除（null）给 agent 用的窗口。"""
        self._not_quarantined()
        browser = self._need(self.computer_browser)
        choice = params.get("selection_id")
        if choice is not None and not isinstance(choice, str):
            raise RpcError(INVALID_PARAMS, "invalid window selection")
        async with browser.selection_lock:
            if not browser.existing:
                raise RpcError(INVALID_PARAMS, t("computer.browser_not_shared"))
            windows = None
            if choice is not None:
                # Check the choice before touching anything, so a stale pick changes nothing.
                try:
                    windows = await browser._api.windows()
                except HelperError as exc:
                    raise RpcError(INVALID_PARAMS, t("computer.helper_down")) from exc
                cached = browser._choices.get(choice)
                if cached is None or not any(browser._identity(w) == browser._identity(cached[1]) for w in windows):
                    raise RpcError(INVALID_PARAMS, t("computer.browser_selection_expired"))
            # No automatic task resume; the user can continue a paused task normally.
            was_enabled = await self._reset_computer_scope()
            try:
                if choice is None:
                    browser.unshare()
                else:
                    browser.share(choice, windows)
            except ValueError as exc:
                raise RpcError(INVALID_PARAMS, t(str(exc))) from exc
            finally:
                if was_enabled:
                    problems = await self.computer_check.quick() if self.computer_check else []
                    if not problems:
                        self.settings.set("computer.enabled", True)
                self.recheck()
                await self.push("home.changed", {})
        return {"ok": True, "enabled": bool(self.settings.get("computer.enabled"))}

    async def computer_policy_commands(self, principal, params: dict) -> dict:
        browser = self._need(self.computer_browser)
        return {"commands": [] if browser.existing else browser.policy_commands()}
