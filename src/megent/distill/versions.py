"""你自己的几个版本：认出是同一份文件的不同版本、排先后、做出两版之间的"改动"段（阶段 1 Task 19；第 4.4 节第 2 步）。"""
from __future__ import annotations
import difflib
import posixpath
import re
from megent.materials.store import Segment

_P = r"[\s_\-]*"
# 顺序不能换：带括号的先删，否则"（终稿）"只剩一对空括号
_MARKS = [
    re.compile(_P + r"[（(]\s*(?:\d+|终稿|定稿|final)\s*[）)]", re.IGNORECASE),
    re.compile(_P + r"(?<![a-z])(?:v|ver|version)\s*\d+(?:\.\d+)*", re.IGNORECASE),
    re.compile(_P + r"(?<![a-z])(?:final|终稿|定稿|修订版?|修改版?|副本|copy)(?![a-z])", re.IGNORECASE),
    re.compile(_P + r"(?<!\d)\d{4}[-_.]?\d{2}[-_.]?\d{2}(?!\d)"),
    re.compile(_P + r"(?<!\d)\d{6}(?!\d)"),
]
_VERSION = re.compile(r"(?<![a-z])(?:v|ver|version)\s*(\d+(?:\.\d+)*)", re.IGNORECASE)
_DATE8 = re.compile(r"(?<!\d)(\d{4})[-_.]?(\d{2})[-_.]?(\d{2})(?!\d)")
_DATE6 = re.compile(r"(?<!\d)(\d{6})(?!\d)")
_SKIP_ROLES = frozenset({"insertion", "deletion", "comment"})


def _split(rel_path: str) -> tuple[str, str, str]:
    d, name = posixpath.split(rel_path)
    stem, ext = posixpath.splitext(name)
    return d, stem, ext


def version_key(rel_path: str) -> str:
    d, stem, ext = _split(rel_path)
    s = stem
    for p in _MARKS:
        s = p.sub("", s)
    s = s.strip()
    if not s:                 # 名字整个就是日期或版本号（"20261003.docx"）：不拿它和别的文件归成一组
        s = stem
    return posixpath.join(d, s + ext) if d else s + ext


def _name_date(stem: str) -> str:
    m = _DATE8.search(stem)
    if m:
        return "".join(m.groups())
    m = _DATE6.search(stem)
    if not m:
        return ""
    s = m.group(1)
    mm, dd = int(s[2:4]), int(s[4:6])
    if 1 <= mm <= 12 and 1 <= dd <= 31:
        return "20" + s                      # YYMMDD
    if s[:2] in ("19", "20") and 1 <= int(s[4:6]) <= 12:
        return s + "00"                      # YYYYMM
    return "20" + s


def version_rank(rel_path: str, meta: dict) -> tuple:
    """(版本号, 名字里的日期, meta["modified"], rel_path)。版本号是整数元组，没有就是 (0,)。"""
    _, stem, _ = _split(rel_path)
    found = _VERSION.findall(stem)
    ver = tuple(int(x) for x in found[-1].split(".")) if found else (0,)
    modified = meta.get("modified") if isinstance(meta, dict) else None
    return ver, _name_date(stem), modified if isinstance(modified, str) else "", rel_path


def revision_segments(old: list[Segment], new: list[Segment], old_label: str, new_label: str) -> list[Segment]:
    """只比你写的正文段：别人的段（批注、引用）不能借"改动"变成你的；修订里删去的文字不能成"改后"。"""
    o = [s for s in old if s.author == "user" and s.role not in _SKIP_ROLES]
    n = [s for s in new if s.author == "user" and s.role not in _SKIP_ROLES]
    sm = difflib.SequenceMatcher(None, [s.text for s in o], [s.text for s in n], autojunk=False)
    out: list[Segment] = []
    for tag, i1, i2, j1, j2 in sm.get_opcodes():
        if tag == "equal":
            continue
        before = "\n".join(s.text for s in o[i1:i2]) or "（没有）"
        after = "\n".join(s.text for s in n[j1:j2]) or "（删去）"
        loc = n[j1].loc if j2 > j1 else o[i1].loc
        out.append(Segment(f"{old_label}->{new_label}:{loc}", "revision", f"改前：{before}\n改后：{after}", "user"))
    return out
