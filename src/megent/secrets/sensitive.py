"""证件号、银行卡号、住址、密钥的识别（第 4.4 节第 3 步；附录 G）。

密钥按 Redactor 的规则（已知值 + PATTERNS）；证件号、银行卡号、住址按本模块的规则。
find_sensitive 返回按起点排序、不重叠的命中；重叠时留先开始的，起点相同留更长的。
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import date

from megent.secrets.redact import MIN_KNOWN_LEN, PATTERNS, Redactor


@dataclass(frozen=True)
class Finding:
    kind: str            # "secret" | "cn_id" | "bank_card" | "address"
    start: int
    end: int


_ID_RE = re.compile(r"(?<!\d)\d{17}[\dXx](?!\d)")
_ID_WEIGHTS = (7, 9, 10, 5, 8, 4, 2, 1, 6, 3, 7, 9, 10, 5, 8, 4, 2)
_ID_CHECK = "10X98765432"

_CARD_RE = re.compile(r"(?<![\d-])(?:\d{4}[ -]?){3}\d{4}(?:\d{1,3})?(?![\d-])")

_ADDR_CN = re.compile(
    r"(?:省|市|区|县|镇|乡|街道)[^\s，。,；;]{0,30}?(?:路|街|道|巷|弄|里)\s*\d+\s*号"
    r"(?:[^\s，。,；;]{0,12}?\d+\s*(?:室|楼|栋|幢|单元))*")
_ADDR_EN = re.compile(
    r"\b\d{1,5}\s+[A-Z][a-z]+(?:\s+[A-Z][a-z]+)*\s+"
    r"(?:Street|St|Road|Rd|Avenue|Ave|Lane|Ln|Boulevard|Blvd|Drive|Dr)\b")


def _id_valid(s: str) -> bool:
    total = sum(int(c) * w for c, w in zip(s[:17], _ID_WEIGHTS))
    if _ID_CHECK[total % 11] != s[17].upper():
        return False
    try:
        date(int(s[6:10]), int(s[10:12]), int(s[12:14]))
    except ValueError:
        return False
    return True


def _luhn_ok(digits: str) -> bool:
    total, alt = 0, False
    for ch in reversed(digits):
        d = int(ch)
        if alt:
            d *= 2
            if d > 9:
                d -= 9
        total += d
        alt = not alt
    return total % 10 == 0


def _secret_spans(text: str, redactor: Redactor) -> list[tuple[int, int]]:
    spans: list[tuple[int, int]] = []
    # 已知值：按长度从长到短
    values = sorted({v for v in redactor._known_values() if isinstance(v, str) and len(v) >= MIN_KNOWN_LEN},
                    key=len, reverse=True)
    if values:
        kp = re.compile("|".join(re.escape(v) for v in values))
        for m in kp.finditer(text):
            spans.append((m.start(), m.end()))
    # 格式规则
    for _kind, pattern, group in PATTERNS:
        for m in pattern.finditer(text):
            spans.append(m.span(group))
    return spans


def find_sensitive(text: str, redactor: Redactor) -> list[Finding]:
    raw: list[Finding] = []
    for start, end in _secret_spans(text, redactor):
        raw.append(Finding("secret", start, end))
    for m in _ID_RE.finditer(text):
        if _id_valid(m.group()):
            raw.append(Finding("cn_id", m.start(), m.end()))
    for m in _CARD_RE.finditer(text):
        digits = re.sub(r"[ -]", "", m.group())
        if 16 <= len(digits) <= 19 and _luhn_ok(digits):
            raw.append(Finding("bank_card", m.start(), m.end()))
    for pattern in (_ADDR_CN, _ADDR_EN):
        for m in pattern.finditer(text):
            raw.append(Finding("address", m.start(), m.end()))
    # 去重叠：按 (start, -length) 排序，留先开始的；起点相同留更长的。
    raw.sort(key=lambda f: (f.start, -(f.end - f.start)))
    out: list[Finding] = []
    last_end = -1
    for f in raw:
        if f.start >= last_end:
            out.append(f)
            last_end = f.end
    return out


def strip_sensitive(text: str, redactor: Redactor) -> tuple[str, list[Finding]]:
    findings = find_sensitive(text, redactor)
    pieces: list[str] = []
    pos = 0
    for f in findings:
        pieces.append(text[pos:f.start])
        pieces.append(f"[已移除:{f.kind}]")
        pos = f.end
    pieces.append(text[pos:])
    return "".join(pieces), findings
