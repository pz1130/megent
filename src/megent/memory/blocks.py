"""地图的块和小项（附录 I）。代码里用英文键；界面上用 i18n 的 map.*、sub.*。"""
from __future__ import annotations

BLOCKS: dict[str, tuple[str, ...]] = {
    "identity": ("identity.name", "identity.org", "identity.study", "identity.family"),
    "people": ("people.boss", "people.colleagues", "people.vendors", "people.audit",
               "people.family", "people.friends"),
    "projects": ("projects.goal", "projects.status", "projects.deadline", "projects.next", "projects.waiting"),
    "expertise": ("expertise.fields", "expertise.depth", "expertise.standards"),
    "working": ("working.start", "working.tools", "working.acceptance", "working.files"),
    "speaking": ("speaking.words", "speaking.never", "speaking.zh", "speaking.en", "speaking.audience",
                 "speaking.refuse", "speaking.pushed"),
    "deciding": ("deciding.priority", "deciding.pace", "deciding.challenged", "deciding.tradeoff",
                 "deciding.redlines"),
    "life": ("life.routine", "life.prefs", "life.family", "life.hobbies"),
    "collab": ("collab.reporting", "collab.when", "collab.dislikes", "collab.never"),
}

# 能标为 "both"（两边都管）的块：说话方式、做事习惯这类通用做法（第 2.4 节）。
BOTH_OK_BLOCKS = frozenset({"working", "speaking", "deciding", "collab"})
# 别人写的材料只能进的块。
OTHER_MATERIAL_BLOCKS = frozenset({"people", "projects", "expertise"})
# "说的和做的"要核对的块（第 8.6 节）。
SELF_CHECK_BLOCKS = frozenset({"speaking", "working", "deciding"})
# "不问私事"的块（第 5.4 节）。
PRIVATE_BLOCKS = frozenset({"life"})


def block_of(sub_item: str) -> str:
    return sub_item.split(".", 1)[0]
