"""Drawer-scoped inbox tools with verified, recoverable mailbox mutations."""
from __future__ import annotations

import asyncio
import hashlib
import imaplib
import inspect
import json
import os
import re
from contextlib import asynccontextmanager
from dataclasses import dataclass
from email import policy
from email.message import EmailMessage
from email.parser import BytesParser
from typing import TYPE_CHECKING
from weakref import WeakValueDictionary

from agentscope.message import ToolResultState

from megent.aio import spawn
from megent.control.intake import owned_path, place_inside, safe_file_name
from megent.db import transaction
from megent.drawers import Drawer
from megent.harness.actions import ActionLedger
from megent.mail.address import sender_address
from megent.mail.imap import MailMoveUnsupported, MailRejected, attachments, folder_roles, norm_mid, parse_message, strip_quoted
from megent.mail.index import MailIndex
from megent.mail.sync import MailSync, MailUnavailable, accounts_in, mail_accounts
from megent.probes.mail import make_message_id
from megent.tasks.store import TaskStore
from megent.tools.service_tools import ServiceTools, ToolOutcome

if TYPE_CHECKING:
    from megent.exam.sent_swap import SentSwap

from megent.prompts import builtin
from megent.prompts.builtin import LABEL_MAIL_MATERIAL as MATERIAL_HEAD
MAIL_GONE = "这封邮件在服务器上已经没了，请重新搜。"
NO_MAIL = "没有这封邮件。"
_UNAVAILABLE = "邮箱连接失败，稍后再试。"
_MAIL_COLS = ("seq", "account", "folder", "uidvalidity", "uid", "message_id", "in_reply_to", "refs",
              "subject", "from_addr", "sent_at", "gone")
_THREAD_MAX = 50
_SNIPPET_CHARS = 120
_ATTACHMENT_MAX = 25 * 1024 * 1024


@dataclass(frozen=True)
class _TaskMailbox:
    task_id: str
    drawer: Drawer


class _MailProblem(Exception):
    """A fixed, model-facing explanation for a refused operation."""


def _failure(text: str) -> ToolOutcome:
    return ToolOutcome(text, ToolResultState.ERROR)


class MailTools:
    def __init__(self, conn, settings, sync: MailSync, index: MailIndex, ledger: ActionLedger,
                 exam, paths, redactor, drafts_out=None):
        self._conn, self._settings, self._sync, self._index = conn, settings, sync, index
        self._ledger, self._exam, self._paths, self._redactor = ledger, exam, paths, redactor
        self._drafts_out = drafts_out
        self._tasks = TaskStore(conn)
        self._mail_locks: WeakValueDictionary[str, asyncio.Lock] = WeakValueDictionary()
        # Task 39 接成 sent_swap。为 None 时读邮件照常，只是被作废的考题要等下一圈 MailSync 才补。
        self.swap: SentSwap | None = None

    def register(self, service_tools: ServiceTools) -> None:
        for name, handler in (("MailSearch", self.search), ("MailRead", self.read),
                              ("MailSaveAttachment", self.save_attachment), ("MailSaveDraft", self.save_draft),
                              ("MailArchive", self.archive), ("MailMove", self.move)):
            service_tools.register(name, handler)

    def _available(self, scope: _TaskMailbox) -> list[str]:
        if self._settings.get("system.quarantine") or self._tasks.get(scope.task_id).drawer != scope.drawer:
            raise _MailProblem(_UNAVAILABLE)
        return accounts_in(self._settings, scope.drawer)

    def _account(self, scope, requested: str | None) -> str:
        available = self._available(scope)
        if requested is not None:
            if requested not in available:
                raise _MailProblem(f"这个任务用不了邮箱 {requested}。")
            return requested
        if not available:
            raise _MailProblem("这个抽屉没有可用的邮箱。")
        if len(available) > 1:
            raise _MailProblem(f"这个抽屉有几个邮箱：{'、'.join(available)}，用 account 指定一个。")
        return available[0]

    def _row(self, scope, seq: int) -> dict:
        if type(seq) is not int or not 0 < seq < 2**63:
            raise _MailProblem(NO_MAIL)
        row = self._conn.execute(
            f"SELECT {','.join(_MAIL_COLS)} FROM mail_messages WHERE seq=?", (seq,),
        ).fetchone()
        if row is None or row[1] not in self._available(scope) or not self._sync.cache_matches(row[1]):
            raise _MailProblem(NO_MAIL)
        return {**dict(zip(_MAIL_COLS, row, strict=True)), "mailbox_identity": self._sync.account_identity(row[1])}

    def _require_mailbox(self, scope, account: str, identity: str | None) -> None:
        if (identity is None or account not in self._available(scope)
                or identity != self._sync.account_identity(account)):
            raise _MailProblem(_UNAVAILABLE)

    @asynccontextmanager
    async def _session(self, scope, account: str, identity: str | None):
        self._require_mailbox(scope, account, identity)
        session = await self._sync.open(account)
        try:
            self._require_mailbox(scope, account, identity)
            yield session
        finally:
            try:
                await session.logout()
            except (imaplib.IMAP4.error, OSError, MailRejected):
                pass

    def _gone(self, seqs) -> None:
        with transaction(self._conn):
            for seq in seqs:
                self._conn.execute("UPDATE mail_messages SET gone=1 WHERE seq=?", (seq,))
                self._index.remove(seq)

    def _refill_after_void(self, voided: list[str]) -> None:
        """读到的往来里有考题被作废：这里已经提交了，早点在后台补一封（失败也没关系，下一圈 MailSync 还会补）。"""
        if voided and self.swap is not None:
            spawn(self.swap.refill_pending(), what="refill_pending")

    async def _fetch_checked(self, session, row: dict, *, readonly: bool = True,
                             on_after_select=None, on_after_fetch=None):
        account = row["account"]
        version = await session.select(row["folder"], readonly=readonly)
        if on_after_select is not None:
            on_after_select()
        if version != row["uidvalidity"]:
            self._sync._invalidate(account, row["folder"], version)
            return None
        uid = row["uid"]
        raw = (await session.fetch_raw([uid])).get(uid)
        if on_after_fetch is not None:
            on_after_fetch()
        if raw is None:
            self._gone([row["seq"]])
            return None
        header = parse_message(uid, raw)
        if row.get("message_id") and norm_mid(row["message_id"]) != header.message_id:
            self._gone([row["seq"]])
            return None
        return header, raw

    async def _server_identity_ok(self, session, row: dict, *, readonly: bool = False) -> bool:
        return await self._fetch_checked(session, row, readonly=readonly) is not None

    async def _fetch(self, session, scope, row: dict, *, readonly: bool = True):
        if row["gone"]:
            raise _MailProblem(MAIL_GONE)
        account, identity = row["account"], row["mailbox_identity"]
        self._require_mailbox(scope, account, identity)
        res = await self._fetch_checked(
            session, row, readonly=readonly,
            on_after_select=lambda: self._require_mailbox(scope, account, identity),
            on_after_fetch=lambda: self._require_mailbox(scope, account, identity),
        )
        if res is None:
            raise _MailProblem(MAIL_GONE)
        return res

    def _thread(self, start: dict) -> list[dict]:
        rows = [{**dict(zip(_MAIL_COLS, row, strict=True)), "mailbox_identity": start["mailbox_identity"]}
                for row in self._conn.execute(
            f"SELECT {','.join(_MAIL_COLS)} FROM mail_messages WHERE account=? AND gone=0 ORDER BY sent_at,seq",
            (start["account"],),
        )]
        if start["gone"]:
            return [start]

        def links(row):
            return {mid for raw in (row["message_id"], row["in_reply_to"], *json.loads(row["refs"]))
                    if (mid := norm_mid(raw))}

        seen = {start["seq"]}
        names = links(start)
        picked = [start]
        while len(picked) < _THREAD_MAX:
            additions = []
            for row in rows:
                if row["seq"] not in seen and names & links(row):
                    names.update(links(row))
                    seen.add(row["seq"])
                    additions.append(row)
                    if len(picked) + len(additions) >= _THREAD_MAX:
                        break
            if not additions:
                break
            picked.extend(additions)
        return sorted(picked, key=lambda row: (row["sent_at"], row["seq"]))

    async def search(self, lease, cfg, args, record_id) -> ToolOutcome:
        scope = _TaskMailbox(lease.task_id, cfg.drawer)
        try:
            account = self._account(scope, args.get("account"))
            excluded = {mid for item in self._exam.items() if (mid := norm_mid(item.message_id))}
            excluded.update(mid for (value,) in self._conn.execute(
                "SELECT f.message_id FROM exam_item_files AS f JOIN exam_items i ON i.id=f.item_id "
                "WHERE i.status='active' AND f.message_id IS NOT NULL"
            ) if (mid := norm_mid(value)))
            identity = self._sync.account_identity(account)
            folder = args.get("folder")
            roles = [folder] if folder and folder != "all" else None
            seqs = self._index.search([account] if self._sync.cache_matches(account) else [],
                                      args["queries"], roles, args.get("since"),
                                      args.get("until"), args.get("from_addr"), excluded)
            lines = [builtin.LABEL_MAIL_MATERIAL]
            if seqs:
                async with self._session(scope, account, identity) as session:
                    for seq in seqs:
                        try:
                            row = self._row(scope, seq)
                            header, _ = await self._fetch(session, scope, row)
                        except _MailProblem:
                            continue
                        if header.message_id in excluded or account not in self._available(scope):
                            continue
                        snippet = " ".join(header.body_text.split())[:_SNIPPET_CHARS]
                        lines.append(f"#{seq} {header.sent_at[:10]} {header.from_addr}：{header.subject} —— {snippet}")
                self._require_mailbox(scope, account, identity)
            if len(lines) == 1:
                lines.append("没有找到符合条件的邮件。")
            return ToolOutcome("\n".join(lines))
        except _MailProblem as exc:
            return _failure(str(exc))
        except (MailUnavailable, MailRejected, imaplib.IMAP4.error, OSError):
            return _failure(_UNAVAILABLE)

    async def read(self, lease, cfg, args, record_id) -> ToolOutcome:
        scope = _TaskMailbox(lease.task_id, cfg.drawer)
        try:
            start = self._row(scope, args["mail_id"])
            if start["gone"]:
                raise _MailProblem(MAIL_GONE)
            rows = self._thread(start) if args.get("thread") else [start]
            lines = [builtin.LABEL_MAIL_MATERIAL]
            async with self._session(scope, start["account"], start["mailbox_identity"]) as session:
                for row in rows:
                    try:
                        header, raw = await self._fetch(session, scope, row)
                    except _MailProblem:
                        if row["seq"] == start["seq"]:
                            raise
                        continue
                    self._row(scope, row["seq"])
                    if header.message_id:
                        self._refill_after_void(self._exam.guard_message_id(header.message_id))
                    names = "、".join(name for name, _ in attachments(raw)) or "无"
                    lines.append(f"发件人：{header.from_addr}\n收件人：{'、'.join(header.to_addrs)}\n"
                                 f"日期：{header.sent_at}\n主题：{header.subject}\n附件：{names}\n{header.body_text}")
            self._require_mailbox(scope, start["account"], start["mailbox_identity"])
            return ToolOutcome("\n\n".join(lines))
        except _MailProblem as exc:
            return _failure(str(exc))
        except (MailUnavailable, MailRejected, imaplib.IMAP4.error, OSError):
            return _failure(_UNAVAILABLE)

    async def save_attachment(self, lease, cfg, args, record_id) -> ToolOutcome:
        scope = _TaskMailbox(lease.task_id, cfg.drawer)
        try:
            row = self._row(scope, args["mail_id"])
            if row["gone"]:
                raise _MailProblem(MAIL_GONE)
            async with self._session(scope, row["account"], row["mailbox_identity"]) as session:
                header, raw = await self._fetch(session, scope, row)
            self._require_mailbox(scope, row["account"], row["mailbox_identity"])
            self._row(scope, row["seq"])
            if header.message_id:
                self._exam.guard_message_id(header.message_id)
            filename = args["name"]
            found = next((data for name, data in attachments(raw) if name == filename), None)
            if found is None:
                raise _MailProblem("没有这个附件。")
            if len(found) > _ATTACHMENT_MAX:
                raise _MailProblem("附件大于 25 MB，保存不了。")
            self._tasks.validate(lease)
            work = owned_path(self._paths.home, self._paths.tasks_root / lease.task_id / "work")
            work.mkdir(parents=True, exist_ok=True)
            dest = place_inside(work, safe_file_name(filename))
            fd = os.open(dest, os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_NOFOLLOW, 0o600)
            try:
                with os.fdopen(fd, "wb") as out:
                    out.write(found)
            except BaseException:
                dest.unlink(missing_ok=True)
                raise
            return ToolOutcome(f"附件保存为 {dest.name}。", discard=lambda: dest.unlink(missing_ok=True))
        except _MailProblem as exc:
            return _failure(str(exc))
        except (MailUnavailable, MailRejected, imaplib.IMAP4.error, OSError, ValueError):
            return _failure("这个附件没有保存成功。")

    def _folder(self, account: str, role: str) -> str | None:
        if not self._sync.cache_matches(account):
            return None
        row = self._conn.execute(
            "SELECT name FROM mail_folders WHERE account=? AND role=? ORDER BY rowid LIMIT 1",
            (account, role),
        ).fetchone()
        return row[0] if row else None

    def _validate_action(self, lease, scope, account: str, identity: str | None) -> None:
        self._tasks.validate(lease)
        self._require_mailbox(scope, account, identity)

    async def _find_draft(self, action: dict, scope) -> bool:
        target = action["target"]
        mid = norm_mid(target.get("message_id"))
        if not mid:
            return False
        account, identity = action["account"], target.get("mailbox_identity")
        async with self._session(scope, account, identity) as session:
            folder = target.get("folder") or self._folder(action["account"], "drafts")
            if not folder:
                return False
            await session.select(folder, readonly=True)
            found = await session.find_by_message_id(mid)
        self._require_mailbox(scope, account, identity)
        return bool(found)

    async def _check_draft(self, action: dict, scope) -> bool:
        try:
            found = await self._find_draft(action, scope)
        except (_MailProblem, MailUnavailable, MailRejected, imaplib.IMAP4.error, OSError, KeyError, ValueError):
            found = False
        if found:
            self._ledger.mark_ok(action["id"])
        else:
            self._ledger.mark_unknown(action["id"])
        return found

    async def save_draft(self, lease, cfg, args, record_id) -> ToolOutcome:
        scope = _TaskMailbox(lease.task_id, cfg.drawer)
        try:
            account = self._account(scope, args.get("account"))
            lock = self._mail_locks.setdefault(account, asyncio.Lock())
            async with lock:
                return await self._save_draft(lease, scope, args, account)
        except _MailProblem as exc:
            return _failure(str(exc))
        except (MailUnavailable, MailRejected, imaplib.IMAP4.error, OSError, ValueError, IndexError):
            return _failure("草稿没有存成。")

    async def _save_draft(self, lease, scope, args, account) -> ToolOutcome:
        to, cc = args["to"], args.get("cc", [])
        subject, body = args["subject"], args["body"]
        reply_id = args.get("reply_to_mail_id")
        if self._redactor.redact("\n".join([subject, body, *to, *cc])).hits:
            return _failure("草稿里有密钥，没有存。")
        identity = self._sync.account_identity(account)
        self._validate_action(lease, scope, account, identity)
        key_bytes = json.dumps(
            [lease.task_id, account, sorted(to), sorted(cc), subject, body, reply_id], ensure_ascii=False,
        ).encode()
        key = "draft:" + hashlib.sha256(key_bytes).hexdigest()
        action = self._ledger.by_key(key)
        if action and action["target"].get("mailbox_identity") != identity:
            raise _MailProblem(_UNAVAILABLE)
        if action and action["status"] == "ok":
            return ToolOutcome(f"这封草稿已经存过了（主题：{subject}）。")
        if action and action["status"] in {"sent", "unknown"}:
            if not await self._check_draft(action, scope):
                return _failure(f"《{subject}》上次存没存成确认不了，没有重存。请用户看一眼草稿箱。")
            used = action["target"]["subject"]
            if self._drafts_out is not None:
                done = self._drafts_out(lease.task_id, scope.drawer, account, norm_mid(action["target"]["message_id"]),
                                        action["target"].get("in_reply_to"), to, used, body)
                if inspect.isawaitable(done):
                    await done
            return ToolOutcome(f"草稿已存进 {account} 的草稿箱（主题：{used}）。不会自动发出。")

        msg = EmailMessage(policy=policy.SMTP)
        sender = sender_address(mail_accounts(self._settings)[account])
        msg["From"], msg["To"] = sender, ", ".join(to)
        if cc:
            msg["Cc"] = ", ".join(cc)
        msg.set_content(body)
        in_reply_to = None
        lost_ack = False
        async with self._session(scope, account, identity) as session:
            if reply_id is not None:
                original = self._row(scope, reply_id)
                if original["account"] != account:
                    raise _MailProblem(NO_MAIL)
                header, original_raw = await self._fetch(session, scope, original)
                in_reply_to = header.message_id
                if in_reply_to:
                    self._exam.guard_message_id(in_reply_to)
                    # Headers keep the original case (threading compares exactly); norm_mid is for our own lookups.
                    raw_headers = BytesParser(policy=policy.default).parsebytes(original_raw, headersonly=True)
                    own = re.findall(r"<[^<>\s]+>", str(raw_headers.get("Message-ID", "")))
                    refs = re.findall(r"<[^<>\s]+>", " ".join(str(v) for v in raw_headers.get_all("References", [])))
                    own_id = own[0] if own else f"<{in_reply_to}>"
                    msg["In-Reply-To"] = own_id
                    msg["References"] = " ".join(dict.fromkeys([*refs, own_id]))
                if not subject.casefold().startswith("re:"):
                    subject = f"Re: {subject}"
            msg["Subject"] = subject
            folder = (action["target"].get("folder") if action else None) or self._folder(account, "drafts")
            if folder is None:
                folder = next((f for f, role in folder_roles(await session.list_folders()).items()
                               if role == "drafts"), None)
            if not folder:
                raise _MailProblem("没有找到草稿箱。")
            if action:
                action_id = action["id"]
                mid = norm_mid(action["target"].get("message_id"))
                if not mid:
                    raise _MailProblem("旧草稿缺少邮件编号，无法重存。")
            else:
                mid = norm_mid(make_message_id(sender))
            msg["Message-ID"] = f"<{mid}>"
            raw = msg.as_bytes()
            self._validate_action(lease, scope, account, identity)
            if action:
                self._ledger.retry(action_id)
            else:
                action_id = self._ledger.prepare(
                    lease.task_id, lease.generation, "mail_save_draft", account,
                    {"to": to, "subject": subject, "body_sha256": hashlib.sha256(body.encode()).hexdigest(),
                     "message_id": mid, "in_reply_to": in_reply_to, "folder": folder, "mailbox_identity": identity}, key,
                )
            stored = self._ledger.get(action_id)["target"]
            if stored.get("mailbox_identity") != identity or norm_mid(stored.get("message_id")) != mid:
                raise _MailProblem(_UNAVAILABLE)
            if not self._ledger.mark_sent(action_id):
                return _failure("草稿正等待核查，没有重存。")
            try:
                uid = await session.append(folder, raw)
            except MailRejected as exc:
                reason = self._redactor.redact(str(exc)).text
                self._ledger.mark_failed(action_id, reason)
                return _failure(f"草稿没有存成：{reason}")
            except (imaplib.IMAP4.error, OSError, TimeoutError):
                lost_ack = True
            else:
                self._ledger.mark_ok(action_id, str(uid) if uid is not None else None)
        if lost_ack and not await self._check_draft(self._ledger.get(action_id), scope):
            return _failure(f"《{subject}》存没存成确认不了（连接断了），没有重存。")
        self._require_mailbox(scope, account, identity)
        if self._drafts_out is not None:
            done = self._drafts_out(lease.task_id, scope.drawer, account, mid, in_reply_to, to, subject, body)
            if inspect.isawaitable(done):
                await done
        return ToolOutcome(f"草稿已存进 {account} 的草稿箱（主题：{subject}）。不会自动发出。")

    async def archive(self, lease, cfg, args, record_id) -> ToolOutcome:
        return await self._move(lease, _TaskMailbox(lease.task_id, cfg.drawer), args["mail_id"], None)

    async def move(self, lease, cfg, args, record_id) -> ToolOutcome:
        return await self._move(lease, _TaskMailbox(lease.task_id, cfg.drawer), args["mail_id"], args["folder"])

    async def _move(self, lease, scope, seq: int, requested: str | None) -> ToolOutcome:
        try:
            row = self._row(scope, seq)
            account = row["account"]
            lock = self._mail_locks.setdefault(account, asyncio.Lock())
            async with lock:
                return await self._guarded_move(lease, scope, row, requested)
        except _MailProblem as exc:
            return _failure(str(exc))
        except (MailUnavailable, MailRejected, imaplib.IMAP4.error, OSError, ValueError):
            return _failure("邮箱移动操作暂时无法完成。")

    async def _guarded_move(self, lease, scope, row: dict, requested: str | None) -> ToolOutcome:
        account, source = row["account"], row["folder"]
        identity = row["mailbox_identity"]
        self._validate_action(lease, scope, account, identity)
        dest = self._folder(account, "archive") if requested is None else requested
        create_folder = dest is None
        if create_folder:
            dest = "Archive"
        name = self._conn.execute("SELECT role FROM mail_folders WHERE account=? AND name=?", (account, dest)).fetchone()
        if not create_folder and not name:
            raise _MailProblem(f"没有这个文件夹：{dest}")
        if name and name[0] == "trash":
            raise _MailProblem("移到垃圾箱需要单独确认。")
        if source == dest:
            return ToolOutcome(f"邮件已经在 {dest} 里了。")
        key = f"move:{lease.task_id}:{account}:{row['message_id'] or row['seq']}:{dest}"
        action = self._ledger.by_key(key)
        if action and action["target"].get("mailbox_identity") != identity:
            raise _MailProblem(_UNAVAILABLE)
        if action and action["status"] == "ok":
            return ToolOutcome(f"邮件已经在 {dest} 里了。")
        if action and action["status"] in {"sent", "unknown"}:
            return await self._check_move(action, scope, lease=lease)

        lost_ack = False
        async with self._session(scope, account, identity) as session:
            header, raw = await self._fetch(session, scope, row, readonly=False)
            self._validate_action(lease, scope, account, identity)
            roles = folder_roles(await session.list_folders())
            self._validate_action(lease, scope, account, identity)
            if roles.get(dest) == "trash":
                raise _MailProblem("移到垃圾箱需要单独确认。")
            if create_folder:
                if dest not in roles:
                    self._validate_action(lease, scope, account, identity)
                    await session.create(dest)
                    self._require_mailbox(scope, account, identity)
                self._conn.execute("INSERT OR IGNORE INTO mail_folders(account,name,role) VALUES(?,?,'archive')",
                                   (account, dest))
            mid = header.message_id
            if mid:
                self._exam.guard_message_id(mid)
            self._validate_action(lease, scope, account, identity)
            checksum = hashlib.sha256(raw).hexdigest()
            if action:
                action_id = action["id"]
            else:
                action_id = self._ledger.prepare(
                    lease.task_id, lease.generation, "mail_move", account,
                    {"seq": row["seq"], "message_id": mid, "src": source, "dest": dest, "subject": row["subject"],
                     "uid": row["uid"], "src_version": row["uidvalidity"], "mailbox_identity": identity,
                     "raw_sha256": checksum}, key,
                )
            stored = self._ledger.get(action_id)["target"]
            if (stored.get("mailbox_identity") != identity or stored.get("src") != source
                    or stored.get("uid") != row["uid"] or stored.get("src_version") != row["uidvalidity"]
                    or stored.get("raw_sha256") != checksum):
                raise _MailProblem(MAIL_GONE)
            if action:
                self._ledger.retry(action_id)
            if not self._ledger.mark_sent(action_id):
                return _failure("邮件移动正等待核查，没有重做。")
            try:
                await session.move(row["uid"], dest)
            except MailMoveUnsupported:
                self._ledger.mark_failed(action_id, "MailMoveUnsupported")
                return _failure("这个邮箱不支持安全地移动邮件（服务器没有 MOVE 或 UIDPLUS），没有移动。")
            except (MailRejected, imaplib.IMAP4.error, OSError, TimeoutError):
                lost_ack = True
            else:
                self._moved(self._ledger.get(action_id), tool=True)
        if lost_ack:
            return await self._check_move(self._ledger.get(action_id), scope, lease=lease)
        return ToolOutcome(f"邮件已经在 {dest} 里了。")

    async def _two_folder_find(self, session, mid: str, src_folder: str, dest_folder: str,
                                 *, readonly_src: bool = True, need_dest_raw: bool = False):
        await session.select(dest_folder, readonly=True)
        copies = await session.find_by_message_id(mid)
        dest_raws = await session.fetch_raw(copies) if (need_dest_raw and copies) else {}
        src_version = await session.select(src_folder, readonly=readonly_src)
        originals = await session.find_by_message_id(mid)
        return copies, src_version, originals, dest_raws

    async def check_trash(self, account: str, items: list[dict], trash: str) -> list[dict]:
        """Inspect trash and source folders without modifying either to classify each item after a crash."""
        if not items:
            return []
        out: list[dict] = []
        session = None
        try:
            session = await self._sync.open(account)
            for it in items:
                seq = int(it["seq"])
                mid = norm_mid(it.get("message_id"))
                if not mid:
                    out.append({"seq": seq, "state": "unknown"})
                    continue
                copies, _, originals, _ = await self._two_folder_find(
                    session, mid, it["folder"], trash, readonly_src=True
                )
                if copies and not originals:
                    state = "done"
                elif copies and originals:
                    state = "half"
                elif not copies and originals:
                    state = "not_moved"
                else:
                    state = "unknown"
                out.append({"seq": seq, "state": state})
        except (MailUnavailable, MailRejected, imaplib.IMAP4.error, OSError, TimeoutError, ValueError, KeyError):
            seen = {r["seq"] for r in out}
            for it in items:
                seq = int(it["seq"])
                if seq not in seen:
                    out.append({"seq": seq, "state": "unknown"})
        finally:
            if session is not None:
                try:
                    await session.logout()
                except (imaplib.IMAP4.error, OSError, MailRejected):
                    pass
        return out

    async def trash_approved(self, account: str, items: list[dict], trash: str) -> list[dict]:
        """Execute an approved trash batch after re-checking local cache and server message identity."""
        results_by_seq: dict[int, dict] = {}
        pending: list[dict] = []
        cur_identity = self._sync.account_identity(account)
        cache_ok = self._sync.cache_matches(account)

        for it in items:
            seq = int(it["seq"])
            if not cache_ok or (it.get("mailbox_identity") and it["mailbox_identity"] != cur_identity):
                results_by_seq[seq] = {"seq": seq, "ok": False, "why": "mail_changed"}
                continue
            row = self._conn.execute(
                "SELECT account, folder, uidvalidity, uid, message_id, gone FROM mail_messages WHERE seq=?",
                (seq,),
            ).fetchone()
            if (row is None or row[5] or row[0] != account or row[1] != it["folder"]
                    or int(row[2]) != int(it["uidvalidity"]) or int(row[3]) != int(it["uid"])
                    or norm_mid(row[4]) != norm_mid(it.get("message_id"))):
                results_by_seq[seq] = {"seq": seq, "ok": False, "why": "mail_changed"}
                continue
            pending.append(it)

        if pending:
            session = None
            disconnected_at: int | None = None
            try:
                session = await self._sync.open(account)
                roles = folder_roles(await session.list_folders())
                if roles.get(trash) != "trash":
                    for it in pending:
                        seq = int(it["seq"])
                        results_by_seq[seq] = {"seq": seq, "ok": False, "why": "mailbox"}
                    pending = []
                for idx, it in enumerate(pending):
                    seq = int(it["seq"])
                    try:
                        if not await self._server_identity_ok(session, {**it, "account": account}, readonly=False):
                            results_by_seq[seq] = {"seq": seq, "ok": False, "why": "mail_changed"}
                            continue
                        await session.move(int(it["uid"]), trash)
                        mid = norm_mid(it.get("message_id"))
                        if mid:
                            await session.select(trash, readonly=True)
                            if not await session.find_by_message_id(mid):
                                results_by_seq[seq] = {"seq": seq, "ok": False, "why": "unknown", "state": "unknown"}
                                continue
                        self._gone([seq])
                        results_by_seq[seq] = {"seq": seq, "ok": True, "why": None}
                    except MailMoveUnsupported:
                        results_by_seq[seq] = {"seq": seq, "ok": False, "why": "MailMoveUnsupported"}
                    except (MailRejected, imaplib.IMAP4.error, OSError, TimeoutError):
                        disconnected_at = idx
                        break
            except (MailUnavailable, MailRejected, imaplib.IMAP4.error, OSError, TimeoutError):
                for it in pending:
                    seq = int(it["seq"])
                    if seq not in results_by_seq:
                        results_by_seq[seq] = {"seq": seq, "ok": False, "why": "mailbox"}
            finally:
                if session is not None:
                    try:
                        await session.logout()
                    except (imaplib.IMAP4.error, OSError, MailRejected):
                        pass

            if disconnected_at is not None:
                cur_it = pending[disconnected_at]
                checked = await self.check_trash(account, [cur_it], trash)
                state = checked[0]["state"]
                cur_seq = int(cur_it["seq"])
                if state == "done":
                    self._gone([cur_seq])
                    results_by_seq[cur_seq] = {"seq": cur_seq, "ok": True, "why": None}
                elif state == "not_moved":
                    results_by_seq[cur_seq] = {"seq": cur_seq, "ok": False, "why": "not_moved"}
                else:
                    results_by_seq[cur_seq] = {"seq": cur_seq, "ok": False, "why": "unknown", "state": state}
                for rest in pending[disconnected_at + 1:]:
                    rseq = int(rest["seq"])
                    results_by_seq[rseq] = {"seq": rseq, "ok": False, "why": "mailbox"}

        return [results_by_seq[int(it["seq"])] for it in items]

    async def _check_move(self, action: dict, scope, *, lease=None):
        """Read the two copies. Only a tool call may finish a proven partial move."""
        target = action["target"]
        account, subject, dest = action["account"], target["subject"], target["dest"]
        identity = target.get("mailbox_identity")
        unknown = f"《{subject}》移没移成确认不了（连接断了），没有重做。"
        both_missing = False
        mid = norm_mid(target.get("message_id"))
        action_id = action["id"]
        if mid:
            try:
                async with self._session(scope, account, identity) as session:
                    checksum = target.get("raw_sha256")
                    copies, src_version, originals, dest_raws = await self._two_folder_find(
                        session, mid, target["src"], dest,
                        readonly_src=(lease is None),
                        need_dest_raw=bool(lease is not None or checksum),
                    )
                    self._require_mailbox(scope, account, identity)
                    matching_copy = not checksum or any(hashlib.sha256(raw).hexdigest() == checksum
                                                        for raw in dest_raws.values())
                    if copies and matching_copy and not originals:
                        return self._moved(action, tool=lease is not None)
                    both_missing = not copies and not originals
                    if copies and matching_copy and originals and lease is None:
                        self._ledger.mark_unknown(action_id)
                        return f"《{subject}》已经复制到 {dest}，原邮件还在，没有删"
                    if lease is not None and len(originals) == 1:
                        uid = originals[0]
                        # A new UIDVALIDITY or another UID cannot authorize changes to a new message.
                        if uid == target.get("uid") and src_version == target.get("src_version"):
                            source_raw = (await session.fetch_raw([uid])).get(uid)
                            if source_raw is None or hashlib.sha256(source_raw).hexdigest() != checksum:
                                raise _MailProblem(MAIL_GONE)
                            if folder_roles(await session.list_folders()).get(dest) == "trash":
                                raise _MailProblem(_UNAVAILABLE)
                            self._validate_action(lease, scope, account, identity)
                            if copies:
                                if source_raw in dest_raws.values():
                                    try:
                                        await session.expunge_one(uid)
                                    except MailMoveUnsupported:
                                        self._ledger.mark_unknown(action_id)
                                        return _failure(f"邮件已经复制到 {dest}，原邮件还在，这个邮箱没法只删这一封，请用户手动删掉原邮件。")
                                    return self._moved(action, tool=True)
                            else:
                                self._ledger.mark_failed(action_id, "confirmed_not_moved")
                                self._ledger.retry(action_id)
                                if self._ledger.mark_sent(action_id):
                                    try:
                                        await session.move(uid, dest)
                                    except MailMoveUnsupported:
                                        self._ledger.mark_failed(action_id, "MailMoveUnsupported")
                                        return _failure("这个邮箱不支持安全地移动邮件（服务器没有 MOVE 或 UIDPLUS），没有移动。")
                                    return self._moved(action, tool=True)
            except (_MailProblem, MailUnavailable, MailRejected, imaplib.IMAP4.error, OSError,
                    MailMoveUnsupported, KeyError, ValueError):
                pass
        self._ledger.mark_unknown(action_id)
        if lease is not None:
            return _failure(f"《{subject}》移没移成确认不了，没有重做。请用户看一眼。" if both_missing else unknown)
        return f"《{subject}》移没移成确认不了，没有重做"

    def _moved(self, action: dict, *, tool: bool = False):
        dest = action["target"]["dest"]
        with transaction(self._conn):
            self._ledger.mark_ok(action["id"])
            if seq := action["target"].get("seq"):
                self._gone([seq])
        text = f"邮件已经在 {dest} 里"
        return ToolOutcome(text + "了。") if tool else text

    async def body_of(self, seq: int) -> str:
        """Fetch and return clean unquoted message text for a cached `mail_messages.seq`."""
        row = self._conn.execute(
            "SELECT seq, account, folder, uidvalidity, uid, message_id FROM mail_messages WHERE seq=? AND gone=0",
            (seq,),
        ).fetchone()
        if row is None:
            return ""
        info = dict(zip(("seq", "account", "folder", "uidvalidity", "uid", "message_id"), row, strict=True))
        session = await self._sync.open(info["account"])
        try:
            fetched = await self._fetch_checked(session, info, readonly=True)
        finally:
            try:
                await session.logout()
            except (imaplib.IMAP4.error, OSError, MailRejected):
                pass
        if fetched is None:
            return ""
        header, _ = fetched
        return strip_quoted(header.body_text)

    async def verify(self, task_id: str) -> list[str]:
        lines = []
        scope = _TaskMailbox(task_id, self._tasks.get(task_id).drawer)
        for action in self._ledger.unsettled(task_id, kinds=("mail_save_draft", "mail_move")):
            account = action["account"]
            lock = self._mail_locks.setdefault(account, asyncio.Lock())
            async with lock:
                action = self._ledger.get(action["id"])
                if action["status"] == "prepared":
                    self._ledger.mark_not_dispatched(action["id"])
                elif action["status"] == "sent":
                    if account not in accounts_in(self._settings, scope.drawer):
                        self._ledger.mark_unknown(action["id"])
                        lines.append("邮箱不可用，外部操作结果不确定")
                    elif action["kind"] == "mail_save_draft":
                        subject = action["target"]["subject"]
                        found = await self._check_draft(action, scope)
                        lines.append(f"草稿《{subject}》已经在草稿箱里" if found
                                     else f"《{subject}》存没存成确认不了，没有重做")
                    else:
                        lines.append(await self._check_move(action, scope))
        if self._tasks.get(task_id).drawer != scope.drawer:
            return ["任务抽屉已更改，邮箱操作的核查没有完成"]
        return lines
