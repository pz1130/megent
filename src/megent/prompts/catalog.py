"""所有可编辑提示的清单，以及占位符的解析和检查。"""
from __future__ import annotations

import string
from dataclasses import dataclass
from typing import Literal

from megent.prompts import CURRENT_TASK_PROMPT, builtin, load_system_prompt
from megent.prompts.templates import ALL_IDS, load_default

Kind = Literal["task", "bg"]
Style = Literal["dollar", "none"]

MAX_PART_CHARS = 50_000


class PlaceholderSyntax(ValueError):
    pass


@dataclass(frozen=True)
class PromptItem:
    id: str
    kind: Kind
    section: str
    style: Style
    parts: tuple[str, ...]
    tested: bool


@dataclass(frozen=True)
class PartError:
    part: str
    missing: tuple[str, ...] = ()
    extra: tuple[str, ...] = ()
    syntax: bool = False
    empty: bool = False
    too_long: bool = False


_TEXT = ("text",)
_TESTED = {"task.system", "task.how_like_user.default", "task.how_like_user.lookup_first", "task.how_like_user.shared"}
_items: dict[str, PromptItem] | None = None


def items() -> dict[str, PromptItem]:
    global _items
    if _items is not None:
        return dict(_items)
    out: dict[str, PromptItem] = {}

    def add(i: str, kind: Kind, section: str, style: Style, parts: tuple[str, ...] = _TEXT) -> None:
        out[i] = PromptItem(i, kind, section, style, parts, i in _TESTED)

    add("task.system", "task", "body", "dollar")
    for i in ("task.how_like_user.default", "task.how_like_user.lookup_first", "task.how_like_user.shared"):
        add(i, "task", "body", "none")
    for t in ALL_IDS:
        add(f"bg.{t}", "bg", "bg", "dollar", ("system", "user"))
    _items = out
    return dict(out)


def item(item_id: str) -> PromptItem:
    return items()[item_id]


def default_version(item_id: str) -> str:
    it = item(item_id)
    if it.kind == "bg":
        return load_default(item_id[len("bg."):]).version
    return CURRENT_TASK_PROMPT


def default_parts(item_id: str, base: str | None = None) -> dict[str, str]:
    it = item(item_id)
    if item_id == "task.system":
        return {"text": load_system_prompt(base or CURRENT_TASK_PROMPT)}
    if it.kind == "bg":
        tpl = load_default(item_id[len("bg."):])
        return {"system": tpl.system, "user": tpl.user}
    how_like = {
        "task.how_like_user.default": builtin.HOW_LIKE_USER_DEFAULT,
        "task.how_like_user.lookup_first": builtin.HOW_LIKE_USER_LOOKUP_FIRST,
        "task.how_like_user.shared": builtin.HOW_LIKE_USER_SHARED,
    }
    if item_id in how_like:
        return {"text": how_like[item_id]}
    raise KeyError(item_id)


def placeholders(style: Style, text: str) -> set[str]:
    if style == "none":
        return set()
    names: set[str] = set()
    if style == "dollar":
        for m in string.Template.pattern.finditer(text):
            if m.group("invalid") is not None:
                raise PlaceholderSyntax(f"invalid placeholder at {m.start()}")
            name = m.group("named") or m.group("braced")
            if name:
                names.add(name)
        return names
    raise ValueError(f"unsupported placeholder style: {style}")


def check(item_id: str, parts: dict[str, str], against: dict[str, str] | None = None) -> list[PartError]:
    it = item(item_id)
    if set(parts) != set(it.parts):
        raise ValueError(f"parts must be exactly {list(it.parts)}, got {sorted(parts)}")
    ref = against if against is not None else default_parts(item_id)
    errors: list[PartError] = []
    for name in it.parts:
        text = parts[name]
        empty = not text.strip()
        too_long = len(text) > MAX_PART_CHARS
        syntax = False
        new: set[str] = set()
        try:
            new = placeholders(it.style, text)
        except PlaceholderSyntax:
            syntax = True
        old: set[str] = set()
        try:
            old = placeholders(it.style, ref.get(name, ""))
        except PlaceholderSyntax:
            pass
        missing = tuple(sorted(old - new)) if not syntax else ()
        extra = tuple(sorted(new - old)) if not syntax else ()
        if empty or too_long or syntax or missing or extra:
            errors.append(PartError(name, missing, extra, syntax, empty, too_long))
    return errors
