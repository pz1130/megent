"""客户端时间线上的一条：推送（chat.appended）和 chat.list 用同一个函数生成，结构完全一样。"""
from __future__ import annotations

from collections.abc import Callable

from megent.history.store import Entry

ITEM_KEYS = ("who", "id", "task_id", "kind", "body", "text", "card", "files", "created_at")


def outgoing_item(row: dict, card_view: Callable[[str], dict | None] = lambda cid: None) -> dict | None:
    """row 是 outgoing 的一行（body 已解析成 dict）。改卡片（card_update）不是时间线上的一条，返回 None。"""
    from megent.outbox import OutgoingKind, render_text
    kind = OutgoingKind(row["kind"])
    body = row["body"]
    if kind is OutgoingKind.CARD_UPDATE:
        return None
    if kind is OutgoingKind.TEXT:
        text, card, files = render_text(body), None, []
    elif kind is OutgoingKind.CARD:
        text, card, files = "", card_view(body["card_id"]), []
    else:  # FILE
        text, card, files = body["name"], None, [body["name"]]
    return {"who": "it", "id": row["id"], "task_id": row["task_id"], "kind": str(kind), "body": body,
            "text": text, "card": card, "files": files, "created_at": row["created_at"]}


def user_item(entry: Entry, task_id: str | None) -> dict:
    deleted = entry.deleted
    return {"who": "you", "id": entry.id, "task_id": task_id, "kind": "user", "body": None,
            "text": "[已删除]" if deleted else entry.content["text"],
            "card": None,
            "files": [] if deleted else entry.content.get("files", []),
            "created_at": entry.created_at}


def inbox_item(row: dict) -> dict:
    """你对正在做的任务说的、还没被读的一句（task_inbox 的一行）：照"你说的"显示，id 是 "inbox:<编号>"。"""
    return {"who": "you", "id": f"inbox:{row['id']}", "task_id": row["task_id"], "kind": "user", "body": None,
            "text": row["text"], "card": None, "files": list(row["files"]), "created_at": row["created_at"]}
