"""从对话历史重建 AgentState：系统提示 + 最近一次压缩摘要 + 其后的记录（第 7.4 节）。"""
from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from agentscope.message import HintBlock, Msg, TextBlock, ToolCallBlock, ToolResultBlock, ToolResultState

from megent.history.store import Entry, EntryKind, HistoryStore
from megent.paths import LEGACY_WORKDIR


DANGLING_RESULT = "（这一步没有执行完：任务在这里停过。先看工作目录的实际状态再决定要不要重做。）"


@dataclass
class Rebuilt:
    summary: str
    context: list[Msg]


def attachments_block(files: list[str], workdir: Path | None = None) -> TextBlock:
    """飞书只发文件时正文为空，得告诉模型有附件、在哪儿。"""
    base = str(workdir) if workdir is not None else LEGACY_WORKDIR
    paths = "、".join(base + "/" + f for f in files)
    return TextBlock(text=f"（随消息附的文件，已放进工作目录：{paths}）")


def _user_msg(e: Entry, workdir: Path | None = None) -> Msg:
    if e.deleted:
        blocks = [TextBlock(text="[已删除]")]
    else:
        blocks = []
        if e.content.get("question"):
            blocks.append(TextBlock(text=f"（回答问题卡：{e.content['question']}）"))
        if e.content.get("text"):
            blocks.append(TextBlock(text=e.content["text"]))
        if e.content.get("files"):
            blocks.append(attachments_block(e.content["files"], workdir=workdir))
        if not blocks:
            blocks = [TextBlock(text="")]
    return Msg(name="user", role="user", content=blocks)


def rebuild(store: HistoryStore, session_id: str, workdir: Path | None = None) -> Rebuilt:
    path = store.path_to_root(session_id)
    summary = ""
    entries = path
    for i in range(len(path) - 1, -1, -1):
        if path[i].kind is EntryKind.COMPACTION:
            summary = path[i].content["summary"]
            keep_from = path[i].content["keep_from"]
            entries = [e for e in path[i + 1:] + [x for x in path[:i] if x.id >= keep_from]
                       if e.kind is not EntryKind.COMPACTION]
            entries.sort(key=lambda e: e.id)
            break

    result_ids_by_msg: dict[str | None, set[str]] = {}
    for e in entries:
        if e.kind is EntryKind.TOOL_RESULT and e.as_block_id:
            result_ids_by_msg.setdefault(e.as_msg_id, set()).add(e.as_block_id)

    context: list[Msg] = []
    cur_key: str | None = None      # 正在合并的 assistant 消息的 as_msg_id
    cur_blocks: list | None = None
    pending_calls: list[ToolCallBlock] = []
    answered_calls: set[str] = set()
    in_results = False

    def close_pending_calls() -> None:
        nonlocal pending_calls, answered_calls, in_results
        if cur_blocks is not None and pending_calls:
            # 缺结果的调用必须紧跟在本轮工具调用批次后面补齐，不能拖到整个 as_msg_id 末尾；
            # 否则多轮工具调用共用同一个 as_msg_id 时，补出来的 ToolResultBlock 会跑到后面几轮之后，
            # 被模型接口拒掉（如 OpenAI / MiniMax 2013: tool call result does not follow tool call）。
            for b in pending_calls:
                if b.id not in answered_calls:
                    cur_blocks.append(ToolResultBlock(id=b.id, name=b.name, output=DANGLING_RESULT,
                                                      state=ToolResultState.ERROR))
        pending_calls = []
        answered_calls = set()
        in_results = False

    def flush() -> None:
        nonlocal cur_key, cur_blocks
        close_pending_calls()
        if cur_blocks:
            context.append(Msg(name="megent", role="assistant", content=cur_blocks))
        cur_key, cur_blocks = None, None

    for e in entries:
        k = e.kind
        if k in (EntryKind.MODEL_TEXT, EntryKind.MODEL_TOOL_CALL, EntryKind.TOOL_RESULT):
            if cur_blocks is None or e.as_msg_id != cur_key:
                flush()
                cur_key, cur_blocks = e.as_msg_id, []
            c = e.content
            if k is EntryKind.MODEL_TEXT:
                if pending_calls and (
                    in_results
                    or e.as_block_id == "0"
                    or not any(b.id in result_ids_by_msg.get(cur_key, ()) for b in pending_calls)
                ):
                    close_pending_calls()
                cur_blocks.append(TextBlock(text=c["text"]))
            elif k is EntryKind.MODEL_TOOL_CALL:
                if in_results:
                    close_pending_calls()
                block = ToolCallBlock(id=e.as_block_id, name=c["name"], input=c["input"])
                cur_blocks.append(block)
                pending_calls.append(block)
            else:
                # 孤立或重复的 TOOL_RESULT（例如压缩从调用和结果之间截断）不能进上下文，
                # 否则模型接口会报 tool call result does not follow tool call。
                pending_ids = {b.id for b in pending_calls}
                if e.as_block_id in pending_ids and e.as_block_id not in answered_calls:
                    # ToolResultBlock 配置了 use_enum_values=True，.state 构造后是 str（"success"）；
                    # StrEnum 与 str 相等，所以 .state == ToolResultState.SUCCESS 成立（agentscope/message/_block.py）
                    cur_blocks.append(ToolResultBlock(id=e.as_block_id, name=c["name"], output=c["output"],
                                                      state=ToolResultState(c["state"])))
                    answered_calls.add(e.as_block_id)
                    in_results = True
            continue
        flush()
        if k is EntryKind.USER_MESSAGE:
            context.append(_user_msg(e, workdir=workdir))
        elif k is EntryKind.SYSTEM_NOTE:
            # AgentScope 的 Msg 校验不允许 user 消息含 HintBlock；它自己的约定是 assistant 角色的 Msg
            # 带 HintBlock（middleware/_longterm_memory/_mem0/_middleware.py:646-665，_reme 同理），
            # 各 formatter 在调模型前把它转成 user 消息（formatter/_anthropic_formatter.py:126、
            # _dashscope_formatter.py:290）。它在 flush() 之后单独成一条，不会并进相邻的模型消息。
            # 文字是空的不放（第 ② 层的说明里条目全被忘掉以后就是空的，Task 19）
            if e.content.get("text"):
                context.append(Msg(name="system", role="assistant", content=[HintBlock(hint=e.content["text"])]))
        # INTERRUPTED / MODEL_SWITCH / TRUNCATION / 其他 COMPACTION 不进上下文
    flush()
    return Rebuilt(summary=summary, context=context)


def split_incoming(context: list[Msg]) -> tuple[list[Msg], Msg | None]:
    """末尾是你的消息时拿出来当 incoming，否则 incoming 为 None（任务从中途接着做）。"""
    if context and context[-1].role == "user" and context[-1].name == "user":
        return context[:-1], context[-1]
    return context, None
