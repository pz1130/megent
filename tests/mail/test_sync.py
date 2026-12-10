import pytest
from megent.mail.index import MailIndex
from megent.mail.sync import MailSync, accounts_in, mail_accounts
from tests.fakes import FakeImap, FakeKeychain, raw_mail as raw

@pytest.fixture
def mailbox():
    return FakeImap({
        "INBOX": {"flags": "\\HasNoChildren", "uidvalidity": 5, "msgs": {1: raw("m1@x", "审计意见", "请在周五前回复审计意见")}},
        "Sent": {"flags": "\\HasNoChildren \\Sent", "uidvalidity": 5, "msgs": {3: raw("s1@x", "Re: 审计意见", "好的")}},
        "Drafts": {"flags": "\\HasNoChildren \\Drafts", "uidvalidity": 5, "msgs": {}},
    })

@pytest.fixture
def sync(conn, settings, mailbox):
    settings.set("mail.accounts", [{"name": "qq", "imap_host": "imap.qq.com", "imap_port": 993, "smtp_host": "smtp.qq.com",
                                    "smtp_port": 465, "username": "alex@example.org", "drawer": "work"},
                                   {"name": "gm", "imap_host": "imap.gmail.com", "imap_port": 993, "smtp_host": "s",
                                    "smtp_port": 465, "username": "alex@gmail.com"}])
    return MailSync(conn, settings, FakeKeychain({"mail:qq": "code", "mail:gm": "code"}), MailIndex(conn),
                    session_factory=lambda: mailbox)

def test_accounts_drawer_default(settings, sync):
    assert mail_accounts(settings)["gm"]["drawer"] == "personal"
    assert accounts_in(settings, "work") == ["qq"] and accounts_in(settings, "personal") == ["gm"]

async def test_sync_indexes_and_body_not_stored(sync, conn):
    assert await sync.sync_account("qq") == 2
    cols = [r[1] for r in conn.execute("PRAGMA table_info(mail_messages)")]
    assert "body" not in cols
    idx = MailIndex(conn)
    assert len(idx.search(["qq"], ["审计意见"], None, None, None, None, set())) == 2
    assert idx.search(["gm"], ["审计意见"], None, None, None, None, set()) == []
    sent_role = conn.execute("SELECT role FROM mail_folders WHERE account='qq' AND name='Sent'").fetchone()[0]
    assert sent_role == "sent"

async def test_uidvalidity_change_and_gone(sync, conn, mailbox):
    await sync.sync_account("qq")
    del mailbox.folders["INBOX"]["msgs"][1]
    await sync.sync_account("qq")
    assert conn.execute("SELECT gone FROM mail_messages WHERE message_id='m1@x'").fetchone()[0] == 1
    assert MailIndex(conn).search(["qq"], ["周五"], None, None, None, None, set()) == []
    mailbox.folders["Sent"]["uidvalidity"] = 6
    await sync.sync_account("qq")
    assert conn.execute("SELECT count(*) FROM mail_messages WHERE folder='Sent' AND gone=0").fetchone()[0] == 1

async def test_rebuilt_folder_same_uid_new_mail_is_a_new_row(sync, conn, mailbox):
    """邮箱重建：UID 还是 1，但 UIDVALIDITY 和内容都变了。旧行作废，新邮件另起一行（不撞唯一键）。"""
    await sync.sync_account("qq")
    old = conn.execute("SELECT seq FROM mail_messages WHERE message_id='m1@x'").fetchone()[0]
    mailbox.folders["INBOX"]["uidvalidity"] = 9
    mailbox.folders["INBOX"]["msgs"] = {1: raw("n1@x", "新邮件", "完全不同的内容")}
    await sync.sync_account("qq")
    rows = conn.execute("SELECT seq, message_id, uidvalidity, gone FROM mail_messages WHERE folder='INBOX' AND uid=1"
                        " ORDER BY seq").fetchall()
    assert rows == [(old, "m1@x", 5, 1), (rows[1][0], "n1@x", 9, 0)] and rows[1][0] != old
    assert MailIndex(conn).search(["qq"], ["周五"], None, None, None, None, set()) == []
    assert conn.execute("SELECT uidvalidity FROM mail_folders WHERE account='qq' AND name='INBOX'").fetchone()[0] == 9

async def test_old_mail_outside_window_is_not_marked_gone(sync, conn, mailbox):
    """运行超过 180 天：早先取过的邮件掉出 SINCE 的时间窗，但服务器上还在，不能当成没了。"""
    await sync.sync_account("qq")
    async def nothing_in_window(date): return []
    mailbox.uids_since = nothing_in_window
    await sync.sync_account("qq")
    assert conn.execute("SELECT count(*) FROM mail_messages WHERE gone=1").fetchone()[0] == 0
    del mailbox.folders["INBOX"]["msgs"][1]
    await sync.sync_account("qq")
    assert conn.execute("SELECT gone FROM mail_messages WHERE message_id='m1@x'").fetchone()[0] == 1

async def test_index_rebuild_refetches_mail_bodies(sync, conn):
    from megent.memory.index import IndexWorker
    await sync.sync_account("qq")
    IndexWorker(conn).rebuild_all()
    assert MailIndex(conn).search(["qq"], ["审计意见"], None, None, None, None, set()) == []
    assert await sync.sync_account("qq") == 0                          # 没有新邮件
    assert len(MailIndex(conn).search(["qq"], ["审计意见"], None, None, None, None, set())) == 2
    assert conn.execute("SELECT max(reindex) FROM mail_folders").fetchone()[0] == 0

async def test_on_sent_called_with_new_rows(sync, conn):
    got = []
    async def on_sent(account, seqs): got.append((account, seqs))
    sync.on_sent = on_sent
    await sync.sync_account("qq")
    seq = conn.execute("SELECT seq FROM mail_messages WHERE message_id='s1@x'").fetchone()[0]
    assert got == [("qq", [seq])]

async def test_missing_code_is_unavailable_and_health_after_three(conn, settings, mailbox):
    settings.set("mail.accounts", [{"name": "qq", "imap_host": "h", "imap_port": 993, "smtp_host": "h",
                                    "smtp_port": 465, "username": "alex@example.org"}])
    s = MailSync(conn, settings, FakeKeychain({}), MailIndex(conn), session_factory=lambda: mailbox)
    for _ in range(2):
        await s.run_once()
    assert s.health_problems() == []
    await s.run_once()
    from types import SimpleNamespace

    from megent.control.health import HealthView

    view = HealthView(lambda: [], SimpleNamespace(health_problem=lambda: None), object(), lambda: [],
                      extra=(s.health_problems,))
    (problem,) = view.problems()
    assert problem["text_key"] == "health.mail_failing"
    assert problem["params"] == {"account": "qq", "reason": "MailUnavailable"}


async def test_rebound_alias_replaces_cached_uids_even_with_same_uidvalidity(sync, conn, mailbox, settings):
    await sync.sync_account("qq")
    old = conn.execute("SELECT seq FROM mail_messages WHERE message_id='m1@x'").fetchone()[0]
    accounts = settings.get("mail.accounts")
    accounts[0] = {**accounts[0], "username": "new@qq.com", "drawer": "personal"}
    settings.set("mail.accounts", accounts)
    assert not sync.cache_matches("qq")
    mailbox.folders["INBOX"]["msgs"][1] = raw("replacement@x", "new mailbox", "new content")
    await sync.sync_account("qq")
    assert sync.cache_matches("qq")
    assert conn.execute("SELECT 1 FROM mail_messages WHERE seq=?", (old,)).fetchone() is None
    assert conn.execute("SELECT count(*) FROM mail_messages WHERE message_id='replacement@x'").fetchone()[0] == 1


async def test_index_hides_previous_mailbox_while_rebound_alias_sync_fails(sync, conn, mailbox, settings, monkeypatch):
    await sync.sync_account("qq")
    index = MailIndex(conn)
    query = (["qq"], ["审计意见"], None, None, None, None, set())
    assert len(index.search(*query)) == 2

    accounts = settings.get("mail.accounts")
    accounts[0]["username"] = "new@qq.com"
    settings.set("mail.accounts", accounts)
    assert index.search(*query) == []
    assert sync.index.search(*query) == []

    async def reject_listing():
        raise ConnectionError("mailbox is unavailable")

    monkeypatch.setattr(mailbox, "list_folders", reject_listing)
    with pytest.raises(ConnectionError):
        await sync.sync_account("qq")

    assert conn.execute("SELECT count(*) FROM mail_messages WHERE account='qq'").fetchone() == (2,)
    assert index.search(*query) == []


async def test_quarantine_blocks_network_and_global_pause_permits_sync(sync, mailbox, settings):
    settings.set("system.paused_all", {"by": "user", "reason": "test", "at": "2026-11-19T00:00:00Z"})
    settings.set("system.quarantine", True)
    assert await sync.sync_account("qq") == 0
    assert await sync.run_once() == 0
    assert mailbox.logins == []

    settings.set("system.quarantine", False)
    assert await sync.sync_account("qq") == 2
    assert mailbox.logins == ["alex@example.org"]
    assert mailbox.readonly is True


async def test_rebuild_during_sync_preserves_reindex_flag(sync, conn, mailbox):
    from megent.memory.index import IndexWorker

    await sync.sync_account("qq")
    search = mailbox.uids_since

    async def search_and_rebuild(date):
        mailbox.uids_since = search
        IndexWorker(conn).rebuild_all()
        return await search(date)

    mailbox.uids_since = search_and_rebuild
    await sync.sync_account("qq")
    assert conn.execute("SELECT reindex FROM mail_folders WHERE name='INBOX'").fetchone() == (1,)
    assert await sync.sync_account("qq") == 0
    assert len(sync.index.search(["qq"], ["审计意见"], None, None, None, None, set())) == 2
