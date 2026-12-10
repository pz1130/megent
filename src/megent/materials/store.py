"""材料库（第 8.1 节"材料库"、第 4.4 节第 4 步；附录 G）。

每份材料解析成若干段，每段先去掉秘密、再按 CHUNK_CHARS 切块入库和入索引。同一路径换了新版本：
旧版本转 replaced，正文有实质变化才调 on_replaced。carry_marks 把"别再学回来"标记和学习开关
按位置迁到新版本；迁不过去就把新版本 paused（不再提取）。
"""
from __future__ import annotations

import hashlib
import json
import re
import sqlite3
import uuid
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from pathlib import Path

from megent.db import now_iso, transaction
from megent.memory.index import enqueue_index
from megent.personas import DEFAULT_PERSONA
from megent.search.fts import FtsTable
from megent.search.tokenize import build_match
from megent.secrets.redact import Redactor
from megent.secrets.sensitive import Finding, strip_sensitive

CHUNK_CHARS = 800
_SNIPPET_MAX = 300
_WS = re.compile(r"\s+")


@dataclass(frozen=True)
class Segment:
    loc: str
    role: str
    text: str
    author: str = "other"


@dataclass(frozen=True)
class Chunk:
    id: int
    material_id: str
    ord: int
    loc: str
    role: str
    author: str
    text: str


@dataclass(frozen=True)
class Material:
    id: str
    rel_path: str
    source_no: int | None
    drawer: str
    author_class: str
    kind: str
    fingerprint: str
    size: int
    status: str
    meta: dict
    persona_id: str = DEFAULT_PERSONA


@dataclass(frozen=True)
class AddResult:
    material_id: str
    created: bool
    replaced: str | None
    findings: list[tuple[str, Finding]]
    paused: bool = False


@dataclass(frozen=True)
class MaterialHit:
    chunk_id: int
    material_id: str
    rel_path: str
    loc: str
    author: str
    text: str
    score: float


def new_material_id() -> str:
    return "mt_" + uuid.uuid4().hex[:12]


def fingerprint_of(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for block in iter(lambda: f.read(65536), b""):
            h.update(block)
    return h.hexdigest()


def span_hash(text: str) -> tuple[str, int]:
    """去掉全部空白后的 sha256 和字数。'别再学回来'标记用它在新版本里找位置。"""
    stripped = _WS.sub("", text)
    return hashlib.sha256(stripped.encode("utf-8")).hexdigest(), len(stripped)


def _split_chunks(loc: str, text: str) -> list[str]:
    """一段按 CHUNK_CHARS 切块；不超过就一块（loc 不变），超过的 loc 变 <loc>#1、#2……"""
    if len(text) <= CHUNK_CHARS:
        return [text]
    pieces: list[str] = []
    rest = text
    while len(rest) > CHUNK_CHARS:
        window = rest[:CHUNK_CHARS]
        cut = max(window.rfind("\n"), window.rfind("。"))
        if cut <= 0:
            cut = CHUNK_CHARS
        else:
            cut += 1
        pieces.append(rest[:cut])
        rest = rest[cut:]
    if rest:
        pieces.append(rest)
    return pieces


def _segment_chunks(segment: Segment, text: str) -> list[tuple[str, str, str, str]]:
    sections = [(segment.loc, segment.role, text)]
    if segment.role == "revision":
        before, separator, after = text.partition("\n改后：")
        if separator and len(text) > CHUNK_CHARS:
            sections = [(f"{segment.loc}#before", "revision_before", before),
                        (f"{segment.loc}#after", "revision_after", after)]
    prepared = []
    for loc, role, value in sections:
        parts = _split_chunks(loc, value)
        for i, part in enumerate(parts, 1):
            prepared.append((loc if len(parts) == 1 else f"{loc}#{i}", role, segment.author, part))
    return prepared


_MAT_COLS = "id, rel_path, source_no, drawer, author_class, kind, fingerprint, size, status, meta, persona_id"


class MaterialStore:
    def __init__(self, conn: sqlite3.Connection, redactor: Redactor,
                 on_replaced: Callable[[str, str], None] = lambda old, new: None) -> None:
        self._conn = conn
        self._redactor = redactor
        self._on_replaced = on_replaced
        self._fts = FtsTable(conn, "material_fts", ("body",))

    def _clean_meta(self, meta: dict, findings: list[tuple[str, Finding]]) -> dict:
        def clean(value, loc: str):
            if isinstance(value, str):
                value, hits = strip_sensitive(value, self._redactor)
                findings.extend((loc, hit) for hit in hits)
            elif isinstance(value, dict):
                result = {}
                for i, (key, item) in enumerate(value.items()):
                    key = clean(key, f"{loc}.key[{i}]")
                    unique = key
                    suffix = 2
                    while unique in result:
                        unique = f"{key} #{suffix}"
                        suffix += 1
                    result[unique] = clean(item, f"{loc}.{unique}")
                return result
            elif isinstance(value, (list, tuple)):
                return [clean(item, f"{loc}[{i}]") for i, item in enumerate(value)]
            return value

        return clean(meta, "meta")

    def add(self, *, rel_path: str, source_no: int | None, drawer: str, author_class: str, kind: str,
            fingerprint: str, size: int, meta: dict, segments: list[Segment], held_out: bool = False,
            derived_from: Sequence[str] = (), refresh_authorship: bool = False,
            persona: str = DEFAULT_PERSONA) -> AddResult:
        replaced: str | None = None
        do_on_replaced = False
        with transaction(self._conn):
            held_out = held_out or (persona == DEFAULT_PERSONA and self.has_exam_holdout(fingerprint))
            # 1. 去秘密，2. 切块
            prepared: list[tuple[str, str, str, str]] = []   # (loc, role, author, text)
            findings: list[tuple[str, Finding]] = []
            meta = self._clean_meta(meta, findings)
            for seg in segments:
                clean, fs = strip_sensitive(seg.text, self._redactor)
                for f in fs:
                    findings.append((seg.loc, f))
                prepared.extend(_segment_chunks(seg, clean))
            # 3. 同抽屉同人格同一路径现有的版本。留出的同一指纹在重试时仍然留出。
            existing = self._conn.execute(
                "SELECT id, fingerprint, status, author_class FROM materials WHERE persona_id=? AND rel_path=? AND drawer=? "
                "AND status IN ('active','paused','held_out') "
                "ORDER BY (status='held_out') DESC, created_at DESC",
                (persona, rel_path, drawer)).fetchall()
            for old_id, old_fp, old_status, old_author in existing:
                if old_fp != fingerprint:
                    continue
                if refresh_authorship and not held_out and old_status == "active" and (
                    old_author != author_class
                    or [(c.loc, c.role, c.author, c.text) for c in self.chunks(old_id)] != prepared
                ):
                    continue
                if held_out and old_status == "active":
                    self.set_status(old_id, "held_out")
                if meta:
                    current_meta = self.get(old_id).meta
                    clean_meta = self._clean_meta(current_meta, [])
                    if current_meta != clean_meta:
                        self._conn.execute("UPDATE materials SET meta=?, updated_at=? WHERE id=?",
                                           (json.dumps(clean_meta, ensure_ascii=False), now_iso(), old_id))
                return AddResult(old_id, False, None, findings, paused=old_status == "paused")
            for old_id, old_fp, old_status, _ in existing:
                if old_status == "held_out":
                    continue
                self.set_status(old_id, "replaced")
                replaced = old_id
                if (refresh_authorship and old_fp == fingerprint) or self._full_text(old_id) != _full_text_of(prepared):
                    do_on_replaced = True
            # 4. 写材料和段落
            mid = new_material_id()
            status = "held_out" if held_out else "active"
            if derived_from:
                meta = dict(meta)
                meta["derived_from"] = list(derived_from)
            now = now_iso()
            self._conn.execute(
                "INSERT INTO materials (id, rel_path, source_no, drawer, author_class, kind, fingerprint, "
                "size, status, meta, created_at, updated_at, persona_id) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (mid, rel_path, source_no, drawer, author_class, kind, fingerprint, size, status,
                 json.dumps(meta, ensure_ascii=False), now, now, persona))
            for ordv, (loc, role, author, text) in enumerate(prepared):
                cur = self._conn.execute(
                    "INSERT INTO material_chunks (material_id, ord, loc, role, author, text) "
                    "VALUES (?,?,?,?,?,?)", (mid, ordv, loc, role, author, text))
                if not held_out:
                    enqueue_index(self._conn, "material", str(cur.lastrowid))
            # 6. 还在同一事务里迁移标记/开关
            paused_ids = self.carry_marks(rel_path, persona=persona)
        if do_on_replaced and replaced is not None:
            self._on_replaced(replaced, mid)
        return AddResult(mid, True, replaced, findings, paused=mid in paused_ids)

    # ---- 读 ----

    def get(self, material_id: str) -> Material:
        r = self._conn.execute(f"SELECT {_MAT_COLS} FROM materials WHERE id=?", (material_id,)).fetchone()
        if r is None:
            raise KeyError(material_id)
        return _mat_row(r)

    def rel_path(self, material_id: str) -> str | None:
        r = self._conn.execute("SELECT rel_path FROM materials WHERE id=?", (material_id,)).fetchone()
        return r[0] if r else None

    def chunks(self, material_id: str) -> list[Chunk]:
        rows = self._conn.execute(
            "SELECT id, material_id, ord, loc, role, author, text FROM material_chunks "
            "WHERE material_id=? ORDER BY ord", (material_id,)).fetchall()
        return [Chunk(*r) for r in rows]

    def chunk(self, chunk_id: int) -> Chunk | None:
        r = self._conn.execute(
            "SELECT id, material_id, ord, loc, role, author, text FROM material_chunks WHERE id=?",
            (chunk_id,)).fetchone()
        return Chunk(*r) if r else None

    def by_fingerprint(self, fingerprint: str) -> list[Material]:
        rows = self._conn.execute(f"SELECT {_MAT_COLS} FROM materials WHERE fingerprint=?",
                                  (fingerprint,)).fetchall()
        return [_mat_row(r) for r in rows]

    def set_status(self, material_id: str, status: str) -> None:
        with transaction(self._conn):
            changed = self._conn.execute("UPDATE materials SET status=?, updated_at=? WHERE id=? AND status<>?",
                                         (status, now_iso(), material_id, status))
            if changed.rowcount:
                self._conn.execute(
                    "INSERT INTO index_jobs (target, object_id, created_at) "
                    "SELECT 'material', CAST(id AS TEXT), ? FROM material_chunks WHERE material_id=?",
                    (now_iso(), material_id))

    def replace_version(self, old_id: str, new_id: str) -> None:
        """另一个路径上的新版本取代了它（导入时按版本分组，Task 21）：改成 replaced；
        正文有实质变化才调 on_replaced(旧, 新)，引用旧版本的记录由那边改成待复核。"""
        with transaction(self._conn):
            r = self._conn.execute("SELECT status FROM materials WHERE id=?", (old_id,)).fetchone()
            if r is None or r[0] not in ("active", "paused"):
                return
            self.set_status(old_id, "replaced")
            changed = self._full_text(old_id) != self._full_text(new_id)
        if changed:
            self._on_replaced(old_id, new_id)

    def hold_out(self, material_id: str) -> None:
        """留作考题：状态改成 held_out，每个段落都入一条索引待办，索引里已有的由 IndexWorker 删掉。"""
        with transaction(self._conn):
            current = self.get(material_id)
            for material in self.by_fingerprint(current.fingerprint):
                if material.status in ("active", "replaced"):
                    self.set_status(material.id, "held_out")

    def has_exam_holdout(self, fingerprint: str) -> bool:
        if not self._conn.execute("SELECT 1 FROM sqlite_master WHERE name='exam_item_files'").fetchone():
            return False
        return self._conn.execute(
            "SELECT 1 FROM exam_item_files f JOIN exam_items i ON i.id=f.item_id "
            "WHERE f.fingerprint=? AND i.status='active'", (fingerprint,)).fetchone() is not None

    def is_live(self, material_id: str, chunk_id: int | None) -> bool:
        r = self._conn.execute("SELECT status, fingerprint FROM materials WHERE id=?", (material_id,)).fetchone()
        if r is None or r[0] != "active" or self.has_exam_holdout(r[1]):
            return False
        if chunk_id is not None:
            return self._conn.execute("SELECT 1 FROM material_chunks WHERE id=? AND material_id=?",
                                      (chunk_id, material_id)).fetchone() is not None
        return True

    def delete(self, material_id: str) -> None:
        with transaction(self._conn):
            for (cid,) in self._conn.execute(
                    "SELECT id FROM material_chunks WHERE material_id=?", (material_id,)):
                enqueue_index(self._conn, "material", str(cid))
            self._conn.execute("DELETE FROM material_chunks WHERE material_id=?", (material_id,))
            self._conn.execute("UPDATE materials SET status='deleted', updated_at=? WHERE id=?",
                               (now_iso(), material_id))

    def search(self, queries: list[str], drawer: str, limit: int = 20, *,
               persona: str = DEFAULT_PERSONA) -> list[MaterialHit]:
        match = build_match(queries)
        if match is None:
            return []
        candidates = self._fts.search(match, limit * 5)
        if not candidates:
            return []
        order = {cid: i for i, (cid, _) in enumerate(candidates)}
        scores = dict(candidates)
        ids = list(order)
        ph = ",".join("?" * len(ids))
        rows = self._conn.execute(
            f"""SELECT c.id, c.material_id, m.rel_path, c.loc, c.author, c.text FROM material_chunks c
                JOIN materials m ON m.id = c.material_id
               WHERE c.id IN ({ph}) AND m.status='active' AND m.drawer=? AND m.persona_id=?""",
            (*ids, drawer, persona)).fetchall()
        hits = [MaterialHit(r[0], r[1], r[2], r[3], r[4], r[5][:_SNIPPET_MAX], scores[r[0]])
                for r in rows if self.is_live(r[1], None)]
        hits.sort(key=lambda h: order[h.chunk_id])
        return hits[:limit]

    # ---- 私有 ----

    def _full_text(self, material_id: str) -> str:
        rows = self._conn.execute(
            "SELECT text FROM material_chunks WHERE material_id=? ORDER BY ord", (material_id,)).fetchall()
        return _WS.sub("", "".join(r[0] for r in rows))

    def carry_marks(self, rel_path: str, *, persona: str = DEFAULT_PERSONA) -> list[str]:
        """把这个路径上的"别再学回来"标记和学习开关迁到它现在的版本上。
        找不回位置的版本改成 paused，返回这些材料编号。"""
        paused: list[str] = []
        # 现在这个路径的 active/paused 版本（可能本身就是合成材料）
        targets = self._conn.execute(
            "SELECT id, fingerprint, meta FROM materials WHERE persona_id=? AND rel_path=? AND status IN ('active','paused')",
            (persona, rel_path)).fetchall()
        # 还包括 derived_from 里引用了这个路径任何一版材料编号的合成材料
        path_mat_ids = {r[0] for r in self._conn.execute(
            "SELECT id FROM materials WHERE persona_id=? AND rel_path=?", (persona, rel_path)).fetchall()}
        derived_targets = self._derived_materials(path_mat_ids, persona=persona)
        seen = set()

        for mid, fp, meta_s in targets:
            src_paths, is_derived = self._source_paths_of(rel_path, meta_s)
            self._carry_one(mid, fp, src_paths, paused, is_derived, persona=persona)
            seen.add(mid)
        for mid, fp, src_paths in derived_targets:
            if mid in seen:
                continue
            self._carry_one(mid, fp, src_paths, paused, True, persona=persona)
        return paused

    def _source_paths_of(self, rel_path: str, meta_s: str) -> tuple[list[str], bool]:
        meta = json.loads(meta_s)
        df = meta.get("derived_from") or []
        if df:
            paths = []
            for x in df:
                p = self.rel_path(x)
                if p is not None and p not in paths:
                    paths.append(p)
            return paths, True
        return [rel_path], False

    def _carry_one(self, mid: str, fp: str, source_paths: list[str], paused: list[str],
                   is_derived: bool, *, persona: str = DEFAULT_PERSONA) -> None:
        hist_fps: list[str] = []
        for p in source_paths:
            hist_fps += [r[0] for r in self._conn.execute(
                "SELECT fingerprint FROM materials WHERE persona_id=? AND rel_path=?", (persona, p)).fetchall()]
        self._carry_to_one(mid, fp, source_paths, hist_fps, paused)
        # 合成材料：原始材料有一份 paused，它也 paused
        if is_derived and self._any_source_paused(source_paths, persona=persona) and mid not in paused:
            self.set_status(mid, "paused")
            paused.append(mid)

    def _derived_materials(self, path_mat_ids: set[str], *, persona: str = DEFAULT_PERSONA):
        out = []
        for mid, meta_s, status in self._conn.execute(
                "SELECT id, meta, status FROM materials WHERE persona_id=? AND status IN ('active','paused')",
                (persona,)):
            meta = json.loads(meta_s)
            df = meta.get("derived_from") or []
            if any(x in path_mat_ids for x in df):
                src_paths = []
                for x in df:
                    p = self.rel_path(x)
                    if p is not None and p not in src_paths:
                        src_paths.append(p)
                fp = self._conn.execute("SELECT fingerprint FROM materials WHERE id=?", (mid,)).fetchone()[0]
                out.append((mid, fp, src_paths))
        return out

    def _any_source_paused(self, src_paths: list[str], *, persona: str = DEFAULT_PERSONA) -> bool:
        for p in src_paths:
            if self._conn.execute(
                    "SELECT 1 FROM materials WHERE persona_id=? AND rel_path=? AND status='paused'",
                    (persona, p)).fetchone():
                return True
        return False

    def _carry_to_one(self, mid: str, fp: str, source_paths: list[str], hist_fps: list[str],
                      paused: list[str]) -> None:
        # 开关：source_paths 曾经的某个指纹开过学习开关 → 给这个版本的指纹也开（INSERT OR IGNORE）
        if hist_fps:
            ph = ",".join("?" * len(hist_fps))
            on = self._conn.execute(
                f"SELECT 1 FROM learn_switches WHERE kind='material' AND key IN ({ph})", hist_fps).fetchone()
            if on:
                self._conn.execute(
                    "INSERT OR IGNORE INTO learn_switches (kind, key, at) VALUES ('material', ?, ?)",
                    (fp, now_iso()))
        # 标记：source_paths 上的 material 标记（text_hash 不为空），按 (text_hash, text_len) 去重
        marks = {}
        for p in source_paths:
            for th, tl in self._conn.execute(
                    "SELECT text_hash, text_len FROM no_relearn WHERE kind='material' AND rel_path=? "
                    "AND text_hash IS NOT NULL", (p,)):
                marks[(th, tl)] = None
        if not marks:
            return
        chunks = self.chunks(mid)
        unplaceable = False
        for (th, tl) in marks:
            found_any = False
            for ch in chunks:
                for loc, cs, ce in self._slide_find(ch.text, th, tl):
                    # 已有同样一行就不插
                    exists = self._conn.execute(
                        "SELECT 1 FROM no_relearn WHERE kind='material' AND fingerprint=? AND chunk_loc=? "
                        "AND char_start=? AND char_end=?", (fp, ch.loc, cs, ce)).fetchone()
                    if not exists:
                        self._conn.execute(
                            "INSERT INTO no_relearn (kind, fingerprint, chunk_loc, char_start, char_end, "
                            "rel_path, text_hash, text_len, at) VALUES ('material', ?, ?, ?, ?, ?, ?, ?, ?)",
                            (fp, ch.loc, cs, ce, self.rel_path(mid), th, tl, now_iso()))
                    found_any = True
            if not found_any:
                unplaceable = True
        if unplaceable:
            self.set_status(mid, "paused")
            if mid not in paused:
                paused.append(mid)

    @staticmethod
    def _slide_find(text: str, text_hash: str, text_len: int) -> list[tuple[str, int, int]]:
        """用长度 text_len 的窗口滑过 text 去掉空白后的字，span_hash 等于 text_hash 的，换回原文位置。"""
        # 记下去掉空白后每个字在原文里的位置
        positions = [i for i, ch in enumerate(text) if not ch.isspace()]
        stripped = "".join(text[i] for i in positions)
        out: list[tuple[str, int, int]] = []
        for start in range(0, len(stripped) - text_len + 1):
            window = stripped[start:start + text_len]
            h = hashlib.sha256(window.encode("utf-8")).hexdigest()
            if h == text_hash:
                cs = positions[start]
                ce = positions[start + text_len - 1] + 1
                out.append(("", cs, ce))
        return out


def _mat_row(r: tuple) -> Material:
    return Material(id=r[0], rel_path=r[1], source_no=r[2], drawer=r[3], author_class=r[4], kind=r[5],
                    fingerprint=r[6], size=r[7], status=r[8], meta=json.loads(r[9]), persona_id=r[10])


def _full_text_of(prepared: list[tuple[str, str, str, str]]) -> str:
    return _WS.sub("", "".join(p[3] for p in prepared))
