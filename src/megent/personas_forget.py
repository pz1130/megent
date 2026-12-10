"""删除人格时清掉它自己的记忆、习惯、速写、做事笔记、材料和待问清单，保留任务与对话历史。"""
from __future__ import annotations

import sqlite3

from megent.db import transaction
from megent.materials.store import MaterialStore
from megent.memory.store import MemoryStore
from megent.notes.store import NoteStore
from megent.personas import DEFAULT_PERSONA, PersonaError, PersonaStore
from megent.search.fts import FtsTable


def forget_persona(
    conn: sqlite3.Connection,
    persona_id: str,
    memory: MemoryStore,
    materials: MaterialStore,
    notes: NoteStore,
    sketch=None,
) -> dict[str, int]:
    ps = PersonaStore(conn)
    with transaction(conn):
        current = ps.get(persona_id)
        if current.deleted:
            raise PersonaError("deleted")
        if persona_id == DEFAULT_PERSONA or persona_id == ps.first_id():
            raise PersonaError("default")

        # 1. 记忆（走 MemoryStore.erase，保证全文索引待办、来源、引文一起清）
        rec_ids = [
            r[0]
            for r in conn.execute(
                "SELECT id FROM memory_records WHERE persona_id=? AND status<>'deleted'",
                (persona_id,),
            ).fetchall()
        ]
        for rid in rec_ids:
            memory.erase(f"forget_persona:{persona_id}:{rid}", rid, "persona_deleted")

        # 2. 习惯、观察、屏蔽、学习状态
        n_habits = conn.execute("DELETE FROM habits WHERE persona_id=?", (persona_id,)).rowcount
        n_obs = conn.execute("DELETE FROM habit_observations WHERE persona_id=?", (persona_id,)).rowcount
        n_blocks = conn.execute("DELETE FROM habit_blocks WHERE persona_id=?", (persona_id,)).rowcount
        conn.execute("DELETE FROM habit_learning_state WHERE persona_id=?", (persona_id,))
        conn.execute(
            "UPDATE cards SET status='void' WHERE status='open' AND kind IN ('habit','habit_edit','habit_revise') "
            "AND json_extract(data,'$.persona_id')=?",
            (persona_id,),
        )

        # 3. 速写行与元数据
        n_sketch = conn.execute("DELETE FROM sketch_lines WHERE persona_id=?", (persona_id,)).rowcount
        conn.execute("DELETE FROM sketch_meta WHERE persona_id=?", (persona_id,))

        # 4. 做事笔记（先走 NoteStore.delete 清全文索引和召回，再删行）
        note_ids = [
            r[0]
            for r in conn.execute("SELECT id FROM work_notes WHERE persona_id=?", (persona_id,)).fetchall()
        ]
        for nid in note_ids:
            notes.delete(nid)
        conn.execute("DELETE FROM work_notes WHERE persona_id=?", (persona_id,))

        # 5. 材料（先走 MaterialStore.delete 清段落和索引待办，再删行）
        mat_ids = [
            r[0]
            for r in conn.execute("SELECT id FROM materials WHERE persona_id=?", (persona_id,)).fetchall()
        ]
        for mid in mat_ids:
            materials.delete(mid)
        conn.execute("DELETE FROM materials WHERE persona_id=?", (persona_id,))

        # 6. 待问清单及关联的 questions（满足外键约束，不动 sessions/entries/outgoing/copyme_sessions）
        ask_ids = [
            r[0]
            for r in conn.execute("SELECT id FROM ask_items WHERE persona_id=?", (persona_id,)).fetchall()
        ]
        if ask_ids:
            q_rows = conn.execute(
                f"SELECT q.id, m.rowid FROM questions q LEFT JOIN question_fts_map m ON m.question_id=q.id "
                f"WHERE q.ask_item_id IN ({','.join('?' * len(ask_ids))})",
                ask_ids,
            ).fetchall()
            if q_rows:
                q_fts = FtsTable(conn, "question_fts")
                for qid, rowid in q_rows:
                    if rowid is not None:
                        q_fts.delete(rowid)
                        conn.execute("DELETE FROM question_fts_map WHERE rowid=?", (rowid,))
                conn.execute(
                    f"DELETE FROM questions WHERE ask_item_id IN ({','.join('?' * len(ask_ids))})",
                    ask_ids,
                )
        n_asks = conn.execute("DELETE FROM ask_items WHERE persona_id=?", (persona_id,)).rowcount

        # 7. 打软删标记（保留历史任务显示人格名）
        ps.mark_deleted(persona_id)

    return {
        "memory": len(rec_ids),
        "habits": n_habits,
        "observations": n_obs,
        "blocks": n_blocks,
        "sketch_lines": n_sketch,
        "notes": len(note_ids),
        "materials": len(mat_ids),
        "ask_items": n_asks,
    }
