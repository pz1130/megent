# tests/mail/test_address.py
import json
import pytest
from megent.mail.address import sender_address


def acc(**kw):
    base = {"name": "a", "imap_host": "imap.example.com", "imap_port": 993, "smtp_host": "smtp.example.com",
            "smtp_port": 465, "username": "alex", "drawer": "personal"}
    return {**base, **kw}


@pytest.mark.parametrize("fields,expected", [
    (acc(), "alex@example.com"),
    (acc(username="Alex@Example.org", imap_host="imap.qq.com"), "alex@example.org"),
    (acc(address="Me@Example.org"), "me@example.org"),
    (acc(imap_host="mail.example.org"), "alex@example.org"),
    (acc(imap_host="imap4.example.org"), "alex@example.org"),
    (acc(imap_host="outlook.office365.com"), "alex@outlook.office365.com"),
])
def test_sender_address(fields, expected):
    assert sender_address(fields) == expected


async def test_save_draft_with_bare_username(conn, settings, tasks, history, home, redactor, materials):
    """2026-11-21：用户名不带 @ 时，存草稿不能出错；邮件编号和 From 用补全的地址。"""
    from megent.exam.holdout import ExamBank
    from megent.harness.actions import ActionLedger
    from megent.mail.index import MailIndex
    from megent.mail.sync import MailSync
    from megent.mail.tools import MailTools
    from megent.drawers import Drawer
    from megent.tasks.store import TaskState as S
    from tests.fakes import FakeImap, FakeKeychain
    settings.set("mail.accounts", [acc(name="n163")])
    box = FakeImap({"INBOX": {"flags": "\\HasNoChildren", "uidvalidity": 1, "msgs": {}},
                    "草稿箱": {"flags": "\\HasNoChildren \\Drafts", "uidvalidity": 1, "msgs": {}}})
    idx = MailIndex(conn)
    sync = MailSync(conn, settings, FakeKeychain({"mail:n163": "c"}), idx, session_factory=lambda: box)
    await sync.sync_account("n163")
    tools = MailTools(conn, settings, sync, idx, ActionLedger(conn), ExamBank(conn, materials), home, redactor)
    t = tasks.create(history.new_session("x"), "草稿", "client", drawer=Drawer.PERSONAL,
                     prompt_version="stage2-1", open_groups=["mail"])
    tasks.transition(t.id, S.RUNNING, "s")
    out = await tools.save_draft(tasks.issue_lease(t.id), tasks.config(t.id),
                                 {"to": ["a@b.com"], "subject": "你好", "body": "正文"}, 1)
    assert "不会自动发出" in out.text, out.text
    folder, data = box.appended[0]
    assert folder == "草稿箱" and b"From: alex@example.com" in data
    mid = json.loads(conn.execute("SELECT target FROM actions").fetchone()[0])["message_id"]
    assert mid.endswith("@example.com")
