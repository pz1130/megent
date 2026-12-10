import json
import sqlite3

from megent.db import _migration_files

SQL = dict(_migration_files())[67]
CARDS = """
CREATE TABLE cards (id TEXT PRIMARY KEY, kind TEXT NOT NULL, options TEXT NOT NULL,
                    status TEXT NOT NULL, data TEXT NOT NULL DEFAULT '{}');
"""


def test_open_edit_cards_get_back_and_draft():
    c = sqlite3.connect(":memory:", isolation_level=None)
    c.executescript(CARDS)
    rows = [
        ("open_edit", "habit_edit", "open", {"free_text": True, "practice": "写 Noted"}),
        ("done_edit", "habit_edit", "answered", {"free_text": True, "practice": "写 Noted"}),
        ("scrubbed", "habit_edit", "open", {"free_text": True}),
        ("habit", "habit", "open", {"practice": "写 Noted"}),
    ]
    for cid, kind, status, data in rows:
        c.execute("INSERT INTO cards VALUES (?,?,?,?,?)", (cid, kind, "[]", status, json.dumps(data)))
    c.executescript(SQL)
    c.executescript(SQL)                    # 跑两遍也只加一次
    got = {r[0]: (json.loads(r[1]), json.loads(r[2])) for r in c.execute("SELECT id, options, data FROM cards")}
    assert got["open_edit"][0] == [{"id": "back", "label_key": "habit.option.back"}]
    assert got["open_edit"][1]["draft"] == "写 Noted"
    for cid in ("done_edit", "scrubbed", "habit"):
        assert got[cid][0] == [] and "draft" not in got[cid][1]
