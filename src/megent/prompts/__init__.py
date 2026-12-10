"""系统提示（第 7.3 节）。每个任务记下自己用的提示版本。"""
from __future__ import annotations
import importlib.resources as resources
from string import Template
from typing import TYPE_CHECKING
from megent.i18n import t
from megent.prompts.builtin import HOW_LIKE_USER_DEFAULT, HOW_LIKE_USER_LOOKUP_FIRST, HOW_LIKE_USER_SHARED
if TYPE_CHECKING:
    from megent.memory.recall import Layer1
    from megent.personas import Persona
CURRENT_TASK_PROMPT = "stage5-2"
RETIRED_TASK_PROMPTS = frozenset({"stage0-1", "stage1-1", "stage2-1", "stage2-2", "stage3-1", "stage4-1", "stage5-1"})
_FILES = {"stage5-2": "task_system.md"}
FAST_FILE = "task_system_fast.md"     # 极速模式：不跟提示版本走，也不进提示词编辑页
HOW_LIKE_USER = {False: HOW_LIKE_USER_DEFAULT + HOW_LIKE_USER_SHARED, True: HOW_LIKE_USER_LOOKUP_FIRST + HOW_LIKE_USER_SHARED}
NO_PROJECT = "（没有指定）"
def task_text(item_id: str, set_version: str | None) -> str:
    from megent.prompts import catalog
    from megent.prompts.book import active
    book = active()
    if book is not None:
        return book.task_text(item_id, set_version or book.current_set())
    return catalog.default_parts(item_id, base=set_version if set_version in _FILES or set_version in RETIRED_TASK_PROMPTS else None)["text"]
def task_version_of(conn, task_id: str | None) -> str | None:
    if not task_id:
        return None
    row = conn.execute("SELECT prompt_version FROM tasks WHERE id = ?", (task_id,)).fetchone()
    return row[0] if row else None
def _join(a: str, b: str) -> str:
    return a.rstrip("\n") + "\n" + b
def load_system_prompt(version: str) -> str:
    name = _FILES.get(CURRENT_TASK_PROMPT if version in RETIRED_TASK_PROMPTS else version)
    if name is None:
        raise ValueError(f"unknown prompt version: {version}")
    return resources.files("megent.prompts").joinpath(name).read_text(encoding="utf-8")
def _compose_fast(*, drawer: str, project: str | None, lang: str, layer1: Layer1,
                  persona: Persona | None) -> str:
    template = resources.files("megent.prompts").joinpath(FAST_FILE).read_text(encoding="utf-8")
    style = layer1.text.strip()
    text = Template(template).substitute(
        who_line=_who_line(persona),
        drawer_name=t(f"drawer.{drawer}", lang),
        project=project or NO_PROJECT,
        lang_name=t("lang.name", lang),
        style=f"\n## 用户的做事风格\n{style}" if style else "",
    )
    return text.rstrip() + "\n"


def _who_line(persona: Persona | None) -> str:
    from megent.personas import DEFAULT_PERSONA
    if persona is None or persona.id == DEFAULT_PERSONA:
        return "你是用户的分身，不是通用助手。"
    desc = f"{persona.name}（{persona.about}）" if persona.about else persona.name
    return f"你是 {desc}的分身，替用户做事，不是通用助手。按 {persona.name} 会做的方式做事。"


def compose_system_prompt(version: str, *, drawer: str, project: str | None, lang: str,
                          layer1: Layer1, lookup_first: bool = False,
                          persona: Persona | None = None, mode: str = "normal") -> str:
    """按顺序拼好主提示、用户规则和本任务参考。极速任务（mode="fast"）只给身份、环境和用户的做事风格。"""
    if mode == "fast":
        return _compose_fast(drawer=drawer, project=project, lang=lang, layer1=layer1, persona=persona)
    template = task_text("task.system", version)
    how_head = task_text("task.how_like_user.lookup_first" if lookup_first else "task.how_like_user.default", version)
    how_shared = task_text("task.how_like_user.shared", version)
    text = Template(template).substitute(
        who_line=_who_line(persona),
        drawer_name=t(f"drawer.{drawer}", lang),
        project=project or NO_PROJECT,
        lang_name=t("lang.name", lang),
        layer1=layer1.text,
        how_like_user=_join(how_head, how_shared),
    )
    return text.rstrip() + "\n"      # 第 ① 层为空时不留空行
