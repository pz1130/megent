"""卡片在飞书里的样子（飞书卡片 JSON 2.0）。按钮回调的写法在 Task 27 实测确认。"""
from __future__ import annotations

from megent.cards import Card
from megent.outbox import render_text


def _header(card: Card) -> dict:
    return {"title": {"tag": "plain_text", "content": render_text(card.prompt)}}


def render_card(card: Card, image_key: str | None = None) -> dict:
    elements: list[dict] = []
    if image_key:
        elements.append({"tag": "img", "img_key": image_key, "alt": {"tag": "plain_text", "content": ""}})
    elements.extend(
        {"tag": "button", "text": {"tag": "plain_text", "content": o.text()}, "type": "default",
         "behaviors": [{"type": "callback", "value": {"card_id": card.id, "option": o.id}}]}
        for o in card.options
    )
    return {"schema": "2.0", "header": _header(card), "body": {"elements": elements}}


def render_resolved(card: Card, text: str) -> dict:
    return {"schema": "2.0", "header": _header(card),
            "body": {"elements": [{"tag": "markdown", "content": text}]}}
