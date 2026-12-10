"""中英文全文检索的切词：建索引用 bigram，查询用 jieba 切词。

- 建索引侧（`index_text`）：把连续的 CJK 字切成重叠的二元组（bigram），其余部分原样
  交给 FTS5 的 `porter unicode61` 分词器处理。不依赖词典，保证任意两字组合都能命中。
- 查询侧（`query_phrases` / `build_match`）：用 jieba 切词，把词典词变成 bigram 短语，
  这样 "长江大桥" 查的是 "长江 江大 大桥" 这个有序短语，而不是三个独立的二元组。
"""
from __future__ import annotations

import re
import threading
import time
import unicodedata
from typing import Iterable

import jieba

# jieba 默认会往 stderr 打初始化日志；60 是 logging.CRITICAL+，彻底静音（计划要求）。
jieba.setLogLevel(60)

# jieba 的词典一载入就常驻约 68 MB，而它只在查询时用（建索引不用）。闲着这么久就放掉，下次查询再载入
# （从缓存文件读，约 0.2 秒），切出来的词和一直留着一模一样。
IDLE_RELEASE_S = 600.0
_lock = threading.Lock()
_tokenizer: jieba.Tokenizer | None = None
_last_use = 0.0
_release_timer: threading.Timer | None = None
_user_words: list[str] = []


def _release_if_idle() -> None:
    global _tokenizer, _release_timer
    with _lock:
        _release_timer = None
        if _tokenizer is None:
            return
        idle = time.monotonic() - _last_use
        if idle >= IDLE_RELEASE_S:
            _tokenizer = None          # 正在切词的调用手里还拿着它，切完才真正放掉
            return
        _arm_release(IDLE_RELEASE_S - idle)


def _arm_release(delay: float) -> None:
    """持锁调用。"""
    global _release_timer
    if _release_timer is None:
        _release_timer = threading.Timer(delay, _release_if_idle)
        _release_timer.daemon = True
        _release_timer.start()


def _lcut(text: str) -> list[str]:
    global _tokenizer, _last_use
    with _lock:
        if _tokenizer is None:
            _tokenizer = jieba.Tokenizer()
            for w in _user_words:
                _tokenizer.add_word(w)
        tokenizer = _tokenizer
        _last_use = time.monotonic()
        _arm_release(IDLE_RELEASE_S)
    return tokenizer.lcut(text)

# CJK 字范围（计划给定）：基本区、扩展 A、兼容表意文字。
_CJK = r"[㐀-䶿一-鿿豈-﫿]"
_CJK_RUN = re.compile(f"{_CJK}+")
_CJK_CHAR = re.compile(_CJK)

ZH_STOP = {"的", "了", "在", "是", "我", "你", "他", "她", "它", "们", "这", "那", "和", "与", "及", "或",
           "就", "都", "也", "还", "把", "被", "给", "一个", "什么", "怎么", "吗", "呢", "吧", "啊", "我的", "你的"}
EN_STOP = {"the", "a", "an", "of", "to", "in", "on", "for", "and", "or", "is", "are", "was", "were", "be",
           "with", "at", "by", "from", "this", "that", "it", "as", "my", "your"}


def normalize(text: str) -> str:
    """Unicode NFKC 归一化：全角转半角、兼容字符折叠等。"""
    return unicodedata.normalize("NFKC", text)


def _bigrams(run: str) -> list[str]:
    """一段纯 CJK 文本切成重叠二元组；长度 1 时原样返回单字。"""
    if len(run) == 1:
        return [run]
    return [run[i:i + 2] for i in range(len(run) - 1)]


def index_text(text: str) -> str:
    """交给 FTS5 索引的文本：CJK 连续段切成重叠 bigram，其余原样，空格连接。"""
    text = normalize(text)
    pieces: list[str] = []
    pos = 0
    for m in _CJK_RUN.finditer(text):
        # CJK 段之前的"其余"部分：按空白切开，原样保留（标点交给 unicode61 处理）。
        other = text[pos:m.start()]
        pieces.extend(other.split())
        pieces.extend(_bigrams(m.group()))
        pos = m.end()
    pieces.extend(text[pos:].split())
    return " ".join(pieces)


def _han_bigram_phrase(word: str) -> str:
    """把一个 CJK 词变成 bigram 短语字符串（不带外层引号）。"""
    return " ".join(_bigrams(word))


def _query_terms(text: str) -> list[str]:
    """查询侧切词的核心：返回短语内容（不带引号），已去停用词、去单字、去空白。

    - CJK 词（长度 >= 2）：一个 bigram 短语，如 "长江 江大 大桥"。
    - 其余片段：抠出字母/数字串（小写），去 EN_STOP，每个成一个词。
    """
    text = normalize(text)
    terms: list[str] = []
    for piece in _lcut(text):
        if not piece.strip():
            continue
        if _CJK_CHAR.search(piece):
            # jieba 会把连续 CJK 切成一个个词；只保留纯 CJK 且长度 >= 2 的词。
            han = "".join(_CJK_CHAR.findall(piece))
            if han in ZH_STOP:
                continue
            if len(han) >= 2:
                terms.append(_han_bigram_phrase(han))
            # 长度 1 的单字：丢弃（计划要求）。
        else:
            for word in re.findall(r"[0-9A-Za-z]+", piece.lower()):
                if word in EN_STOP:
                    continue
                terms.append(word)
    return terms


def query_phrases(text: str) -> list[str]:
    """一条说法切出的 FTS5 短语列表，每个已加上双引号。"""
    return [f'"{t}"' for t in _query_terms(text)]


def build_match(queries: list[str]) -> str | None:
    """把 1-3 条说法合并成一个 MATCH 表达式，按出现顺序去重，用 OR 连接。

    没有任何可切词内容时返回 None。
    """
    seen: set[str] = set()
    ordered: list[str] = []
    for q in queries:
        for phrase in query_phrases(q):
            if phrase not in seen:
                seen.add(phrase)
                ordered.append(phrase)
    if not ordered:
        return None
    return " OR ".join(ordered)


def add_user_words(words: Iterable[str]) -> None:
    """把词加入 jieba用户词典，只影响查询侧切词。词典放掉再载入时这些词也会再加上。"""
    with _lock:
        for w in words:
            _user_words.append(w)
            if _tokenizer is not None:
                _tokenizer.add_word(w)


def is_single_char_query(queries: list[str]) -> bool:
    """去停用词后只剩一个 Han 单字时为 True。

    此时 `build_match` 会返回 None（单字被丢弃），但本函数据此可区分"查了一个单字"
    和"什么都没查到"。
    """
    text = normalize(" ".join(queries))
    han_singles: list[str] = []
    for piece in _lcut(text):
        if not piece.strip():
            continue
        if _CJK_CHAR.search(piece):
            han = "".join(_CJK_CHAR.findall(piece))
            if han in ZH_STOP:
                continue
            han_singles.append(han)
        else:
            if re.findall(r"[0-9A-Za-z]+", piece.lower()):
                # 有英文/数字内容，就不是"单字查询"。
                return False
    return len(han_singles) == 1 and len(han_singles[0]) == 1
