# tests/mail/test_smtp.py
import smtplib
import pytest
from megent.mail.smtp import SentCopy, SmtpAfterData, SmtpBeforeData, SmtpRejected, SmtpSender
from megent.mail.index import MailIndex
from megent.mail.sync import MailSync
from tests.fakes import FakeImap, FakeKeychain, raw_mail

ACC = {"name": "n163", "imap_host": "imap.163.com", "imap_port": 993, "smtp_host": "smtp.163.com",
       "smtp_port": 465, "username": "alex", "drawer": "personal"}


class ScriptedSmtp:
    """smtplib.SMTP_SSL 的替身：fail_at 是在哪一步出错。"""
    instances = []
    fail_at = None

    def __init__(self, host, port, timeout=None):
        self.host, self.port, self.calls = host, port, []
        ScriptedSmtp.instances.append(self)
        if ScriptedSmtp.fail_at == "connect":
            raise OSError("no route")

    def login(self, user, pw):
        self.calls.append(("login", user))
        if ScriptedSmtp.fail_at == "login":
            raise smtplib.SMTPAuthenticationError(535, b"bad")

    def sendmail(self, frm, to, raw):
        self.calls.append(("sendmail", frm, tuple(to)))
        if ScriptedSmtp.fail_at == "rcpt":
            raise smtplib.SMTPRecipientsRefused({to[0]: (550, b"no such user")})
        if ScriptedSmtp.fail_at == "data_timeout":
            raise smtplib.SMTPServerDisconnected("gone")
        if ScriptedSmtp.fail_at == "partial":
            return {to[1]: (550, b"no such user")}                     # smtplib：部分收件人被拒时照常返回拒收字典
        return {}

    def quit(self):
        self.calls.append(("quit",))


@pytest.fixture
def sender(settings):
    settings.set("mail.accounts", [ACC])
    ScriptedSmtp.instances, ScriptedSmtp.fail_at = [], None
    return SmtpSender(settings, FakeKeychain({"mail:n163": "pw"}), factory=ScriptedSmtp)


async def test_send_logs_in_with_username_and_sends(sender):
    r = await sender.send("n163", b"raw", "alex@example.com", ["a@x.com"])
    assert r.refused == {}
    s = ScriptedSmtp.instances[0]
    assert (s.host, s.port) == ("smtp.163.com", 465)
    assert s.calls[:2] == [("login", "alex"), ("sendmail", "alex@example.com", ("a@x.com",))]


@pytest.mark.parametrize("fail,exc", [("connect", SmtpBeforeData), ("login", SmtpBeforeData),
                                      ("rcpt", SmtpRejected), ("data_timeout", SmtpAfterData)])
async def test_failures_are_classified(sender, fail, exc):
    ScriptedSmtp.fail_at = fail
    with pytest.raises(exc):
        await sender.send("n163", b"raw", "alex@example.com", ["a@x.com"])


async def test_partial_refusal_is_reported_not_raised(sender):
    ScriptedSmtp.fail_at = "partial"
    r = await sender.send("n163", b"raw", "alex@example.com", ["a@x.com", "nobody@x.com"])
    assert r.refused == {"nobody@x.com": "550 no such user"}


@pytest.fixture
async def copy_env(conn, settings):
    settings.set("mail.accounts", [ACC])
    box = FakeImap({"INBOX": {"flags": "\\HasNoChildren", "uidvalidity": 1, "msgs": {}},
                    "已发送": {"flags": "\\HasNoChildren \\Sent", "uidvalidity": 1, "msgs": {}}})
    sync = MailSync(conn, settings, FakeKeychain({"mail:n163": "pw"}), MailIndex(conn), session_factory=lambda: box)
    await sync.sync_account("n163")
    t = {"now": 0.0}

    async def sleep(s):
        t["now"] += s

    return SentCopy(conn, settings, sync, sleep=sleep, clock=lambda: t["now"]), box, settings, t


async def test_server_saved_copy_is_detected_and_remembered(copy_env):
    copy, box, settings, t = copy_env
    raw = raw_mail("m1@163.com", "报价", "您好", frm="alex@example.com")
    box.folders["已发送"]["msgs"][5] = raw                         # 163：服务器自己存了一份
    assert await copy.ensure("n163", raw, "m1@163.com") == "auto"
    assert box.appended == [] and settings.get("mail.sent_copy") == {"n163": "auto"}


async def test_missing_copy_is_appended_after_waiting(copy_env):
    copy, box, settings, t = copy_env
    raw = raw_mail("m2@163.com", "报价", "您好", frm="alex@example.com")
    assert await copy.ensure("n163", raw, "m2@163.com") == "appended"
    assert t["now"] >= 60 and box.appended[0][0] == "已发送"
    assert settings.get("mail.sent_copy") == {"n163": "append"}
    box.appended.clear()
    assert await copy.ensure("n163", raw_mail("m3@163.com", "x", "y"), "m3@163.com") == "appended"
    assert t["now"] < 61                                         # 记住了：下次不等，直接补存


async def test_auto_account_never_appends_even_if_slow(copy_env):
    copy, box, settings, t = copy_env
    settings.set("mail.sent_copy", {"n163": "auto"})
    assert await copy.ensure("n163", raw_mail("m4@163.com", "x", "y"), "m4@163.com") == "unknown"
    assert box.appended == []                                    # 宁可少一份，不存成两份
