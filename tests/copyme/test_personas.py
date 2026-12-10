import pytest

from megent.cards import CardService
from megent.control.client_api import ClientApi
from megent.control.conversations import conversation_of
from megent.control.health import HealthView
from megent.control.intake import Intake
from megent.control.router import MessageRouter
from megent.copyme.session import CopyMe
from megent.exam.holdout import ExamBank
from megent.history.search import HistorySearch
from megent.keychain import KnownSecrets
from megent.memory.asklist import AskList, AskPicker
from megent.memory.extract import Extractor
from megent.memory.recall import Recall
from megent.memory.relate import Relator
from megent.memory.sketch import Sketch
from megent.memory.store import MemoryStore
from megent.memory.worker import Summaries
from megent.outbox import Notifier, OutboxStore
from megent.personas import DEFAULT_PERSONA, PersonaStore
from megent.rpc.protocol import RpcError
from megent.rpc.server import Principal
from tests.fakes import FakeBg, FakeClock

P = Principal(kind="client", pid=1)
ASK = lambda q: {"decision": "ask", "question": q, "known_ids": [], "same_as": None}


def _cand(content, ref, quote, **kw):
    c = {
        "type": "preference",
        "tag": None,
        "content": content,
        "block": "speaking",
        "sub_item": "speaking.audience",
        "drawer": "work",
        "project": None,
        "context": None,
        "not_applicable": None,
        "terms": [],
        "valid_from": None,
        "valid_to": None,
        "sources": [{"ref": ref, "quote": quote}],
        "confirm_ref": None,
        "inferred": False,
        "self_description": False,
        "relation": {"kind": "new", "record_id": None, "context_old": None},
        "principle": None,
    }
    c.update(kw)
    return c


@pytest.fixture
def env(conn, home, tasks, history, materials, checks, redactor, settings):
    bg = FakeBg()
    pushed = []

    async def push(m, p):
        pushed.append((m, p))

    async def stop_all(via, request_id=None):
        pass

    async def toggle(ch, what):
        pass

    notifier = Notifier(conn, lambda: [], push, redactor=redactor, clock=FakeClock())
    cards = CardService(conn, notifier, push)
    mem = MemoryStore(conn, checks=checks)
    al = AskList(conn)
    picker = AskPicker(conn, mem, al)
    rc = Recall(conn, mem, HistorySearch(conn), materials, history)
    relator = Relator(
        conn, mem, materials, bg, al, lambda d, c, persona=DEFAULT_PERSONA: rc.memory_hits(d, [c], persona=persona)
    )
    ex = Extractor(conn, mem, materials, bg, checks, names=lambda: ["Alex"], place=relator.place)
    exam = ExamBank(conn, materials, "s")
    copyme = CopyMe(
        conn,
        history=history,
        memory=mem,
        recall=rc,
        picker=picker,
        asklist=al,
        extractor=ex,
        materials=materials,
        sketch=Sketch(conn, mem, bg),
        summaries=Summaries(conn),
        notifier=notifier,
        cards=cards,
        bg=bg,
        settings=settings,
        exam=exam,
        parse_one=lambda p: None,
        push=push,
        clock=FakeClock(),
    )
    router = MessageRouter(
        conn,
        settings=settings,
        notifier=notifier,
        cards=cards,
        history=history,
        tasks=tasks,
        copyme=copyme,
        review=None,
        noted=None,
        forgetter=None,
        summaries=Summaries(conn),
        profile=None,
        memory=mem,
        push=push,
    )
    intake = Intake(conn, home, tasks, history, stop_all, lambda: None, push=push, router=router)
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
        copyme=copyme,
    )
    return dict(api=api, copyme=copyme, conn=conn, personas=PersonaStore(conn), memory=mem, bg=bg, al=al, pushed=pushed)


async def test_start_for_persona_and_switch(env):
    copyme, conn, personas, bg = env["copyme"], env["conn"], env["personas"], env["bg"]
    wang = personas.create("小王")
    bg.outputs = [ASK("小王回邮件怎么称呼？"), ASK("你回邮件怎么称呼？")]
    await copyme.start("client", persona_id=wang.id)
    assert conn.execute("SELECT persona_id, active FROM copyme_state").fetchone() == (wang.id, 1)
    assert conn.execute("SELECT persona_id FROM copyme_sessions").fetchone() == (wang.id,)
    await copyme.start("client", persona_id=DEFAULT_PERSONA)
    assert conn.execute("SELECT persona_id, active FROM copyme_state").fetchone() == (DEFAULT_PERSONA, 1)


def test_old_copyme_sessions_belong_to_me(conn):
    conn.execute("INSERT INTO copyme_sessions (owner, persona_id, started_at) VALUES ('cm_old', 'pe_me', 't')")
    assert conversation_of(conn, "cm_old") == "copyme:pe_me"
    assert conversation_of(conn, "cm_unknown") == "copyme:pe_me"


async def test_general_chat_no_longer_hijacked(env):
    api, copyme, bg = env["api"], env["copyme"], env["bg"]
    bg.outputs = [ASK("你回邮件怎么称呼？")]
    await copyme.start("client")
    r = await api.chat_send(P, {"client_msg_id": "g1", "text": "帮我查下明天的会"})
    assert r["task_id"] is not None


async def test_copyme_answers_extract_into_persona_and_list_conversation(env):
    api, personas, memory, bg, conn = env["api"], env["personas"], env["memory"], env["bg"], env["conn"]
    wang = personas.create("小王")
    bg.outputs = [ASK("小王回邮件开头一般怎么称呼？")]
    await api.copyme_start(P, {"persona_id": wang.id})
    home = await api.home_get(P, {})
    assert home["copyme"] == {"active": True, "persona_id": wang.id}

    # Pre-calculate the next entry id (model question is entry 1, user reply will be entry 2)
    next_eid = conn.execute("SELECT COALESCE(MAX(id), 0) + 1 FROM entries").fetchone()[0]
    bg.outputs = [
        {"candidates": [_cand("小王回邮件开头写'王总您好'", f"e{next_eid}", "王总您好")], "skipped": []},
        ASK("小王发周报一般几点？"),
    ]
    res = await api.chat_send(P, {"client_msg_id": "a1", "text": "一般写王总您好", "copyme": wang.id})
    assert res["task_id"] is None and res["conversation"] == f"copyme:{wang.id}"
    assert memory.find(drawers=["work", "personal", "both"]) == []
    assert len(memory.find(drawers=["work", "personal", "both"], personas=[wang.id])) == 1

    # CopyMe messages appear in copyme:<wang.id>, NOT in general
    cm_items = await api.chat_list(P, {"conversation": f"copyme:{wang.id}"})
    assert any(it.get("who") == "you" and "王总您好" in it.get("text", "") for it in cm_items)
    assert all(it["conversation"] == f"copyme:{wang.id}" for it in cm_items)
    gen_items = await api.chat_list(P, {"conversation": "general"})
    assert not any("王总您好" in (it.get("text") or "") for it in gen_items)

    # Sending with wrong persona is rejected
    with pytest.raises(RpcError):
        await api.chat_send(P, {"client_msg_id": "a2", "text": "hi", "copyme": DEFAULT_PERSONA})
