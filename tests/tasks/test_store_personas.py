import json
import pytest

from megent.cards import CardService
from megent.control.client_api import ClientApi
from megent.control.health import HealthView
from megent.control.intake import Intake
from megent.harness.inbox import Inbox
from megent.keychain import KnownSecrets
from megent.outbox import Notifier, OutboxStore
from megent.personas import DEFAULT_PERSONA, PersonaStore
from megent.rpc.protocol import RpcError
from megent.rpc.server import Principal
from megent.tasks.store import Origin
from tests.fakes import FakeClock

P = Principal(kind="client", pid=1)


@pytest.fixture
def api_env(conn, home, tasks, history, settings):
    pushed = []

    async def push(m, p):
        pushed.append((m, p))

    async def stop_all(via, request_id=None):
        pass

    async def toggle(ch, what):
        pass

    notifier = Notifier(conn, lambda: [], push, clock=FakeClock())
    cards = CardService(conn, notifier, push)
    intake = Intake(conn, home, tasks, history, stop_all, lambda: None, push=push)
    health = HealthView(lambda: [], type("M", (), {"health_problem": lambda self: None})(), OutboxStore(conn), lambda: [])
    api = ClientApi(
        conn, settings, None, cards, notifier, intake, stop_all, health, lambda: None, toggle, KnownSecrets(), push=push
    )
    return api, conn, tasks, history, notifier, home


def test_task_store_carries_persona(history, tasks):
    sid = history.new_session("t_p1")
    t = tasks.create(sid, "回客户邮件", "client", task_id="t_p1", persona_id="pe_0000000a")
    assert t.persona_id == "pe_0000000a"
    assert tasks.get("t_p1").persona_id == "pe_0000000a"
    assert tasks.config("t_p1").persona_id == "pe_0000000a"


async def test_new_conversation_takes_persona(api_env):
    api, conn, *_ = api_env
    wang = PersonaStore(conn).create("小王")
    r = await api.chat_send(
        P, {"client_msg_id": "c1", "text": "回客户邮件", "new_conversation": True, "persona_id": wang.id}
    )
    assert conn.execute("SELECT persona_id FROM tasks WHERE id=?", (r["task_id"],)).fetchone()[0] == wang.id


async def test_new_conversation_defaults_to_first_persona(api_env):
    api, conn, *_ = api_env
    ps = PersonaStore(conn)
    wang = ps.create("小王")
    ps.move(wang.id, -1)
    r = await api.chat_send(P, {"client_msg_id": "c2", "text": "x", "new_conversation": True})
    assert conn.execute("SELECT persona_id FROM tasks WHERE id=?", (r["task_id"],)).fetchone()[0] == wang.id


async def test_persona_rejected_outside_new_conversation_or_unknown_or_deleted(api_env):
    api, conn, *_ = api_env
    ps = PersonaStore(conn)
    wang = ps.create("小王")
    ps.mark_deleted(wang.id)
    with pytest.raises(RpcError):
        await api.chat_send(P, {"client_msg_id": "c3", "text": "x", "persona_id": DEFAULT_PERSONA})
    with pytest.raises(RpcError):
        await api.chat_send(
            P, {"client_msg_id": "c4", "text": "x", "new_conversation": True, "persona_id": "pe_ffffffff"}
        )
    with pytest.raises(RpcError):
        await api.chat_send(
            P, {"client_msg_id": "c5", "text": "x", "new_conversation": True, "persona_id": wang.id}
        )


async def test_inbox_followup_inherits_persona(api_env):
    _, conn, tasks, history, notifier, home = api_env
    ps = PersonaStore(conn)
    wang = ps.create("小王")
    sid = history.new_session("t_parent")
    tasks.create(sid, "写报告", "client", task_id="t_parent", persona_id=wang.id)
    conn.execute("UPDATE tasks SET state='done', delivered_at='x' WHERE id='t_parent'")
    conn.execute(
        "INSERT INTO deliveries (task_id, verified, unverified, not_done, files, created_at) "
        "VALUES ('t_parent', '[]', '[]', '[]', '[]', 'x')"
    )
    conn.execute(
        "INSERT INTO task_inbox (task_id, channel, external_id, text, files, route, status, created_at) "
        "VALUES ('t_parent', 'feishu', 'm9', '补一段', '[]', 'reply_to', 'unread', 'x')"
    )
    ib = Inbox(conn, tasks, history, notifier, home, wake=lambda: None)
    new_id = await ib.on_task_finished("t_parent")
    new = tasks.get(new_id)
    assert new.origin is Origin.FOLLOWUP
    assert new.persona_id == wang.id
