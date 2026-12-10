"""服务端工具（第 8.5 节、第 7.5 节）：阶段 1 的 SearchMemory、SearchHistory、SearchMaterials、Remember，
阶段 2 的 Plan、Ask、Deliver、Note、InstallPackages、Job*、Mail*（附录 E.3、G.2）。

它们在控制服务里执行，不经容器。查询范围（抽屉、项目）一律取任务配置；参数 Schema 是
additionalProperties: false，agent 塞一个 drawer 会被退回。

每个工具由各自的任务用 ServiceTools.register 登记处理器；没登记的回"还不可用"。
处理器在没有任何事务开着的时候执行（工具网关的规矩：不跨 await 持有事务）；
要和工具结果一起提交的写入放进 ToolOutcome.commit，提交以后才做的放进 ToolOutcome.after。
"""
from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field

from agentscope.message import DataBlock, ToolResultState

from megent.memory.blocks import BLOCKS
from megent.memory.recall import Recall, Scope, scope_for
from megent.prompts.builtin import NOT_AVAILABLE, TOOL_DESCRIPTIONS
from megent.tasks.store import Lease, TaskConfig
from megent.tools.registry import ToolSpec

_QUERIES = {"type": "array", "minItems": 1, "maxItems": 3,
            "items": {"type": "string", "minLength": 1, "maxLength": 200}}
_DATE = {"type": "string", "pattern": "^\\d{4}-\\d{2}-\\d{2}$"}

_SCHEMAS = {
    "SearchMemory": {"type": "object", "additionalProperties": False, "required": ["queries"],
                     "properties": {"queries": _QUERIES, "since": _DATE, "until": _DATE}},
    "SearchHistory": {"type": "object", "additionalProperties": False,
                      "properties": {"queries": _QUERIES, "since": _DATE, "until": _DATE,
                                     "entry_id": {"type": "integer", "minimum": 1},
                                     "before": {"type": "integer", "minimum": 0, "maximum": 20},
                                     "after": {"type": "integer", "minimum": 0, "maximum": 40},
                                     "offset": {"type": "integer", "minimum": 0}},
                      "anyOf": [{"required": ["queries"]}, {"required": ["entry_id"]}]},
    "SearchMaterials": {"type": "object", "additionalProperties": False, "required": ["queries"],
                        "properties": {"queries": _QUERIES}},
    "Remember": {"type": "object", "additionalProperties": False,
                 "required": ["content", "quote", "type", "block"],
                 "properties": {"content": {"type": "string", "minLength": 2, "maxLength": 300},
                                "quote": {"type": "string", "minLength": 2, "maxLength": 200},
                                "type": {"enum": ["fact", "preference", "decision"]},
                                "block": {"enum": list(BLOCKS)},
                                "sub_item": {"type": "string"}}},
}

# 附录 G.2（给模型看的，不是界面文字；原样照抄）
_STEP = {"type": "integer", "minimum": 1}
SCHEMAS_V2 = {
    "Plan": {"type": "object", "additionalProperties": False, "required": ["steps"],
             "properties": {"steps": {"type": "array", "minItems": 1, "maxItems": 60, "items": {
                 "type": "object", "additionalProperties": False, "required": ["text", "done"],
                 "properties": {"text": {"type": "string", "minLength": 1, "maxLength": 200},
                                "done": {"type": "boolean"}}}}}},
    "Ask": {"type": "object", "additionalProperties": False, "required": ["question"],
            "properties": {"question": {"type": "string", "minLength": 2, "maxLength": 500},
                           "options": {"type": "array", "maxItems": 4, "items": {
                               "type": "object", "additionalProperties": False, "required": ["label", "consequence"],
                               "properties": {"label": {"type": "string", "minLength": 1, "maxLength": 60},
                                              "consequence": {"type": "string", "maxLength": 200}}}},
                           "recommendation": {"type": "string", "maxLength": 300},
                           "blocking_step": _STEP,
                           "takeover": {"type": "boolean"}}},
    "Deliver": {"type": "object", "additionalProperties": False,
                "properties": {
                    "verified": {"type": "array", "maxItems": 30, "items": {
                        "type": "object", "additionalProperties": False, "required": ["text", "records"],
                        "properties": {"text": {"type": "string", "minLength": 1, "maxLength": 500},
                                       "records": {"type": "array", "minItems": 1, "maxItems": 10,
                                                   "items": {"type": "integer", "minimum": 1}}}}},
                    "unverified": {"type": "array", "maxItems": 30, "items": {"type": "string", "minLength": 1, "maxLength": 500}},
                    "not_done": {"type": "array", "maxItems": 30, "items": {
                        "type": "object", "additionalProperties": False, "required": ["text", "reason"],
                        "properties": {"text": {"type": "string", "minLength": 1, "maxLength": 500},
                                       "reason": {"type": "string", "minLength": 1, "maxLength": 300}}}},
                    "files": {"type": "array", "maxItems": 20, "items": {"type": "string", "minLength": 1, "maxLength": 300}},
                    "nothing_to_do": {"type": "string", "minLength": 2, "maxLength": 200}}},
    "Note": {"type": "object", "additionalProperties": False, "required": ["action"],
             "properties": {"action": {"enum": ["write", "update", "void"]},
                            "note_id": {"type": "string", "pattern": "^n_[0-9a-f]{12}$"},
                            "topic": {"type": "string", "minLength": 1, "maxLength": 60},
                            "content": {"type": "string", "minLength": 2, "maxLength": 300},
                            "basis": {"type": "array", "minItems": 1, "maxItems": 10,
                                      "items": {"type": "integer", "minimum": 1}}}},
    "InstallPackages": {"type": "object", "additionalProperties": False,
                        "required": ["source", "packages", "reason", "plan_step"],
                        "properties": {"source": {"enum": ["pypi", "npm", "github"]},
                                       "packages": {"type": "array", "minItems": 1, "maxItems": 10,
                                                    "items": {"type": "string", "minLength": 1, "maxLength": 100}},
                                       "reason": {"type": "string", "minLength": 2, "maxLength": 200},
                                       "plan_step": _STEP}},
    "JobStatus": {"type": "object", "additionalProperties": False, "required": ["job_id"],
                  "properties": {"job_id": {"type": "string", "pattern": "^j\\d{1,6}$"}}},
    "JobWait": {"type": "object", "additionalProperties": False, "required": ["job_id"],
                "properties": {"job_id": {"type": "string", "pattern": "^j\\d{1,6}$"},
                               "timeout_s": {"type": "number", "minimum": 1, "maximum": 120}}},
    "JobStop": {"type": "object", "additionalProperties": False, "required": ["job_id"],
                "properties": {"job_id": {"type": "string", "pattern": "^j\\d{1,6}$"}}},
    "MailSearch": {"type": "object", "additionalProperties": False, "required": ["queries"],
                   "properties": {"account": {"type": "string"},
                                  "queries": {"type": "array", "minItems": 1, "maxItems": 3,
                                              "items": {"type": "string", "minLength": 1, "maxLength": 200}},
                                  "folder": {"enum": ["inbox", "sent", "archive", "drafts", "all"]},
                                  "since": {"type": "string", "pattern": "^\\d{4}-\\d{2}-\\d{2}$"},
                                  "until": {"type": "string", "pattern": "^\\d{4}-\\d{2}-\\d{2}$"},
                                  "from_addr": {"type": "string", "maxLength": 200}}},
    "MailRead": {"type": "object", "additionalProperties": False, "required": ["mail_id"],
                 "properties": {"mail_id": {"type": "integer", "minimum": 1},
                                "thread": {"type": "boolean"}}},
    "MailSaveAttachment": {"type": "object", "additionalProperties": False, "required": ["mail_id", "name"],
                           "properties": {"mail_id": {"type": "integer", "minimum": 1},
                                          "name": {"type": "string", "minLength": 1, "maxLength": 200}}},
    "MailSaveDraft": {"type": "object", "additionalProperties": False, "required": ["to", "subject", "body"],
                      "properties": {"account": {"type": "string"},
                                     "to": {"type": "array", "minItems": 1, "maxItems": 20,
                                            "items": {"type": "string", "maxLength": 200}},
                                     "cc": {"type": "array", "maxItems": 20, "items": {"type": "string", "maxLength": 200}},
                                     "subject": {"type": "string", "maxLength": 300},
                                     "body": {"type": "string", "minLength": 1, "maxLength": 50000},
                                     "reply_to_mail_id": {"type": "integer", "minimum": 1}}},
    "MailArchive": {"type": "object", "additionalProperties": False, "required": ["mail_id"],
                    "properties": {"mail_id": {"type": "integer", "minimum": 1}}},
    "MailMove": {"type": "object", "additionalProperties": False, "required": ["mail_id", "folder"],
                 "properties": {"mail_id": {"type": "integer", "minimum": 1},
                                "folder": {"type": "string", "minLength": 1, "maxLength": 200}}},
}
SCHEMAS_V3 = {
    "MailPrepareSend": {"type": "object", "additionalProperties": False,
                        "required": ["to", "subject", "body", "plan_step"],
                        "properties": {"account": {"type": "string"},
                                       "to": {"type": "array", "minItems": 1, "maxItems": 20,
                                              "items": {"type": "string", "maxLength": 200}},
                                       "cc": {"type": "array", "maxItems": 20, "items": {"type": "string", "maxLength": 200}},
                                       "subject": {"type": "string", "maxLength": 300},
                                       "body": {"type": "string", "minLength": 1, "maxLength": 50000},
                                       "reply_to_mail_id": {"type": "integer", "minimum": 1},
                                       "attachments": {"type": "array", "maxItems": 10,
                                                       "items": {"type": "string", "minLength": 1, "maxLength": 300}},
                                       "replaces": {"type": "integer", "minimum": 1},
                                       "plan_step": _STEP}},
    "MailPrepareTrash": {"type": "object", "additionalProperties": False,
                         "required": ["mail_ids", "reason", "plan_step"],
                         "properties": {"mail_ids": {"type": "array", "minItems": 1, "maxItems": 50,
                                                     "items": {"type": "integer", "minimum": 1}},
                                        "reason": {"type": "string", "minLength": 2, "maxLength": 200},
                                        "plan_step": _STEP}},
    "FilePrepareWrite": {"type": "object", "additionalProperties": False, "required": ["items", "reason", "plan_step"],
                         "properties": {"items": {"type": "array", "minItems": 1, "maxItems": 20, "items": {
                                            "type": "object", "additionalProperties": False, "required": ["from", "to"],
                                            "properties": {"from": {"type": "string", "minLength": 1, "maxLength": 1024},
                                                           "to": {"type": "string", "minLength": 1, "maxLength": 1024}}}},
                                        "reason": {"type": "string", "minLength": 2, "maxLength": 200},
                                        "replaces": {"type": "integer", "minimum": 1},
                                        "plan_step": _STEP}},
    "ConnectorFind": {"type": "object", "additionalProperties": False, "required": ["query"],
                      "properties": {"query": {"type": "string", "minLength": 2, "maxLength": 100}}},
    "ConnectorInstall": {"type": "object", "additionalProperties": False,
                         "required": ["name", "reason", "plan_step"],
                         "properties": {"name": {"type": "string", "minLength": 3, "maxLength": 200},
                                        "version": {"type": "string", "maxLength": 50},
                                        "reason": {"type": "string", "minLength": 2, "maxLength": 200},
                                        "plan_step": _STEP}},
    "ConnectorList": {"type": "object", "additionalProperties": False, "properties": {}},
    "ConnectorCall": {"type": "object", "additionalProperties": False,
                      "required": ["connector", "function", "arguments", "plan_step"],
                      "properties": {"connector": {"type": "string", "pattern": "^k_[0-9a-f]{8}$"},
                                     "function": {"type": "string", "minLength": 1, "maxLength": 128},
                                     "arguments": {"type": "object"},
                                     "plan_step": _STEP}},
}
SCHEMAS_V4 = {
    "ComputerScreenshot": {"type": "object", "additionalProperties": False,
                           "properties": {"with_elements": {"type": "boolean"}}},
    "ComputerAct": {"type": "object", "additionalProperties": False, "required": ["action"], "properties": {
        "action": {"enum": ["click", "double_click", "right_click", "type", "key", "scroll", "drag", "move", "wait"]},
        "x": {"type": "integer", "minimum": 0}, "y": {"type": "integer", "minimum": 0},
        "x2": {"type": "integer", "minimum": 0}, "y2": {"type": "integer", "minimum": 0},
        "text": {"type": "string", "minLength": 1, "maxLength": 2000},
        "keys": {"type": "string", "minLength": 1, "maxLength": 40},
        "dx": {"type": "integer", "minimum": -50, "maximum": 50}, "dy": {"type": "integer", "minimum": -50, "maximum": 50},
        "seconds": {"type": "number", "minimum": 0, "maximum": 10}}},
    "ComputerOpenApp": {"type": "object", "additionalProperties": False, "required": ["app"], "properties": {
        "app": {"type": "string", "minLength": 1, "maxLength": 200},        # "browser" 或 bundle id
        "url": {"type": "string", "minLength": 1, "maxLength": 2000}}},
    "ComputerChooseFile": {"type": "object", "additionalProperties": False, "required": ["file", "reason", "plan_step"],
                           "properties": {"file": {"type": "string", "minLength": 1, "maxLength": 1024},
                                          "reason": {"type": "string", "minLength": 2, "maxLength": 300},
                                          "plan_step": _STEP}},
    "ComputerSaveFile": {"type": "object", "additionalProperties": False, "required": ["name"],
                         "properties": {"name": {"type": "string", "minLength": 1, "maxLength": 200}}},
    "ComputerFetchDownload": {"type": "object", "additionalProperties": False,
                              "properties": {"name": {"type": "string", "minLength": 1, "maxLength": 255}}},
    "ComputerPrepareAct": {"type": "object", "additionalProperties": False, "required": ["action", "reason", "plan_step"],
                           "properties": {"action": {"enum": ["click", "double_click", "key", "drag"]},
                                          "x": {"type": "integer", "minimum": 0}, "y": {"type": "integer", "minimum": 0},
                                          "x2": {"type": "integer", "minimum": 0}, "y2": {"type": "integer", "minimum": 0},
                                          "keys": {"type": "string", "minLength": 1, "maxLength": 40},
                                          "reason": {"type": "string", "minLength": 2, "maxLength": 300},
                                          "plan_step": _STEP}},
}
SCHEMAS_V5 = {
    "SkillRead": {"type": "object", "additionalProperties": False, "required": ["name"],
                  "properties": {"name": {"type": "string", "minLength": 1, "maxLength": 64},
                                 "file": {"type": "string", "minLength": 1, "maxLength": 300}}},
    "SkillCopy": {"type": "object", "additionalProperties": False, "required": ["name", "path"],
                  "properties": {"name": {"type": "string", "minLength": 1, "maxLength": 64},
                                 "path": {"type": "string", "minLength": 1, "maxLength": 300}}},
    "SkillFind": {"type": "object", "additionalProperties": False,
                  "properties": {"query": {"type": "string", "maxLength": 200},
                                 "page": {"type": "integer", "minimum": 1, "maximum": 50}}},
}
SERVICE_NAMES = ("SearchMemory", "SearchHistory", "SearchMaterials", "Remember", *SCHEMAS_V2, *SCHEMAS_V3, *SCHEMAS_V4, *SCHEMAS_V5)
_ALL_SCHEMAS = {**_SCHEMAS, **SCHEMAS_V2, **SCHEMAS_V3, **SCHEMAS_V4, **SCHEMAS_V5}
SERVICE_SPECS: list[ToolSpec] = [ToolSpec(n, TOOL_DESCRIPTIONS[n], _ALL_SCHEMAS[n]) for n in SERVICE_NAMES]



@dataclass
class ToolResult:
    text: str
    state: ToolResultState = ToolResultState.SUCCESS
    # The final rendered lines, in order, came from these notes.
    note_ids: list[str] = field(default_factory=list)


@dataclass
class ToolOutcome:
    text: str
    state: ToolResultState = ToolResultState.SUCCESS
    # 在记工具结果的同一个事务里调（同步，不能 await）；返回提交后要 announce 的 outgoing 编号
    commit: Callable[[], list[int]] | None = None
    # 提交以后调
    after: Callable[[], Awaitable[None]] | None = None
    # commit 没成（被停、被取消、记结果的事务出错）时调（同步）：收拾处理器在事务外做下的东西，例如复制出来的文件
    discard: Callable[[], None] | None = None
    # tool_calls.outcome；None 时按 state 定（出错 error，否则 ok）。后台作业还在跑时是 pending（Task 18）
    outcome: str | None = None
    # tool_calls.exit_code，例如 JobWait 等到的后台命令的退出码
    exit_code: int | None = None
    # 在记工具结果的事务中先执行，用同一份数据决定写入和最终结果（例如 Note）。
    run_in_txn: Callable[[], ToolResult] | None = None
    blocks: list[DataBlock] = field(default_factory=list)
    on_blocks_delivered: Callable[[], None] | None = None
    blocks_omitted_text: str | None = None


Handler = Callable[[Lease, TaskConfig, dict, int | None], Awaitable[ToolOutcome]]


class ServiceTools:
    def __init__(self, recall: Recall | None,
                 remember: Callable[[Lease, TaskConfig, dict], Awaitable[str]] | None = None) -> None:
        # remember：RememberTool（Task 12）；None 时"记住"回"还不可用"
        self._recall = recall
        self._remember = remember
        self._handlers: dict[str, Handler] = {}
        if recall is not None:
            self.register("SearchMemory", self._search_memory)
            self.register("SearchHistory", self._search_history)
            self.register("SearchMaterials", self._search_materials)
        if remember is not None:
            self.register("Remember", self._do_remember)

    def register(self, name: str, handler: Handler) -> None:
        """handler(lease, cfg, args, record_id)：record_id 是这次调用在 tool_calls 里占的编号（还没提交结果）。"""
        if name not in SERVICE_NAMES:
            raise KeyError(name)
        self._handlers[name] = handler

    def names(self) -> frozenset[str]:
        """全部有说明的服务端工具名（登没登记处理器都算）。"""
        return frozenset(SERVICE_NAMES)

    async def invoke(self, lease: Lease, cfg: TaskConfig, tool_name: str, args: dict,
                     record_id: int | None) -> ToolOutcome:
        if tool_name not in SERVICE_NAMES:
            return ToolOutcome(f"未知工具 {tool_name}", ToolResultState.ERROR)
        handler = self._handlers.get(tool_name)
        if handler is None:
            from megent.prompts import builtin

            return ToolOutcome(builtin.NOT_AVAILABLE, ToolResultState.ERROR)
        return await handler(lease, cfg, args, record_id)

    # ---- 阶段 1 的四个工具（行为不变）----

    def _scope(self, lease: Lease, cfg: TaskConfig) -> Scope:
        return scope_for(self._recall._conn, lease.task_id, str(cfg.drawer), cfg.project, cfg.persona_id)

    async def _search_memory(self, lease, cfg, args, record_id) -> ToolOutcome:
        def search() -> ToolResult:
            text, note_ids = self._recall.search_memory_with_notes(
                self._scope(lease, cfg), args["queries"], args.get("since"), args.get("until"))
            return ToolResult(text, note_ids=note_ids)

        return ToolOutcome("", run_in_txn=search)

    async def _search_history(self, lease, cfg, args, record_id) -> ToolOutcome:
        scope = self._scope(lease, cfg)
        if "entry_id" in args:
            return ToolOutcome(self._recall.fetch_history(scope, args["entry_id"], args.get("before", 0),
                                                          args.get("after", 0), args.get("offset", 0)))
        return ToolOutcome(self._recall.search_history(scope, args["queries"], args.get("since"),
                                                       args.get("until")))

    async def _search_materials(self, lease, cfg, args, record_id) -> ToolOutcome:
        return ToolOutcome(self._recall.search_materials(self._scope(lease, cfg), args["queries"]))

    async def _do_remember(self, lease, cfg, args, record_id) -> ToolOutcome:
        return ToolOutcome(await self._remember(lease, cfg, args))
