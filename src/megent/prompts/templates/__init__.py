"""带版本的后台调用模板（第 8 节）。

每个模板是一个 `<id>.md` 文件，和本加载器放在同一个资源目录里，
用 `importlib.resources.files(__package__)` 读取。文件格式见 README/计划：

    id: extract
    version: extract-1
    ## system
    ……
    ## user
    ……$items……

占位符用 `$name`，字面量 `$` 写作 `$$`；`render` 用 string.Template.substitute，
缺任何一个值都会抛 KeyError。system 里只放指令（中文），所有原始素材/引用内容
一律作为数据放进 user。
"""
from __future__ import annotations

import importlib.resources as resources
from dataclasses import dataclass
from string import Template as _StringTemplate

ALL_IDS: tuple[str, ...] = (
    "route",
    "extract",
    "relate",
    "said_vs_did",
    "copyme_ask",
    "sketch",
    "chapter",
    "review",
    "overview",
    "exam_write",
    "exam_score",
    "exam_judge",
    "exam_questions",
    "task_summary",
    "task_profile",
    "habit_observe",
    "habit_propose",
    "schedule_parse",
    "schedule_edit",
    "bg_judge",
    "tidy_conflict",
    "tidy_same_meaning",
    "reflect",
    "skill_intro",
    "skill_export",
    "skill_privacy",
    "plugin_intro",
)


@dataclass(frozen=True)
class Template:
    id: str
    version: str
    system: str
    user: str

    def render(self, **values: str) -> tuple[str, str]:
        """渲染 (system, user)。缺少任何被引用的占位符会抛 KeyError。"""
        system = _StringTemplate(self.system).substitute(values)
        user = _StringTemplate(self.user).substitute(values)
        return system, user


def _parse(text: str) -> tuple[str, str, str, str]:
    """返回 (id, version, system, user)。"""
    lines = text.splitlines()
    tid: str | None = None
    version: str | None = None
    system_lines: list[str] = []
    user_lines: list[str] = []
    section: str | None = None  # None / "system" / "user"
    for line in lines:
        if section is None:
            stripped = line.strip()
            if stripped.startswith("id:"):
                tid = stripped[len("id:"):].strip()
                continue
            if stripped.startswith("version:"):
                version = stripped[len("version:"):].strip()
                continue
            if stripped == "## system":
                section = "system"
                continue
            # 在遇到第一个 ## system 之前，忽略其它行
            continue
        if line.strip() == "## user":
            section = "user"
            continue
        if line.strip() == "## system":
            section = "system"
            continue
        if section == "system":
            system_lines.append(line)
        elif section == "user":
            user_lines.append(line)
    if tid is None or version is None:
        raise ValueError("template missing id/version header")
    return tid, version, "\n".join(system_lines).strip(), "\n".join(user_lines).strip()


def load(template_id: str) -> Template:
    from megent.prompts.book import active
    book = active()
    if book is not None:
        return book.template(template_id)
    return load_default(template_id)


def load_default(template_id: str) -> Template:
    """读取 `<id>.md`（当前版本），拆分 ## system / ## user 两段并去掉首尾空白。"""
    path = resources.files(__package__).joinpath(f"{template_id}.md")
    text = path.read_text(encoding="utf-8")
    tid, version, system, user = _parse(text)
    return Template(id=tid, version=version, system=system, user=user)
