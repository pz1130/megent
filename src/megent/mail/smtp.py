"""SMTP mail sending with before/after-data error classification and single Sent-copy handling."""
from __future__ import annotations

import asyncio
import contextlib
import smtplib
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass

from megent.harness.limits import SENT_COPY_POLL_S, SENT_COPY_WAIT_S, SMTP_TIMEOUT_S
from megent.mail.imap import folder_roles, norm_mid
from megent.mail.sync import MailSync, MailUnavailable, mail_accounts


class SmtpRejected(Exception):
    """Raised when the SMTP server explicitly rejects recipients/sender/data (5xx)."""


class SmtpBeforeData(Exception):
    """Raised when sending failed before data could be transmitted (safe to retry)."""


class SmtpAfterData(Exception):
    """Raised when connection dropped/timed out during sendmail (outcome uncertain; never auto-resent)."""


@dataclass(frozen=True)
class SmtpReceipt:
    text: str
    refused: dict[str, str]


def _fmt_refusal(val: object) -> str:
    if isinstance(val, tuple) and len(val) >= 2:
        code, msg = val[0], val[1]
        text = msg.decode(errors="replace") if isinstance(msg, bytes) else str(msg)
        return f"{code} {text}".strip()
    return str(val)


class SmtpSender:
    """Sends prebuilt RFC822 bytes over SMTP_SSL in a worker thread with failure classification."""

    def __init__(
        self,
        settings,
        keychain,
        factory: Callable[..., smtplib.SMTP_SSL] = smtplib.SMTP_SSL,
        timeout: float = SMTP_TIMEOUT_S,
    ) -> None:
        self._settings = settings
        self._keychain = keychain
        self._factory = factory
        self._timeout = timeout

    async def send(self, account: str, raw: bytes, sender: str, recipients: list[str]) -> SmtpReceipt:
        fields = mail_accounts(self._settings).get(account)
        if fields is None:
            raise SmtpBeforeData(f"unknown account: {account}")
        try:
            password = await self._keychain.get(f"mail:{account}")
        except Exception as exc:
            raise SmtpBeforeData(f"credential unavailable: {type(exc).__name__}") from exc
        if not password:
            raise SmtpBeforeData("empty mail credential")

        host = fields["smtp_host"]
        port = fields["smtp_port"]
        username = fields["username"]
        recips = list(recipients)

        def _deliver() -> SmtpReceipt:
            try:
                smtp = self._factory(host, port, timeout=self._timeout)
            except Exception as exc:
                raise SmtpBeforeData(f"connect failed: {exc}") from exc
            try:
                try:
                    smtp.login(username, password)
                except Exception as exc:
                    raise SmtpBeforeData(f"login failed: {exc}") from exc
                try:
                    refused_raw = smtp.sendmail(sender, recips, raw)
                except smtplib.SMTPRecipientsRefused as exc:
                    raise SmtpRejected(str(exc)) from exc
                except smtplib.SMTPDataError as exc:
                    if exc.smtp_code >= 500:
                        raise SmtpRejected(str(exc)) from exc
                    raise SmtpAfterData(str(exc)) from exc
                except (smtplib.SMTPSenderRefused, smtplib.SMTPHeloError) as exc:
                    raise SmtpBeforeData(str(exc)) from exc
                except smtplib.SMTPResponseException as exc:
                    if exc.smtp_code >= 500:
                        raise SmtpRejected(str(exc)) from exc
                    raise SmtpAfterData(str(exc)) from exc
                except (smtplib.SMTPServerDisconnected, OSError, TimeoutError) as exc:
                    raise SmtpAfterData(f"after data: {exc}") from exc
                refused = {str(addr): _fmt_refusal(val) for addr, val in (refused_raw or {}).items()}
                return SmtpReceipt("250 OK", refused)
            finally:
                with contextlib.suppress(Exception):
                    smtp.quit()

        return await asyncio.to_thread(_deliver)


class SentCopy:
    """Ensures a single Sent-folder copy exists without duplicating server auto-saved messages."""

    def __init__(
        self,
        conn,
        settings,
        sync: MailSync,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._conn = conn
        self._settings = settings
        self._sync = sync
        self._sleep = sleep
        self._clock = clock

    async def _sent_folder(self, account: str, session) -> str:
        if self._sync.cache_matches(account):
            row = self._conn.execute(
                "SELECT name FROM mail_folders WHERE account=? AND role='sent' ORDER BY rowid LIMIT 1",
                (account,),
            ).fetchone()
            if row is not None:
                return row[0]
        folders = folder_roles(await session.list_folders())
        for name, role in folders.items():
            if role == "sent":
                return name
        raise MailUnavailable(f"no sent folder for {account}")

    async def find(self, account: str, message_id: str) -> bool:
        mid = norm_mid(message_id)
        session = await self._sync.open(account)
        try:
            sent_name = await self._sent_folder(account, session)
            await session.select(sent_name, readonly=True)
            uids = await session.find_by_message_id(mid)
            return bool(uids)
        finally:
            with contextlib.suppress(Exception):
                await session.logout()

    async def _append(self, account: str, raw: bytes) -> None:
        session = await self._sync.open(account)
        try:
            sent_name = await self._sent_folder(account, session)
            await session.append(sent_name, raw, flags="(\\Seen)")
        finally:
            with contextlib.suppress(Exception):
                await session.logout()

    def _record_mode(self, account: str, mode: str) -> None:
        current = dict(self._settings.get("mail.sent_copy") or {})
        if current.get(account) != mode:
            current[account] = mode
            self._settings.set("mail.sent_copy", current)

    async def ensure(self, account: str, raw: bytes, message_id: str) -> str:
        modes = self._settings.get("mail.sent_copy") or {}
        mode = modes.get(account)
        if mode == "append":
            await self._append(account, raw)
            return "appended"

        start = self._clock()
        found = await self.find(account, message_id)
        while not found and (self._clock() - start) < SENT_COPY_WAIT_S:
            await self._sleep(SENT_COPY_POLL_S)
            found = await self.find(account, message_id)

        if found:
            if mode is None:
                self._record_mode(account, "auto")
            return "auto"

        if mode == "auto":
            return "unknown"

        await self._append(account, raw)
        self._record_mode(account, "append")
        return "appended"
