# tests/control/test_service_stage3.py
import json
from contextlib import closing

from megent.db import connect, migrate
from megent.drawers import Drawer
from megent.harness.actions import ActionLedger
from megent.tasks.store import TaskState as S
from tests.control.test_service_stage2 import deps, in_process_service_factory, preset  # noqa: F401


def test_record_stop_voids_delivered_tasks_actions_in_same_txn(conn, tasks, history):
    """全部停下：已交付任务的待审批发信也在 record_stop 的同一个事务里作废，不等 StopController。"""
    from megent.control.stop_record import record_stop

    t = tasks.create(history.new_session("x"), "回报价", "client", drawer=Drawer.PERSONAL, prompt_version="stage3-1")
    tasks.transition(t.id, S.RUNNING, "s")
    tasks.transition(t.id, S.DONE, "delivered")
    aid = ActionLedger(conn).prepare_outbound(t.id, 1, "mail_send", "n163", {}, {"to": ["a@x.com"]}, 1, "smtp")
    conn.execute(
        "INSERT INTO cards (id, task_id, kind, prompt, options, data, status, created_at) "
        "VALUES ('c_9', ?, 'mail_send', '{}', '[]', '{}', 'open', 'x')",
        (t.id,),
    )
    conn.execute(
        "INSERT INTO approvals (action_id, card_id, binding_sha256, epoch, status, created_at) "
        "VALUES (?, 'c_9', 'b', 0, 'pending', 'x')",
        (aid,),
    )
    rid = record_stop(tasks, "client")
    row = conn.execute("SELECT task_ids, voided_cards, voided_actions FROM stop_requests WHERE id=?", (rid,)).fetchone()
    assert json.loads(row[0]) == [] and json.loads(row[1]) == ["c_9"] and row[2] == 1
    assert conn.execute("SELECT status FROM cards WHERE id='c_9'").fetchone()[0] == "void"
    assert conn.execute("SELECT status FROM actions WHERE id=?", (aid,)).fetchone()[0] == "void"
    rid2 = record_stop(tasks, "client", task_id=t.id)  # 单独停已交付的：没有可停的任务，也没有动作了
    assert conn.execute("SELECT voided_actions FROM stop_requests WHERE id=?", (rid2,)).fetchone()[0] == 0


async def test_stage3_tools_and_card_handlers_wired(in_process_service_factory, home):
    preset(home)
    async with in_process_service_factory(**deps()) as svc:
        names = svc.service_tools._handlers.keys()
        for n in (
            "MailPrepareSend",
            "MailPrepareTrash",
            "ConnectorFind",
            "ConnectorInstall",
            "ConnectorList",
            "ConnectorCall",
            "FilePrepareWrite",
        ):
            assert n in names, n
        for kind in (
            "mail_send",
            "mail_trash",
            "connector_call",
            "file_write",
            "letgo",
            "connector_installed",
            "connector_authorize",
            "weekly",
        ):
            assert kind in svc.cards._handlers, kind
        assert svc.ask.letgo is not None and svc.commands.ledger_view is not None
        assert svc.weekly_forget.on_record_dropped in svc.forgetter.record_drops


async def test_crash_while_sending_becomes_unknown_not_resent(in_process_service_factory, home):
    """启动时还在 sent 的发信动作：记成结果不明，不重发。"""
    preset(home)
    c = connect(home.db)
    migrate(c)
    led = ActionLedger(c)
    aid = led.prepare_outbound(
        "t_x",
        1,
        "mail_send",
        "n163",
        {},
        {
            "account": "n163",
            "from": "a@b.c",
            "to": ["x@y.z"],
            "cc": [],
            "subject": "s",
            "body": "b",
            "in_reply_to": None,
            "references": [],
            "message_id": "m@b.c",
            "attachments": [],
        },
        1,
        "smtp",
    )
    led.mark_approved(aid, "c_1")
    led.mark_sent(aid)
    c.close()
    async with in_process_service_factory(**deps()) as svc:
        assert svc.ledger.get(aid)["status"] in ("unknown", "ok")
        assert svc.smtp_sent == []  # 假的发信服务器一次都没被调用


async def test_stop_delivered_task_with_open_actions_via_api_and_command(in_process_service_factory, home):
    preset(home)
    async with in_process_service_factory(**deps()) as svc:
        t1 = svc.tasks.create(svc.history.new_session("p1"), "回报价A", "client", drawer=Drawer.PERSONAL)
        svc.tasks.transition(t1.id, S.RUNNING, "s")
        svc.tasks.transition(t1.id, S.DONE, "delivered")
        aid1 = svc.ledger.prepare_outbound(t1.id, 1, "mail_send", "n163", {}, {"to": ["a@x.com"]}, 1, "smtp")
        svc.payloads.write(aid1, {"to": ["a@x.com"]})
        svc.conn.execute(
            "INSERT INTO cards (id, task_id, kind, prompt, options, data, status, created_at) "
            "VALUES ('c_done_1', ?, 'mail_send', '{\"text\":\"x\"}', '[]', '{}', 'open', 'x')",
            (t1.id,),
        )
        svc.conn.execute(
            "INSERT INTO approvals (action_id, card_id, binding_sha256, epoch, status, created_at) "
            "VALUES (?, 'c_done_1', 'b', 0, 'pending', 'x')",
            (aid1,),
        )

        r = await svc.client_api.call("task.stop", {"task_id": t1.id})
        assert r == {"ok": True}
        assert svc.tasks.get(t1.id).state is S.DONE
        assert svc.ledger.get(aid1)["status"] == "void"
        assert not (home.outbound_dir / str(aid1)).exists()
        assert svc.conn.execute("SELECT status FROM cards WHERE id='c_done_1'").fetchone()[0] == "void"

        # Second task stopped via text command "停止 回报价B"
        t2 = svc.tasks.create(svc.history.new_session("p2"), "回报价B", "client", drawer=Drawer.PERSONAL)
        svc.tasks.transition(t2.id, S.RUNNING, "s")
        svc.tasks.transition(t2.id, S.DONE, "delivered")
        aid2 = svc.ledger.prepare_outbound(t2.id, 1, "mail_send", "n163", {}, {"to": ["b@x.com"]}, 1, "smtp")
        svc.conn.execute(
            "INSERT INTO cards (id, task_id, kind, prompt, options, data, status, created_at) "
            "VALUES ('c_done_2', ?, 'mail_send', '{\"text\":\"x\"}', '[]', '{}', 'open', 'x')",
            (t2.id,),
        )
        svc.conn.execute(
            "INSERT INTO approvals (action_id, card_id, binding_sha256, epoch, status, created_at) "
            "VALUES (?, 'c_done_2', 'b', 0, 'pending', 'x')",
            (aid2,),
        )
        assert [t.id for t in svc.tasks.find_by_name("回报价B", with_open_actions=True)] == [t2.id]
        from megent.control.intake import InboundMessage

        await svc.intake.handle(InboundMessage("client", "msg-stop-b", "停止 回报价B", 1.0, [], None))
        assert svc.ledger.get(aid2)["status"] == "void"
        bodies = [
            json.loads(r[0])
            for r in svc.conn.execute("SELECT body FROM outgoing WHERE kind='text' ORDER BY id DESC LIMIT 5").fetchall()
        ]
        assert any(b.get("text_key") == "task.stopped_actions" and b.get("params") == {"n": 1} for b in bodies)


def test_doctor_connectors_runtime(home, monkeypatch, capsys):
    import argparse
    from megent import cli
    from megent.connectors.install import Installer

    preset(home)
    monkeypatch.setenv("MEGENT_HOME", str(home.home))
    monkeypatch.setattr(Installer, "runtime", lambda self: {"node": None, "npm": None, "uv": None})
    rc = cli._doctor(argparse.Namespace(json=True))
    out = capsys.readouterr().out
    rows = json.loads(out)
    crt = next(r for r in rows if r["name"] == "connectors_runtime")
    assert crt["ok"] is True and "node=missing" in crt["text"]
    assert rc in (0, 1)


async def test_health_connectors_runtime(in_process_service_factory, home, monkeypatch):
    from megent.connectors.install import Installer

    preset(home)
    monkeypatch.setattr(Installer, "runtime", lambda self: {"node": None, "npm": None, "uv": None})
    async with in_process_service_factory(**deps()) as svc:
        svc.conn.execute(
            "INSERT INTO connectors (id, name, title, source, package, version, drawer, status, env, argv, created_at)"
            " VALUES ('k_00000099', 'x/n', 'n', 'npm', 'p', '1', 'personal', 'installed', '[]', '[]', 'x')"
        )
        probs = svc.health.problems()
        assert any(p["text_key"] == "health.connector_runtime" for p in probs)
