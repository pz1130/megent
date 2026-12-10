"""Whole-word safety tier inference and immutable floor enforcement for MCP connector functions."""
from __future__ import annotations

import re
from typing import Any

PAYMENT_EN: frozenset[str] = frozenset({
    "pay",
    "payment",
    "purchase",
    "checkout",
    "charge",
    "transfer",
    "refund",
    "buy",
    "subscribe",
    "subscription",
})
PAYMENT_ZH: tuple[str, ...] = ("付款", "支付", "转账", "购买", "下单", "订阅", "退款")

FORCED_THREE_EN: frozenset[str] = PAYMENT_EN | frozenset({
    "delete",
    "remove",
    "destroy",
    "drop",
    "erase",
    "trash",
    "purge",
    "wipe",
})
FORCED_THREE_ZH: tuple[str, ...] = PAYMENT_ZH + ("删除", "删掉", "清空")

_CAMEL_1 = re.compile(r"([a-z0-9])([A-Z])")
_CAMEL_2 = re.compile(r"([A-Z]+)([A-Z][a-z])")
_WORD_RE = re.compile(r"[A-Za-z0-9]+")


def words(text: str) -> set[str]:
    """Split identifiers (camelCase, snake_case, kebab-case, punctuation) into lowercase words."""
    expanded = _CAMEL_2.sub(r"\1 \2", _CAMEL_1.sub(r"\1 \2", text or ""))
    return {m.group(0).lower() for m in _WORD_RE.finditer(expanded)}


def has_word(text: str, en: frozenset[str], zh: tuple[str, ...]) -> bool:
    """Return True if any whole English word (allowing -s/-es plural) or Chinese keyword matches."""
    raw = text or ""
    if any(term in raw for term in zh):
        return True
    for w in words(raw):
        if w in en:
            return True
        if w.endswith("s") and w[:-1] in en:
            return True
        if w.endswith("es") and w[:-2] in en:
            return True
    return False


def is_payment(name: str, description: str) -> bool:
    """Return True if function name/description denotes payment, billing, or fund transfer."""
    return has_word(f"{name} {description}", PAYMENT_EN, PAYMENT_ZH)


def floor_tier(name: str, description: str) -> int:
    """Return minimum allowed tier (3 for destructive/payment actions, 1 otherwise)."""
    return 3 if has_word(f"{name} {description}", FORCED_THREE_EN, FORCED_THREE_ZH) else 1


def suggest_tier(name: str, description: str, hints: dict[str, Any] | None) -> int:
    """Determine initial suggested tier from name/description safety keywords and MCP annotations."""
    if floor_tier(name, description) == 3:
        return 3
    h = hints or {}
    if h.get("destructiveHint"):
        return 3
    if h.get("readOnlyHint"):
        return 1
    return 2
