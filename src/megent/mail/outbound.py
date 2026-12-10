"""Outbound mail preparation, approval cards, commitment detection, and related task chaining."""
from __future__ import annotations

import hashlib
import inspect
import json
import logging
import mimetypes
import re
import time
from collections import deque
from datetime import UTC, datetime
from email import policy
from email.message import EmailMessage
from email.parser import BytesParser
from email.utils import format_datetime
from pathlib import Path, PurePosixPath
from typing import Any

from agentscope.message import ToolResultState

from megent.aio import spawn
from megent.cards import CardOption, CardStatus, new_card_id
from megent.control.intake import safe_file_name
from megent.db import transaction
from megent.harness.actions import ActionLedger, business_sha256
from megent.harness.approvals import ApprovalStore
from megent.harness.executor_base import ApprovalExecutor, _parse_iso, reason_text
from megent.harness.limits import (
    ATTACH_MAX_BYTES,
    ATTACH_MAX_FILES,
    CARD_BODY_CHARS,
    SEND_RETRY_EVERY_S,
    SENT_MATCH_DAYS,
    TRASH_MAX_ITEMS,
)
from megent.harness.payloads import PayloadMissing, Payloads
from megent.hostrun.backend import SandboxUnavailable
from megent.i18n import t
from megent.mail.address import sender_address
from megent.mail.imap import MailRejected, norm_mid, parse_message
from megent.mail.learn import _subject_key
from megent.mail.selfdone import SelfDone, SelfDoneCheck
from megent.mail.smtp import SmtpAfterData, SmtpBeforeData, SmtpRejected
from megent.mail.sync import MailSync, MailUnavailable, accounts_in, mail_accounts
from megent.probes.mail import make_message_id
from megent.prompts import builtin
from megent.tasks.store import TaskStore
from megent.tools.service_tools import ServiceTools, ToolOutcome, ToolResult

log = logging.getLogger("megent.mail.outbound")

COMMITMENT_PATTERNS = (
    re.compile(r"(?:我|我们)(?:会|将|保证|承诺|一定|争取)[^。！？!?\n]{1,40}"),
    re.compile(r"[^。！？!?\n]{0,20}(?:周[一二三四五六日天]|明天|后天|下周|月底|\d{1,2}\s*[月号日])(?:之?前)[^。！？!?\n]{0,30}"),
    re.compile(r"\b(?:I|We)(?:'ll| will| promise to| commit to)\b[^.!?\n]{1,60}", re.IGNORECASE),
    re.compile(r"\b(?:by|before) (?:Monday|Tuesday|Wednesday|Thursday|Friday|Saturday|Sunday|tomorrow|the end of)\b[^.!?\n]{0,40}",
               re.IGNORECASE),
)
_SENTENCE_SPLIT = re.compile(r"(?:\n|[。！？!?]|(?<!\d)\.(?=\s|$))+")
_MAIL_COLS = ("seq", "account", "folder", "uidvalidity", "uid", "message_id", "subject", "gone")


class _PrepError(Exception):
    pass


def _iso(ts: float) -> str:
    return datetime.fromtimestamp(ts, tz=UTC).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"


def _local_stamp(iso_str: str) -> str:
    try:
        dt = datetime.fromisoformat(iso_str.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=UTC)
        return dt.astimezone().strftime("%m-%d %H:%M")
    except ValueError:
        return iso_str[:16]


def find_commitments(body: str) -> list[str]:
    """Extract up to 5 distinct commitment sentences (each capped at 60 chars) from email body."""
    out: list[str] = []
    seen: set[str] = set()
    for part in _SENTENCE_SPLIT.split(body or ""):
        sent = part.strip()
        if not sent:
            continue
        if any(pat.search(sent) for pat in COMMITMENT_PATTERNS):
            item = sent[:60]
            if item not in seen:
                seen.add(item)
                out.append(item)
                if len(out) >= 5:
                    break
    return out


def related_tasks(conn, task_id: str) -> list[str]:
    """Walk up follows_task (max 50 hops) to root, then BFS descendants (max 200), returning task IDs."""
    cur = task_id
    visited_up = {cur}
    for _ in range(50):
        row = conn.execute("SELECT follows_task FROM tasks WHERE id=?", (cur,)).fetchone()
        if row is None or not row[0] or row[0] in visited_up:
            break
        cur = row[0]
        visited_up.add(cur)

    root = cur
    result: list[str] = [root]
    seen = {root}
    queue = deque([root])
    while queue and len(result) < 200:
        parent = queue.popleft()
        rows = conn.execute(
            "SELECT id FROM tasks WHERE follows_task=? ORDER BY created_at, id",
            (parent,),
        ).fetchall()
        for (cid,) in rows:
            if cid not in seen:
                seen.add(cid)
                result.append(cid)
                queue.append(cid)
                if len(result) >= 200:
                    break
    if task_id not in seen:
        result.append(task_id)
    return result


def _draft_key(account: str, subject: str, in_reply_to: str | None, recips: list[str]) -> str:
    norm_subj = _subject_key(subject)
    if in_reply_to:
        target_part = f"reply:{norm_mid(in_reply_to)}"
    else:
        target_part = "to:" + ",".join(sorted({r.strip().lower() for r in recips if r.strip()}))
    raw = f"{account}\0{norm_subj}\0{target_part}".encode("utf-8")
    return hashlib.sha256(raw).hexdigest()[:16]


def _send_options() -> list[CardOption]:
    return [
        CardOption("approve", label_key="approval.option.send"),
        CardOption("edit", label_key="approval.option.edit"),
        CardOption("decline", label_key="approval.option.decline"),
    ]


class MailOutbound:
    """Prepares outbound mail sends (and later trash/executions) as approval cards."""

    def __init__(
        self,
        conn,
        settings,
        sync: MailSync,
        ledger: ActionLedger,
        approvals: ApprovalStore,
        cards,
        notifier,
        selfdone: SelfDoneCheck,
        sandbox_for,
        paths,
        redactor,
        exam,
        payloads: Payloads,
        letgo=None,
        drafts_out=None,
        clock=time.time,
    ) -> None:
        self._conn = conn
        self._settings = settings
        self._sync = sync
        self._ledger = ledger
        self._approvals = approvals
        self._cards = cards
        self._notifier = notifier
        self._selfdone = selfdone
        self._sandbox_for = sandbox_for
        self._paths = paths
        self._redactor = redactor
        self._exam = exam
        self._payloads = payloads
        self._letgo = letgo
        self._drafts_out = drafts_out
        self._clock = clock
        self._tasks = TaskStore(conn)

        if cards is not None:
            handlers = getattr(cards, "_handlers", {})
            if "mail_send" not in handlers:
                cards.on_answer("mail_send", self._fallback_card_in_txn, None)
            if "mail_trash" not in handlers:
                cards.on_answer("mail_trash", self._fallback_card_in_txn, None)

    def _fallback_card_in_txn(self, card, option_id: str) -> list[int]:
        via = card.answered_via or "client"
        if option_id == "decline":
            self._approvals.decide_in_txn(card.id, "declined", via)
        elif option_id == "edit":
            self._approvals.decide_in_txn(card.id, "edit", via)
            oid = self._notifier.enqueue(card.task_id, "text", {"text_key": "approval.edit_hint", "params": {}})
            return [oid]
        return []

    def register(self, service_tools: ServiceTools) -> None:
        service_tools.register("MailPrepareSend", self.prepare_send)
        service_tools.register("MailPrepareTrash", self.prepare_trash)

    def _available_accounts(self, task_id: str, expected_drawer) -> list[str]:
        if self._settings.get("system.quarantine") or self._tasks.get(task_id).drawer != expected_drawer:
            raise _PrepError("邮箱现在用不了。")
        return accounts_in(self._settings, expected_drawer)

    def _pick_account(self, task_id: str, drawer, requested: str | None) -> str:
        available = self._available_accounts(task_id, drawer)
        if requested is not None:
            if requested not in available:
                raise _PrepError(f"这个任务用不了邮箱 {requested}。")
            return requested
        if not available:
            raise _PrepError("这个抽屉没有可用的邮箱。")
        if len(available) > 1:
            raise _PrepError(f"这个抽屉有几个邮箱：{'、'.join(available)}，用 account 指定一个。")
        return available[0]

    async def _read_attachments(self, task_id: str, raw_paths: list[str]) -> tuple[list[dict], dict[str, bytes]]:
        if not raw_paths:
            return [], {}
        if len(raw_paths) > ATTACH_MAX_FILES:
            raise _PrepError(f"一封信最多附 {ATTACH_MAX_FILES} 个文件。")
        sb = self._sandbox_for(task_id)
        if sb is None:
            raise _PrepError("沙箱不可用，读不到附件。")
        metas: list[dict] = []
        files_bytes: dict[str, bytes] = {}
        total_bytes = 0
        for rel in raw_paths:
            p = PurePosixPath(rel)
            if not rel or "\\" in rel or p.is_absolute() or ".." in p.parts:
                raise _PrepError(f"附件路径只能在工作目录里：{rel}")
            store_name = safe_file_name(p.name)
            if not store_name:
                raise _PrepError(f"附件文件名无效：{rel}")
            if store_name in files_bytes:
                raise _PrepError(f"有两个附件都叫 {store_name}，改个名再准备。")
            try:
                data = await sb.backend.read_file(rel)
            except (FileNotFoundError, PermissionError, OSError, ValueError, SandboxUnavailable):
                raise _PrepError(f"附件 {rel} 找不到。") from None
            total_bytes += len(data)
            if total_bytes > ATTACH_MAX_BYTES:
                raise _PrepError("附件加起来超过 25 MB 了。")
            sha = hashlib.sha256(data).hexdigest()
            files_bytes[store_name] = data
            metas.append({"name": store_name, "sha256": sha, "size": len(data)})
        return metas, files_bytes

    async def _reply_headers(self, task_id: str, drawer, account: str, reply_id: int) -> tuple[str | None, list[str]]:
        if type(reply_id) is not int or not 0 < reply_id < 2**63:
            raise _PrepError("没有这封邮件。")
        row = self._conn.execute(
            f"SELECT {','.join(_MAIL_COLS)} FROM mail_messages WHERE seq=?",
            (reply_id,),
        ).fetchone()
        available = self._available_accounts(task_id, drawer)
        if row is None or row[1] not in available or not self._sync.cache_matches(row[1]):
            raise _PrepError("没有这封邮件。")
        original = dict(zip(_MAIL_COLS, row, strict=True))
        if original["account"] != account or original["gone"]:
            raise _PrepError("没有这封邮件。")

        session = await self._sync.open(account)
        try:
            ver = await session.select(original["folder"], readonly=True)
            if ver != original["uidvalidity"]:
                raise _PrepError("原邮件所在的文件夹已经变了。")
            raw = (await session.fetch_raw([original["uid"]])).get(original["uid"])
            if raw is None:
                raise _PrepError("邮箱里已经没有那封邮件了。")
        finally:
            try:
                await session.logout()
            except (MailRejected, OSError, Exception):
                pass

        header = parse_message(original["uid"], raw)
        in_reply_to = header.message_id
        refs: list[str] = []
        if in_reply_to:
            self._exam.guard_message_id(in_reply_to)
            raw_headers = BytesParser(policy=policy.default).parsebytes(raw, headersonly=True)
            own = re.findall(r"<[^<>\s]+>", str(raw_headers.get("Message-ID", "")))
            prev_refs = re.findall(r"<[^<>\s]+>", " ".join(str(v) for v in raw_headers.get_all("References", [])))
            own_id = own[0] if own else f"<{in_reply_to}>"
            refs = list(dict.fromkeys([*prev_refs, own_id]))
        return in_reply_to, refs

    def render_send_card(self, action_id: int, letgo_line: bool = False) -> dict:
        try:
            content = self._payloads.read(action_id)
        except PayloadMissing:
            content = self._ledger.content_of(action_id)
        account = str(content.get("account") or "")
        to = ", ".join(content.get("to") or ())
        cc_list = content.get("cc") or ()
        cc = t("approval.card.cc", cc=", ".join(cc_list)) if cc_list else ""
        subject = str(content.get("subject") or "")
        atts = content.get("attachments") or ()
        att_names = ", ".join(str(a["name"]) for a in atts)
        att_line = t("approval.card.attachments", names=att_names) if att_names else ""
        raw_body = str(content.get("body") or "")
        commits = find_commitments(raw_body)
        commit_line = t("approval.card.commitments", items="；".join(commits)) if commits else ""
        if len(raw_body) > CARD_BODY_CHARS:
            body_shown = raw_body[:CARD_BODY_CHARS] + t("approval.card.truncated", n=len(raw_body))
        else:
            body_shown = raw_body
        if letgo_line:
            body_shown = body_shown + t("approval.card.letgo")
        return {
            "text_key": "approval.card.send",
            "params": {
                "account": account,
                "to": to,
                "cc": cc,
                "subject": subject,
                "attachments": att_line,
                "commitments": commit_line,
                "body": body_shown,
            },
        }

    def _validate_replaces(self, replaces_id: int, rel_ids: list[str], account: str) -> dict[str, Any]:
        try:
            old = self._ledger.get(replaces_id)
        except KeyError:
            raise _PrepError(f"动作 #{replaces_id} 不是这件事里还在等审批的信。") from None
        if (
            old["task_id"] not in rel_ids
            or old["kind"] != "mail_send"
            or old["account"] != account
            or old["status"] not in ("prepared", "approved")
        ):
            raise _PrepError(f"动作 #{replaces_id} 不是这件事里还在等审批的信。")
        return old

    def _find_related_business(self, rel_ids: list[str], b_hash: str) -> dict[str, Any] | None:
        placeholders = ",".join("?" for _ in rel_ids)
        row = self._conn.execute(
            f"SELECT id FROM actions WHERE task_id IN ({placeholders})"
            " AND kind='mail_send' AND business_sha256=? ORDER BY id DESC LIMIT 1",
            (*rel_ids, b_hash),
        ).fetchone()
        return self._ledger.get(int(row[0])) if row is not None else None

    def _has_open_card(self, action_id: int) -> bool:
        row = self._conn.execute(
            "SELECT 1 FROM approvals ap JOIN cards c ON c.id = ap.card_id"
            " WHERE ap.action_id=? AND ap.status IN ('pending','approved') AND c.status='open' LIMIT 1",
            (action_id,),
        ).fetchone()
        return row is not None

    async def prepare_send(self, lease, cfg, args: dict, record_id) -> ToolOutcome:
        try:
            account = self._pick_account(lease.task_id, cfg.drawer, args.get("account"))
            to = [str(x).strip() for x in args["to"]]
            cc = [str(x).strip() for x in (args.get("cc") or ())]
            subject = str(args["subject"])
            body = str(args["body"])

            for field in (subject, body, *to, *cc):
                if self._redactor.redact(field).hits:
                    raise _PrepError("信里有密钥，没有准备。")

            att_metas, files_bytes = await self._read_attachments(lease.task_id, list(args.get("attachments") or ()))

            in_reply_to: str | None = None
            references: list[str] = []
            if args.get("reply_to_mail_id") is not None:
                in_reply_to, references = await self._reply_headers(
                    lease.task_id, cfg.drawer, account, args["reply_to_mail_id"]
                )
                if not subject.casefold().startswith("re:"):
                    subject = f"Re: {subject}"

            acct_fields = mail_accounts(self._settings)[account]
            sender = sender_address(acct_fields)
            d_key = _draft_key(account, subject, in_reply_to, [*to, *cc])
            plan_step = args["plan_step"]
            replaces_id = args.get("replaces")

            proto_content = {
                "account": account,
                "from": sender,
                "to": to,
                "cc": cc,
                "subject": subject,
                "body": body,
                "in_reply_to": in_reply_to,
                "references": references,
                "message_id": "",
                "attachments": att_metas,
            }
            b_hash = business_sha256("mail_send", proto_content)
            since_sent = _iso(self._clock() - SENT_MATCH_DAYS * 86400)

            def check_prestate() -> tuple[ToolResult | None, dict[str, Any] | None]:
                sent_hit = self._ledger.sent_business_since("mail_send", b_hash, since_sent)
                if sent_hit is not None:
                    return (
                        ToolResult(
                            f"这封信已经发过（动作 #{sent_hit['id']}，{sent_hit['status']}），没有再准备。要再发一次请用户明说。",
                            ToolResultState.ERROR,
                        ),
                        None,
                    )
                rel_ids = related_tasks(self._conn, lease.task_id)
                if replaces_id is not None:
                    self._validate_replaces(replaces_id, rel_ids, account)
                existing = self._find_related_business(rel_ids, b_hash)
                if existing is not None:
                    st = existing["status"]
                    if st in ("prepared", "approved") and self._has_open_card(existing["id"]):
                        txt = builtin.NOTE_PREPARED.format(
                            action_id=existing["id"], what="发出"
                        )
                        return ToolResult(txt), None
                    if st == "self_done":
                        rec = json.loads(existing["receipt"] or "{}")
                        txt = builtin.NOTE_SELF_DONE.format(at=rec.get("at", ""))
                        return ToolResult(txt), None
                    if st == "void":
                        return None, existing
                return None, None

            early_result, reopen_action = check_prestate()
            if early_result is not None:
                return ToolOutcome(early_result.text, early_result.state)

            if reopen_action is not None:
                message_id = (
                    (reopen_action.get("content") or {}).get("message_id")
                    or reopen_action["target"].get("message_id")
                    or norm_mid(make_message_id(sender))
                )
            else:
                message_id = norm_mid(make_message_id(sender))

            content = {**proto_content, "message_id": message_id}
            staged = self._payloads.stage(content, files_bytes)
            try:
                check_since = reopen_action["created_at"] if reopen_action is not None else _iso(self._clock())
                sd = await self._selfdone.find(account, content, check_since)
                matched_sd = sd if isinstance(sd, SelfDone) else None
                letgo_line = self._letgo is not None and await self._letgo.is_let_go(lease.task_id)
            except BaseException:
                self._payloads.discard(staged)
                raise

        except (_PrepError, MailUnavailable, MailRejected) as exc:
            msg = str(exc) if isinstance(exc, _PrepError) else "邮箱现在用不了。"
            return ToolOutcome(msg, ToolResultState.ERROR)

        target = {
            "to": to,
            "cc": cc,
            "subject": subject,
            "message_id": message_id,
            "in_reply_to": in_reply_to,
            "draft_key": d_key,
        }
        state_box: dict[str, Any] = {"oids": [], "voided_cids": [], "promoted_aid": None, "selfdone_aid": None}

        def run_in_txn() -> ToolResult:
            nonlocal staged
            try:
                early, reopen_now = check_prestate()
            except _PrepError as exc:
                self._payloads.discard(staged)
                return ToolResult(str(exc), ToolResultState.ERROR)
            if early is not None:
                self._payloads.discard(staged)
                return early

            if reopen_now is not None and reopen_now["task_id"] == lease.task_id:
                aid = reopen_now["id"]
                self._ledger.reopen(aid)
            else:
                aid = self._ledger.prepare_outbound(
                    lease.task_id, lease.generation, "mail_send", account,
                    target, content, plan_step, "smtp",
                )

            self._payloads.promote(staged, aid)
            state_box["promoted_aid"] = aid

            if matched_sd is not None:
                at_local = _local_stamp(matched_sd.at)
                self._ledger.mark_self_done(
                    aid, json.dumps({"seq": matched_sd.seq, "at": at_local}, ensure_ascii=False)
                )
                self._payloads.drop(aid)
                state_box["promoted_aid"] = None
                state_box["selfdone_aid"] = aid
                txt = builtin.NOTE_SELF_DONE.format(at=at_local)
                return ToolResult(txt)

            rel_ids = related_tasks(self._conn, lease.task_id)
            rel_ph = ",".join("?" for _ in rel_ids)
            if replaces_id is not None:
                sup_rows = [(replaces_id,)]
            else:
                sup_rows = [
                    (r[0],)
                    for r in self._conn.execute(
                        f"SELECT id, target FROM actions WHERE task_id IN ({rel_ph})"
                        " AND kind='mail_send' AND account=? AND id<>? AND status IN ('prepared','approved')",
                        (*rel_ids, account, aid),
                    ).fetchall()
                    if json.loads(r[1]).get("draft_key") == d_key
                ]

            voided_cids: list[str] = []
            for (old_aid,) in sup_rows:
                ap_rows = self._conn.execute(
                    "SELECT id FROM approvals WHERE action_id=? AND status IN ('pending','approved')",
                    (old_aid,),
                ).fetchall()
                for (old_apid,) in ap_rows:
                    voided_cids.extend(self._approvals.void_in_txn(int(old_apid), "superseded"))
                self._ledger.mark_void(old_aid, "superseded")
                self._payloads.drop(old_aid)
            if voided_cids:
                self._cards.void_ids_in_txn(voided_cids)
                state_box["voided_cids"] = voided_cids

            cid = new_card_id()
            ap_id = self._approvals.open_in_txn(aid, cid)
            prompt = self.render_send_card(aid, letgo_line)
            drawer_val = cfg.drawer.value if hasattr(cfg.drawer, "value") else str(cfg.drawer)
            _, oid = self._cards.create_in_txn(
                lease.task_id,
                "mail_send",
                prompt,
                _send_options(),
                data={"drawer": drawer_val, "action_id": aid, "approval_id": ap_id},
                card_id=cid,
            )
            state_box["oids"] = [oid]
            txt = builtin.NOTE_PREPARED.format(action_id=aid, what="发出")
            return ToolResult(txt)

        def commit() -> list[int]:
            return list(state_box["oids"])

        async def after() -> None:
            if state_box["voided_cids"]:
                await self._cards.announce_void(state_box["voided_cids"])
            if state_box["oids"] or state_box["voided_cids"]:
                await self._cards.push("home.changed", {})
            if state_box["selfdone_aid"] is not None and self._drafts_out is not None:
                res = self._drafts_out(
                    lease.task_id, cfg.drawer, account, message_id, in_reply_to, to, subject, body
                )
                if inspect.isawaitable(res):
                    await res

        def discard() -> None:
            self._payloads.discard(staged)
            if state_box["promoted_aid"] is not None:
                self._payloads.drop(state_box["promoted_aid"])

        return ToolOutcome("", run_in_txn=run_in_txn, commit=commit, after=after, discard=discard)


def _build_mime_bytes(content: dict[str, Any], payloads: Payloads, action_id: int, clock=time.time) -> bytes:
    """Assemble RFC 5322 MIME bytes from unredacted payload and verified attachment digests."""
    msg = EmailMessage()
    msg["From"] = str(content["from"])
    msg["To"] = ", ".join(content["to"])
    if content.get("cc"):
        msg["Cc"] = ", ".join(content["cc"])
    msg["Subject"] = str(content["subject"])
    msg["Date"] = format_datetime(datetime.fromtimestamp(clock(), tz=UTC))
    msg["Message-ID"] = f"<{norm_mid(content['message_id'])}>"
    if content.get("in_reply_to"):
        msg["In-Reply-To"] = f"<{norm_mid(content['in_reply_to'])}>"
    refs = [norm_mid(r) for r in (content.get("references") or ()) if norm_mid(r)]
    if refs:
        msg["References"] = " ".join(f"<{r}>" for r in refs)
    msg.set_content(str(content.get("body") or ""), subtype="plain", charset="utf-8")

    for att in content.get("attachments") or ():
        name = str(att["name"])
        data = payloads.read_file(action_id, name)
        if hashlib.sha256(data).hexdigest() != att["sha256"]:
            raise ValueError(f"attachment digest mismatch: {name}")
        ctype, _ = mimetypes.guess_type(name)
        maintype, subtype = ctype.split("/", 1) if ctype and "/" in ctype else ("application", "octet-stream")
        msg.add_attachment(data, maintype=maintype, subtype=subtype, filename=name)
    return msg.as_bytes()


class SendExecutor(ApprovalExecutor):
    """Executes approved mail_send actions with selfdone recheck, single-flight claim, and recovery."""

    kind = "mail_send"

    def __init__(
        self,
        conn,
        settings,
        ledger: ActionLedger,
        approvals: ApprovalStore,
        cards,
        notifier,
        smtp,
        sent_copy,
        selfdone: SelfDoneCheck,
        payloads: Payloads,
        letgo=None,
        drafts_out=None,
        clock=time.time,
    ) -> None:
        super().__init__(conn, settings, ledger, approvals, cards, notifier, letgo=letgo, clock=clock)
        self._smtp = smtp
        self._sent_copy = sent_copy
        self._selfdone = selfdone
        self._payloads = payloads
        self._drafts_out = drafts_out

    async def _pre_claim(self, action: dict[str, Any], approval: dict[str, Any]) -> Any:
        aid = int(action["id"])
        try:
            content = self._payloads.read(aid)
        except PayloadMissing:
            content = self.ledger.content_of(aid)
        sd = await self._selfdone.find(action["account"], content, action["created_at"])
        if isinstance(sd, SelfDone):
            at_local = _local_stamp(sd.at)
            receipt = json.dumps({"seq": sd.seq, "at": at_local, "first_line": sd.first_line}, ensure_ascii=False)
            with transaction(self.conn):
                # Mark ledger self_done BEFORE void_in_txn so void_in_txn's mark_void does not overwrite status.
                self.ledger.mark_self_done(aid, receipt)
                self.approvals.void_in_txn(int(approval["id"]), "self_done")
                upd_oid = self.cards.void_with_prompt_in_txn(
                    approval["card_id"],
                    {"text_key": "approval.self_done", "params": {"at": at_local, "first_line": sd.first_line}},
                )
            await self.notifier.announce(upd_oid)
            await self.cards.announce_void([approval["card_id"]])
            self._drop_payload(aid)
            if self._drafts_out is not None:
                res = self._drafts_out(
                    action["task_id"],
                    None,
                    action["account"],
                    content.get("message_id"),
                    content.get("in_reply_to"),
                    content.get("to") or [],
                    content.get("subject") or "",
                    content.get("body") or "",
                )
                if inspect.isawaitable(res):
                    await res
            return ("__halt__", "self_done")
        return "unchecked" if sd == "unchecked" else "checked"

    def _retry_due(self, now: float, *, resume: bool = False) -> list[int]:
        due: list[int] = []
        for action in self.ledger.by_status((self.kind,), ("approved",)):
            if action.get("receipt") != "connect":
                continue
            aid = int(action["id"])
            if resume:
                due.append(aid)
                continue
            last_t = self._last_attempt.get(aid)
            if last_t is None:
                last_t = _parse_iso(action["updated_at"])
            if now - last_t >= SEND_RETRY_EVERY_S:
                due.append(aid)
        return due

    async def _reconcile_unknown(self, action: dict[str, Any], *, why_code: str = "after_data") -> str:
        aid = int(action["id"])
        self.ledger.mark_unknown(aid)
        try:
            content = self._payloads.read(aid)
        except PayloadMissing:
            content = self.ledger.content_of(aid)
        account = action["account"]
        mid = str(content.get("message_id") or "")
        subject = str(content.get("subject") or "")
        to_list = content.get("to") or ()
        found = False
        if mid:
            try:
                found = await self._sent_copy.find(account, mid)
            except Exception as exc:
                log.warning("sent_copy.find_failed aid=%s error_type=%s", aid, type(exc).__name__)
        if found:
            self.ledger.mark_ok(aid, "found_in_sent")
            self._drop_payload(aid)
            await self._notify(
                action["task_id"],
                {"text_key": "mail.sent_ok", "params": {"subject": subject, "to": ", ".join(to_list)}},
            )
            return "ok"
        self._drop_payload(aid)
        await self._notify(
            action["task_id"],
            {"text_key": "mail.sent_unknown", "params": {"subject": subject, "why": reason_text(why_code)}},
        )
        return "unknown"

    async def _recover_sent(self, action: dict[str, Any]) -> None:
        await self._reconcile_unknown(action, why_code="after_data")

    async def _execute(self, action: dict[str, Any], approval_id: int, pre: Any) -> str:
        aid = int(action["id"])
        task_id = action["task_id"]
        account = action["account"]
        try:
            content = self._payloads.read(aid)
            raw = _build_mime_bytes(content, self._payloads, aid, clock=self.clock)
        except (PayloadMissing, ValueError, KeyError) as exc:
            log.warning("mail_send.payload_invalid aid=%s error=%s", aid, exc)
            self.ledger.mark_failed(aid, "changed")
            self._drop_payload(aid)
            fallback = self.ledger.content_of(aid)
            await self._notify(
                task_id,
                {
                    "text_key": "mail.sent_failed",
                    "params": {"subject": str(fallback.get("subject") or ""), "why": reason_text("changed")},
                },
            )
            return "failed"

        sender = str(content["from"])
        to_list = [str(a) for a in (content.get("to") or ())]
        cc_list = [str(a) for a in (content.get("cc") or ())]
        recipients = [*to_list, *cc_list]
        subject = str(content["subject"])
        message_id = str(content["message_id"])

        try:
            receipt = await self._smtp.send(account, raw, sender, recipients)
        except SmtpBeforeData:
            self._last_attempt[aid] = self.clock()
            with transaction(self.conn):
                requeued = self.approvals.unuse_in_txn(approval_id)
            if not requeued:
                self._drop_payload(aid)
                await self._notify(
                    task_id,
                    {"text_key": "approval.void", "params": {"why": reason_text("task_stopped")}},
                )
                return "void"
            return "approved"
        except SmtpRejected as exc:
            self.ledger.mark_failed(aid, str(exc)[:300] or "rejected")
            self._drop_payload(aid)
            await self._notify(
                task_id,
                {"text_key": "mail.sent_failed", "params": {"subject": subject, "why": str(exc) or reason_text("rejected")}},
            )
            return "failed"
        except SmtpAfterData:
            return await self._reconcile_unknown(action, why_code="after_data")

        sd_flag = "unchecked" if pre == "unchecked" else "checked"
        receipt_json = json.dumps(
            {"smtp": receipt.text, "refused": receipt.refused, "selfdone": sd_flag},
            ensure_ascii=False,
        )
        self.ledger.mark_ok(aid, receipt_json)
        self._drop_payload(aid)
        try:
            await self._sent_copy.ensure(account, raw, message_id)
        except Exception as exc:
            log.warning("sent_copy.ensure_failed aid=%s error_type=%s", aid, type(exc).__name__)
        if receipt.refused:
            refused_text = ", ".join(f"{addr} ({why})" if why else addr for addr, why in receipt.refused.items())
            await self._notify(
                task_id,
                {"text_key": "mail.sent_partial", "params": {"subject": subject, "refused": refused_text}},
            )
        else:
            await self._notify(
                task_id,
                {"text_key": "mail.sent_ok", "params": {"subject": subject, "to": ", ".join(to_list)}},
            )
        return "ok"


def _trash_options() -> list[CardOption]:
    return [
        CardOption("approve", label_key="approval.option.trash"),
        CardOption("decline", label_key="approval.option.keep"),
    ]


def _render_trash_prompt(content: dict[str, Any]) -> dict[str, Any]:
    items = content.get("items") or ()
    lines = [
        t(
            "approval.card.trash_item",
            subject=str(it.get("subject") or ""),
            sender=str(it.get("sender") or ""),
            date=str(it.get("date") or ""),
            folder=str(it.get("folder") or ""),
        )
        for it in items
    ]
    return {
        "text_key": "approval.card.trash",
        "params": {
            "n": len(items),
            "trash": str(content.get("trash") or ""),
            "items": "\n".join(lines),
            "reason": str(content.get("reason") or ""),
        },
    }


def _render_trash_card_method(self: MailOutbound, action_id: int) -> dict[str, Any]:
    try:
        content = self._payloads.read(action_id)
    except PayloadMissing:
        content = self._ledger.content_of(action_id)
    return _render_trash_prompt(content)


async def _prepare_trash_method(self: MailOutbound, lease, cfg, args: dict[str, Any], record_id: int | None) -> ToolOutcome:
    raw_ids = args["mail_ids"]
    mail_ids = list(dict.fromkeys(raw_ids))
    if not mail_ids or len(mail_ids) > TRASH_MAX_ITEMS:
        return ToolOutcome(f"一次最多移 {TRASH_MAX_ITEMS} 封邮件。", ToolResultState.ERROR)

    try:
        available = self._available_accounts(lease.task_id, cfg.drawer)
        items: list[dict[str, Any]] = []
        accounts_seen: set[str] = set()
        for seq in mail_ids:
            if type(seq) is not int or not 0 < seq < 2**63:
                raise _PrepError(f"没有这封邮件（#{seq}）。")
            row = self._conn.execute(
                "SELECT seq, account, folder, uidvalidity, uid, message_id, subject, from_addr, sent_at, gone"
                " FROM mail_messages WHERE seq=?",
                (seq,),
            ).fetchone()
            if row is None or row[9] or row[1] not in available or not self._sync.cache_matches(row[1]):
                raise _PrepError(f"没有这封邮件（#{seq}）。")
            acct = row[1]
            accounts_seen.add(acct)
            if len(accounts_seen) > 1:
                raise _PrepError("一次只能删同一个邮箱里的邮件。")
            items.append({
                "seq": int(row[0]),
                "account": acct,
                "folder": row[2],
                "uidvalidity": int(row[3]),
                "uid": int(row[4]),
                "message_id": row[5],
                "subject": row[6] or "",
                "sender": row[7] or "",
                "date": _local_stamp(row[8]) if row[8] else "",
            })

        account = next(iter(accounts_seen))
        trash_row = self._conn.execute(
            "SELECT name FROM mail_folders WHERE account=? AND role='trash' ORDER BY rowid LIMIT 1",
            (account,),
        ).fetchone()
        if trash_row is None:
            raise _PrepError("这个邮箱没有垃圾箱文件夹。")
        trash_folder = trash_row[0]

        for it in items:
            role_row = self._conn.execute(
                "SELECT role FROM mail_folders WHERE account=? AND name=?",
                (account, it["folder"]),
            ).fetchone()
            if it["folder"] == trash_folder or (role_row is not None and role_row[0] == "trash"):
                raise _PrepError(f"《{it['subject']}》已经在垃圾箱里了。")

        identity = self._sync.account_identity(account)
        if identity is None:
            raise _PrepError("邮箱现在用不了。")
        content = {
            "account": account,
            "trash": trash_folder,
            "items": [{**it, "mailbox_identity": identity} for it in items],
            "reason": args["reason"],
            "mailbox_identity": identity,
        }
    except _PrepError as exc:
        return ToolOutcome(str(exc), ToolResultState.ERROR)

    b_hash = business_sha256("mail_trash", content)
    target = {
        "account": account,
        "trash": trash_folder,
        "seqs": [it["seq"] for it in items],
        "subjects": [it["subject"] for it in items],
        "mailbox_identity": identity,
    }
    staged = self._payloads.stage(content)
    state_box: dict[str, Any] = {"oids": [], "promoted_aid": None}

    def run_in_txn() -> ToolResult:
        try:
            avail = self._available_accounts(lease.task_id, cfg.drawer)
        except _PrepError as exc:
            self._payloads.discard(staged)
            return ToolResult(str(exc), ToolResultState.ERROR)
        if account not in avail or self._sync.account_identity(account) != identity:
            self._payloads.discard(staged)
            return ToolResult("邮箱现在用不了。", ToolResultState.ERROR)

        rel_ids = related_tasks(self._conn, lease.task_id)
        ph = ",".join("?" for _ in rel_ids)
        open_row = self._conn.execute(
            f"SELECT id FROM actions WHERE task_id IN ({ph}) AND kind='mail_trash' AND business_sha256=?"
            " AND status IN ('prepared','approved') ORDER BY id DESC LIMIT 1",
            (*rel_ids, b_hash),
        ).fetchone()
        if open_row is not None and self._has_open_card(int(open_row[0])):
            self._payloads.discard(staged)
            txt = builtin.NOTE_PREPARED.format(
                action_id=int(open_row[0]), what="移到垃圾箱"
            )
            return ToolResult(txt)

        aid = self._ledger.prepare_outbound(
            lease.task_id, lease.generation, "mail_trash", account, target, content, args["plan_step"],
            "imap", record_id=record_id,
        )
        cur_action = self._ledger.get(aid)
        if cur_action["status"] == "void":
            self._ledger.reopen(aid)
        elif cur_action["status"] != "prepared":
            aid = self._ledger.prepare_outbound(
                lease.task_id, lease.generation, "mail_trash", account, target, content, args["plan_step"],
                "imap", record_id=f"{record_id}:{len(items)}:{self._clock()}",
            )

        self._payloads.promote(staged, aid)
        state_box["promoted_aid"] = aid
        cid = new_card_id()
        ap_id = self._approvals.open_in_txn(aid, cid)
        prompt = self.render_trash_card(aid)
        drawer_val = cfg.drawer.value if hasattr(cfg.drawer, "value") else str(cfg.drawer)
        _, oid = self._cards.create_in_txn(
            lease.task_id,
            "mail_trash",
            prompt,
            _trash_options(),
            data={"drawer": drawer_val, "action_id": aid, "approval_id": ap_id},
            card_id=cid,
        )
        state_box["oids"] = [oid]
        txt = builtin.NOTE_PREPARED.format(action_id=aid, what="移到垃圾箱")
        return ToolResult(txt)

    def commit() -> list[int]:
        return list(state_box["oids"])

    async def after() -> None:
        if state_box["oids"]:
            await self._cards.push("home.changed", {})

    def discard() -> None:
        self._payloads.discard(staged)
        if state_box["promoted_aid"] is not None:
            self._payloads.drop(state_box["promoted_aid"])

    return ToolOutcome("", run_in_txn=run_in_txn, commit=commit, after=after, discard=discard)


MailOutbound.render_trash_card = _render_trash_card_method
MailOutbound.prepare_trash = _prepare_trash_method


class TrashExecutor(ApprovalExecutor):
    """Executes approved mail_trash actions (tier 3: always asks, moves only to trash folder)."""

    kind = "mail_trash"

    def __init__(
        self,
        conn,
        settings,
        ledger: ActionLedger,
        approvals: ApprovalStore,
        cards,
        notifier,
        mail_tools,
        payloads: Payloads,
        clock=time.time,
    ) -> None:
        super().__init__(conn, settings, ledger, approvals, cards, notifier, letgo=None, clock=clock)
        self._mail_tools = mail_tools
        self._payloads = payloads

    async def _recover_sent(self, action: dict[str, Any]) -> None:
        aid = int(action["id"])
        try:
            content = self._payloads.read(aid)
        except PayloadMissing:
            content = self.ledger.content_of(aid)
        items = list(content.get("items") or ())
        trash = str(content.get("trash") or "")
        checks = await self._mail_tools.check_trash(action["account"], items, trash)
        self._drop_payload(aid)
        receipt = json.dumps({"results": checks}, ensure_ascii=False)
        subjects = {int(it["seq"]): str(it.get("subject") or "") for it in items}
        uncertain = [c for c in checks if c["state"] in ("half", "unknown")]
        if uncertain:
            self.ledger.mark_unknown(aid, receipt)
            subjs = "、".join(f"《{subjects.get(int(c['seq']), '')}》" for c in uncertain)
            await self._notify(
                action["task_id"],
                {"text_key": "mail.trash_unknown", "params": {"n": len(uncertain), "subjects": subjs}},
            )
            return
        done = [c for c in checks if c["state"] == "done"]
        if len(done) == len(checks) and checks:
            self._mail_tools._gone([int(it["seq"]) for it in items])
            self.ledger.mark_ok(aid, receipt)
            await self._notify(
                action["task_id"],
                {"text_key": "mail.trash_done", "params": {"n": len(items), "trash": trash}},
            )
            return
        if done:
            self._mail_tools._gone([int(c["seq"]) for c in done])
        self.ledger.mark_failed(aid, receipt)
        left = len(checks) - len(done)
        await self._notify(
            action["task_id"],
            {
                "text_key": "mail.trash_partial",
                "params": {"done": len(done), "left": left, "why": reason_text("after_data")},
            },
        )

    async def _execute(self, action: dict[str, Any], approval_id: int, pre: Any) -> str:
        aid = int(action["id"])
        task_id = action["task_id"]
        try:
            content = self._payloads.read(aid)
        except PayloadMissing:
            self.ledger.mark_failed(aid, "changed")
            self._drop_payload(aid)
            await self._notify(
                task_id,
                {"text_key": "mail.trash_partial", "params": {"done": 0, "left": 1, "why": reason_text("changed")}},
            )
            return "failed"

        items = list(content.get("items") or ())
        trash = str(content.get("trash") or "")
        results = await self._mail_tools.trash_approved(action["account"], items, trash)
        self._drop_payload(aid)

        subjects = {int(it["seq"]): str(it.get("subject") or "") for it in items}
        uncertain = [r for r in results if r.get("state") in ("half", "unknown") or r.get("why") == "unknown"]
        if uncertain:
            self.ledger.mark_unknown(aid, json.dumps({"results": results}, ensure_ascii=False))
            subjs = "、".join(f"《{subjects.get(int(r['seq']), '')}》" for r in uncertain)
            await self._notify(
                task_id,
                {"text_key": "mail.trash_unknown", "params": {"n": len(uncertain), "subjects": subjs}},
            )
            return "unknown"

        done = [r for r in results if r.get("ok")]
        failed = [r for r in results if not r.get("ok")]
        if not failed:
            self.ledger.mark_ok(aid, json.dumps({"moved": [r["seq"] for r in results]}, ensure_ascii=False))
            await self._notify(
                task_id,
                {"text_key": "mail.trash_done", "params": {"n": len(done), "trash": trash}},
            )
            return "ok"

        self.ledger.mark_failed(aid, json.dumps({"results": results}, ensure_ascii=False))
        why = ", ".join(sorted({reason_text(str(r.get("why") or "mailbox")) for r in failed}))
        await self._notify(
            task_id,
            {"text_key": "mail.trash_partial", "params": {"done": len(done), "left": len(failed), "why": why}},
        )
        return "failed"
