"""考题的程序指标（第 7.12 节"比什么"）：句子长短、确定词和不确定词、你从来不用的词、口头禅。
都是数出来的，不调模型。"每千字"按不算空白的字符数算。
"""
from __future__ import annotations
import re
from collections import Counter
from dataclasses import dataclass
from megent.search.tokenize import EN_STOP
CERTAIN = ("一定", "显然", "肯定", "必须", "毫无疑问", "certainly", "obviously", "definitely", "must", "clearly")
HEDGE = ("可能", "也许", "大概", "或许", "似乎", "maybe", "perhaps", "probably", "might", "possibly")
NEVER_CANDIDATES = ("赋能", "抓手", "闭环", "深入探讨", "不难看出", "值得注意的是", "delve", "leverage", "robust",
                    "seamless", "tapestry", "in conclusion")
CATCHPHRASES = 20
_CJK_RUN = re.compile(r"[\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff]+")
_EN_WORD = re.compile(r"[A-Za-z]{3,}")
_SENTENCE_END = re.compile(r"[。！？.!?\n]")
_ASCII_WORD = re.compile(r"[a-z]+")
@dataclass(frozen=True)
class CorpusStats:
    never_words: tuple[str, ...]        # NEVER_CANDIDATES 里你自己的文字中一次都没出现过的
    catchphrases: dict[str, float]      # 你最常用的 20 个两字词或英文词，每千字出现几次
def _chars(text: str) -> int:
    return sum(1 for c in text if not c.isspace())
def _per_k(count: int, chars: int) -> float:
    return count * 1000 / chars if chars else 0.0
def _bigrams(text: str) -> list[str]:
    out: list[str] = []
    for run in _CJK_RUN.findall(text):
        out.extend(run[i:i + 2] for i in range(len(run) - 1))
    return out
def _en_words(text: str) -> list[str]:
    return [w for w in (m.lower() for m in _EN_WORD.findall(text)) if w not in EN_STOP]
def _count_phrase(text: str, phrase: str) -> int:
    """不分大小写地数，允许重叠（"哈哈哈"里有两个"哈哈"）。"""
    hay, needle = text.casefold(), phrase.casefold()
    if not needle:
        return 0
    n, i = 0, hay.find(needle)
    while i >= 0:
        n += 1
        i = hay.find(needle, i + 1)
    return n
def _count_catchphrase(text: str, phrase: str) -> int:
    """口头禅和 corpus_stats 数法一致：英文按整词，中文按两字片段。"""
    if _ASCII_WORD.fullmatch(phrase):
        return sum(1 for w in _en_words(text) if w == phrase)
    return sum(1 for b in _bigrams(text) if b == phrase)
def corpus_stats(texts: list[str]) -> CorpusStats:
    joined = "\n".join(texts)
    never = tuple(w for w in NEVER_CANDIDATES if _count_phrase(joined, w) == 0)
    counts: Counter[str] = Counter()
    for text in texts:
        counts.update(_bigrams(text))
        counts.update(_en_words(text))
    chars = _chars(joined)
    top = sorted(counts.items(), key=lambda kv: (-kv[1], kv[0]))[:CATCHPHRASES]
    return CorpusStats(never_words=never, catchphrases={w: _per_k(n, chars) for w, n in top})
def sentence_len(text: str) -> float:
    """按 。！？.!? 和换行切句，平均每句几个字（不算空白）。"""
    lens = [_chars(s) for s in _SENTENCE_END.split(text)]
    lens = [n for n in lens if n > 0]
    return sum(lens) / len(lens) if lens else 0.0
def style_metrics(draft: str, reference: str, stats: CorpusStats) -> dict:
    chars = _chars(draft)
    ref_len, draft_len = sentence_len(reference), sentence_len(draft)
    gap = abs(draft_len - ref_len) / ref_len if ref_len else draft_len
    ratios = []
    for phrase, mine in stats.catchphrases.items():
        n = _count_catchphrase(draft, phrase)
        if n and mine > 0:
            ratios.append(_per_k(n, chars) / mine)
    return {
        "sentence_len_gap": gap,
        "certain": _per_k(sum(_count_phrase(draft, w) for w in CERTAIN), chars),
        "hedge": _per_k(sum(_count_phrase(draft, w) for w in HEDGE), chars),
        "never_used": sum(_count_phrase(draft, w) for w in stats.never_words),
        "catchphrase_ratio": max(ratios) if ratios else 0.0,
    }
