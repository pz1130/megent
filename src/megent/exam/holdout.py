"""留出"像不像你"考题；碰到了就换题（第 7.12 节"怎么出题""碰到了就换题"）。

首次蒸馏之前，从你写的邮件和文档里按组轮流抽 EMAILS 封邮件、DOCS 份文档（邮件不够用文档补），
材料改成 held_out：不进提取、不进材料检索。之后你在任何地方碰到其中的文件（同一指纹、同一 Message-ID，
包括同组的旧版本和副本），这道题作废，按同类、更新的材料补一道。

题目背景和 reference 是你自己写的原文：只存在 exam_items 里，不写日志。忘掉的东西不能留在考题里：
按材料忘掉、按记录忘掉，都把题目、它写的稿子和盲选卡的正文清空。
"""
from __future__ import annotations

import json
import logging
import random
import re
import sqlite3
import uuid
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import PurePosixPath
from email.utils import getaddresses, parseaddr

from megent.db import now_iso, transaction
from megent.logs import log_event
from megent.materials.store import Material, MaterialStore, Segment
from megent.personas import DEFAULT_PERSONA

log = logging.getLogger("megent.exam.holdout")

EMAILS = 20
DOCS = 5

DOC_KINDS = frozenset({"docx", "md", "pdf", "pptx"})
DOC_MIN_CHARS = 200          # 正文（不算空白）不到这么多字的文档不出题
DOC_REFERENCE_CHARS = 4000
QUOTED_CHARS = 1500
_TRACKED = frozenset({"insertion", "deletion", "comment"})   # 修订和批注不算正文
_HAN = re.compile(r"[\u3400-\u9fff\uf900-\ufaff\U00020000-\U0003ffff]")

_ITEM_COLS = ("id, kind, material_id, fingerprint, message_id, lang, group_key, drawer, prompt, reference, "
              "status, replaces, record_ids, source_date")
_MESSAGE_ID_MATCH = ("lower(i.message_id) IN (?,?) OR i.id IN "
                     "(SELECT item_id FROM exam_item_files WHERE lower(message_id) IN (?,?))")


@dataclass(frozen=True)
class ExamCandidate:
    material_id: str
    kind: str                # email / doc
    lang: str                # zh / en
    group_key: str
    drawer: str
    fingerprint: str
    message_id: str | None
    prompt: dict
    reference: str
    date: str


@dataclass(frozen=True)
class ExamItem:
    id: str
    kind: str
    material_id: str | None
    fingerprint: str | None
    message_id: str | None
    lang: str | None
    group_key: str
    drawer: str
    prompt: dict
    reference: str
    status: str
    replaces: str | None
    record_ids: tuple[str, ...] = ()
    source_date: str | None = None


def lang_of(text: str) -> str:
    """汉字占非空白字符 30% 以上为 zh，否则 en。"""
    chars = [c for c in text if not c.isspace()]
    if not chars:
        return "en"
    han = sum(1 for c in chars if _HAN.match(c))
    return "zh" if han / len(chars) >= 0.3 else "en"


def norm_message_id(value: object) -> str | None:
    """Message-ID 去掉空白和尖括号后再包上尖括号，两边写法不同也认得出。"""
    if not isinstance(value, str):
        return None
    s = value.strip().strip("<>").strip()
    return f"<{s}>" if s else None


def _str_list(value: object) -> list[str]:
    if isinstance(value, str):
        return [value] if value.strip() else []
    if isinstance(value, list):
        return [v for v in value if isinstance(v, str) and v.strip()]
    return []


def _domain(addr: str) -> str:
    email = parseaddr(addr)[1]
    return email.rsplit("@", 1)[-1].strip().lower() if "@" in email else ""


def _is_internal(sender: object, recipients: list[str]) -> bool:
    """收件人（含抄送）的域名都和发件人一样，算 internal；没有收件人或认不出域名的算 external。"""
    own = _domain(sender) if isinstance(sender, str) else ""
    addrs = [a for _, a in getaddresses(recipients)]
    if not own or not addrs:
        return False
    return all(_domain(a) == own for a in addrs)


def _text(segments: Sequence[Segment], mine: bool) -> str:
    parts = [s.text for s in segments
             if (s.author == "user") == mine and s.role not in _TRACKED and s.text.strip()]
    return "\n\n".join(p.strip() for p in parts).strip()


def _date(material: Material) -> str:
    meta = material.meta
    email = meta.get("email") if isinstance(meta.get("email"), dict) else {}
    for v in (meta.get("modified"), email.get("date")):
        if isinstance(v, str) and v:
            return v
    return ""


def _build(material: Material, segments: Sequence[Segment], kind: str,
           group_key: str | None = None) -> ExamCandidate:
    """按材料拼出题目背景和你的原文。group_key 给了就照用（补题时用原题的组）。"""
    own = _text(segments, mine=True)
    meta = material.meta
    if kind == "email":
        email = meta.get("email") if isinstance(meta.get("email"), dict) else {}
        reference = own
        lang = group_key.rsplit(":", 1)[-1] if group_key else lang_of(reference)
        to, cc = _str_list(email.get("to")), _str_list(email.get("cc"))
        cls = "internal" if _is_internal(email.get("from"), to + cc) else "external"
        subject = email.get("subject") if isinstance(email.get("subject"), str) else ""
        prompt = {"kind": "email", "subject": subject, "to": to, "cc": cc,
                  "quoted": _text(segments, mine=False)[:QUOTED_CHARS], "lang": lang}
        return ExamCandidate(material.id, "email", lang, group_key or f"email:{cls}:{lang}", material.drawer,
                             material.fingerprint, norm_message_id(email.get("message_id")), prompt, reference,
                             _date(material))
    reference = own[:DOC_REFERENCE_CHARS]
    lang = group_key.rsplit(":", 1)[-1] if group_key else lang_of(reference)
    title = meta.get("title") if isinstance(meta.get("title"), str) and meta.get("title").strip() else \
        PurePosixPath(material.rel_path).stem
    prompt = {"kind": "doc", "title": title, "doc_type": material.kind, "length_chars": len(own), "lang": lang}
    return ExamCandidate(material.id, "doc", lang, group_key or f"doc:{material.kind}:{lang}", material.drawer,
                         material.fingerprint, None, prompt, reference, _date(material))


def candidate_from(material: Material, segments: Sequence[Segment]) -> ExamCandidate | None:
    """只收你写的邮件（有 email 头、你写的那段不为空）和你写的文档（docx / md / pdf / pptx，正文 ≥ 200 字）。"""
    if material.persona_id != DEFAULT_PERSONA or material.author_class != "user":
        return None
    if isinstance(material.meta.get("email"), dict):
        c = _build(material, segments, "email")
        return c if c.reference else None
    if material.kind not in DOC_KINDS:
        return None
    body = _text(segments, mine=True)
    if sum(1 for ch in body if not ch.isspace()) < DOC_MIN_CHARS:
        return None
    return _build(material, segments, "doc")


def _new_item_id() -> str:
    return "ex_" + uuid.uuid4().hex[:8]


def _to_item(r) -> ExamItem:
    return ExamItem(id=r[0], kind=r[1], material_id=r[2], fingerprint=r[3], message_id=r[4], lang=r[5],
                    group_key=r[6], drawer=r[7], prompt=json.loads(r[8]), reference=r[9], status=r[10],
                    replaces=r[11], record_ids=tuple(json.loads(r[12])), source_date=r[13])


def drop_comparison_samples(conn: sqlite3.Connection, item_id: str | None = None) -> None:
    """Keep numeric rollout results and discard their copied personal text."""
    query = "SELECT r.outgoing_id FROM rollouts r WHERE r.kind='prompt' AND r.outgoing_id IS NOT NULL"
    args = ()
    if item_id is not None:
        query += " AND EXISTS (SELECT 1 FROM exam_answers a WHERE a.run_id=r.candidate_run AND a.item_id=?)"
        args = (item_id,)
    with transaction(conn):
        conn.execute(f"UPDATE outgoing SET body=json_extract(body,'$.parts[0]') WHERE id IN ({query}) "
                     "AND json_type(body,'$.parts[0]')='object'", args)
        conn.execute(f"UPDATE outbox SET sent_payload=NULL WHERE outgoing_id IN ({query})", args)


class ExamBank:
    def __init__(self, conn: sqlite3.Connection, materials: MaterialStore, seed: str = "") -> None:
        self._conn = conn
        self._materials = materials
        self._seed = seed

    # ---- 出题 ----

    def choose(self, candidates: list[ExamCandidate]) -> list[ExamCandidate]:
        rng = random.Random(self._seed)
        emails = _round_robin(rng, [c for c in candidates if c.kind == "email"], EMAILS)
        docs = _round_robin(rng, [c for c in candidates if c.kind == "doc"], DOCS + (EMAILS - len(emails)))
        return sorted(emails + docs, key=lambda c: c.material_id)

    def hold_out(self, cands: list[ExamCandidate]) -> list[str]:
        """把材料改成 held_out，建考题，返回题号。同一份材料已经有在用的题就返回那道（崩溃后重做不重复建）；
        材料已经不在（删了、忘掉了、暂停学习了）或者里面有"别再学回来"标记的，跳过。"""
        ids: list[str] = []
        for c in cands:
            with transaction(self._conn):
                existing = self._conn.execute(
                    "SELECT id FROM exam_items WHERE material_id=? AND status='active'",
                    (c.material_id,)).fetchone()
                if existing:
                    self._materials.hold_out(c.material_id)
                    ids.append(existing[0])
                    continue
                if not self._usable(c.material_id, c.fingerprint, c.drawer, c.message_id):
                    log_event(log, "exam.hold_out_skipped", material_id=c.material_id)
                    continue
                ids.append(self._create(c, replaces=None))
        return ids

    def link_files(self, item_id: str, fingerprints: Sequence[str], message_ids: Sequence[str] = ()) -> None:
        """一起留出的其他文件（同组的旧版本、副本）也挂到这道题上。"""
        with transaction(self._conn):
            active = self._conn.execute("SELECT 1 FROM exam_items WHERE id=? AND status='active'",
                                        (item_id,)).fetchone()
            mids = {mid for raw in message_ids if (mid := norm_message_id(raw))}
            linked_fps = set(fingerprints)
            if active and mids:
                # 同一轮解析时，两份邮件可能都早于考题入库，且字节不同。
                copies = self._conn.execute(
                    "SELECT fingerprint, json_extract(meta, '$.email.message_id') FROM materials "
                    "WHERE persona_id='pe_me' AND status IN ('active','replaced','held_out') AND kind IN ('eml','msg')")
                linked_fps.update(fp for fp, raw in copies if norm_message_id(raw) in mids)
            for fp in sorted(linked_fps):
                if fp and not self._conn.execute(
                        "SELECT 1 FROM exam_item_files WHERE item_id=? AND fingerprint=?", (item_id, fp)).fetchone():
                    self._conn.execute("INSERT INTO exam_item_files (item_id, fingerprint) VALUES (?, ?)",
                                       (item_id, fp))
                if fp and active:
                    copies = self._materials.by_fingerprint(fp)
                    if copies:
                        self._materials.hold_out(copies[0].id)
            for mid in sorted(mids):
                if not self._conn.execute(
                        "SELECT 1 FROM exam_item_files WHERE item_id=? AND message_id=?", (item_id, mid)).fetchone():
                    self._conn.execute("INSERT INTO exam_item_files (item_id, message_id) VALUES (?, ?)",
                                       (item_id, mid))

    def add_question(self, kind: str, drawer: str, group_key: str, prompt: dict, reference: str,
                     record_ids: Sequence[str] = ()) -> str:
        """已知题（known）、没底题（unknown），Task 28 用。record_ids：已知题依据的记录。"""
        if kind not in ("known", "unknown"):
            raise ValueError(f"add_question kind must be known or unknown, got {kind!r}")
        iid = _new_item_id()
        with transaction(self._conn):
            self._conn.execute(
                "INSERT INTO exam_items (id, kind, group_key, drawer, prompt, reference, record_ids, status, "
                "created_at) VALUES (?,?,?,?,?,?,?,'active',?)",
                (iid, kind, group_key, drawer, json.dumps(prompt, ensure_ascii=False), reference,
                 json.dumps(list(record_ids)), now_iso()))
        return iid

    def add_sent_item(self, *, drawer: str, message_id: str, lang: str, group_key: str, prompt: dict,
                      reference: str, source_date: str, replaces: str | None = None) -> str:
        """从"已发送"换进来的邮件题：没有材料，只有 Message-ID。调用方已开事务就并进去。"""
        mid = norm_message_id(message_id)
        if mid is None:
            raise ValueError("a sent item needs its Message-ID")
        iid = _new_item_id()
        with transaction(self._conn):
            self._conn.execute(
                "INSERT INTO exam_items (id, kind, material_id, fingerprint, message_id, lang, group_key, drawer, "
                "prompt, reference, status, replaces, created_at, source_date) "
                "VALUES (?,'email',NULL,NULL,?,?,?,?,?,?,'active',?,?,?)",
                (iid, mid, lang, group_key, drawer, json.dumps(prompt, ensure_ascii=False), reference,
                 replaces, now_iso(), source_date))
            self._conn.execute("INSERT INTO exam_item_files (item_id, fingerprint, message_id) VALUES (?,NULL,?)",
                               (iid, mid))
            self._event(iid, "replaced" if replaces else "created", replaces)
        return iid

    # ---- 读 ----

    def items(self, status: str = "active") -> list[ExamItem]:
        rows = self._conn.execute(f"SELECT {_ITEM_COLS} FROM exam_items WHERE status=? ORDER BY rowid",
                                  (status,)).fetchall()
        return [_to_item(r) for r in rows]

    def item(self, item_id: str) -> ExamItem | None:
        row = self._conn.execute(f"SELECT {_ITEM_COLS} FROM exam_items WHERE id=?", (item_id,)).fetchone()
        return _to_item(row) if row is not None else None

    def events(self) -> list[tuple[str, str, str | None]]:
        return [tuple(r) for r in self._conn.execute(
            "SELECT item_id, kind, detail FROM exam_events ORDER BY id").fetchall()]

    # ---- 碰到了、忘掉了 ----

    def guard_file(self, fingerprint: str) -> list[str]:
        """你碰到了某个文件（导入、"复制我"里传、任务里附上）：挂着这个指纹的题作废、补题。"""
        if not fingerprint:
            return []
        return self._void_matching(
            "i.fingerprint=? OR i.id IN (SELECT item_id FROM exam_item_files WHERE fingerprint=?)",
            (fingerprint, fingerprint), "contact:file")

    def guard_message_id(self, message_id: str) -> list[str]:
        mid = norm_message_id(message_id)
        if mid is None:
            return []
        return self._void_matching(_MESSAGE_ID_MATCH, (mid.lower(), mid[1:-1].lower()) * 2, "contact:message")

    def guard_import(self, fingerprint: str, message_id: object) -> bool:
        """作废碰到的题。已作废的考题副本也继续留出。"""
        mid = norm_message_id(message_id)
        with transaction(self._conn):
            found = self._conn.execute(
                "SELECT 1 FROM exam_items WHERE fingerprint=? OR message_id=? UNION ALL "
                "SELECT 1 FROM exam_item_files WHERE fingerprint=? OR message_id=? LIMIT 1",
                (fingerprint, mid, fingerprint, mid)).fetchone()
            if found is None:
                return False
            self.guard_file(fingerprint)
            if mid is not None:
                self.guard_message_id(mid)
            return True

    def on_material_forgotten(self, material_id: str) -> list[str]:
        """按材料忘掉：这份材料及同指纹、同 Message-ID 的题作废、清空正文、补题。
        以前因为"碰到了"已经作废、正文还在的，也清空。返回这次处理的题号。"""
        row = self._conn.execute("SELECT fingerprint,json_extract(meta,'$.email.message_id') FROM materials WHERE id=?",
                                 (material_id,)).fetchone()
        fp, message_id = row if row else (None, None)
        where = "i.material_id=?"
        params: tuple = (material_id,)
        if fp:
            where += " OR i.fingerprint=? OR i.id IN (SELECT item_id FROM exam_item_files WHERE fingerprint=?)"
            params += (fp, fp)
        mid = norm_message_id(message_id)
        if mid is not None:
            where += f" OR ({_MESSAGE_ID_MATCH})"
            params += (mid.lower(), mid[1:-1].lower()) * 2
        with transaction(self._conn):
            voided = self._void_matching(where, params, "forgotten")
            stale = [r[0] for r in self._conn.execute(
                f"SELECT i.id FROM exam_items i WHERE i.status='void' AND ({where}) "
                "AND (i.prompt<>'{}' OR i.reference<>'') ORDER BY i.rowid", params).fetchall()]
            for iid in stale:
                self._clear(iid)
                self._event(iid, "clear:forgotten", None)
        return voided + stale

    def on_record_forgotten(self, record_id: str) -> list[str]:
        """依据里有这条记录的题：作废、清空正文，返回题号。已知题不补题。再调一次返回 []。"""
        with transaction(self._conn):
            rows = self._conn.execute(
                "SELECT i.id, i.status FROM exam_items i WHERE i.status IN ('active','void') "
                "AND (i.prompt<>'{}' OR i.reference<>'') "
                "AND EXISTS (SELECT 1 FROM json_each(i.record_ids) j WHERE j.value=?) ORDER BY i.rowid",
                (record_id,)).fetchall()
            for iid, status in rows:
                if status == "active":
                    self._conn.execute("UPDATE exam_items SET status='void', void_reason='forgotten:record' "
                                       "WHERE id=?", (iid,))
                self._clear(iid)
                self._event(iid, "void:forgotten:record", None)
                log_event(log, "exam.void", item_id=iid, reason="forgotten:record")
        return [r[0] for r in rows]

    # ---- 私有 ----

    def _usable(self, material_id: str, fingerprint: str, drawer: str, message_id: str | None = None) -> bool:
        r = self._conn.execute(
            "SELECT 1 FROM materials m WHERE m.id=? AND m.persona_id='pe_me' AND m.fingerprint=? AND m.drawer=? "
            "AND m.author_class='user' AND m.status IN ('active','held_out') "
            "AND NOT EXISTS (SELECT 1 FROM no_relearn n WHERE n.kind='material' AND n.fingerprint=m.fingerprint) "
            "AND NOT EXISTS (SELECT 1 FROM memory_sources s WHERE s.fingerprint=m.fingerprint "
            "OR s.material_id IN (SELECT id FROM materials WHERE fingerprint=m.fingerprint)) "
            "AND NOT EXISTS (SELECT 1 FROM learn_switches l WHERE (l.kind='material' AND l.key=m.fingerprint) "
            "OR (l.kind='folder' AND instr(m.rel_path, l.key)=1))", (material_id, fingerprint, drawer)).fetchone()
        if r is None or self._materials.has_exam_holdout(fingerprint):
            return False
        mid = norm_message_id(message_id)
        return mid is None or not self._conn.execute(
            "SELECT 1 FROM exam_items WHERE message_id=? UNION ALL "
            "SELECT 1 FROM exam_item_files WHERE message_id=? LIMIT 1", (mid, mid)).fetchone()

    def _create(self, c: ExamCandidate, replaces: str | None) -> str:
        """调用方已在事务里。"""
        self._materials.hold_out(c.material_id)
        iid = _new_item_id()
        mid = norm_message_id(c.message_id)
        self._conn.execute(
            "INSERT INTO exam_items (id, kind, material_id, fingerprint, message_id, lang, group_key, drawer, "
            "prompt, reference, status, replaces, created_at, source_date) VALUES (?,?,?,?,?,?,?,?,?,?,'active',?,?,?)",
            (iid, c.kind, c.material_id, c.fingerprint, mid, c.lang, c.group_key, c.drawer,
             json.dumps(c.prompt, ensure_ascii=False), c.reference, replaces, now_iso(), c.date or None))
        self._conn.execute("INSERT INTO exam_item_files (item_id, fingerprint, message_id) VALUES (?,?,?)",
                           (iid, c.fingerprint, mid))
        meta = self._materials.get(c.material_id).meta
        meta["exam_group"], meta["exam_kind"] = c.group_key, c.kind
        self._conn.execute("UPDATE materials SET meta=? WHERE id=?",
                           (json.dumps(meta, ensure_ascii=False), c.material_id))
        return iid

    def _void_matching(self, where: str, params: tuple, reason: str) -> list[str]:
        with transaction(self._conn):
            ids = [r[0] for r in self._conn.execute(
                f"SELECT i.id FROM exam_items i WHERE i.status='active' AND ({where}) ORDER BY i.rowid",
                params).fetchall()]
            for iid in ids:
                self._conn.execute("UPDATE exam_items SET status='void', void_reason=? WHERE id=?", (reason, iid))
                if reason == "forgotten":
                    self._clear(iid)
                else:
                    drop_comparison_samples(self._conn, iid)
                self._event(iid, f"void:{reason}", None)
                log_event(log, "exam.void", item_id=iid, reason=reason)
            for iid in ids:
                self._replace(iid)
        return ids

    def _clear(self, item_id: str) -> None:
        """忘掉的东西不能留在考题里：题目、标准答案、它写的稿子、盲选卡正文都清空。分数和指标是数字，留着。"""
        drop_comparison_samples(self._conn, item_id)
        self._conn.execute("UPDATE exam_items SET prompt='{}', reference='', source_date=NULL WHERE id=?", (item_id,))
        self._conn.execute("UPDATE exam_answers SET draft='' WHERE item_id=?", (item_id,))
        for (card_id,) in self._conn.execute("SELECT card_id FROM exam_blind WHERE item_id=?",
                                             (item_id,)).fetchall():
            self._conn.execute("UPDATE cards SET prompt='{}' WHERE id=?", (card_id,))
            self._conn.execute("UPDATE cards SET status='void' WHERE id=? AND status='open'", (card_id,))
            self._conn.execute("UPDATE outbox SET sent_payload=NULL WHERE outgoing_id IN "
                               "(SELECT id FROM outgoing WHERE json_extract(body,'$.card_id')=?)", (card_id,))
        self._conn.execute("UPDATE exam_blind SET guess=substr(guess,1,length(guess)-5) "
                           "WHERE item_id=? AND guess LIKE '%:tell'", (item_id,))

    def _replace(self, item_id: str) -> None:
        """按同组、比原题新、没被学过、没挂在别的题上的材料补一道题；找最早的一份。"""
        kind, group_key, orig_mid, drawer = self._conn.execute(
            "SELECT kind, group_key, material_id, drawer FROM exam_items WHERE id=?", (item_id,)).fetchone()
        if kind not in ("email", "doc"):
            return
        if orig_mid is None and self._conn.execute(
                "SELECT message_id FROM exam_items WHERE id=?", (item_id,)).fetchone()[0] is not None:
            # 从"已发送"出的题：材料库里没有替身。这里在作废的事务里只记待办，补题由 SentSwap.refill_pending 异步做。
            self._event(item_id, "replace_pending", None)
            return
        orig = self._conn.execute("SELECT json_extract(meta, '$.modified') FROM materials WHERE id=?",
                                  (orig_mid,)).fetchone()
        orig_modified = (orig[0] if orig and isinstance(orig[0], str) else "") or ""
        rows = self._conn.execute(
            "SELECT m.id, json_extract(m.meta, '$.exam_kind') FROM materials m "
            "WHERE m.persona_id='pe_me' AND m.status='active' AND m.author_class='user' AND m.drawer=? AND json_extract(m.meta, '$.exam_group')=? "
            "AND json_extract(m.meta, '$.modified') > ? "
            "AND NOT EXISTS (SELECT 1 FROM exam_item_files f WHERE f.fingerprint=m.fingerprint) "
            "ORDER BY json_extract(m.meta, '$.modified'), m.created_at", (drawer, group_key, orig_modified)).fetchall()
        for mid, exam_kind in rows:
            cand = _build(self._materials.get(mid), self._materials.chunks(mid),
                          exam_kind if exam_kind in ("email", "doc") else kind, group_key)
            if not cand.reference or not self._usable(mid, cand.fingerprint, drawer, cand.message_id):
                continue
            new_id = self._create(cand, replaces=item_id)
            self._event(new_id, "replaced", item_id)
            log_event(log, "exam.replaced", item_id=new_id, replaces=item_id)
            return
        self._event(item_id, "no_replacement", group_key)
        log_event(log, "exam.no_replacement", item_id=item_id)

    def record_event(self, item_id: str, kind: str, detail: str | None = None) -> None:
        with transaction(self._conn):
            self._event(item_id, kind, detail)

    def _event(self, item_id: str, kind: str, detail: str | None) -> None:
        self._conn.execute("INSERT INTO exam_events (item_id, kind, detail, at) VALUES (?,?,?,?)",
                           (item_id, kind, detail, now_iso()))


def _round_robin(rng: random.Random, cands: list[ExamCandidate], n: int) -> list[ExamCandidate]:
    """按 group_key 分组，组的顺序和组内顺序都打乱，轮流各抽一个，抽满 n 个或抽完为止。
    先按 material_id 排好、同一份材料或同一指纹只留一个，抽法只看种子、不看传进来的顺序。"""
    groups: dict[str, list[ExamCandidate]] = {}
    seen: set[str] = set()
    for c in sorted(cands, key=lambda c: (c.material_id, c.fingerprint)):
        if c.material_id in seen or c.fingerprint in seen:
            continue
        seen.update((c.material_id, c.fingerprint))
        groups.setdefault(c.group_key, []).append(c)
    keys = sorted(groups)
    rng.shuffle(keys)
    for k in keys:
        rng.shuffle(groups[k])
    out: list[ExamCandidate] = []
    while len(out) < n and any(groups[k] for k in keys):
        for k in keys:
            if len(out) >= n:
                break
            if groups[k]:
                out.append(groups[k].pop(0))
    return out
