"""设置表与配置格式（附录 C）。值以 JSON 存在 settings 表；密钥本身永远不进这里。"""
import json
import sqlite3
from typing import Any

import jsonschema

from megent.db import now_iso, transaction
from megent.i18n import available_langs

PROVIDER_KINDS = ["anthropic", "openai", "gemini", "deepseek", "dashscope", "moonshot",
                  "zhipu", "openai_compat", "anthropic_compat"]

DEFAULTS: dict[str, Any] = {
    "ui.language": "zh-Hans",
    "models.providers": [],
    "models.slots": {"work": None, "background": None, "screen": None},
    "channels.feishu.enabled": False,
    "channels.feishu.app_id": "",
    "feishu.owner_open_id": None,
    "feishu.owner_chat_id": None,
    "client.requirement": None,
    "mail.accounts": [],
    "secrets.names": [],
    "models.prices": {},
    "profile.names": [],
    "import.prompt_dismissed": False,
    "import.folders": [],
    "drawers.work_words": ["审计", "采购", "合规", "制度", "供应商", "合同", "报销",
                           "audit", "procurement", "compliance", "vendor", "contract"],
    "system.quarantine": False,
    "budget.monthly": None,
    "budget.fallback_price": {"input_per_mtok": 110, "output_per_mtok": 550},
    "limits.task_default": {"cost": 20, "minutes": 60, "tool_calls": 200},
    "quiet.hours": {"start": "23:00", "end": "07:00"},
    "system.paused_all": None,
    "prompts.task_version": "stage5-2",
    "prompts.task_latest": None,
    "prompts.task_note": None,
    "prompts.lookup_first": False,
    "tasks.fast_mode": False,
    "tasks.thinking": "on",
    "tasks.effort": "medium",
    "tasks.memory_search": "auto",
    "tasks.model": None,            # 发送框选的模型（只管之后新开的任务）；None = 跟随干活模型
    "models.thinking_caps": {},
    "models.pending_work": None,
    "models.pending_background": None,
    "habits.learning": {"paused": False, "off_types": []},
    "files.folders": [],
    "host.tool_roots": [
        "/opt/homebrew", "/usr/local", "~/.local", "~/.cargo/bin",
        "~/.nvm", "~/.pyenv", "~/.bun", "/Library/Developer/CommandLineTools",
    ],
    "host.proxy": None,
    "approval.epoch": 0,
    "mail.sent_copy": {},
    "weekly.at": {"weekday": 6, "time": "20:00"},
    "connectors.runtime": {"node": None, "npm": None, "uv": None},
    # 浏览器不进 computer.apps：独立模式按抽屉隔离；已有窗口模式由客户端授权一个窗口给所有任务用。
    "computer.enabled": False,
    "computer.browser": "com.google.Chrome",
    "computer.browser_mode": "isolated",
    # 已打开窗口模式下给 agent 用的那一个窗口（所有任务共用）；只经 computer.share_browser 写。
    "computer.shared_window": None,
    "computer.apps": [],
    "models.vision": [],
}

# 客户端经 settings.set 能改的键；其余只由程序在特定流程里写（绑定飞书、信任客户端、钥匙串标记）
# computer.enabled、computer.browser 走 computer.enable / computer.set_browser 命令（要收回占用、验管控设置）
CLIENT_WRITABLE_KEYS: frozenset[str] = frozenset({
    "ui.language", "models.providers", "models.slots",
    "channels.feishu.enabled", "channels.feishu.app_id", "mail.accounts",
    "models.prices", "profile.names", "drawers.work_words", "import.prompt_dismissed",
    "budget.monthly", "budget.fallback_price", "limits.task_default", "quiet.hours", "habits.learning",
    "files.folders", "host.tool_roots", "host.proxy",
    "weekly.at", "connectors.runtime",
    "computer.apps", "models.vision", "tasks.fast_mode",
    "tasks.thinking", "tasks.effort", "tasks.memory_search", "tasks.model",
})

_SLOT = {"anyOf": [
    {"type": "null"},
    {"type": "object", "required": ["provider", "model"], "additionalProperties": False,
     "properties": {"provider": {"type": "string"}, "model": {"type": "string"}}},
]}
_PORT = {"type": "integer", "minimum": 1, "maximum": 65535}

SCHEMAS: dict[str, dict] = {
    "ui.language": {"type": "string"},   # 具体有哪些语言看翻译目录，_validate 里核对
    "models.providers": {
        "type": "array",
        "items": {
            "type": "object",
            "required": ["id", "kind", "context_size"],
            "properties": {
                "id": {"type": "string", "pattern": r"^[a-z0-9_-]{1,32}$"},
                "kind": {"enum": PROVIDER_KINDS},
                "context_size": {"type": "integer", "minimum": 1000},
                "base_url": {"anyOf": [{"type": "null"}, {"type": "string", "pattern": "^https://"}]},
                "max_output_tokens": {"type": "integer", "minimum": 256, "maximum": 200000},
                # 常用模型：发送框的模型下拉从这里列
                "models": {"type": "array", "maxItems": 20,
                           "items": {"type": "string", "minLength": 1, "maxLength": 200}},
            },
            # 两种 *_compat 必须给 base_url（且不能是 null）
            "if": {"properties": {"kind": {"enum": ["openai_compat", "anthropic_compat"]}}},
            "then": {"required": ["base_url"], "properties": {"base_url": {"type": "string"}}},
        },
    },
    "models.slots": {
        "type": "object", "required": ["work", "background", "screen"], "additionalProperties": False,
        "properties": {"work": _SLOT, "background": _SLOT, "screen": _SLOT},
    },
    "channels.feishu.enabled": {"type": "boolean"},
    "channels.feishu.app_id": {"type": "string"},
    "mail.accounts": {
        "type": "array",
        "items": {
            "type": "object",
            "required": ["name", "imap_host", "imap_port", "smtp_host", "smtp_port", "username"],
            "properties": {
                "name": {"type": "string"}, "imap_host": {"type": "string"}, "imap_port": _PORT,
                "smtp_host": {"type": "string"}, "smtp_port": _PORT, "username": {"type": "string"},
                "drawer": {"enum": ["work", "personal"]},
                "address": {"type": "string", "pattern": r"^[^@\s]+@[^@\s]+$"},
            },
        },
    },
    "models.prices": {"type": "object", "additionalProperties": {
        "type": "object", "required": ["input_per_mtok", "output_per_mtok", "currency"], "additionalProperties": False,
        "properties": {"input_per_mtok": {"type": "number", "minimum": 0},
                       "output_per_mtok": {"type": "number", "minimum": 0},
                       "currency": {"type": "string", "pattern": "^[A-Z]{3}$"}}}},
    "profile.names": {"type": "array", "maxItems": 20,
                      "items": {"type": "string", "minLength": 1, "maxLength": 50}},
    "drawers.work_words": {"type": "array", "maxItems": 100,
                           "items": {"type": "string", "minLength": 1, "maxLength": 50}},
    "system.quarantine": {"type": "boolean"},
    "import.prompt_dismissed": {"type": "boolean"},
    "import.folders": {"type": "array", "maxItems": 20, "uniqueItems": True,
                       "items": {"type": "string", "pattern": "^/", "minLength": 2, "maxLength": 1024}},
}

_MONEY = {"type": "number", "exclusiveMinimum": 0}
_HHMM = {"type": "string", "pattern": r"^([01]\d|2[0-3]):[0-5]\d$"}
SCHEMAS.update({
    "budget.monthly": {"anyOf": [{"type": "null"}, {"type": "object", "required": ["amount", "currency"],
        "additionalProperties": False, "properties": {"amount": _MONEY,
        "currency": {"type": "string", "pattern": "^[A-Z]{3}$"}}}]},
    "budget.fallback_price": {"type": "object", "required": ["input_per_mtok", "output_per_mtok"],
        "additionalProperties": False, "properties": {"input_per_mtok": _MONEY, "output_per_mtok": _MONEY}},
    "limits.task_default": {"type": "object", "required": ["cost", "minutes", "tool_calls"],
        "additionalProperties": False, "properties": {"cost": _MONEY,
        "minutes": {"type": "integer", "minimum": 1, "maximum": 1440},
        "tool_calls": {"type": "integer", "minimum": 10, "maximum": 5000}}},
    "quiet.hours": {"type": "object", "required": ["start", "end"], "additionalProperties": False,
        "properties": {"start": _HHMM, "end": _HHMM}},
    "system.paused_all": {"anyOf": [{"type": "null"}, {"type": "object", "required": ["by", "reason", "at"],
        "properties": {"by": {"enum": ["user", "system"]}, "reason": {"type": "string"}, "at": {"type": "string"}}}]},
    "prompts.task_version": {"type": "string"},
    "tasks.fast_mode": {"type": "boolean"},
    "tasks.thinking": {"enum": ["on", "off"]},
    "tasks.effort": {"enum": ["low", "medium", "high"]},
    "tasks.memory_search": {"enum": ["auto", "on", "off"]},
    "tasks.model": {"anyOf": [{"type": "null"}, {
        "type": "object", "required": ["provider", "model"], "additionalProperties": False,
        "properties": {"provider": {"type": "string", "pattern": r"^[a-z0-9_-]{1,32}$"},
                       "model": {"type": "string", "minLength": 1, "maxLength": 200}}}]},
    "models.thinking_caps": {
        "type": "object",
        "additionalProperties": {
            "type": "object",
            "required": ["off", "effort", "on_shape", "checked_at"],
            "additionalProperties": False,
            "properties": {
                "off": {"type": "boolean"},
                "effort": {"type": "boolean"},
                "on_shape": {"type": "string"},
                "off_shape": {"anyOf": [{"type": "null"}, {"type": "string"}]},
                "checked_at": {"type": "string"},
                "provisional": {"type": "boolean"},
            },
        },
    },
    "prompts.task_latest": {"anyOf": [{"type": "null"}, {"type": "string"}]},
    "prompts.task_note": {"anyOf": [{"type": "null"}, {"type": "object", "required": ["version", "note"],
        "additionalProperties": False, "properties": {"version": {"type": "string"},
        "note": {"enum": ["rollback", "untested", "no_exam_items", "retired"]}}}]},
    "prompts.lookup_first": {"type": "boolean"},
    "models.pending_work": _SLOT,
    "models.pending_background": _SLOT,
    "habits.learning": {"type": "object", "required": ["paused", "off_types"], "additionalProperties": False,
        "properties": {"paused": {"type": "boolean"}, "off_types": {"type": "array", "uniqueItems": True,
            "items": {"enum": ["email", "message", "document", "other"]}}}},
    "files.folders": {
        "type": "array", "maxItems": 30,
        "items": {
            "type": "object", "required": ["path", "drawer", "access"], "additionalProperties": False,
            "properties": {
                "path": {"type": "string", "minLength": 1, "maxLength": 1024},
                "drawer": {"enum": ["work", "personal"]},
                "access": {"enum": ["read", "write"]},
            },
        },
    },
    "host.tool_roots": {
        "type": "array", "maxItems": 40,
        "items": {"type": "string", "pattern": r"^(/|~/)"},
    },
    "host.proxy": {
        "type": ["object", "null"], "additionalProperties": False,
        "properties": {
            "http": {"type": "string", "pattern": "^https?://"},
            "https": {"type": "string", "pattern": "^https?://"},
        },
    },
    "approval.epoch": {"type": "integer", "minimum": 0},
    "mail.sent_copy": {"type": "object", "additionalProperties": {"enum": ["auto", "append"]}},
    "weekly.at": {
        "type": "object",
        "required": ["weekday", "time"],
        "additionalProperties": False,
        "properties": {
            "weekday": {"type": "integer", "minimum": 0, "maximum": 6},
            "time": _HHMM,
        },
    },
    "connectors.runtime": {
        "type": "object",
        "required": ["node", "npm", "uv"],
        "additionalProperties": False,
        "properties": {
            "node": {"type": ["string", "null"]},
            "npm": {"type": ["string", "null"]},
            "uv": {"type": ["string", "null"]},
        },
    },
    "computer.enabled": {"type": "boolean"},
    "computer.browser": {"enum": ["com.google.Chrome", "com.google.Chrome.beta"]},
    "computer.browser_mode": {"enum": ["isolated", "existing"]},
    "computer.shared_window": {"anyOf": [{"type": "null"}, {
        "type": "object", "required": ["id", "pid", "bundle_id", "process_start", "title"],
        "additionalProperties": False,
        "properties": {
            "id": {"type": "integer"}, "pid": {"type": "integer"},
            "bundle_id": {"enum": ["com.google.Chrome", "com.google.Chrome.beta"]},
            "process_start": {"type": "string", "minLength": 1, "maxLength": 100},
            "title": {"type": "string", "maxLength": 500},
        },
    }]},
    "computer.apps": {
        "type": "array", "maxItems": 30,
        "items": {
            "type": "object", "required": ["bundle_id", "name", "drawers"], "additionalProperties": False,
            "properties": {
                "bundle_id": {"type": "string", "minLength": 1, "maxLength": 200},
                "name": {"type": "string", "minLength": 1, "maxLength": 100},
                "drawers": {"type": "array", "minItems": 1, "uniqueItems": True,
                            "items": {"enum": ["work", "personal"]}},
            },
        },
    },
    "models.vision": {"type": "array", "items": _SLOT["anyOf"][1]},
})


class InvalidSetting(ValueError):
    pass


class Settings:
    def __init__(self, conn: sqlite3.Connection):
        self._conn = conn

    def get(self, key: str) -> Any:
        default = DEFAULTS[key]  # 不认识的键抛 KeyError
        # 每次都读库、不缓存：别人事务里写的值可能被回滚
        row = self._conn.execute("SELECT value FROM settings WHERE key = ?", (key,)).fetchone()
        return json.loads(row[0]) if row else json.loads(json.dumps(default))

    def set(self, key: str, value: Any) -> int:
        if key not in DEFAULTS:
            raise KeyError(key)
        self._validate(key, value)
        with transaction(self._conn):
            return self._write(key, value)

    def _validate(self, key: str, value: Any) -> None:
        if key == "ui.language" and value not in available_langs():
            raise InvalidSetting(f"{key}: {value!r} is not one of {list(available_langs())}")
        schema = SCHEMAS.get(key)
        if schema is None:
            return
        try:
            jsonschema.validate(value, schema)
        except jsonschema.ValidationError as e:
            path = ".".join(str(p) for p in e.absolute_path)
            raise InvalidSetting(f"{key}{'.' + path if path else ''}: {e.message}") from e

    def _write(self, key: str, value: Any) -> int:
        self._conn.execute(
            "INSERT INTO settings (key, value, updated_at) VALUES (?, ?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value = excluded.value, updated_at = excluded.updated_at",
            (key, json.dumps(value, ensure_ascii=False), now_iso()))
        self._conn.execute("UPDATE settings_meta SET version = version + 1 WHERE id = 1")
        return self.version()

    def version(self) -> int:
        return self._conn.execute("SELECT version FROM settings_meta WHERE id = 1").fetchone()[0]

    def secret_names(self) -> list[str]:
        return list(self.get("secrets.names"))

    def mark_secret(self, name: str) -> None:
        with transaction(self._conn):
            names = self.secret_names()
            if name not in names:
                names.append(name)
            self._write("secrets.names", names)

    def unmark_secret(self, name: str) -> None:
        with transaction(self._conn):
            self._write("secrets.names", [n for n in self.secret_names() if n != name])

    def snapshot(self) -> dict[str, Any]:
        return {k: self.get(k) for k in DEFAULTS}
