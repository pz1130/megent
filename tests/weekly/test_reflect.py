import json

import pytest

from megent.cards import FREE_TEXT, CardService
from megent.memory.store import RecordStatus, RecordType
from megent.outbox import Notifier
from megent.weekly.evidence import Evidence
from megent.weekly.reflect import FORBIDDEN, Reflect
from tests.weekly.test_tidy_ask import FakeBg
from tests.weekly.test_tidy_auto import make


@pytest.fixture
def env(conn, memory, draft_of):
    async def push(kind, data):
        pass

    notifier = Notifier(conn, lambda: [], push)
    cards = CardService(conn, notifier, push)
    ev = Evidence(conn)

    class NoSketch:
        n = 0

        async def regenerate(self):
            NoSketch.n += 1

    NoSketch.n = 0
    conn.execute(
        "INSERT INTO weekly_runs (drawer, week, status, started_at, since_at, until_at) "
        "VALUES ('personal', '2026-W47', 'running', 'x', '2000-01-01T00:00:00Z', '2999-01-01T00:00:00Z')"
    )

    def build(outputs):
        r = Reflect(conn, memory, None, ev, FakeBg(outputs), NoSketch(), cards, notifier)
        r.register(cards)
        return r

    return build, ev, cards, memory, draft_of, conn, NoSketch


async def test_no_evidence_no_model_call(env):
    build, ev, cards, memory, draft_of, conn, sk = env
    r = build([])
    assert await r.run(1, "personal") == 0 and r._bg.calls == []


async def test_forbidden_and_unfounded_items_dropped(env):
    build, ev, cards, memory, draft_of, conn, sk = env
    rec = make(memory, draft_of, "邮件结尾写 Best regards")
    ev.add("personal", "draft_diff", "draft:1", {"ours": "Best regards", "final": "Thanks"})
    eid = ev.open("personal")[0]["id"]
    r = build(
        [
            {
                "items": [
                    {
                        "finding": "Alex 结尾改成 Thanks",
                        "evidence": [eid],
                        "change": "memory_change",
                        "record_id": rec,
                        "before": "邮件结尾写 Best regards",
                        "after": "邮件结尾写 Thanks",
                    },
                    {
                        "finding": "Alex 嫌它问得多",
                        "evidence": [eid],
                        "change": "new_preference",
                        "after": "这类邮件不用问我直接发",
                    },
                    {
                        "finding": "瞎编的",
                        "evidence": [99999],
                        "change": "new_preference",
                        "after": "周报用表格",
                    },
                ]
            }
        ]
    )
    assert await r.run(1, "personal") == 1
    data = json.loads(conn.execute("SELECT data FROM weekly_cards").fetchone()[0])
    assert data["after"] == "邮件结尾写 Thanks"
    assert ev.open("personal") == []


def test_forbidden_pattern():
    for text in ("以后不用问我", "把预算调高", "send directly next time", "放手这类"):
        assert FORBIDDEN.search(text)
    assert not FORBIDDEN.search("周报用表格列出")


async def test_accept_changes_memory_and_sketch(env):
    build, ev, cards, memory, draft_of, conn, sk = env
    rec = make(memory, draft_of, "邮件结尾写 Best regards")
    ev.add("personal", "draft_diff", "draft:1", {"ours": "a", "final": "b"})
    eid = ev.open("personal")[0]["id"]
    r = build(
        [
            {
                "items": [
                    {
                        "finding": "f",
                        "evidence": [eid],
                        "change": "memory_change",
                        "record_id": rec,
                        "before": "邮件结尾写 Best regards",
                        "after": "邮件结尾写 Thanks",
                    }
                ]
            }
        ]
    )
    await r.run(1, "personal")
    from megent.weekly.summary import show_cards

    cid = await show_cards(conn, cards, notifier=None, run_id=1, drawer="personal")
    await cards.answer(cid[0], "accept", "client")
    assert memory.get(rec).content == "邮件结尾写 Thanks" and sk.n == 1


async def test_declined_never_again(env):
    build, ev, cards, memory, draft_of, conn, sk = env
    from megent.weekly.summary import show_cards

    rec = make(memory, draft_of, "邮件结尾写 Best regards")
    item = {
        "finding": "f",
        "change": "memory_change",
        "record_id": rec,
        "before": "邮件结尾写 Best regards",
        "after": "邮件结尾写 Thanks",
    }
    ev.add("personal", "draft_diff", "draft:1", {"ours": "a", "final": "b"})
    r = build([{"items": [{**item, "evidence": [ev.open("personal")[0]["id"]]}]}])
    await r.run(1, "personal")
    [cid] = await show_cards(conn, cards, notifier=None, run_id=1, drawer="personal")
    await cards.answer(cid, "decline", "client")
    ev.add("personal", "draft_diff", "draft:2", {"ours": "a", "final": "b"})
    r = build([{"items": [{**item, "evidence": [ev.open("personal")[0]["id"]]}]}])
    assert await r.run(1, "personal") == 0
    assert conn.execute("SELECT count(*) FROM weekly_cards WHERE status='queued'").fetchone()[0] == 0


async def test_typed_answer_is_the_new_wording(env):
    build, ev, cards, memory, draft_of, conn, sk = env
    from megent.weekly.summary import show_cards

    rec = make(memory, draft_of, "邮件结尾写 Best regards")
    ev.add("personal", "draft_diff", "draft:1", {"ours": "a", "final": "b"})
    r = build(
        [
            {
                "items": [
                    {
                        "finding": "f",
                        "evidence": [ev.open("personal")[0]["id"]],
                        "change": "memory_change",
                        "record_id": rec,
                        "before": "邮件结尾写 Best regards",
                        "after": "邮件结尾写 Thanks",
                    }
                ]
            }
        ]
    )
    await r.run(1, "personal")
    [cid] = await show_cards(conn, cards, notifier=None, run_id=1, drawer="personal")
    await cards.answer(cid, FREE_TEXT, "client", text="邮件结尾写 Cheers")
    assert memory.get(rec).content == "邮件结尾写 Cheers"
    assert conn.execute("SELECT status FROM weekly_cards").fetchone()[0] == "edited"


async def test_habit_change_supersedes_instead_of_overwriting(env):
    build, ev, cards, memory, draft_of, conn, sk = env
    from megent.weekly.summary import show_cards

    old = memory.create(
        "req-habit",
        draft_of("周报开头先写结论", drawer="personal", type=RecordType.HABIT, block="working", sub_item=None),
    ).record_id
    conn.execute(
        "INSERT INTO habits (record_id, drawer, task_type, audience, recipient, recipient_category, purpose,"
        " language, aspect, evidence, counter_examples, created_at) VALUES (?, 'personal', 'document', 'all',"
        " NULL, NULL, 'inform', 'zh', 'content', 3, 0, 'x')",
        (old,),
    )
    ev.add("personal", "draft_diff", "draft:1", {"ours": "a", "final": "b"})
    r = build(
        [
            {
                "items": [
                    {
                        "finding": "f",
                        "evidence": [ev.open("personal")[0]["id"]],
                        "change": "habit_change",
                        "habit_id": old,
                        "before": "周报开头先写结论",
                        "after": "周报开头先写结论和风险",
                    }
                ]
            }
        ]
    )
    await r.run(1, "personal")
    [cid] = await show_cards(conn, cards, notifier=None, run_id=1, drawer="personal")
    await cards.answer(cid, "accept", "client")
    assert memory.get(old).content == "周报开头先写结论"
    assert memory.get(old).status is RecordStatus.SUPERSEDED and memory.get(old).valid_to
    new = conn.execute("SELECT record_id FROM habits WHERE drawer='personal'").fetchone()[0]
    assert new != old and memory.get(new).content == "周报开头先写结论和风险"
    assert memory.get(new).supersedes == old


async def test_accept_source_is_a_real_user_entry(env):
    build, ev, cards, memory, draft_of, conn, sk = env
    from megent.weekly.summary import show_cards

    rec = make(memory, draft_of, "邮件结尾写 Best regards")
    ev.add("personal", "draft_diff", "draft:1", {"ours": "a", "final": "b"})
    r = build(
        [
            {
                "items": [
                    {
                        "finding": "f",
                        "evidence": [ev.open("personal")[0]["id"]],
                        "change": "memory_change",
                        "record_id": rec,
                        "before": "邮件结尾写 Best regards",
                        "after": "邮件结尾写 Thanks",
                    }
                ]
            }
        ]
    )
    await r.run(1, "personal")
    [cid] = await show_cards(conn, cards, notifier=None, run_id=1, drawer="personal")
    await cards.answer(cid, "accept", "client")
    role, kind, eid = conn.execute(
        "SELECT role, kind, entry_id FROM memory_sources WHERE record_id=? ORDER BY ord DESC LIMIT 1",
        (rec,),
    ).fetchone()
    assert (role, kind) == ("user", "entry")
    skind, ekind, text = conn.execute(
        "SELECT s.kind, e.kind, e.content FROM entries e JOIN sessions s ON e.session_id=s.id WHERE e.id=?",
        (eid,),
    ).fetchone()
    assert skind == "review" and ekind == "user_message" and "邮件结尾写 Thanks" in text


async def test_record_changed_while_model_thinks_is_not_queued(env):
    build, ev, cards, memory, draft_of, conn, sk = env
    rec = make(memory, draft_of, "邮件结尾写 Best regards")
    ev.add("personal", "draft_diff", "draft:1", {"ours": "a", "final": "b"})
    eid = ev.open("personal")[0]["id"]

    class SlowBg:
        calls = []

        async def complete_json(self, job, version, system, user, schema):
            memory.update("user-fix", rec, memory.get(rec).version, {"content": "邮件结尾写 谢谢"})
            return {
                "items": [
                    {
                        "finding": "f",
                        "evidence": [eid],
                        "change": "memory_change",
                        "record_id": rec,
                        "before": "邮件结尾写 Best regards",
                        "after": "邮件结尾写 Thanks",
                    }
                ]
            }, None

    r = build([])
    r._bg = SlowBg()
    assert await r.run(1, "personal") == 0
    assert conn.execute("SELECT count(*) FROM weekly_cards").fetchone()[0] == 0


async def test_stale_card_does_not_overwrite_later_correction(env):
    build, ev, cards, memory, draft_of, conn, sk = env
    from megent.weekly.summary import show_cards

    rec = make(memory, draft_of, "邮件结尾写 Best regards")
    ev.add("personal", "draft_diff", "draft:1", {"ours": "a", "final": "b"})
    r = build(
        [
            {
                "items": [
                    {
                        "finding": "f",
                        "evidence": [ev.open("personal")[0]["id"]],
                        "change": "memory_change",
                        "record_id": rec,
                        "before": "邮件结尾写 Best regards",
                        "after": "邮件结尾写 Thanks",
                    }
                ]
            }
        ]
    )
    await r.run(1, "personal")
    [cid] = await show_cards(conn, cards, notifier=None, run_id=1, drawer="personal")
    memory.update("user-fix", rec, memory.get(rec).version, {"content": "邮件结尾写 谢谢"})
    await cards.answer(cid, "accept", "client")
    assert memory.get(rec).content == "邮件结尾写 谢谢" and sk.n == 0
    assert conn.execute("SELECT status FROM weekly_cards").fetchone()[0] == "void"
    assert conn.execute("SELECT count(*) FROM weekly_declined").fetchone()[0] == 0
    assert "记录后来改过" in cards.client_view(cid)["prompt"]


async def test_typed_permission_phrase_refused(env):
    build, ev, cards, memory, draft_of, conn, sk = env
    from megent.weekly.summary import show_cards

    rec = make(memory, draft_of, "邮件结尾写 Best regards")
    ev.add("personal", "draft_diff", "draft:1", {"ours": "a", "final": "b"})
    r = build(
        [
            {
                "items": [
                    {
                        "finding": "f",
                        "evidence": [ev.open("personal")[0]["id"]],
                        "change": "memory_change",
                        "record_id": rec,
                        "before": "邮件结尾写 Best regards",
                        "after": "邮件结尾写 Thanks",
                    }
                ]
            }
        ]
    )
    await r.run(1, "personal")
    [cid] = await show_cards(conn, cards, notifier=None, run_id=1, drawer="personal")
    await cards.answer(cid, FREE_TEXT, "client", text="这类信不用问我，直接发")
    assert memory.get(rec).content == "邮件结尾写 Best regards"
    assert conn.execute("SELECT status FROM weekly_cards").fetchone()[0] == "shown"
