import json

import pytest

from megent.cards import CardOption, CardService
from megent.outbox import Notifier, render_text
from megent.weekly.cards import queue_card
from megent.weekly.changes import TidyChanges
from megent.weekly.summary import WeeklySummary
from tests.control.conftest import api3, harness2, harness2_habits, harness2_inbox, stack  # noqa: F401


@pytest.fixture
def env(conn, memory, redactor):
    from megent.harness.calls import ToolCallLog
    from megent.notes.store import NoteStore

    async def push(kind, data):
        pass

    notifier = Notifier(conn, lambda: [], push)
    cards = CardService(conn, notifier, push)
    changes = TidyChanges(conn, memory, NoteStore(conn, redactor, ToolCallLog(conn)))
    conn.execute(
        "INSERT INTO weekly_runs (drawer, week, status, started_at, since_at, until_at) "
        "VALUES ('personal', '2026-W47', 'running', 'x', '2000-01-01T00:00:00Z', '2999-01-01T00:00:00Z')"
    )
    return WeeklySummary(conn, cards, notifier, changes), cards, conn, changes


def texts(conn):
    return [render_text(json.loads(r[0])) for r in conn.execute("SELECT body FROM outgoing WHERE kind='text' ORDER BY id")]


async def test_quiet_week_sends_nothing(env):
    s, cards, conn, changes = env
    assert await s.send(1, "personal", {"updated": 0, "merged": 2, "notes": 1, "refs": 0}) is None
    assert texts(conn) == []


async def test_summary_with_cards_and_tidy_line(env):
    s, cards, conn, changes = env
    for i in range(7):
        queue_card(
            conn,
            "personal",
            "reflect",
            "memory_change",
            f"fp{i}",
            i,
            {"finding": f"发现{i}", "examples": [], "before": "a", "after": "b"},
        )
    oid = await s.send(1, "personal", {"updated": 1, "merged": 2, "notes": 0, "refs": 3})
    assert oid is not None
    [summary] = texts(conn)
    assert summary.startswith("这周的小结") and "更新 1 条记忆，合并 2 条，改了 0 条经验，修了 3 处引用" in summary
    shown = conn.execute("SELECT evidence FROM weekly_cards WHERE status='shown' ORDER BY evidence DESC").fetchall()
    assert [r[0] for r in shown] == [6, 5, 4, 3, 2]
    assert conn.execute("SELECT count(*) FROM weekly_cards WHERE status='queued'").fetchone()[0] == 2


async def test_tidy_and_reflect_caps_are_separate(env):
    s, cards, conn, changes = env
    for i in range(5):
        queue_card(conn, "personal", "tidy", "same_meaning", f"t{i}", 1, {"finding": "x", "examples": [], "before": "a", "after": "b"})
    for i in range(5):
        queue_card(conn, "personal", "reflect", "memory_change", f"r{i}", 1, {"finding": "x", "examples": [], "before": "a", "after": "b"})
    await s.send(1, "personal", {"updated": 0, "merged": 0, "notes": 0, "refs": 0})
    rows = dict(conn.execute("SELECT source, count(*) FROM weekly_cards WHERE status='shown' GROUP BY source").fetchall())
    assert rows == {"tidy": 3, "reflect": 5}


def test_detail_and_undo(env, memory, draft_of):
    s, cards, conn, changes = env
    from megent.weekly.tidy import Tidy
    from tests.weekly.test_tidy_auto import iso, make

    make(memory, draft_of, "给审计回邮件要编号列出所需材料")
    make(memory, draft_of, "给审计回邮件，要编号列出所需材料。")
    Tidy(conn, memory, None, None, None, None, changes).merge_near_same(1, "personal", iso(7))
    text = render_text({"parts": s.detail_parts("personal")})
    assert "1. 合并了记忆" in text
    assert render_text({"parts": s.undo_parts(1, "personal")}).startswith("已撤销")


async def test_reply_to_free_text_card_answers_it(api3, conn):
    h = api3
    cid = await h.cards.create(
        None,
        "weekly",
        {"text": "x"},
        [CardOption("accept", label="认可")],
        data={"free_text": True, "drawer": "personal"},
    )
    answered = []
    h.cards.on_answer("weekly", lambda card, opt: answered.append((card.id, opt)) or [])
    oid = conn.execute(
        "SELECT id FROM outgoing WHERE kind='card' AND json_extract(body,'$.card_id')=?", (cid,)
    ).fetchone()[0]
    await h.call("chat.send", {"client_msg_id": "m1", "text": "邮件结尾写 Cheers", "reply_to": oid})
    assert answered == [(cid, "__text__")]
    assert conn.execute("SELECT answer FROM cards WHERE id=?", (cid,)).fetchone()[0] == "邮件结尾写 Cheers"
    assert conn.execute("SELECT count(*) FROM tasks").fetchone()[0] == 0


async def test_unquoted_text_with_weekly_card_open_is_not_an_answer(api3, conn):
    h = api3
    cid = await h.cards.create(
        None,
        "weekly",
        {"text": "x"},
        [CardOption("accept", label="认可")],
        data={"free_text": True, "drawer": "personal"},
    )
    await h.call("chat.send", {"client_msg_id": "m2", "text": "帮我查一下明天的日程"})
    assert h.cards.is_open(cid)


async def test_tidy_detail_and_undo_commands_via_harness(api3, conn, memory, draft_of):
    h = api3
    from megent.weekly.tidy import Tidy
    from tests.weekly.test_tidy_auto import iso, make

    conn.execute(
        "INSERT INTO weekly_runs (drawer, week, status, started_at, since_at, until_at) "
        "VALUES ('personal', '2026-W47', 'done', 'x', '2000-01-01T00:00:00Z', '2999-01-01T00:00:00Z')"
    )
    changes = TidyChanges(conn, memory, h.notes)
    h.commands.weekly_summary = WeeklySummary(conn, h.cards, h.notifier, changes)
    make(memory, draft_of, "给审计回邮件要编号列出所需材料")
    make(memory, draft_of, "给审计回邮件，要编号列出所需材料。")
    Tidy(conn, memory, None, None, None, None, changes).merge_near_same(1, "personal", iso(7))
    await h.call("chat.send", {"client_msg_id": "m3", "text": "整理了什么"})
    assert any("1. 合并了记忆" in render_text(item["body"]) for item in h.outgoing if item.get("kind") == "text")
    await h.call("chat.send", {"client_msg_id": "m4", "text": "撤销整理 1"})
    assert any(render_text(item["body"]).startswith("已撤销：合并了记忆") for item in h.outgoing if item.get("kind") == "text")

