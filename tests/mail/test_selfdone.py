# tests/mail/test_selfdone.py
import pytest
from email.message import EmailMessage
from megent.mail.index import MailIndex
from megent.mail.selfdone import SelfDoneCheck
from megent.mail.sync import MailSync
from tests.fakes import FakeImap, FakeKeychain

ACC = {"name": "n163", "imap_host": "imap.163.com", "imap_port": 993, "smtp_host": "smtp.163.com",
       "smtp_port": 465, "username": "alex", "drawer": "personal"}


def mail(mid, subject, body, to="a@x.com", in_reply_to=None, date="Sat, 21 Nov 2026 12:00:00 +0800"):
    m = EmailMessage(); m["Message-ID"] = f"<{mid}>"; m["Subject"] = subject; m["From"] = "alex@example.com"
    m["To"] = to; m["Date"] = date
    if in_reply_to:
        m["In-Reply-To"] = f"<{in_reply_to}>"
    m.set_content(body); return m.as_bytes()


@pytest.fixture
async def env(conn, settings):
    settings.set("mail.accounts", [ACC])
    box = FakeImap({"INBOX": {"flags": "\\HasNoChildren", "uidvalidity": 1, "msgs": {}},
                    "已发送": {"flags": "\\HasNoChildren \\Sent", "uidvalidity": 1, "msgs": {}}})
    sync = MailSync(conn, settings, FakeKeychain({"mail:n163": "pw"}), MailIndex(conn), session_factory=lambda: box)

    async def body(seq):
        return "我已经回过了\n第二行"

    return SelfDoneCheck(conn, sync, body), box, sync


REPLY = {"account": "n163", "to": ["a@x.com"], "cc": [], "subject": "Re: 报价", "in_reply_to": "orig@x",
         "message_id": "ours@163.com"}
NEW = {"account": "n163", "to": ["a@x.com", "b@x.com"], "cc": [], "subject": "周报", "in_reply_to": None,
       "message_id": "ours2@163.com"}


async def test_reply_found_by_in_reply_to_even_if_subject_changed(env):
    check, box, sync = env
    box.folders["已发送"]["msgs"][1] = mail("mine@163.com", "换了个主题", "我已经回过了", in_reply_to="orig@x")
    found = await check.find("n163", REPLY, "2026-11-21T03:00:00Z")
    assert found.first_line == "我已经回过了" and found.at.startswith("2026-11-21T04:00")


async def test_reply_before_preparation_does_not_count(env):
    check, box, sync = env
    box.folders["已发送"]["msgs"][1] = mail("mine@163.com", "Re: 报价", "x", in_reply_to="orig@x",
                                           date="Fri, 20 Nov 2026 12:00:00 +0800")
    assert await check.find("n163", REPLY, "2026-11-21T03:00:00Z") is None


async def test_our_own_message_is_not_you(env):
    check, box, sync = env
    box.folders["已发送"]["msgs"][1] = mail("ours@163.com", "Re: 报价", "x", in_reply_to="orig@x")
    assert await check.find("n163", REPLY, "2026-11-21T03:00:00Z") is None


async def test_new_mail_needs_same_recipients_and_subject(env):
    check, box, sync = env
    box.folders["已发送"]["msgs"][1] = mail("m1@163.com", "周报", "x", to="a@x.com")              # 少一个收件人
    box.folders["已发送"]["msgs"][2] = mail("m2@163.com", "周报（补）", "x", to="a@x.com, b@x.com")  # 主题不同
    assert await check.find("n163", NEW, "2026-11-21T03:00:00Z") is None
    box.folders["已发送"]["msgs"][3] = mail("m3@163.com", "周报", "x", to="B@x.com, a@x.com")
    assert (await check.find("n163", NEW, "2026-11-21T03:00:00Z")).seq > 0


async def test_unreachable_mailbox_is_unchecked(env, settings):
    check, box, sync = env

    async def broken(account):
        raise OSError("down")

    sync.sync_account = broken
    assert await check.find("n163", REPLY, "2026-11-21T03:00:00Z") == "unchecked"
