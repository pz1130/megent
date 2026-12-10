"""Learns from what you did with the drafts and files we handed you (Task 26).

Our version is a mail draft we saved or a file we delivered. Your version is the mail you sent from that
draft, or the file you sent back. This module pairs the two and records whether they differ. Turning the
difference into habits is Task 28. A draft with no clear partner never counts as evidence.
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import re
import secrets
import stat
import threading
import time
import unicodedata
from collections import Counter, defaultdict
from collections.abc import Awaitable, Callable
from datetime import datetime, timedelta, timezone
from email.utils import getaddresses
from pathlib import Path

from megent.control.intake import safe_file_name
from megent.db import now_iso, transaction
from megent.distill.parse import ParseFailed, Parsed
from megent.harness.limits import (FILE_LEARN_MAX_ATTEMPTS, FILE_LEARN_RETRY_S, MAIL_BODY_MAX_CHARS,
                                   RETURNED_GRACE_S, SENT_MATCH_DAYS)
from megent.logs import log_event
from megent.mail.imap import norm_mid, parse_message, strip_quoted
from megent.mail.sync import MailSync, mail_accounts

log = logging.getLogger("megent.mail.learn")

_CLOSED = frozenset({"compared", "unchanged", "expired", "superseded", "ambiguous"})
_COPY_CHUNK = 1024 * 1024
_COPY_LOCK = threading.Lock()          # stash and the sweep both take it, so the sweep never removes a copy being kept
_REPLY_PREFIX = re.compile(r"^\s*(?:re|fw|fwd|回复|答复)\s*[:：]\s*", re.IGNORECASE)


def norm_text(text: str) -> str:
    """The form two versions are compared in: quoted lines and the signature dropped, whitespace joined."""
    kept: list[str] = []
    for line in text.splitlines():
        if line == "-- ":                     # signature separator, exact on the raw line: "--" or "-- 下周一…" is text
            break
        kept.append(line)
    return strip_quoted("\n".join(kept))


def _iso(when: datetime) -> str:
    return when.isoformat(timespec="milliseconds").replace("+00:00", "Z")


def _subject_key(subject: str | None) -> str:
    text = subject or ""
    while match := _REPLY_PREFIX.match(text):
        text = text[match.end():]
    return " ".join(text.split()).casefold()


def _addresses(values) -> set[str]:
    return {addr.strip().lower() for _, addr in getaddresses(list(values)) if addr.strip()}


def _same_letter(one: dict, other: dict) -> bool:
    """Two mails answer the same letter: same In-Reply-To, or same subject (without Re:) and a shared recipient."""
    if one["in_reply_to"] and other["in_reply_to"] and norm_mid(one["in_reply_to"]) == norm_mid(other["in_reply_to"]):
        return True
    return (_subject_key(one["subject"]) == _subject_key(other["subject"])
            and bool(_addresses(one["to_addrs"]) & _addresses(other["to_addrs"])))


def _in_window(draft: dict, sent: dict) -> bool:
    created = datetime.fromisoformat(draft["created_at"])
    return created < datetime.fromisoformat(sent["sent_at"]) <= created + timedelta(days=SENT_MATCH_DAYS)


def _same_name(a: str, b: str) -> bool:
    stem_a, ext_a = os.path.splitext(unicodedata.normalize("NFC", a))
    stem_b, ext_b = os.path.splitext(unicodedata.normalize("NFC", b))
    return stem_a == stem_b and ext_a.lower() == ext_b.lower()


def _ext(name: str) -> str:
    return os.path.splitext(unicodedata.normalize("NFC", name))[1].lower()


def _sha_of(path: Path) -> str | None:
    """sha256 of a regular file (not a symlink); None when it is missing or unreadable."""
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except OSError:
        return None
    with os.fdopen(fd, "rb") as f:
        try:
            if not stat.S_ISREG(os.fstat(f.fileno()).st_mode):
                return None
            return hashlib.file_digest(f, "sha256").hexdigest()
        except OSError:
            return None


def _private_dir(path: Path) -> None:
    path.mkdir(mode=0o700, exist_ok=True)
    os.chmod(path, 0o700)


class DraftsOut:
    """Our versions waiting for yours: mail drafts we saved and files we delivered (drafts_out)."""

    def __init__(self, conn, redactor) -> None:
        self.conn = conn
        self.redactor = redactor

    def clean(self, text: str) -> str:
        return self.redactor.redact(text).text

    def mail(self, task_id, drawer, account, message_id, in_reply_to, to, subject, body) -> int:
        mid, reply = norm_mid(message_id), norm_mid(in_reply_to)
        text = self.clean(body[:MAIL_BODY_MAX_CHARS])
        with transaction(self.conn):
            row = self.conn.execute("SELECT id FROM drafts_out WHERE kind='mail' AND account=? AND message_id=?",
                                    (account, mid)).fetchone()
            if row is not None:                # the same saved draft again (a retry after a lost reply): one row
                return row[0]
            cur = self.conn.execute(
                "INSERT INTO drafts_out (kind, task_id, drawer, account, message_id, in_reply_to, to_addrs, subject,"
                " body, fingerprint, status, created_at) VALUES ('mail',?,?,?,?,?,?,?,?,?,'waiting',?)",
                (task_id, str(drawer), account, mid, reply, json.dumps([str(a) for a in to], ensure_ascii=False),
                 subject, text, hashlib.sha256(text.encode()).hexdigest(), now_iso()))
        return cur.lastrowid

    def file(self, task_id, drawer, file_name, fingerprint) -> int:
        cur = self.conn.execute(
            "INSERT INTO drafts_out (kind, task_id, drawer, file_name, fingerprint, body, status, created_at)"
            " VALUES ('file',?,?,?,?,'','waiting',?)",
            (task_id, str(drawer), file_name, fingerprint, now_iso()))
        return cur.lastrowid

    def waiting(self, kind: str) -> list[dict]:
        cur = self.conn.execute("SELECT * FROM drafts_out WHERE kind=? AND status='waiting' ORDER BY id", (kind,))
        columns = [c[0] for c in cur.description]
        rows = [dict(zip(columns, row)) for row in cur.fetchall()]
        for row in rows:
            row["to_addrs"] = json.loads(row["to_addrs"])
        return rows

    def close(self, id: int, status: str, final_ref: str | None = None, final_body: str | None = None,
              body: str | None = None) -> bool:
        """Closes a waiting draft. Returns False when it was not waiting any more.

        "compared" needs both versions: ours (the stored body, or `body`) and yours (`final_body`).
        Every other closing status drops the body, because it is not evidence.
        """
        if status not in _CLOSED:
            raise ValueError(f"not a closing status: {status}")
        with transaction(self.conn):
            row = self.conn.execute("SELECT body, status FROM drafts_out WHERE id=?", (id,)).fetchone()
            if row is None or row[1] != "waiting":
                return False
            if status == "compared":
                ours = self.clean(body) if body is not None else row[0]
                yours = self.clean(final_body) if final_body is not None else ""
                if not ours or not yours:
                    raise ValueError("compared needs both versions of the text")
                kept_body, kept_final = ours, yours
            else:
                kept_body, kept_final = "", None
            cur = self.conn.execute(
                "UPDATE drafts_out SET status=?, final_ref=?, final_body=?, body=?, closed_at=?"
                " WHERE id=? AND status='waiting'",
                (status, final_ref, kept_final, kept_body, now_iso(), id))
        return cur.rowcount == 1


class _Gone(Exception):
    """The sent mail is no longer where the local cache says it is."""


class _Session:
    """One IMAP session shared by the body fetches of one scan. Dropped after any failure."""

    def __init__(self) -> None:
        self.session = None

    async def reset(self) -> None:
        session, self.session = self.session, None
        if session is not None:
            try:
                await session.logout()
            except Exception as exc:
                log_event(log, "mail.learn_logout_failed", error_type=type(exc).__name__)


class MailLearner:
    """Finds the mail you sent from a saved draft and records whether you changed it."""

    def __init__(self, conn, drafts: DraftsOut, sync: MailSync, clock=time.time, on_outcome=None) -> None:
        self.conn = conn
        self.drafts = drafts
        self.sync = sync
        self.clock = clock
        self.on_outcome = on_outcome
        self.evidence = None
        self._lock = asyncio.Lock()

    async def on_sent(self, account: str, seqs: list[int]) -> int:
        """MailSync.on_sent. An empty list means no new sent mail; the per-cycle scan covers that case."""
        if not seqs:
            return 0
        return await self.scan(account)

    async def cycle(self) -> None:
        """Once per MailSync cycle (MailSync.on_cycle): every account is scanned, new mail or not, then expire()."""
        for account in mail_accounts(self.sync.settings):
            try:
                await self.scan(account)
            except Exception as exc:
                log_event(log, "mail.learn_failed", account=account, error_type=type(exc).__name__)
        self.expire()

    async def scan(self, account: str) -> int:
        async with self._lock:
            return await self._scan(account)

    def expire(self) -> int:
        """Waiting drafts older than SENT_MATCH_DAYS: the final version was never seen, so no evidence."""
        cutoff = _iso(datetime.fromtimestamp(self.clock(), timezone.utc) - timedelta(days=SENT_MATCH_DAYS))
        ids = [row[0] for row in self.conn.execute(
            "SELECT id FROM drafts_out WHERE status='waiting' AND created_at < ?", (cutoff,)).fetchall()]
        return sum(self.drafts.close(i, "expired") for i in ids)

    def _waiting(self, account: str, drawer: str) -> list[dict]:
        cur = self.conn.execute(
            "SELECT * FROM drafts_out WHERE kind='mail' AND account=? AND drawer=? AND status='waiting' ORDER BY id",
            (account, drawer),
        )
        columns = [c[0] for c in cur.description]
        rows = [dict(zip(columns, row)) for row in cur.fetchall()]
        for row in rows:
            row["to_addrs"] = json.loads(row["to_addrs"])
        return rows

    def _sent(self, account: str) -> list[dict]:
        cur = self.conn.execute(
            "SELECT m.seq, m.folder, m.uidvalidity, m.uid, m.message_id, m.in_reply_to, m.subject, m.to_addrs,"
            " m.sent_at FROM mail_messages AS m JOIN mail_folders AS f ON f.account=m.account AND f.name=m.folder"
            " WHERE m.account=? AND f.role='sent' AND m.gone=0", (account,))
        held_out = {norm_mid(mid) for (mid,) in self.conn.execute(
            "SELECT message_id FROM exam_items WHERE (status='active' OR void_reason LIKE 'forgotten%')"
            " AND message_id IS NOT NULL UNION ALL"
            " SELECT f.message_id FROM exam_item_files f JOIN exam_items i ON i.id=f.item_id"
            " WHERE (i.status='active' OR i.void_reason LIKE 'forgotten%') AND f.message_id IS NOT NULL"
        )}
        columns = [c[0] for c in cur.description]
        rows = [dict(zip(columns, row)) for row in cur.fetchall() if norm_mid(row[4]) not in held_out]
        for row in rows:
            row["to_addrs"] = json.loads(row["to_addrs"])
        return rows

    async def _fetch(self, account: str, holder: _Session, row: dict) -> tuple[str, bool] | None:
        """(body, has a text/plain part) of that sent mail. None when it cannot be read now (the draft then waits)."""
        try:
            if holder.session is None:
                holder.session = await self.sync.open(account)
            session = holder.session
            if await session.select(row["folder"], readonly=True) != row["uidvalidity"]:
                raise _Gone()
            raw = (await session.fetch_raw([row["uid"]])).get(row["uid"])
            if raw is None:
                raise _Gone()
            header = parse_message(row["uid"], raw)
            if row["message_id"] and header.message_id != row["message_id"]:
                raise _Gone()
            return header.body_text.strip(), header.body_plain
        except Exception as exc:
            log_event(log, "mail.learn_fetch_failed", seq=row["seq"], error_type=type(exc).__name__)
            await holder.reset()
            return None

    def _judge(self, draft: dict, sent: dict, read: tuple[str, bool]) -> bool:
        text, plain = read
        ref = str(sent["seq"])
        if not plain:
            # An HTML-only reply flattens to one line, so its quoted history cannot be cut from it. The mail is the
            # final version but cannot be read as text: no evidence. Closing the draft also claims this mail.
            return self.drafts.close(draft["id"], "expired", final_ref=ref)
        ours = norm_text(draft["body"])
        yours = norm_text(self.drafts.clean(text))
        if not ours or not yours:               # nothing to compare: no evidence, the draft keeps waiting
            return False
        if ours == yours:
            return self.drafts.close(draft["id"], "unchanged", final_ref=ref)
        return self.drafts.close(draft["id"], "compared", final_ref=ref, final_body=text)

    async def _scan(self, account: str) -> int:
        fields = mail_accounts(self.sync.settings).get(account)
        if fields is None or not self.sync.cache_matches(account) or self.sync.settings.get("system.quarantine"):
            return 0
        drafts = self._waiting(account, fields["drawer"])
        if not drafts:
            return 0
        claimed = {ref for (ref,) in self.conn.execute("SELECT final_ref FROM drafts_out WHERE final_ref IS NOT NULL")}
        sent = [m for m in self._sent(account) if str(m["seq"]) not in claimed]
        by_mid: dict[str, dict] = {}
        for m in sent:
            if m["message_id"]:
                by_mid.setdefault(m["message_id"], m)
        # Round 1: the sent mail carries the Message-ID of one of our drafts, so it is the version you sent.
        exact: list[tuple[dict, dict]] = []
        taken: set[int] = set()
        for d in drafts:
            m = by_mid.get(norm_mid(d["message_id"]) or "")
            if m is not None and m["seq"] not in taken:
                exact.append((d, m))
                taken.add(m["seq"])
        exact_ids = {d["id"] for d, _ in exact}
        holder = _Session()
        try:
            won: list[tuple[dict, dict, tuple[str, bool]]] = []
            superseded: dict[int, dict] = {}
            for d, m in exact:
                read = await self._fetch(account, holder, m)
                if read is None:                 # not readable now: this draft waits, and it claims nothing
                    continue
                won.append((d, m, read))
                for other in drafts:             # earlier versions of the same letter in the same task
                    if other["id"] not in exact_ids and other["task_id"] == d["task_id"] and _same_letter(other, d):
                        superseded[other["id"]] = other
            # Round 2: the drafts without an exact match, against the sent mail nobody has claimed.
            rest = [d for d in drafts if d["id"] not in exact_ids and d["id"] not in superseded]
            pool = [m for m in sent if m["seq"] not in taken]
            options = {d["id"]: [m for m in pool if _in_window(d, m) and _same_letter(d, m)] for d in rest}
            contested = Counter(m["seq"] for d in rest for m in options[d["id"]])
            pairs: list[tuple[dict, dict]] = []
            ambiguous: list[dict] = []
            for d in rest:
                found = options[d["id"]]
                if not found:
                    continue
                if len(found) > 1 or any(contested[m["seq"]] > 1 for m in found):
                    ambiguous.append(d)
                else:
                    pairs.append((d, found[0]))
            for d, m in pairs:
                read = await self._fetch(account, holder, m)
                if read is not None:
                    won.append((d, m, read))
        finally:
            await holder.reset()
        closed = 0
        outcomes: list[tuple[str, bool, str]] = []
        diffs: list[tuple[dict, str]] = []
        with transaction(self.conn):
            if (fields != mail_accounts(self.sync.settings).get(account) or not self.sync.cache_matches(account)
                    or self.sync.settings.get("system.quarantine")):
                return 0
            # A sync or a held-out exam selection may have changed while the bodies were being fetched.
            if {m["seq"] for m in sent} != {m["seq"] for m in self._sent(account) if str(m["seq"]) not in claimed}:
                return 0
            for d in superseded.values():
                self.drafts.close(d["id"], "superseded")
            for d in ambiguous:
                self.drafts.close(d["id"], "ambiguous")
            for d, m, read in won:
                did_close = self._judge(d, m, read)
                closed += did_close
                if did_close:
                    row_st = self.conn.execute(
                        "SELECT status, COALESCE(final_body, '') FROM drafts_out WHERE id=?", (d["id"],)
                    ).fetchone()
                    if row_st is not None and row_st[0] in ("unchanged", "compared"):
                        if row_st[0] == "compared":
                            diffs.append((d, row_st[1]))
                        if d.get("task_id"):
                            outcomes.append((d["task_id"], row_st[0] == "unchanged", (d.get("body") or "")[:80]))
        if self.evidence is not None:
            for d, final_text in diffs:
                try:
                    self.evidence.add(
                        d["drawer"],
                        "draft_diff",
                        f"draft:{d['id']}",
                        {"task_id": d.get("task_id"), "ours": (d.get("body") or "")[:600], "final": final_text[:600]},
                    )
                except Exception as exc:
                    log_event(log, "evidence.hook_failed", hook="draft_diff", error_type=type(exc).__name__)
        if self.on_outcome is not None:
            for tid, clean, excerpt in outcomes:
                try:
                    res = self.on_outcome(tid, clean, excerpt)
                    if asyncio.iscoroutine(res) or hasattr(res, "__await__"):
                        await res
                except Exception as exc:
                    log_event(log, "mail.letgo_signal_failed", task_id=tid, error_type=type(exc).__name__)
        return closed


def _pair(drafts: list[dict], files: list[dict]) -> tuple[list[tuple[dict, dict]], list[dict], list[dict]]:
    """Pairs our drafts with the files you sent back; one file pairs with at most one draft.

    Returns (pairs, superseded drafts, ambiguous drafts).
    """
    pairs: list[tuple[dict, dict]] = []
    superseded: list[dict] = []
    left_drafts, left_files = list(drafts), list(files)
    for f in files:                                   # 1. same name: the newest draft claims the file
        same = [d for d in left_drafts if _same_name(d["file_name"], f["orig"])]
        if not same:
            continue
        newest = max(same, key=lambda d: d["id"])
        pairs.append((newest, f))
        superseded.extend(d for d in same if d is not newest)
        left_drafts = [d for d in left_drafts if d not in same]
        left_files.remove(f)
    ambiguous: list[dict] = []                        # 2. one-to-one per extension, for what is left
    by_ext_drafts: dict[str, list[dict]] = defaultdict(list)
    by_ext_files: dict[str, list[dict]] = defaultdict(list)
    for d in left_drafts:
        by_ext_drafts[_ext(d["file_name"])].append(d)
    for f in left_files:
        by_ext_files[_ext(f["orig"])].append(f)
    for ext, ds in by_ext_drafts.items():
        fs = by_ext_files.get(ext)
        if not fs:                                    # no file of that kind came back: these keep waiting
            continue
        if len(ds) == 1 and len(fs) == 1:
            pairs.append((ds[0], fs[0]))
        else:
            ambiguous.extend(ds)
    return pairs, superseded, ambiguous


class _Unparsed(Exception):
    """Parsing one side failed (the parse sandbox is unavailable, or the file cannot be read)."""


class FileLearner:
    """Finds the files you sent back, pairs them with the versions we delivered, and records whether you changed them."""

    def __init__(self, conn, drafts: DraftsOut, paths, parse_one: Callable[[Path], Awaitable[Parsed | ParseFailed]],
                 clock=time.time) -> None:
        self.conn = conn
        self.drafts = drafts
        self.paths = paths
        self.parse_one = parse_one
        self.clock = clock
        self._lock = asyncio.Lock()

    def _returned(self, sha: str, name: str) -> Path:
        return Path(self.paths.returned_root) / sha[:2] / sha / safe_file_name(name)

    def stash(self, src: Path, name: str) -> str:
        """Keeps a read-only copy of a file you sent, as it is now. Returns its sha256."""
        root = Path(self.paths.returned_root)
        _private_dir(root)
        tmp = root / f".incoming-{secrets.token_hex(8)}"
        digest = hashlib.sha256()
        try:
            sfd = os.open(src, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
            try:
                if not stat.S_ISREG(os.fstat(sfd).st_mode):
                    raise OSError("not a regular file")
                with os.fdopen(os.open(tmp, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600), "wb") as out:
                    while chunk := os.read(sfd, _COPY_CHUNK):
                        digest.update(chunk)
                        out.write(chunk)
                    out.flush()
                    os.fsync(out.fileno())
            finally:
                os.close(sfd)
            sha = digest.hexdigest()
            final = self._returned(sha, name)
            with _COPY_LOCK:                         # the sweep takes this lock too, so it cannot remove the copy
                if final.exists():                   # the same bytes under the same name are already kept
                    tmp.unlink(missing_ok=True)
                    os.utime(final)                  # its age starts again, so no prune takes it before enqueue
                else:
                    _private_dir(final.parent.parent)
                    _private_dir(final.parent)
                    os.chmod(tmp, 0o400)
                    os.replace(tmp, final)
            return sha
        except BaseException:
            tmp.unlink(missing_ok=True)
            raise

    def enqueue(self, followed_task: str, new_task: str, files: list[tuple[str, str, str]]) -> int:
        """Queues the files you sent for comparison. Call it inside the caller's transaction. Returns the batch."""
        with transaction(self.conn):
            batch = self.conn.execute("SELECT coalesce(max(batch), 0) + 1 FROM file_returns").fetchone()[0]
            now = now_iso()
            self.conn.executemany(
                "INSERT INTO file_returns (batch, followed_task, new_task, orig_name, landed_name, sha256, status,"
                " attempts, created_at) VALUES (?,?,?,?,?,?,'pending',0,?)",
                [(batch, followed_task, new_task, orig, landed, sha, now) for orig, landed, sha in files])
        return batch

    async def run_pending(self) -> int:
        """Runs every pending batch, one at a time. Returns how many drafts were closed as compared or unchanged."""
        if self._lock.locked():
            return 0
        async with self._lock:
            closed = 0
            batches = [row[0] for row in self.conn.execute(
                "SELECT DISTINCT batch FROM file_returns WHERE status='pending' ORDER BY batch").fetchall()]
            for batch in batches:
                closed += await self._run_batch(batch)
            return closed

    async def run_forever(self) -> None:
        while True:
            try:
                await self.run_pending()
                self.prune_returned()
            except Exception as exc:
                log_event(log, "mail.file_learn_failed", error_type=type(exc).__name__)
            await asyncio.sleep(FILE_LEARN_RETRY_S)

    def prune_returned(self) -> int:
        """Removes finished rows older than SENT_MATCH_DAYS, then the copies no row refers to. Returns files removed."""
        now = self.clock()
        cutoff = _iso(datetime.fromtimestamp(now, timezone.utc) - timedelta(days=SENT_MATCH_DAYS))
        with transaction(self.conn):
            self.conn.execute("DELETE FROM file_returns WHERE status IN ('done', 'failed')"
                              " AND coalesce(done_at, created_at) < ?", (cutoff,))
        return _sweep(self.conn, Path(self.paths.returned_root), now)

    def _ours_path(self, followed: str, draft: dict) -> Path | None:
        entries = [entry for (raw,) in self.conn.execute("SELECT files FROM deliveries WHERE task_id=?", (followed,))
                   for entry in json.loads(raw)]
        same = [e for e in entries if e.get("fingerprint") == draft["fingerprint"]
                and os.path.basename(e.get("path") or "") == draft["file_name"]]
        for entry in same:
            if entry.get("stored"):                  # the copy kept at delivery (Task 9): later work cannot change it
                path = Path(entry["stored"])
                return path if _sha_of(path) == draft["fingerprint"] else None
        # Deliveries from before the copies were kept: the file in the task's work directory.
        rel = same[0]["path"] if same else draft["file_name"]
        path = Path(self.paths.tasks_root) / followed / "work" / rel
        return path if _sha_of(path) == draft["fingerprint"] else None

    async def _text(self, path: Path) -> str:
        try:
            parsed = await self.parse_one(path)
        except Exception as exc:
            raise _Unparsed(type(exc).__name__) from None
        if not isinstance(parsed, Parsed):
            raise _Unparsed(type(parsed).__name__)
        return "\n".join(seg.text for seg in parsed.segments if seg.role == "body")[:MAIL_BODY_MAX_CHARS]

    def _finish(self, ids: list[int], status: str) -> None:
        with transaction(self.conn):
            self.conn.executemany("UPDATE file_returns SET status=?, done_at=? WHERE id=?",
                                  [(status, now_iso(), i) for i in ids])

    def _fail_attempt(self, batch: int, rows: list[tuple], reason: str) -> None:
        with transaction(self.conn):
            for row in rows:
                attempts = row[6] + 1
                status = "failed" if attempts >= FILE_LEARN_MAX_ATTEMPTS else "pending"
                self.conn.execute("UPDATE file_returns SET attempts=?, status=?, done_at=? WHERE id=?",
                                  (attempts, status, now_iso() if status == "failed" else None, row[0]))
        log_event(log, "mail.file_learn_retry", batch=batch, error_type=reason)

    async def _run_batch(self, batch: int) -> int:
        rows = self.conn.execute(
            "SELECT id, followed_task, new_task, orig_name, landed_name, sha256, attempts FROM file_returns"
            " WHERE batch=? AND status='pending' ORDER BY id", (batch,)).fetchall()
        if not rows:
            return 0
        followed = rows[0][1]
        files = [{"id": r[0], "new": r[2], "orig": r[3], "landed": r[4], "sha": r[5]} for r in rows]
        # Your version: the copy kept when you sent it must still have the recorded hash.
        if any(_sha_of(self._returned(f["sha"], f["orig"])) != f["sha"] for f in files):
            self._finish([f["id"] for f in files], "failed")
            return 0
        drafts = [dict(zip(("id", "file_name", "fingerprint"), r)) for r in self.conn.execute(
            "SELECT id, file_name, fingerprint FROM drafts_out WHERE kind='file' AND status='waiting' AND task_id=?"
            " ORDER BY id", (followed,)).fetchall()]
        pairs, superseded, ambiguous = _pair(drafts, files)
        compared: list[tuple[dict, dict, str, str]] = []
        try:  # parsing runs outside the transaction; a failure leaves the whole batch pending
            for draft, f in pairs:
                ours_path = self._ours_path(followed, draft)
                if ours_path is None:                # our version changed or is gone: this draft waits for expire
                    continue
                ours = await self._text(ours_path)
                yours = await self._text(self._returned(f["sha"], f["orig"]))
                if not norm_text(self.drafts.clean(ours)) or not norm_text(self.drafts.clean(yours)):
                    continue
                compared.append((draft, f, ours, yours))
        except _Unparsed as exc:
            self._fail_attempt(batch, rows, str(exc))
            return 0
        closed = 0
        with transaction(self.conn):                  # the results and the batch's "done" commit together
            pending = self.conn.execute("SELECT count(*) FROM file_returns WHERE batch=? AND status='pending'",
                                        (batch,)).fetchone()[0]
            if pending != len(files):                 # forgotten while it was being read: write nothing
                return 0
            for draft in superseded:
                self.drafts.close(draft["id"], "superseded")
            for draft in ambiguous:
                self.drafts.close(draft["id"], "ambiguous")
            for draft, f, ours, yours in compared:
                ref = f"{f['new']}:{f['landed']}"
                if norm_text(self.drafts.clean(ours)) == norm_text(self.drafts.clean(yours)):
                    closed += self.drafts.close(draft["id"], "unchanged", final_ref=ref)
                else:
                    closed += self.drafts.close(draft["id"], "compared", final_ref=ref, final_body=yours, body=ours)
            self.conn.executemany("UPDATE file_returns SET status='done', done_at=? WHERE id=?",
                                  [(now_iso(), f["id"]) for f in files])
        return closed


def _sweep(conn, root: Path, now: float) -> int:
    """Deletes copies that no row refers to, once they are older than RETURNED_GRACE_S. Returns files removed."""
    if not root.is_dir():
        return 0
    referenced = {(sha, safe_file_name(orig)) for sha, orig in conn.execute("SELECT sha256, orig_name FROM file_returns")}
    removed = 0
    for shard in root.iterdir():
        if not shard.is_dir() or shard.is_symlink():
            continue
        for bucket in shard.iterdir():
            if not bucket.is_dir() or bucket.is_symlink():
                continue
            for copy in bucket.iterdir():
                with _COPY_LOCK:                     # checked and removed under the lock that stash holds while keeping
                    if (bucket.name, copy.name) not in referenced and now - copy.lstat().st_mtime >= RETURNED_GRACE_S:
                        copy.unlink(missing_ok=True)
                        removed += 1
            with _COPY_LOCK:
                if now - bucket.lstat().st_mtime >= RETURNED_GRACE_S:
                    try:
                        bucket.rmdir()              # only succeeds when it is empty
                    except OSError:
                        pass
    for tmp in root.glob(".incoming-*"):            # left behind by a copy that never finished
        if now - tmp.lstat().st_mtime >= RETURNED_GRACE_S:
            tmp.unlink(missing_ok=True)
            removed += 1
    return removed


def drop_learning_for_tasks(conn, paths, task_ids: list[str]) -> None:
    """Forgetting a task's conversation: its drafts and its returned-file comparisons go, and so do copies nothing refers to."""
    from megent.habits.observe import drop_for_drafts

    for task_id in task_ids:
        copies = conn.execute("SELECT sha256, orig_name FROM file_returns WHERE followed_task=? OR new_task=?",
                              (task_id, task_id)).fetchall()
        conn.execute("DELETE FROM file_returns WHERE followed_task=? OR new_task=?", (task_id, task_id))
        # The earlier draft that a returned file was compared with still holds the text you sent back. Clear it, and
        # close the row without evidence: Task 28 reads compared rows and would otherwise get an empty final body.
        prefix = f"{task_id}:"
        draft_ids = [draft_id for (draft_id,) in conn.execute(
            "SELECT id FROM drafts_out WHERE task_id=? OR substr(final_ref, 1, ?) = ?",
            (task_id, len(prefix), prefix),
        )]
        drop_for_drafts(conn, draft_ids)
        conn.execute("UPDATE drafts_out SET status='expired', final_ref=NULL, final_body=NULL, body='',"
                     " closed_at=coalesce(closed_at, ?) WHERE final_ref IS NOT NULL AND substr(final_ref, 1, ?) = ?",
                     (now_iso(), len(prefix), prefix))
        conn.execute("DELETE FROM drafts_out WHERE task_id=?", (task_id,))
        if paths is None:
            continue
        for sha, orig in copies:
            still = {safe_file_name(name) for (name,) in conn.execute(
                "SELECT orig_name FROM file_returns WHERE sha256=?", (sha,))}
            if safe_file_name(orig) in still:
                continue
            bucket = Path(paths.returned_root) / sha[:2] / sha
            (bucket / safe_file_name(orig)).unlink(missing_ok=True)
            try:
                bucket.rmdir()
            except OSError:
                pass
