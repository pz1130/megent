"""Local privacy screening for explicit skill exports; originals stay with the draft."""
from __future__ import annotations

import json
import re
from dataclasses import dataclass
from email.utils import getaddresses
from urllib.parse import parse_qsl, urlsplit

from megent.connectors.paste import URL_SECRET_PARAMS
from megent.memory.checks import PERMISSION_PHRASES
from megent.secrets.sensitive import find_sensitive

PLACEHOLDERS = dict(person="[某同事]", company="[某客户公司]", project="[某项目]", email="[邮箱]",
                    phone="[电话]", url="[网址]", path="[本机路径]", money="[金额]", cn_id="[证件号]",
                    bank_card="[银行卡号]", address="[地址]", secret="[密钥]")
PUBLIC_MAIL_DOMAINS = frozenset({"gmail.com", "qq.com", "163.com", "126.com", "outlook.com", "hotmail.com",
                                "icloud.com", "yahoo.com", "foxmail.com", "sina.com", "me.com", "live.com"})


@dataclass(frozen=True)
class KnownNames:
    people: frozenset[str]
    companies: frozenset[str]
    projects: frozenset[str]


def known_names(conn, settings, drawer: str) -> KnownNames:
    people, companies, projects = set(), set(), set()

    def add(dest, text):
        text = str(text).strip()
        if len(text) >= (2 if re.search(r"[\u3400-\u9fff]", text) else 3):
            dest.add(text)

    def person(text):
        for name, address in getaddresses([str(text)]):
            if name:
                add(people, name)
            if "@" in address:
                local, domain = address.rsplit("@", 1)
                add(people, local)
                if domain.casefold() not in PUBLIC_MAIL_DOMAINS:
                    add(companies, domain.split(".")[0])
            elif address:
                add(people, address)

    for name in settings.get("profile.names") or []:
        add(people, name)
    from megent.personas import PersonaStore
    for name in PersonaStore(conn).all_names():
        add(people, name)
    for (recipient,) in conn.execute("SELECT recipient FROM recipient_categories WHERE drawer=?", (drawer,)):
        person(recipient)
    for (recipient,) in conn.execute("SELECT p.recipient FROM task_profiles p JOIN tasks t ON t.id=p.task_id WHERE t.drawer=? AND p.recipient IS NOT NULL", (drawer,)):
        person(recipient)
    # Cached mail belongs only to the configured account's drawer.
    from megent.mail.sync import accounts_in
    for account in accounts_in(settings, drawer):
        for sender, recipients in conn.execute("SELECT from_addr,to_addrs FROM mail_messages WHERE account=? AND gone=0", (account,)):
            person(sender)
            for value in json.loads(recipients):
                person(value)
    for block, sub, terms in conn.execute("SELECT block,sub_item,terms FROM memory_records WHERE drawer IN (?, 'both') AND status='active'", (drawer,)):
        dest = companies if sub == "identity.org" else projects if block == "projects" else people if block == "people" or sub == "identity.name" else None
        if dest is not None:
            for term in re.split(r"[,，;；\n]+", terms or ""):
                add(dest, term)
                for word in term.split():
                    add(dest, word)
    return KnownNames(frozenset(people), frozenset(companies), frozenset(projects))


@dataclass
class Replacement:
    file: str
    original: str
    placeholder: str
    kind: str


@dataclass
class ScrubResult:
    text: str
    replacements: list[Replacement]
    removed: list[str]


class Scrubber:
    def __init__(self, redactor, names: KnownNames):
        self.redactor, self.names = redactor, names

    def _hits(self, text):
        hits = [(f.start, f.end, f.kind) for f in find_sensitive(text, self.redactor)]
        patterns = [
            ("email", r"[\w.+-]+@[\w-]+(?:\.[\w-]+)+"),
            ("path", r"(?:/Users/|/home/|~/|/Volumes/)[^\s`'\"）)>\]]+|[A-Za-z]:\\Users\\[^\s]+"),
            ("phone", r"(?<!\d)1[3-9]\d{9}(?!\d)|(?<![\w])\+?\d{1,3}[- ]?\(?\d{2,4}\)?[- ]?\d{3,4}[- ]?\d{3,4}(?![\w])"),
            ("money", r"[¥￥$€£]\s?\d[\d,]*(?:\.\d+)?|\d[\d,]*(?:\.\d+)?\s?(?:万美元|万港元|万元|亿元|美元|港元|元|万|亿|USD|RMB|CNY|EUR|HKD)"),
        ]
        for kind, pattern in patterns:
            hits.extend((m.start(), m.end(), kind) for m in re.finditer(pattern, text))
        for match in re.finditer(r"https?://[^\s<>\"'。]+", text):
            try:
                url = urlsplit(match.group())
                if url.username is not None or any(k.casefold() in URL_SECRET_PARAMS for k, _ in parse_qsl(url.query)):
                    hits.append((match.start(), match.end(), "url"))
            except ValueError:
                hits.append((match.start(), match.end(), "url"))
        for kind, names in (("person", self.names.people), ("company", self.names.companies), ("project", self.names.projects)):
            for name in sorted(names, key=len, reverse=True):
                pattern = re.escape(name)
                if not re.search(r"[\u3400-\u9fff]", name):
                    pattern = r"(?<![A-Za-z0-9])" + pattern + r"(?![A-Za-z0-9])"
                hits.extend((m.start(), m.end(), kind) for m in re.finditer(pattern, text, re.I))
        # Prefer the enclosing whole URL/path over an embedded secret/email/name.
        chosen = []
        for hit in sorted(hits, key=lambda h: (-(h[1]-h[0]), h[0])):
            if not any(hit[0] < old[1] and hit[1] > old[0] for old in chosen):
                chosen.append(hit)
        return sorted(chosen)

    def scrub(self, file: str, text: str) -> ScrubResult:
        removed, kept = [], []
        for sentence in re.findall(r".+?(?:[。！？]|[.!?](?=\s|$)|\n|$)", text, re.S):
            if any(p in sentence.casefold() for p in PERMISSION_PHRASES):
                removed.append(sentence.strip())
            else:
                kept.append(sentence)
        text = "".join(kept)
        replacements = [Replacement(file, text[a:b], PLACEHOLDERS[k], k) for a, b, k in self._hits(text)]
        for a, b, kind in reversed(self._hits(text)):
            text = text[:a] + PLACEHOLDERS[kind] + text[b:]
        return ScrubResult(text, replacements, removed)

    def check(self, file: str, text: str) -> list[dict]:
        return [{"file": file, "text": text[a:b], "kind": kind} for a, b, kind in self._hits(text)]
