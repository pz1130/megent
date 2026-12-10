"""秘密识别与脱敏（设计 8.3、9.2）。

文字先拆成片段列表（str 或 Redacted），每条规则只在还是 str 的片段里找，
命中处切开、中间换成 Redacted(kind)；全部规则跑完再拼回文字。
不用占位符：占位符本身会被后面的规则（\\S）匹配到，原文里有同样的字节时也会被误换。
"""
from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from typing import Any, Callable, Iterable

PATTERNS: list[tuple[str, re.Pattern, int]] = [
    ("private_key", re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----[\s\S]*?-----END [A-Z ]*PRIVATE KEY-----"), 0),
    ("anthropic", re.compile(r"sk-ant-[A-Za-z0-9_\-]{20,}"), 0),
    ("openai", re.compile(r"sk-(?:proj-)?[A-Za-z0-9_\-]{20,}"), 0),
    ("aws", re.compile(r"AKIA[0-9A-Z]{16}"), 0),
    ("google", re.compile(r"AIza[0-9A-Za-z_\-]{35}"), 0),
    ("github", re.compile(r"gh[pousr]_[A-Za-z0-9]{36,}"), 0),
    ("slack", re.compile(r"xox[abposr]-[A-Za-z0-9\-]{10,}"), 0),
    ("assignment", re.compile(r"(?i)(api[_-]?key|secret|password|passwd|token|授权码|密码)\s*[:=：]\s*(\S{8,})"), 2),
]

MIN_KNOWN_LEN = 8


@dataclass
class RedactResult:
    text: str
    hits: list[str] = field(default_factory=list)


@dataclass(frozen=True)
class Redacted:
    kind: str


def _apply(parts: list, kind: str, pattern: re.Pattern, group: int) -> list:
    out: list = []
    for part in parts:
        if not isinstance(part, str):
            out.append(part)
            continue
        pos = 0
        for m in pattern.finditer(part):
            start, end = m.span(group)
            if start > pos:
                out.append(part[pos:start])
            out.append(Redacted(kind))
            pos = end
        if pos < len(part):
            out.append(part[pos:])
    return out


class Redactor:
    def __init__(self, known_values: Callable[[], Iterable[str]] = lambda: ()):
        # 只读内存清单；绝不在这里读钥匙串（会弹窗卡住控制服务）
        self._known_values = known_values

    def _known_pattern(self) -> re.Pattern | None:
        values = {v for v in self._known_values() if isinstance(v, str) and len(v) >= MIN_KNOWN_LEN}
        if not values:
            return None
        # 从长到短：避免短值先把长值的一部分换掉
        return re.compile("|".join(re.escape(v) for v in sorted(values, key=len, reverse=True)))

    def redact(self, text: str) -> RedactResult:
        parts: list = [text]
        known = self._known_pattern()
        rules = ([("known", known, 0)] if known else []) + PATTERNS
        for kind, pattern, group in rules:
            parts = _apply(parts, kind, pattern, group)
        hits: list[str] = []
        pieces: list[str] = []
        for part in parts:
            if isinstance(part, Redacted):
                if part.kind not in hits:
                    hits.append(part.kind)
                pieces.append(f"[已脱敏:{part.kind}]")
            else:
                pieces.append(part)
        return RedactResult("".join(pieces), hits)

    def _walk(self, obj: Any, hits: list[str]) -> Any:
        if isinstance(obj, str):
            r = self.redact(obj)
            hits.extend(h for h in r.hits if h not in hits)
            return r.text
        if isinstance(obj, dict):
            out: dict = {}
            for k, v in obj.items():
                nk = self._walk(k, hits) if isinstance(k, str) else k   # 键也可能是秘密（工具调用入参 JSON）
                if nk in out:   # 脱敏后撞键：两个都留，后来的加 " #2"、" #3"，绝不丢值
                    n = 2
                    while f"{nk} #{n}" in out:
                        n += 1
                    nk = f"{nk} #{n}"
                out[nk] = self._walk(v, hits)
            return out
        if isinstance(obj, list):
            return [self._walk(v, hits) for v in obj]
        if isinstance(obj, tuple):
            return tuple(self._walk(v, hits) for v in obj)
        return obj

    def redact_obj(self, obj: Any) -> Any:
        return self._walk(obj, [])

    def redact_json(self, text: str) -> RedactResult:
        """给"内容是一段 JSON 的字符串"用：脱敏后仍是合法 JSON。"""
        try:
            obj = json.loads(text)
        except (ValueError, TypeError):
            return self.redact(text)
        hits: list[str] = []
        out = self._walk(obj, hits)
        return RedactResult(json.dumps(out, ensure_ascii=False), hits)
