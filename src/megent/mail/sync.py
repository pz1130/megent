"""Read-only synchronization into the local mailbox index."""
from __future__ import annotations

import asyncio
import json
import logging
import time
from collections.abc import Callable
from datetime import datetime, timedelta, timezone
from typing import TYPE_CHECKING
from weakref import WeakValueDictionary

from megent.aio import spawn
from megent.db import now_iso, transaction
from megent.harness.limits import MAIL_CACHE_DAYS, MAIL_SYNC_EVERY_S
from megent.keychain import KeychainLocked, KeychainPending
from megent.logs import log_event
from megent.mail.imap import ImapSession, folder_roles, parse_message
from megent.mail.index import MailIndex, mailbox_identity

if TYPE_CHECKING:
    from megent.exam.sent_swap import SentSwap

_CACHE_ROLES = frozenset({"inbox", "sent", "archive"})
_HEALTH_FAILS = 3
_IMAP_MONTHS = ("Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec")
log = logging.getLogger(__name__)


class MailUnavailable(Exception):
    """The named account is absent or has no accessible credentials."""


def mail_accounts(settings) -> dict[str, dict]:
    return {row["name"]: {"drawer": "personal", **row} for row in settings.get("mail.accounts")}


def accounts_in(settings, drawer: str) -> list[str]:
    return [name for name, account in mail_accounts(settings).items() if account["drawer"] == drawer]


async def _ignore_sent(account: str, new_seqs: list[int]) -> None:
    pass


async def _ignore_cycle() -> None:
    pass


class MailSync:
    def __init__(self, conn, settings, keychain, index: MailIndex,
                 session_factory: Callable[[], ImapSession] = ImapSession, clock=time.time):
        self.conn = conn
        self.settings = settings
        self.index = index
        self._keychain = keychain
        self._session_factory = session_factory
        self._clock = clock
        self._failures: dict[str, tuple[int, str]] = {}
        self._locks: WeakValueDictionary[str, asyncio.Lock] = WeakValueDictionary()
        self.on_sent = _ignore_sent
        # Called once per run_forever cycle after every account has synced, whether or not mail arrived.
        self.on_cycle = _ignore_cycle
        # 考题换题和补题（Task 27）：每圈同步完以后调一次。Task 39 接成 sent_swap；为 None 时不做。
        self.swap: SentSwap | None = None
        self._exam_task: asyncio.Task | None = None

    def account_identity(self, account: str) -> str | None:
        """Return the identity of the configured IMAP mailbox behind an account name."""
        fields = mail_accounts(self.settings).get(account)
        return mailbox_identity(fields) if fields is not None else None

    def cache_matches(self, account: str) -> bool:
        row = self.conn.execute("SELECT identity FROM mail_cache_accounts WHERE account=?", (account,)).fetchone()
        return row is not None and row[0] == self.account_identity(account)

    def _bind_cache(self, account: str, fields: dict) -> None:
        identity = mailbox_identity(fields)
        with transaction(self.conn):
            row = self.conn.execute("SELECT identity FROM mail_cache_accounts WHERE account=?", (account,)).fetchone()
            if row is not None and row[0] != identity:
                # A configured name can be reused for a different mailbox. Its previous drafts cannot match it.
                self.conn.execute(
                    "UPDATE drafts_out SET status='expired', body='', closed_at=?"
                    " WHERE kind='mail' AND account=? AND status='waiting'", (now_iso(), account),
                )
                for (seq,) in self.conn.execute("SELECT seq FROM mail_messages WHERE account=?", (account,)).fetchall():
                    self.index.remove(seq)
                self.conn.execute("DELETE FROM mail_messages WHERE account=?", (account,))
                self.conn.execute("DELETE FROM mail_folders WHERE account=?", (account,))
            self.conn.execute(
                "INSERT INTO mail_cache_accounts(account,identity) VALUES(?,?) "
                "ON CONFLICT(account) DO UPDATE SET identity=excluded.identity", (account, identity),
            )

    async def open(self, account: str) -> ImapSession:
        fields = mail_accounts(self.settings).get(account)
        if fields is None or self.settings.get("system.quarantine"):
            raise MailUnavailable(account)
        try:
            password = await self._keychain.get(f"mail:{account}")
        except (KeychainLocked, KeychainPending):
            raise MailUnavailable(account) from None
        if not password or not self._active(account, fields):
            raise MailUnavailable(account)
        session = self._session_factory()
        await session.login(fields["imap_host"], fields["imap_port"], fields["username"], password)
        if not self._active(account, fields):
            await session.logout()
            raise MailUnavailable(account)
        return session

    def _active(self, account: str, fields: dict) -> bool:
        return not self.settings.get("system.quarantine") and fields == mail_accounts(self.settings).get(account)

    def _invalidate(self, account: str, name: str, uidvalidity: int) -> None:
        # This helper is shared with mailbox tools that observe a new UIDVALIDITY.
        with transaction(self.conn):
            retired = self.conn.execute(
                "SELECT seq FROM mail_messages WHERE account=? AND folder=? AND uidvalidity<>? AND gone=0",
                (account, name, uidvalidity),
            ).fetchall()
            self._mark_gone(retired)
            self.conn.execute(
                "UPDATE mail_folders SET uidvalidity=?,last_uid=0 WHERE account=? AND name=?",
                (uidvalidity, account, name),
            )

    def _mark_gone(self, rows: list[tuple[int]]) -> None:
        for (seq,) in rows:
            self.conn.execute("UPDATE mail_messages SET gone=1 WHERE seq=?", (seq,))
            self.index.remove(seq)

    def _index_message(self, seq, message):
        self.index.add(seq, message.subject, " ".join(
            [message.from_addr, *message.to_addrs, *message.cc_addrs]), message.body_text)

    async def sync_account(self, account: str) -> int:
        if self.settings.get("system.quarantine"):
            return 0
        lock = self._locks.setdefault(account, asyncio.Lock())
        async with lock:
            if self.settings.get("system.quarantine"):
                return 0
            return await self._sync_account(account)

    async def _sync_account(self, account: str) -> int:
        fields = mail_accounts(self.settings).get(account)
        session = await self.open(account)
        total = 0
        try:
            roles = folder_roles(await session.list_folders())
            if not self._active(account, fields):
                return 0
            with transaction(self.conn):
                self._bind_cache(account, fields)
                self.conn.executemany(
                    "INSERT INTO mail_folders(account,name,role) VALUES(?,?,?) "
                    "ON CONFLICT(account,name) DO UPDATE SET role=excluded.role",
                    [(account, folder, role) for folder, role in roles.items()],
                )
                for (removed,) in self.conn.execute("SELECT name FROM mail_folders WHERE account=?", (account,)).fetchall():
                    if removed not in roles:
                        self._mark_gone(self.conn.execute(
                            "SELECT seq FROM mail_messages WHERE account=? AND folder=? AND gone=0",
                            (account, removed),
                        ).fetchall())
                        self.conn.execute("DELETE FROM mail_folders WHERE account=? AND name=?", (account, removed))
            cutoff = datetime.fromtimestamp(self._clock(), timezone.utc) - timedelta(days=MAIL_CACHE_DAYS)
            since = f"{cutoff.day:02d}-{_IMAP_MONTHS[cutoff.month - 1]}-{cutoff.year}"
            for name, role in roles.items():
                if not self._active(account, fields):
                    return total
                if role not in _CACHE_ROLES:
                    self.conn.execute("UPDATE mail_folders SET reindex=0 WHERE account=? AND name=?",
                                      (account, name))
                    continue
                new = await self._sync_folder(session, account, name, since, fields)
                total += len(new)
                if role == "sent" and self._active(account, fields):
                    await self.on_sent(account, new)
        finally:
            await session.logout()
        return total

    async def _sync_folder(self, session, account, name, since, fields) -> list[int]:
        uidvalidity = await session.select(name, readonly=True)
        if not self._active(account, fields):
            return []
        old_version, reindex = self.conn.execute(
            "SELECT uidvalidity,reindex FROM mail_folders WHERE account=? AND name=?", (account, name),
        ).fetchone()
        if old_version != uidvalidity:
            self._invalidate(account, name, uidvalidity)
        known = dict(self.conn.execute(
            "SELECT uid,seq FROM mail_messages WHERE account=? AND folder=? AND uidvalidity=? AND gone=0",
            (account, name, uidvalidity),
        ))
        searched = set(await session.uids_since(since))
        still_here = await session.existing(list(known))
        wanted = (searched - known.keys()) | (still_here if reindex else set())
        messages = [parse_message(uid, body) for uid, body in (await session.fetch_raw(sorted(wanted))).items()]
        if not self._active(account, fields):
            return []
        new_spots = []
        with transaction(self.conn):
            version = self.conn.execute("SELECT uidvalidity FROM mail_folders WHERE account=? AND name=?",
                                        (account, name)).fetchone()
            if version is None or version[0] != uidvalidity:
                return []
            self._mark_gone([(known[uid],) for uid in known.keys() - still_here])
            for message in messages:
                seq = known.get(message.uid)
                if seq is None:
                    cursor = self.conn.execute(
                        "INSERT INTO mail_messages(account,folder,uidvalidity,uid,message_id,in_reply_to,refs,"
                        "subject,from_addr,to_addrs,cc_addrs,sent_at,has_attachments,synced_at) "
                        "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?) ON CONFLICT(account,folder,uidvalidity,uid) DO NOTHING",
                        (account, name, uidvalidity, message.uid, message.message_id, message.in_reply_to,
                         json.dumps(message.refs), message.subject, message.from_addr, json.dumps(message.to_addrs),
                         json.dumps(message.cc_addrs), message.sent_at, int(message.has_attachments), now_iso()),
                    )
                    if cursor.rowcount != 1:
                        continue
                    seq = cursor.lastrowid
                    new_spots.append(seq)
                elif not self.conn.execute("SELECT 1 FROM mail_messages WHERE seq=? AND gone=0", (seq,)).fetchone():
                    continue
                self._index_message(seq, message)
            self.conn.execute(
                "UPDATE mail_folders SET last_uid=MAX(last_uid,?) WHERE account=? AND name=?",
                (max(searched, default=0), account, name),
            )
            # A rebuild requested while the fetch was in progress must survive this sync.
            if reindex and still_here <= {message.uid for message in messages}:
                self.conn.execute("UPDATE mail_folders SET reindex=0 WHERE account=? AND name=?", (account, name))
        return new_spots

    async def run_once(self) -> int:
        if self.settings.get("system.quarantine"):
            return 0
        current = mail_accounts(self.settings)
        self._failures = {name: count for name, count in self._failures.items() if name in current}
        total = 0
        for account in current:
            try:
                total += await self.sync_account(account)
            except Exception as exc:
                self._failures[account] = (self._failures.get(account, (0, ''))[0] + 1, type(exc).__name__)
                log_event(log, "mail.sync_failed", account=account, error_type=type(exc).__name__)
            else:
                self._failures.pop(account, None)
        return total

    async def _refresh_exam(self) -> None:
        """每圈同步完以后：补还没补上的考题（每圈都做，自己有锁）；换题在后台跑，同一时间只留一个。
        换题后的基线可能要跑好几分钟，所以不让邮箱同步等它。"""
        if self.swap is None or self.settings.get("system.quarantine"):
            return
        if self._exam_task is None or self._exam_task.done():
            self._exam_task = spawn(self._swap_once(), what="exam_swap")
        try:
            await self.swap.refill_pending()
        except Exception as exc:
            log_event(log, "mail.exam_refill_failed", error_type=type(exc).__name__)

    async def _swap_once(self) -> None:
        try:
            await self.swap.swap()
        except Exception as exc:
            log_event(log, "mail.exam_swap_failed", error_type=type(exc).__name__)

    async def run_forever(self, wakeup: asyncio.Event) -> None:
        while True:
            wakeup.clear()
            await self.run_once()
            await self._refresh_exam()
            try:
                await self.on_cycle()
            except Exception as exc:
                log_event(log, "mail.cycle_failed", error_type=type(exc).__name__)
            try:
                await asyncio.wait_for(wakeup.wait(), MAIL_SYNC_EVERY_S)
            except TimeoutError:
                pass

    def health_problems(self) -> list[dict]:
        return [{"text_key": "health.mail_failing", "params": {"account": name, "reason": reason}}
                for name, (count, reason) in sorted(self._failures.items()) if count >= _HEALTH_FAILS]
