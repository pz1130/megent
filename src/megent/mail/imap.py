"""IMAP mailbox operations and parsing of untrusted mail."""
from __future__ import annotations

import asyncio
import base64
import imaplib
import re
import ssl
from dataclasses import dataclass
from datetime import datetime, timezone
from email import policy
from email.message import EmailMessage
from email.parser import BytesHeaderParser, BytesParser
from email.utils import getaddresses, parsedate_to_datetime
from html.parser import HTMLParser
from itertools import pairwise

from megent.db import now_iso
from megent.harness.limits import MAIL_BODY_MAX_CHARS

ROLE_FLAGS = {"\\Sent": "sent", "\\Drafts": "drafts", "\\Archive": "archive", "\\All": "archive", "\\Trash": "trash"}
FALLBACK_NAMES = {
    "sent": ["Sent", "Sent Messages", "已发送", "[Gmail]/Sent Mail", "[Gmail]/已发邮件"],
    "drafts": ["Drafts", "草稿箱", "[Gmail]/Drafts", "[Gmail]/草稿"],
    "archive": ["Archive", "归档", "[Gmail]/All Mail", "[Gmail]/所有邮件"],
    "trash": ["Trash", "Deleted Messages", "已删除", "[Gmail]/Trash", "[Gmail]/已删除邮件"],
}
_LIST = re.compile(rb'^\(([^)]*)\)\s+(?:"(?:[^"\\]|\\.)*"|NIL)\s+(.+)$')
_LIST_LITERAL = re.compile(rb"(?<=\s)\{(\d+)\}$")
_UID = re.compile(rb'\bUID\s+(\d+)\b')
_ATOM = re.compile(r"[A-Za-z0-9._/-]+")
_FETCH_BATCH = 50
_EXISTING_BATCH = 500
_IMAP_TIMEOUT = 30


class MailRejected(Exception):
    """The server explicitly rejected a command."""


class MailMoveUnsupported(Exception):
    """The server lacks the capability to move one message safely."""


def decode_imap_utf7(name: str) -> str:
    def decode(match):
        token = match[1].replace(",", "/")
        if not token:
            return "&"
        try:
            return base64.b64decode(token + "=" * (-len(token) % 4), validate=True).decode("utf-16-be")
        except (UnicodeError, ValueError):
            return match[0]
    return re.sub(r"&([A-Za-z0-9+,]*)-", decode, name)


def encode_imap_utf7(name: str) -> str:
    def encode(match):
        encoded = base64.b64encode(match[0].encode("utf-16-be")).decode("ascii")
        return "&" + encoded.rstrip("=").replace("/", ",") + "-"
    return re.sub(r"[^ -~]+", encode, name.replace("&", "&-"))


def imap_quote(value: str) -> str:
    if any(ord(char) < 32 or ord(char) == 127 for char in value):
        raise ValueError("invalid IMAP string")
    return '"' + value.replace("\\", "\\\\").replace('"', '\\"') + '"'


def _mailbox(name: str) -> str:
    value = encode_imap_utf7(name)
    return value if _ATOM.fullmatch(value) else imap_quote(value)


def _list_line(item) -> bytes | None:
    # imaplib splits a literal mailbox name from its LIST response prefix.
    if isinstance(item, tuple):
        prefix, name = item
        if (marker := _LIST_LITERAL.search(prefix)) and int(marker[1]) == len(name):
            quoted = name.replace(b"\\", b"\\\\").replace(b'"', b'\\"')
            return prefix[:marker.start()] + b'"' + quoted + b'"'
        return None
    return item if isinstance(item, bytes) else None


def _parse_list(list_response: list) -> list[tuple[str, str]]:
    folders = []
    for item in list_response:
        if (line := _list_line(item)) and (match := _LIST.fullmatch(line.strip())):
            flags, name = match[1].decode("ascii", errors="replace").lower(), match[2].decode(errors="replace")
            if name.startswith('"') and name.endswith('"'):
                name = re.sub(r'\\(.)', r'\1', name[1:-1])
            folders.append((flags, name))
    return folders


def find_sent_folder(list_response: list[bytes]) -> str | None:
    """Return the wire-format Sent folder name for the phase-0 probe."""
    folders = _parse_list(list_response)
    for flags, name in folders:
        if "\\sent" in flags.split():
            return name
    decoded = {decode_imap_utf7(name): name for _, name in folders}
    return next((decoded[name] for name in FALLBACK_NAMES["sent"] if name in decoded), None)


def folder_roles(list_response: list[bytes]) -> dict[str, str]:
    role_flags = {flag.lower(): role for flag, role in ROLE_FLAGS.items()}
    name_roles = {name.casefold(): role for role, names in FALLBACK_NAMES.items() for name in names}
    entries = [(decode_imap_utf7(name), flags.split()) for flags, name in _parse_list(list_response)]
    folders = dict.fromkeys((name for name, _ in entries), "other")
    assigned: set[str] = set()
    for name, flags in entries:
        if "\\noselect" in flags:
            continue
        role = ("inbox" if name.casefold() == "inbox" else
                next((role_flags[flag] for flag in flags if flag in role_flags), None))
        if role and role not in assigned:
            folders[name] = role
            assigned.add(role)
    for name, flags in entries:
        role = name_roles.get(name.casefold())
        if (role and role not in assigned and folders[name] == "other"
                and "\\noselect" not in flags and not any(flag in role_flags for flag in flags)):
            folders[name] = role
            assigned.add(role)
    return folders


def norm_mid(value: str | None) -> str | None:
    return (str(value).strip().strip("<>").strip().lower() or None) if value is not None else None


def strip_quoted(text: str) -> str:
    lines = []
    for line in text.splitlines():
        if re.match(r"\s*(?:On .+ wrote:|在 .+ 写道[：:]|-----Original Message-----|发件人[：:])", line, re.I):
            break
        if not line.lstrip().startswith(">"):
            lines.append(line)
    return " ".join(" ".join(lines).split())


class _TextHTML(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.parts: list[str] = []
        self._hidden = 0

    def handle_starttag(self, tag, attrs):
        if tag in {"style", "script"}:
            self._hidden += 1

    def handle_endtag(self, tag):
        if tag in {"style", "script"} and self._hidden:
            self._hidden -= 1

    def handle_data(self, data):
        if not self._hidden:
            self.parts.append(data)


@dataclass
class MailHeader:
    uid: int
    message_id: str | None
    in_reply_to: str | None
    refs: list[str]
    subject: str
    from_addr: str
    to_addrs: list[str]
    cc_addrs: list[str]
    sent_at: str
    has_attachments: bool
    body_text: str
    body_plain: bool        # has a text/plain body part; False for an HTML-only mail, whose text is flattened from HTML


def _addresses(msg: EmailMessage, field: str) -> list[str]:
    return [addr.lower() for _, addr in getaddresses(msg.get_all(field, [])) if addr]


def _sent_at(msg: EmailMessage) -> str:
    try:
        when = parsedate_to_datetime(str(msg.get("Date", "")))
        if when.tzinfo is None:
            when = when.replace(tzinfo=timezone.utc)
        return when.astimezone(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")
    except (ValueError, TypeError, OverflowError):
        return now_iso()


def _body(msg: EmailMessage) -> str:
    part = msg.get_body(preferencelist=("plain", "html"))
    if part is None:
        return ""
    try:
        result = part.get_content()
    except LookupError:
        result = (part.get_payload(decode=True) or b"").decode(errors="replace")
    if part.get_content_subtype() == "html":
        parser = _TextHTML()
        parser.feed(result)
        parser.close()
        result = " ".join(" ".join(parser.parts).split())
    return result[:MAIL_BODY_MAX_CHARS]


def _has_plain_part(msg: EmailMessage) -> bool:
    return msg.get_body(preferencelist=("plain",)) is not None


def parse_message(uid: int, raw: bytes) -> MailHeader:
    msg = BytesParser(policy=policy.default).parsebytes(raw)
    references = re.findall(r"<[^>]*>|[^\s,]+", str(msg.get("References", "")))
    from_addrs = _addresses(msg, "From")
    return MailHeader(uid, norm_mid(msg.get("Message-ID")), norm_mid(msg.get("In-Reply-To")),
                      [mid for ref in references if (mid := norm_mid(ref))],
                      str(msg.get("Subject", "")), from_addrs[0] if from_addrs else "",
                      _addresses(msg, "To"), _addresses(msg, "Cc"), _sent_at(msg),
                      any(part.get_filename() is not None for part in msg.walk()), _body(msg),
                      _has_plain_part(msg))


def attachments(raw: bytes) -> list[tuple[str, bytes]]:
    msg = BytesParser(policy=policy.default).parsebytes(raw)
    result = []
    for part in msg.walk():
        name = part.get_filename()
        if name is None:
            continue
        data = part.get_payload(decode=True)
        if data is not None:
            result.append((name, data))
    return result


def _check(result, name: str):
    status, data = result
    if status != "OK":
        text = next((part.decode(errors="replace")[:120] for part in data or [] if isinstance(part, bytes)), "")
        raise MailRejected(f"{name}: {status} {text}".strip())
    return data


def _search_uids(data) -> list[int]:
    return [int(uid) for line in data or [] if isinstance(line, bytes) for uid in line.split() if uid.isdigit()]


def _batches(uids: list[int], size: int):
    for pos in range(0, len(uids), size):
        yield ",".join(str(uid) for uid in uids[pos:pos + size])


class ImapSession:
    def __init__(self, client_factory=imaplib.IMAP4_SSL):
        self._factory = client_factory
        self._imap: imaplib.IMAP4_SSL | None = None
        self._caps: set[str] = set()

    async def _call(self, operation, *args, **kwargs):
        # Finish a command before logout can touch the same imaplib session on cancellation.
        request = asyncio.create_task(asyncio.to_thread(operation, *args, **kwargs))
        try:
            return await asyncio.shield(request)
        except asyncio.CancelledError:
            await asyncio.gather(request, return_exceptions=True)
            raise

    async def login(self, host, port, user, password):
        def connect():
            if self._factory is imaplib.IMAP4_SSL:
                self._imap = self._factory(host, port, ssl_context=ssl.create_default_context(),
                                           timeout=_IMAP_TIMEOUT)
            else:
                self._imap = self._factory(host, port)
            _check(self._imap.login(user, password), "LOGIN")
            if any(host.lower() == root or host.lower().endswith("." + root) for root in ("163.com", "126.com")):
                imaplib.Commands.setdefault("ID", ("AUTH",))
                _check(self._imap._simple_command("ID", '("name" "MEgent" "version" "0.1")'), "ID")
            data = _check(self._imap.capability(), "CAPABILITY")
            self._caps = {cap.decode("ascii", errors="replace").upper()
                          for part in data or [] if isinstance(part, bytes) for cap in part.split()}

        try:
            await self._call(connect)
        except BaseException:
            await self.logout()
            raise

    async def list_folders(self) -> list[bytes]:
        data = _check(await self._call(self._imap.list), "LIST")
        return [line for item in data or [] if (line := _list_line(item))]

    async def select(self, name: str, *, readonly: bool = False) -> int:
        _check(await self._call(self._imap.select, _mailbox(name), readonly=readonly),
               "EXAMINE" if readonly else "SELECT")
        _, data = await self._call(self._imap.response, "UIDVALIDITY")
        uids = _search_uids(data)
        if not uids or uids[0] <= 0:
            raise MailRejected("SELECT: missing UIDVALIDITY")
        return uids[0]

    async def _uid(self, command: str, *args):
        return _check(await self._call(self._imap.uid, command, *args), command)

    async def uids_since(self, date: str) -> list[int]:
        return _search_uids(await self._uid("SEARCH", "SINCE", date))

    async def _fetch(self, uids: list[int], query: str) -> dict[int, bytes]:
        messages = {}
        for batch in _batches(uids, _FETCH_BATCH):
            data = await self._uid("FETCH", batch, query) or []
            for item, following in pairwise([*data, None]):
                if not isinstance(item, tuple):
                    continue
                prefix, literal = item
                uid = _UID.search(prefix)
                if uid is None and isinstance(following, bytes) and following[:1].isspace():
                    uid = _UID.search(following)
                if uid:
                    messages[int(uid[1])] = literal
        return messages

    async def fetch_raw(self, uids: list[int]) -> dict[int, bytes]:
        return await self._fetch(uids, "(UID BODY.PEEK[])")

    async def find_by_message_id(self, mid: str) -> list[int]:
        if not (mid := norm_mid(mid)):
            return []
        candidates = _search_uids(await self._uid("SEARCH", "HEADER", "Message-ID", imap_quote(f"<{mid}>")))
        headers = await self._fetch(candidates, "(UID BODY.PEEK[HEADER.FIELDS (MESSAGE-ID)])")
        parser = BytesHeaderParser(policy=policy.default)
        return [uid for uid in candidates if uid in headers and
                norm_mid(parser.parsebytes(headers[uid]).get("Message-ID")) == mid]

    async def existing(self, uids: list[int]) -> set[int]:
        result = set()
        for batch in _batches(uids, _EXISTING_BATCH):
            result.update(_search_uids(await self._uid("SEARCH", "UID", batch)))
        return result

    async def append(self, folder: str, raw: bytes, flags: str = "(\\Draft)") -> int | None:
        try:
            _check(await self._call(self._imap.append, _mailbox(folder), flags, None, raw), "APPEND")
        except imaplib.IMAP4.abort:
            raise
        except imaplib.IMAP4.error as exc:
            raise MailRejected("APPEND rejected by server") from exc
        _, data = await self._call(self._imap.response, "APPENDUID")
        values = _search_uids(data)
        return values[1] if len(values) == 2 else None

    async def move(self, uid: int, dest: str) -> None:
        if "MOVE" in self._caps:
            await self._uid("MOVE", str(uid), _mailbox(dest))
        elif "UIDPLUS" in self._caps:
            await self._uid("COPY", str(uid), _mailbox(dest))
            await self.expunge_one(uid)
        else:
            raise MailMoveUnsupported()

    async def expunge_one(self, uid: int) -> None:
        if "UIDPLUS" not in self._caps:
            raise MailMoveUnsupported()
        await self._uid("STORE", str(uid), "+FLAGS.SILENT", "(\\Deleted)")
        await self._uid("EXPUNGE", str(uid))

    async def create(self, name: str) -> None:
        _check(await self._call(self._imap.create, _mailbox(name)), "CREATE")

    async def logout(self) -> None:
        imap, self._imap = self._imap, None
        if imap is not None:
            try:
                await self._call(imap.logout)
            except (imaplib.IMAP4.error, OSError):
                await self._call(imap.shutdown)
