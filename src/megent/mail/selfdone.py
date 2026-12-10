"""Detect whether the user already sent an equivalent message manually via local Sent cache."""
from __future__ import annotations

import json
import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, Literal

from megent.mail.imap import norm_mid, strip_quoted
from megent.mail.learn import _addresses, _subject_key
from megent.mail.sync import MailSync

log = logging.getLogger("megent.mail.selfdone")


@dataclass(frozen=True)
class SelfDone:
    seq: int
    at: str
    first_line: str


def _parse_dt(iso: str) -> datetime:
    dt = datetime.fromisoformat(iso.replace("Z", "+00:00"))
    return dt if dt.tzinfo is not None else dt.replace(tzinfo=UTC)


def _first_line(body: str, max_chars: int = 60) -> str:
    for raw_line in body.splitlines():
        if raw_line == "-- ":
            break
        cleaned = strip_quoted(raw_line).strip()
        if not cleaned:
            # Stop if strip_quoted dropped a quote header ("On ... wrote:", etc.)
            if raw_line.strip() and not raw_line.lstrip().startswith(">"):
                break
            continue
        return cleaned[:max_chars]
    return ""


class SelfDoneCheck:
    """Checks the local Sent folder cache after syncing an account to avoid double-sending."""

    def __init__(
        self,
        conn,
        sync: MailSync,
        read_body: Callable[[int], Awaitable[str]],
    ) -> None:
        self._conn = conn
        self._sync = sync
        self._read_body = read_body

    async def find(
        self,
        account: str,
        content: dict[str, Any],
        since_iso: str,
    ) -> SelfDone | None | Literal["unchecked"]:
        try:
            await self._sync.sync_account(account)
        except Exception as exc:
            log.warning("selfdone.sync_failed account=%s error_type=%s", account, type(exc).__name__)
            return "unchecked"

        since_dt = _parse_dt(since_iso)
        our_mid = norm_mid(content.get("message_id") or "")
        in_reply_to = content.get("in_reply_to")
        reply_target = norm_mid(in_reply_to) if in_reply_to else None

        want_recips = {
            str(addr).strip().lower()
            for addr in [*(content.get("to") or ()), *(content.get("cc") or ())]
            if str(addr).strip()
        }
        want_subject = _subject_key(content.get("subject"))

        rows = self._conn.execute(
            "SELECT m.seq, m.message_id, m.in_reply_to, m.subject, m.to_addrs, m.cc_addrs, m.sent_at"
            " FROM mail_messages m"
            " JOIN mail_folders f ON f.account = m.account AND f.name = m.folder"
            " WHERE m.account=? AND f.role='sent' AND m.gone=0"
            " ORDER BY m.sent_at ASC, m.seq ASC",
            (account,),
        ).fetchall()

        candidates: list[tuple[datetime, int, str]] = []
        for seq, mid, row_reply, subj, to_raw, cc_raw, sent_at in rows:
            try:
                sent_dt = _parse_dt(sent_at)
            except ValueError:
                continue
            if sent_dt < since_dt:
                continue
            if our_mid and mid and norm_mid(mid) == our_mid:
                continue

            if reply_target:
                if not row_reply or norm_mid(row_reply) != reply_target:
                    continue
            else:
                got_recips = _addresses(json.loads(to_raw) + json.loads(cc_raw))
                if got_recips != want_recips or _subject_key(subj) != want_subject:
                    continue

            candidates.append((sent_dt, int(seq), sent_at))

        if not candidates:
            return None

        candidates.sort(key=lambda item: (item[0], item[1]))
        _, matched_seq, matched_at = candidates[0]
        try:
            body_text = await self._read_body(matched_seq)
        except Exception:
            body_text = ""
        return SelfDone(seq=matched_seq, at=matched_at, first_line=_first_line(body_text))
