import pytest

from megent.cards import CardService
from megent.control.client_api import API_VERSION, CLIENT_METHODS, ClientApi
from megent.control.health import HealthView
from megent.control.intake import Intake
from megent.drawers import Drawer
from megent.harness.calls import ToolCallLog
from megent.history.store import EntryKind
from megent.keychain import KnownSecrets
from megent.materials.store import Segment
from megent.memory.asklist import AskList
from megent.memory.store import Draft, RecordStatus, RecordType, SourceRef, SourceRole
from megent.notes.store import NoteStore
from megent.outbox import Notifier, OutboxStore
from megent.personas import DEFAULT_PERSONA
from megent.rpc.protocol import RpcError
from megent.rpc.server import Principal
from tests.fakes import FakeClock

P = Principal(kind="client", pid=1)


@pytest.fixture
def env(conn, home, tasks, history, settings, memory, materials, redactor):
    pushed = []

    async def push(m, p):
        pushed.append((m, p))

    async def stop_all(via, request_id=None):
        pass

    async def toggle(ch, what):
        pass

    calls = ToolCallLog(conn)
    notes = NoteStore(conn, redactor, calls)
    notifier = Notifier(conn, lambda: [], push, redactor=redactor, clock=FakeClock())
    cards = CardService(conn, notifier, push)
    intake = Intake(conn, home, tasks, history, stop_all, lambda: None, push=push)
    health = HealthView(lambda: [], type("M", (), {"health_problem": lambda self: None})(), OutboxStore(conn), lambda: [])
    api = ClientApi(
        conn,
        settings,
        None,
        cards,
        notifier,
        intake,
        stop_all,
        health,
        lambda: None,
        toggle,
        KnownSecrets(),
        push=push,
        notes=notes,
        tasks=tasks,
    )

    def make_task(title: str, *, persona_id: str = DEFAULT_PERSONA) -> str:
        sid = history.new_session("pending")
        tk = tasks.create(sid, title, "client", drawer=Drawer.WORK, persona_id=persona_id)
        conn.execute("UPDATE sessions SET task_id=? WHERE id=?", (tk.id, sid))
        history.append(sid, EntryKind.USER_MESSAGE, {"text": title}, role="user", channel="client")
        return tk.id

    def seed_persona_data(pid: str) -> str:
        tid = make_task(f"任务-{pid}", persona_id=pid)
        eid = conn.execute("SELECT id FROM entries ORDER BY id DESC LIMIT 1").fetchone()[0]
        src = (SourceRef(kind="entry", role=SourceRole.USER, char_start=0, char_end=2, entry_id=eid),)
        rid = memory.create(
            f"rec-{pid}",
            Draft(
                type=RecordType.PREFERENCE,
                content=f"偏好-{pid}",
                drawer="work",
                block="speaking",
                sources=src,
                quotes=(f"任务-{pid}"[:2],),
                persona_id=pid,
            ),
        ).record_id
        hid = memory.create(
            f"hab-{pid}",
            Draft(
                type=RecordType.HABIT,
                content=f"习惯-{pid}",
                drawer="work",
                block="speaking",
                sources=src,
                quotes=(f"任务-{pid}"[:2],),
                persona_id=pid,
            ),
        ).record_id
        conn.execute(
            "INSERT INTO habits (record_id, drawer, task_type, audience, purpose, language, aspect, evidence, created_at, persona_id) "
            "VALUES (?, 'work', 'email', 'all', 'other', 'zh', 'tone', 3, '2026-11-01T00:00:00Z', ?)",
            (hid, pid),
        )
        cid = calls.record(tid, 1, f"call-{pid}", "Bash", {"cmd": "ls"}, "ok")
        notes.write(tid, "work", f"主题-{pid}", f"笔记内容-{pid}", [cid], persona=pid)
        materials.add(
            rel_path=f"doc-{pid}.docx",
            source_no=1,
            drawer="work",
            author_class="user",
            kind="docx",
            fingerprint=f"fp-{pid}",
            size=10,
            meta={},
            segments=[Segment("p1", "body", f"材料-{pid}", "user")],
            persona=pid,
        )
        conn.execute(
            "INSERT INTO sketch_lines (segment, ord, text, record_ids, record_versions, persona_id) "
            "VALUES ('work', 0, ?, ?, ?, ?)",
            (f"速写-{pid}", f'["{rid}"]', f'{{"{rid}": 1}}', pid),
        )
        conn.execute(
            "INSERT OR REPLACE INTO sketch_meta (persona_id, generation, template_version) VALUES (?, 1, 'sketch-4')",
            (pid,),
        )
        AskList(conn).add(block="speaking", drawer="work", origin="guess", seed=f"线索-{pid}", persona=pid)
        return tid

    return dict(api=api, conn=conn, memory=memory, pushed=pushed, make_task=make_task, seed=seed_persona_data)


def test_api_version_and_persona_methods():
    assert API_VERSION == 14
    assert {"persona.list", "persona.create", "persona.update", "persona.move", "persona.delete"} <= CLIENT_METHODS


async def test_persona_crud_and_title(env):
    api, make_task, pushed = env["api"], env["make_task"], env["pushed"]
    created = await api.persona_create(P, {"name": "小王", "about": "我的助理"})
    pid = created["id"]
    assert ("personas.changed", {}) in pushed
    tid = make_task("回客户邮件", persona_id=pid)
    convs = (await api.conv_list(P, {}))["conversations"]
    row = next(c for c in convs if tid in c["task_ids"])
    assert row["title"] == "小王 · 回客户邮件" and row["persona_id"] == pid

    home = await api.home_get(P, {})
    assert any(r["task_id"] == tid and r["title"] == "小王 · 回客户邮件" for r in home["recent"])
    assert any(r["task_id"] == tid and r["title"] == "小王 · 回客户邮件" for r in home["tasks"])
    detail = await api.task_get(P, {"task_id": tid})
    assert detail["title"] == "小王 · 回客户邮件"

    await api.persona_update(P, {"id": pid, "name": "小李", "share_work": True})
    convs = (await api.conv_list(P, {}))["conversations"]
    assert next(c for c in convs if tid in c["task_ids"])["title"] == "小李 · 回客户邮件"

    me_tid = make_task("写周报")      # my own task not opened with "+ new conversation": stays in the main chat
    assert next(c for c in (await api.conv_list(P, {}))["conversations"] if me_tid in c["task_ids"])["id"] == "general"

    moved = await api.persona_move(P, {"id": pid, "delta": -1})
    assert [p["id"] for p in moved["personas"]] == [pid, DEFAULT_PERSONA]
    assert moved["personas"][0]["first"] is True and moved["personas"][0]["is_me"] is False


async def test_delete_persona_removes_only_its_data(env):
    api, conn, seed = env["api"], env["conn"], env["seed"]
    pid = (await api.persona_create(P, {"name": "小王"}))["id"]
    other = (await api.persona_create(P, {"name": "阿杰"}))["id"]
    tid = seed(pid)
    seed(other)
    seed(DEFAULT_PERSONA)
    before_me = conn.execute(
        "SELECT count(*) FROM memory_records WHERE persona_id='pe_me' AND status<>'deleted'"
    ).fetchone()[0]

    await api.persona_delete(P, {"id": pid})

    for table in ("memory_records", "habits", "work_notes", "materials", "sketch_lines", "ask_items"):
        cond = "status<>'deleted'" if table == "memory_records" else "1"
        assert conn.execute(f"SELECT count(*) FROM {table} WHERE persona_id=? AND {cond}", (pid,)).fetchone()[0] == 0, table
        assert conn.execute(f"SELECT count(*) FROM {table} WHERE persona_id=? AND {cond}", (other,)).fetchone()[0] > 0, table
    assert (
        conn.execute("SELECT count(*) FROM memory_records WHERE persona_id='pe_me' AND status<>'deleted'").fetchone()[0]
        == before_me
    )
    assert conn.execute("SELECT count(*) FROM tasks WHERE persona_id=?", (pid,)).fetchone()[0] == 1
    assert pid not in [p["id"] for p in (await api.persona_list(P, {}))["personas"]]
    # Deleted persona's conversation still displays its name
    convs = (await api.conv_list(P, {}))["conversations"]
    assert next(c for c in convs if tid in c["task_ids"])["title"] == f"小王 · 任务-{pid}"


async def test_cannot_delete_me_or_first(env):
    api = env["api"]
    with pytest.raises(RpcError) as e:
        await api.persona_delete(P, {"id": DEFAULT_PERSONA})
    assert e.value.message == "default"
    pid = (await api.persona_create(P, {"name": "小王"}))["id"]
    await api.persona_move(P, {"id": pid, "delta": -1})
    with pytest.raises(RpcError) as e2:
        await api.persona_delete(P, {"id": pid})
    assert e2.value.message == "default"
