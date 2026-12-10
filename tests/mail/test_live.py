"""真邮箱的同步检查：在客户端里填好账户和授权码以后，`MEGENT_LIVE_MAIL=<账户名> uv run pytest -m live_mail -q -rs`。
账户设置从真库只读取，授权码从真钥匙串读；同步写进测试自己的临时库，不碰真库。"""
import os
import sqlite3
import pytest
from megent.keychain import Keychain
from megent.mail.index import MailIndex
from megent.mail.sync import MailSync
from megent.paths import Paths
from megent.settings import Settings

def _real_account(name):
    db = Paths.from_env().db
    if not db.exists():
        return None
    conn = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
    try:
        return next((a for a in Settings(conn).get("mail.accounts") if a["name"] == name), None)
    finally:
        conn.close()

@pytest.mark.live_mail
async def test_real_account_lists_and_syncs(conn, settings):
    name = os.environ.get("MEGENT_LIVE_MAIL")
    if not name:
        pytest.skip("跳过：没设 MEGENT_LIVE_MAIL")
    account = _real_account(name)
    if account is None:
        pytest.skip(f"跳过：设置里没有邮箱 {name}")
    settings.set("mail.accounts", [account])
    kc = Keychain()
    try:
        if await kc.get(f"mail:{name}") is None:
            pytest.skip("跳过：没有授权码")
        sync = MailSync(conn, settings, kc, MailIndex(conn))
        await sync.sync_account(name)
        roles = {r[0] for r in conn.execute("SELECT role FROM mail_folders WHERE account=?", (name,))}
        assert {"inbox", "sent"} <= roles
        newest = conn.execute("SELECT seq, subject FROM mail_messages WHERE account=? AND gone=0 "
                              "ORDER BY sent_at DESC LIMIT 1", (name,)).fetchone()
        if newest and newest[1].strip():
            word = newest[1].strip().split()[0][:6]
            assert newest[0] in MailIndex(conn).search([name], [word], None, None, None, None, set(), limit=50)
    finally:
        await kc.aclose()
