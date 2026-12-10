"""作者判断（阶段 1 Task 19；设计第 4.2 节、第 4.4 节第 2 步、附录 H）。
解析脚本给的 Segment.author 是文档里的原始姓名（没有就是 ""）。这里按规则换成 user / other，之后才进材料库。
拿不准的一律判成 other：别人的话被记成你的，比少学一点更糟（Review Focus #3）。"""
from __future__ import annotations
import re
import unicodedata
from dataclasses import dataclass, replace
from email.utils import parseaddr
from megent.distill.parse import Parsed
from megent.materials.store import Segment

QUOTE_START = re.compile(r"^\s*(?:>|-{2,}\s*Original Message|-{2,}\s*原始邮件|发件人[:：]|From:\s|"
                         r"在.{1,40}写道[:：]|On .{1,80} wrote:)", re.IGNORECASE | re.MULTILINE)
_TRACKED = frozenset({"insertion", "deletion", "comment"})      # 各自带 w:author 的三类
_CJK = re.compile(r"[\u3400-\u9fff\uf900-\ufaff\U00020000-\U0003ffff]")
_CJK_SPLIT = re.compile(r"[\s,，<>]+")
_WS = re.compile(r"\s+")
_LOCAL_JOIN = ("", ".", "_", "-")


def _norm(s: str) -> str:
    return _WS.sub(" ", unicodedata.normalize("NFKC", s).casefold()).strip()


def _norm_names(names: list[str]) -> list[str]:
    return [n for n in (_norm(x) for x in names if isinstance(x, str)) if n]


def _match_one(value: str, name: str) -> bool:
    """value、name 都已 _norm 过。"""
    if not value or not name:
        return False
    if _CJK.search(name):
        return value == name or name in _CJK_SPLIT.split(value)
    return re.search(r"(?<!\w)" + re.escape(name) + r"(?!\w)", value) is not None


def _matches(value: object, norm_names: list[str]) -> bool:
    if not isinstance(value, str) or not value.strip() or not norm_names:
        return False
    if "@" not in value:
        v = _norm(value)
        return any(_match_one(v, n) for n in norm_names)
    # 邮件地址：显示名、@ 前面那段分别比。整串不比："Li Wei <li@example.com>" 不能因为域名里有 alex 就算你
    display, addr = parseaddr(value)
    d = _norm(display)
    if d and any(_match_one(d, n) for n in norm_names):
        return True
    local = _norm(addr.rsplit("@", 1)[0]) if "@" in addr else ""
    if not local:
        return False
    # @ 前面那段要整段等于名字（名字里的空格可写成 . _ -），"alex.wang" 不算用户
    return any(local == n.replace(" ", j) for n in norm_names for j in _LOCAL_JOIN)


def matches_name(value: str | None, names: list[str]) -> bool:
    return _matches(value, _norm_names(names))


def split_email_body(text: str) -> tuple[str, str]:
    """(你写的部分, 引用的部分)；没有引用时第二项为 ""。第一处引用开头（含以 > 开头的行）之后全算引用。"""
    m = QUOTE_START.search(text)
    if m is None:
        return text, ""
    g = m.group(0)
    start = m.start() + len(g) - len(g.lstrip())       # ^\s* 可能吞进前面的空行，从第一个非空白字符切
    return text[:start].rstrip(), text[start:]


def has_signature(text: str, names: list[str]) -> bool:
    """最后 6 个非空行里有一行就是你的名字，或以你的名字结尾（名字前面不能紧挨着字母、数字、汉字）。"""
    nn = _norm_names(names)
    if not nn:
        return False
    lines = [_norm(ln) for ln in text.splitlines() if ln.strip()][-6:]
    for ln in lines:
        for n in nn:
            if ln == n or re.search(r"(?<!\w)" + re.escape(n) + r"$", ln):
                return True
    return False


@dataclass(frozen=True)
class Authored:
    author_class: str            # user / other / mixed
    segments: list[Segment]      # 每段都定好 author


def _office_class(meta: dict, nn: list[str]) -> str | None:
    creator = meta.get("creator") if isinstance(meta.get("creator"), str) else ""
    lmb = meta.get("last_modified_by") if isinstance(meta.get("last_modified_by"), str) else ""
    creator, lmb = creator.strip(), lmb.strip()
    if not creator and not lmb:
        return None
    c_me, m_me = _matches(creator, nn), _matches(lmb, nn)
    if creator and c_me:
        return "user" if (m_me or not lmb) else "mixed"   # 你建的、别人最后改过：表里没有这一行，按 mixed（正文不算你的）
    if creator:
        return "mixed" if m_me else "other"
    return "user" if m_me else "other"


def _strip_others_insertions(segs: list[Segment]) -> list[Segment]:
    """你写的文档里别人的插入：段落正文里含着插入的文字（解析脚本把 w:ins 并进段落），
    从紧挨着它前面的那个段落里去掉，只留在它自己的 other 段里。去掉后段落空了就不要这一段。"""
    out: list[Segment] = []
    cur: int | None = None              # out 里最近一个正文段的下标
    for s in segs:
        if s.role not in _TRACKED:
            out.append(s)
            cur = len(out) - 1
            continue
        if s.role == "insertion" and s.author == "other" and cur is not None and s.text:
            p = out[cur]
            i = p.text.rfind(s.text)
            if i >= 0:
                out[cur] = replace(p, text=p.text[:i] + p.text[i + len(s.text):])
        out.append(s)
    return [s for s in out if s.role in _TRACKED or s.text.strip()]


def assign_authors(parsed: Parsed, names: list[str], mine_folder: bool) -> Authored:
    nn = _norm_names(names)
    segs = parsed.segments
    # 1. 邮件
    if parsed.email is not None:
        if not _matches(parsed.email.get("from"), nn):
            return Authored("other", [replace(s, author="other") for s in segs])
        out: list[Segment] = []
        for s in segs:
            if s.role != "email_body":
                out.append(replace(s, author="other"))
                continue
            own, quoted = split_email_body(s.text)
            if own.strip():
                out.append(replace(s, text=own, author="user"))
            if quoted.strip():
                out.append(Segment(f"{s.loc}#quoted", s.role, quoted, "other"))
        return Authored("user", out)

    def tracked(s: Segment) -> str:
        return "user" if _matches(s.author, nn) else "other"

    # 2. 有作者信息的 Office / PDF
    meta = parsed.meta if isinstance(parsed.meta, dict) else {}
    cls = _office_class(meta, nn)
    if cls is not None:
        body = "user" if cls == "user" else "other"
        out = [replace(s, author=tracked(s) if s.role in _TRACKED else body) for s in segs]
        if cls == "user":
            out = _strip_others_insertions(out)
        return Authored(cls, out)
    # 3. 没有作者信息：文件夹标了"都是我写的"，或者有你的署名。修订、批注上写着别人名字的仍算别人
    if mine_folder or has_signature("\n\n".join(s.text for s in segs), names):
        out = [replace(s, author=tracked(s) if (s.role in _TRACKED and s.author) else "user") for s in segs]
        return Authored("user", _strip_others_insertions(out))
    # 4. 其余
    return Authored("other", [replace(s, author="other") for s in segs])
