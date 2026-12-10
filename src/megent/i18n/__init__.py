"""界面文字：翻译目录里每种语言一份 <lang>.json（附录 F），代码里只引用键。"""
from __future__ import annotations
import json
import re
import string
from datetime import date, datetime
from functools import lru_cache
from importlib.resources import files
_FIRST_LANG = "zh-Hans"
_default_lang = _FIRST_LANG
class MissingString(KeyError):
    """目录里没有这个键。"""
def _root():
    """翻译目录。平时是包里的 megent/i18n；测试可以换成别的目录。"""
    return files("megent.i18n")
@lru_cache(maxsize=None)
def _load_at(root, lang: str) -> dict[str, str]:
    return json.loads(root.joinpath(f"{lang}.json").read_text(encoding="utf-8"))
@lru_cache(maxsize=None)
def _langs_at(root) -> tuple[str, ...]:
    names = sorted(f.name[:-len(".json")] for f in root.iterdir() if f.name.endswith(".json"))
    if _FIRST_LANG in names:
        names.remove(_FIRST_LANG)
        names.insert(0, _FIRST_LANG)
    return tuple(names)
def _load(lang: str) -> dict[str, str]:
    """缓存按 (_root(), lang) 记，换了目录自然读新的。"""
    return _load_at(_root(), lang)
def _cache_clear() -> None:
    _load_at.cache_clear()
    _langs_at.cache_clear()
_load.cache_clear = _cache_clear  # type: ignore[attr-defined]
def available_langs() -> tuple[str, ...]:
    """翻译目录里有哪些 <lang>.json，zh-Hans 排第一。"""
    return _langs_at(_root())
def load_catalog(lang: str) -> dict[str, str]:
    if lang not in available_langs():
        raise ValueError(f"unsupported language: {lang}")
    return dict(_load(lang))
def set_default_lang(lang: str) -> None:
    global _default_lang
    if lang not in available_langs():
        raise ValueError(f"unsupported language: {lang}")
    _default_lang = lang
def t(key: str, lang: str | None = None, **fmt) -> str:
    lang = lang or _default_lang
    if lang not in available_langs():
        raise ValueError(f"unsupported language: {lang}")
    try:
        template = _load(lang)[key]
    except KeyError:
        raise MissingString(key) from None
    return template.format(**fmt)


def placeholders_of(template: str) -> set[str]:
    """Return the set of format field names inside an i18n template string."""
    return {field for _, field, _, _ in string.Formatter().parse(template) if field}
# ---- 日期、数字 ----
def fmt_date(d: date | datetime, lang: str | None = None) -> str:
    return d.strftime(t("format.date", lang))
def fmt_datetime(d: datetime, lang: str | None = None) -> str:
    return d.strftime(t("format.datetime", lang))
def fmt_number(n: float, lang: str | None = None, decimals: int = 0) -> str:
    s = f"{n:,.{decimals}f}"
    # 先换成占位字符，免得两次替换互相影响（比如千位符是 "."、小数点是 ","）
    s = s.replace(",", "\x00").replace(".", "\x01")
    return s.replace("\x00", t("format.group", lang)).replace("\x01", t("format.decimal", lang))
# ---- 命令词：所有语言都认 ----
def _cmd_key(key: str) -> str:
    return key if key.startswith("cmd.") else "cmd." + key
def command_matches(key: str, text: str) -> re.Match | None:
    """所有语言的 cmd.<key> 都试一遍：去掉首尾空白后整句匹配，不分大小写（附录 F）。
    key 写 "skip" 或 "cmd.skip" 都行。"""
    s = (text or "").strip()
    k = _cmd_key(key)
    for lang in available_langs():
        pattern = _load(lang).get(k)
        if pattern:
            m = re.fullmatch(pattern, s, re.IGNORECASE)
            if m is not None:
                return m
    return None
def command_search(key: str, text: str) -> re.Match | None:
    """和 command_matches 一样试所有语言，但用 re.search：话里任何地方出现就算（例如 cmd.continue_last）。"""
    s = text or ""
    k = _cmd_key(key)
    for lang in available_langs():
        pattern = _load(lang).get(k)
        if pattern:
            m = re.search(pattern, s, re.IGNORECASE)
            if m is not None:
                return m
    return None
def drawer_from_word(word: str) -> str | None:
    """用各语言的 cmd.drawer_words（"bank=银行;personal=个人;both=两边"）把说法换成抽屉值；不认识返回 None。"""
    w = (word or "").strip().casefold()
    if not w:
        return None
    for lang in available_langs():
        for pair in (_load(lang).get("cmd.drawer_words") or "").split(";"):
            value, _, said = pair.partition("=")
            if said and said.strip().casefold() == w:
                return value.strip()
    return None
def lang_by_name(name: str) -> str | None:
    """用各语言的 cmd.lang_names（"|" 分隔）把"英文"/"Chinese"换成语言代码；不认识返回 None。"""
    n = (name or "").strip().casefold()
    if not n:
        return None
    for lang in available_langs():
        names = (_load(lang).get("cmd.lang_names") or "").split("|")
        if any(x.strip().casefold() == n for x in names if x.strip()):
            return lang
    return None
