# tests/mail/conftest.py
import json
import time
from types import SimpleNamespace
import pytest
from megent.cards import CardService
from megent.drawers import Drawer
from megent.harness.actions import ActionLedger
from megent.harness.approvals import ApprovalStore
from megent.mail.index import MailIndex
from megent.mail.outbound import MailOutbound
from megent.mail.selfdone import SelfDoneCheck
from megent.mail.sync import MailSync
from megent.outbox import Notifier, render_text
from megent.tasks.store import TaskState as S
from tests.fakes import FakeImap, FakeKeychain, FakeSmtp, ThroughGateway, raw_mail

ACC = {"name": "n163", "imap_host": "imap.163.com", "imap_port": 993, "smtp_host": "smtp.163.com",
       "smtp_port": 465, "username": "alex", "address": "alex@example.com", "drawer": "personal"}


class FakeFiles:
    """sandbox_for(task_id) 的替身：backend.read_file 读 files 里的字节。"""
    def __init__(self):
        self.files = {}
        self.backend = self

    async def read_file(self, path):
        if path not in self.files:
            raise FileNotFoundError(path)
        return self.files[path]


@pytest.fixture
async def outbound(conn, settings, tasks, history, home, redactor, materials):
    from megent.exam.holdout import ExamBank
    settings.set("mail.accounts", [ACC])
    box = FakeImap({
        "INBOX": {"flags": "\\HasNoChildren", "uidvalidity": 1, "msgs": {
            1: raw_mail("orig@x", "报价", "请报个价", frm="a@x.com", to="alex@example.com")}},
        "已发送": {"flags": "\\HasNoChildren \\Sent", "uidvalidity": 1, "msgs": {}},
        "已删除": {"flags": "\\HasNoChildren \\Trash", "uidvalidity": 1, "msgs": {}},
        "草稿箱": {"flags": "\\HasNoChildren \\Drafts", "uidvalidity": 1, "msgs": {}}})
    idx = MailIndex(conn)
    sync = MailSync(conn, settings, FakeKeychain({"mail:n163": "pw"}), idx, session_factory=lambda: box)
    await sync.sync_account("n163")
    pushed = []

    async def push(kind, data):
        pushed.append((kind, data))

    notifier = Notifier(conn, lambda: [], push)
    cards = CardService(conn, notifier, push)
    clock = {"t": time.time()}
    ledger = ActionLedger(conn)
    from megent.harness.payloads import Payloads
    approvals = ApprovalStore(conn, settings, ledger, Payloads(home), clock=lambda: clock["t"])

    async def body(seq):
        return "我已经回过了"

    selfdone = SelfDoneCheck(conn, sync, body)
    files = FakeFiles()
    out = MailOutbound(conn, settings, sync, ledger, approvals, cards, notifier, selfdone, lambda tid: files,
                       home, redactor, ExamBank(conn, materials), approvals._payloads, clock=lambda: clock["t"])
    t = tasks.create(history.new_session("x"), "回报价", "client", drawer=Drawer.PERSONAL,
                     prompt_version="stage3-1", open_groups=["mail", "mail_out"])
    tasks.transition(t.id, S.RUNNING, "s")
    seq = conn.execute("SELECT seq FROM mail_messages WHERE message_id='orig@x'").fetchone()[0]
    from megent.files.writeback import WritebackContext, prepare_write as _prepare_write
    wb_ctx = WritebackContext(
        conn, settings, ledger, approvals, cards, notifier, approvals._payloads,
        lambda tid: files, home, clock=lambda: clock["t"],
    )
    out.prepare_write = lambda lease, cfg, args, record_id: _prepare_write(wb_ctx, lease, cfg, args, record_id)
    out = ThroughGateway(out, conn, tasks, notifier, methods=("prepare_send", "prepare_trash", "prepare_write"))
    return SimpleNamespace(out=out, box=box, sync=sync, ledger=ledger, approvals=approvals, cards=cards,
                           notifier=notifier, files=files, t=t, lease=tasks.issue_lease(t.id), cfg=tasks.config(t.id),
                           conn=conn, settings=settings, clock=clock, seq=seq, smtp=FakeSmtp(), pushed=pushed,
                           tasks=tasks, history=history, home=home)


def outgoing_texts(conn):
    out = []
    for (raw,) in conn.execute("SELECT body FROM outgoing ORDER BY id"):
        body = json.loads(raw)
        if "text_key" in body or "text" in body or "parts" in body:
            out.append(render_text(body))
    return out
