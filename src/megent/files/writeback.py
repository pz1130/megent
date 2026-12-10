"""Approve-gated writeback from task workdir to the user's editable local folders with snapshot undo."""
from __future__ import annotations

import difflib
import hashlib
import json
import logging
import os
import posixpath
import time
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Any

from agentscope.message import ToolResultState

from megent.cards import CardOption, new_card_id
from megent.db import now_iso, transaction
from megent.harness.actions import ActionLedger, business_sha256
from megent.harness.approvals import ApprovalStore
from megent.harness.executor_base import ApprovalExecutor, reason_text
from megent.harness.limits import FILE_HELPER_MAX_BYTES
from megent.harness.payloads import PayloadMissing, Payloads
from megent.hostrun.backend import SandboxUnavailable
from megent.hostrun.nofollow import FileTooLargeError, nofollow_read, nofollow_remove, nofollow_write
from megent.i18n import t
from megent.mail.outbound import related_tasks
from megent.paths import Paths
from megent.prompts import builtin
from megent.tasks.store import TaskStore
from megent.tools.service_tools import ToolOutcome, ToolResult

log = logging.getLogger("megent.files.writeback")

WRITEBACK_TOTAL_MAX_BYTES = 50 * 1024 * 1024
_DIFF_MAX_LINES = 40


class _WritePrepError(Exception):
    pass


def _writeback_options() -> list[CardOption]:
    return [
        CardOption("approve", label_key="approval.option.run"),
        CardOption("edit", label_key="approval.option.edit"),
        CardOption("decline", label_key="approval.option.decline"),
    ]


def _human_size(n: int) -> str:
    if n < 1024:
        return f"{n} B"
    if n < 1024 * 1024:
        return f"{n / 1024:.1f} KB"
    return f"{n / (1024 * 1024):.1f} MB"


def _decode_utf8(data: bytes) -> str | None:
    if b"\x00" in data:
        return None
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError:
        return None


def _build_diff_detail(before: bytes | None, after: bytes) -> str:
    after_txt = _decode_utf8(after)
    if before is None:
        if after_txt is not None:
            lines = [f"+{ln}" for ln in after_txt.splitlines()[:_DIFF_MAX_LINES]]
            if len(after_txt.splitlines()) > _DIFF_MAX_LINES:
                lines.append("...")
            return "\n".join(lines) if lines else "(空文件)"
        return f"二进制文件，新建 {_human_size(len(after))}"

    before_txt = _decode_utf8(before)
    if before_txt is not None and after_txt is not None:
        diff = list(
            difflib.unified_diff(
                before_txt.splitlines(),
                after_txt.splitlines(),
                fromfile="改前",
                tofile="改后",
                lineterm="",
                n=3,
            )
        )
        if len(diff) > _DIFF_MAX_LINES:
            diff = [*diff[:_DIFF_MAX_LINES], "..."]
        return "\n".join(diff)
    return f"二进制文件，改前 {_human_size(len(before))}，改后 {_human_size(len(after))}"


def _resolve_writable_folder(settings, drawer_val: str, to_path: str) -> tuple[Path, str]:
    """Match absolute target `to_path` to the longest writable folder prefix for `drawer_val`."""
    if not to_path or "\\" in to_path or not to_path.startswith("/"):
        raise _WritePrepError(f"{to_path} 不在用户允许改的文件夹里。")
    p_raw = PurePosixPath(to_path)
    if any(part == ".." for part in p_raw.parts):
        raise _WritePrepError(f"{to_path} 不在用户允许改的文件夹里。")
    to_norm = posixpath.normpath(to_path)

    best_root: Path | None = None
    best_rel: str = ""
    best_len = -1
    home_dir = Path.home()
    for entry in settings.get("files.folders") or ():
        if entry.get("drawer") != drawer_val or entry.get("access") != "write":
            continue
        raw_cfg = str(entry.get("path") or "")
        if not raw_cfg:
            continue
        if raw_cfg == "~":
            expanded = str(home_dir)
        elif raw_cfg.startswith("~/"):
            expanded = posixpath.join(str(home_dir), raw_cfg[2:])
        else:
            expanded = raw_cfg
        cand_norms = [posixpath.normpath(expanded)]
        resolved_cfg = posixpath.normpath(str(Path(expanded).resolve(strict=False)))
        if resolved_cfg not in cand_norms:
            cand_norms.append(resolved_cfg)
        for root_str in cand_norms:
            prefix = root_str.rstrip("/") + "/"
            if to_norm.startswith(prefix):
                rel = to_norm[len(prefix):]
                if rel and len(root_str) > best_len:
                    best_len = len(root_str)
                    best_root = Path(root_str)
                    best_rel = rel

    if best_root is None or not best_rel or any(seg in ("", ".", "..") for seg in best_rel.split("/")):
        raise _WritePrepError(f"{to_path} 不在用户允许改的文件夹里。")
    return best_root, best_rel


def _render_file_card_prompt(content: dict[str, Any]) -> dict[str, Any]:
    blocks: list[str] = []
    for it in content.get("items") or ():
        kind_word = "新建" if it.get("before_sha256") is None else "覆盖"
        header = f"{it['to']}（{kind_word}，{_human_size(int(it['size']))}）"
        detail = str(it.get("diff") or "")
        blocks.append(f"{header}\n{detail}" if detail else header)
    return {
        "text_key": "approval.card.file",
        "params": {"items": "\n\n".join(blocks), "reason": str(content.get("reason") or "")},
    }


@dataclass
class WritebackContext:
    conn: Any
    settings: Any
    ledger: ActionLedger
    approvals: ApprovalStore
    cards: Any
    notifier: Any
    payloads: Payloads
    sandbox_for: Any
    paths: Paths
    clock: Any = time.time


async def prepare_write(ctx: WritebackContext, lease, cfg, args: dict[str, Any], record_id: int | None) -> ToolOutcome:
    """Prepare a file_write outbound action and open its approval card bound to current target hashes."""
    drawer_val = cfg.drawer.value if hasattr(cfg.drawer, "value") else str(cfg.drawer)
    tasks = TaskStore(ctx.conn)
    if ctx.settings.get("system.quarantine") or tasks.get(lease.task_id).drawer != cfg.drawer:
        return ToolOutcome("写回现在用不了。", ToolResultState.ERROR)

    sb = ctx.sandbox_for(lease.task_id)
    if sb is None:
        return ToolOutcome("沙箱不可用，读不到产出文件。", ToolResultState.ERROR)

    raw_items = list(args["items"])
    seen_tos: set[str] = set()
    total_bytes = 0
    prepared_pairs: list[tuple[dict[str, Any], bytes]] = []

    try:
        for pair in raw_items:
            from_rel = str(pair["from"])
            to_abs = str(pair["to"])
            fp = PurePosixPath(from_rel)
            if not from_rel or "\\" in from_rel or fp.is_absolute() or any(seg in ("", ".", "..") for seg in fp.parts):
                raise _WritePrepError(f"源文件只能在工作目录里：{from_rel}")
            to_norm = posixpath.normpath(to_abs)
            if to_norm in seen_tos:
                raise _WritePrepError(f"同一个目标文件写了两次：{to_abs}")
            seen_tos.add(to_norm)

            root, rel = _resolve_writable_folder(ctx.settings, drawer_val, to_abs)
            try:
                new_bytes = await sb.backend.read_file(from_rel)
            except (FileNotFoundError, PermissionError, OSError, ValueError, SandboxUnavailable):
                raise _WritePrepError(f"工作目录里找不到 {from_rel}。") from None

            if len(new_bytes) > FILE_HELPER_MAX_BYTES:
                raise _WritePrepError(f"{from_rel} 超过单个文件大小上限。")
            total_bytes += len(new_bytes)
            if total_bytes > WRITEBACK_TOTAL_MAX_BYTES:
                raise _WritePrepError("一次写回的文件加起来超过 50 MiB 了。")

            try:
                before_bytes = nofollow_read(root, rel, FILE_HELPER_MAX_BYTES)
            except FileTooLargeError:
                raise _WritePrepError(f"{to_abs} 原文件太大，没法对比写回。") from None
            except PermissionError:
                raise _WritePrepError(f"{to_abs} 路径里有符号链接，不跟随。") from None
            except (IsADirectoryError, OSError):
                raise _WritePrepError(f"{to_abs} 读不了。") from None

            before_sha = hashlib.sha256(before_bytes).hexdigest() if before_bytes is not None else None
            new_sha = hashlib.sha256(new_bytes).hexdigest()
            if before_sha == new_sha:
                continue

            item = {
                "from": from_rel,
                "to": to_norm,
                "root": str(root),
                "rel": rel,
                "size": len(new_bytes),
                "sha256": new_sha,
                "before_sha256": before_sha,
                "diff": _build_diff_detail(before_bytes, new_bytes),
            }
            prepared_pairs.append((item, new_bytes))
    except _WritePrepError as exc:
        return ToolOutcome(str(exc), ToolResultState.ERROR)

    if not prepared_pairs:
        return ToolOutcome("这些文件和用户那边的一模一样，不用写。")

    prepared_pairs.sort(key=lambda pair: pair[0]["to"])
    items = [pair[0] for pair in prepared_pairs]
    files_bytes = {str(idx): pair[1] for idx, pair in enumerate(prepared_pairs)}
    content = {"items": items, "reason": args["reason"]}
    b_hash = business_sha256("file_write", content)
    target = {"items": [{"from": it["from"], "to": it["to"]} for it in items]}
    replaces_id = args.get("replaces")

    staged = ctx.payloads.stage(content, files_bytes)
    state_box: dict[str, Any] = {"oids": [], "voided_cids": [], "promoted_aid": None}

    def run_in_txn() -> ToolResult:
        if ctx.settings.get("system.quarantine") or tasks.get(lease.task_id).drawer != cfg.drawer:
            ctx.payloads.discard(staged)
            return ToolResult("写回现在用不了。", ToolResultState.ERROR)
        for it in items:
            try:
                _resolve_writable_folder(ctx.settings, drawer_val, it["to"])
            except _WritePrepError as exc:
                ctx.payloads.discard(staged)
                return ToolResult(str(exc), ToolResultState.ERROR)

        rel_ids = related_tasks(ctx.conn, lease.task_id)
        rel_ph = ",".join("?" for _ in rel_ids)
        if replaces_id is not None:
            row = ctx.conn.execute("SELECT id, task_id, kind, status FROM actions WHERE id=?", (replaces_id,)).fetchone()
            if row is None or row[1] not in rel_ids or row[2] != "file_write" or row[3] not in ("prepared", "approved"):
                ctx.payloads.discard(staged)
                return ToolResult(f"找不到要替换的写回动作 #{replaces_id}。", ToolResultState.ERROR)

        existing = ctx.conn.execute(
            f"SELECT id FROM actions WHERE task_id IN ({rel_ph}) AND kind='file_write' AND business_sha256=?"
            " AND status IN ('prepared', 'approved') ORDER BY id DESC LIMIT 1",
            (*rel_ids, b_hash),
        ).fetchone()
        if existing is not None:
            ex_id = int(existing[0])
            open_c = ctx.conn.execute(
                "SELECT 1 FROM approvals ap JOIN cards c ON c.id=ap.card_id"
                " WHERE ap.action_id=? AND ap.status IN ('pending','approved') AND c.status='open' LIMIT 1",
                (ex_id,),
            ).fetchone()
            if open_c is not None:
                ctx.payloads.discard(staged)
                txt = builtin.NOTE_PREPARED.format(action_id=ex_id, what="写回")
                return ToolResult(txt)

        aid = ctx.ledger.prepare_outbound(
            lease.task_id, lease.generation, "file_write", drawer_val, target, content, args["plan_step"],
            "fs", record_id=record_id,
        )
        ctx.payloads.promote(staged, aid)
        state_box["promoted_aid"] = aid

        if replaces_id is not None and replaces_id != aid:
            voided_cids: list[str] = []
            ap_rows = ctx.conn.execute(
                "SELECT id FROM approvals WHERE action_id=? AND status IN ('pending','approved')",
                (replaces_id,),
            ).fetchall()
            for (old_apid,) in ap_rows:
                voided_cids.extend(ctx.approvals.void_in_txn(int(old_apid), "superseded"))
            ctx.ledger.mark_void(replaces_id, "superseded")
            ctx.payloads.drop(replaces_id)
            if voided_cids:
                state_box["voided_cids"] = ctx.cards.void_ids_in_txn(voided_cids)

        cid = new_card_id()
        ap_id = ctx.approvals.open_in_txn(aid, cid)
        prompt = _render_file_card_prompt(content)
        _, oid = ctx.cards.create_in_txn(
            lease.task_id,
            "file_write",
            prompt,
            _writeback_options(),
            data={"drawer": drawer_val, "action_id": aid, "approval_id": ap_id},
            card_id=cid,
        )
        state_box["oids"] = [oid]
        txt = builtin.NOTE_PREPARED.format(action_id=aid, what="写回")
        return ToolResult(txt)

    def commit() -> list[int]:
        return list(state_box["oids"])

    async def after() -> None:
        if state_box["voided_cids"]:
            await ctx.cards.announce_void(state_box["voided_cids"])
        if state_box["oids"] or state_box["voided_cids"]:
            await ctx.cards.push("home.changed", {})

    def discard() -> None:
        ctx.payloads.discard(staged)
        if state_box["promoted_aid"] is not None:
            ctx.payloads.drop(state_box["promoted_aid"])

    return ToolOutcome("", run_in_txn=run_in_txn, commit=commit, after=after, discard=discard)


class FileWriteExecutor(ApprovalExecutor):
    """Executes approved file_write actions after verifying target versions, writing snapshots for undo."""

    kind = "file_write"

    def __init__(
        self,
        conn,
        settings,
        ledger: ActionLedger,
        approvals: ApprovalStore,
        cards,
        notifier,
        payloads: Payloads,
        paths: Paths,
        clock=time.time,
    ) -> None:
        super().__init__(conn, settings, ledger, approvals, cards, notifier, letgo=None, clock=clock)
        self._payloads = payloads
        self._paths = paths
        self._tasks = TaskStore(conn)

    def _drawer_for(self, action: dict[str, Any]) -> str:
        try:
            return self._tasks.get(action["task_id"]).drawer.value
        except Exception:
            return str(action["account"])

    async def _recover_sent(self, action: dict[str, Any]) -> None:
        aid = int(action["id"])
        try:
            content = self._payloads.read(aid)
        except PayloadMissing:
            content = self.ledger.content_of(aid)
        items = list(content.get("items") or ())
        states: list[str] = []
        for it in items:
            try:
                cur = nofollow_read(Path(it["root"]), it["rel"], FILE_HELPER_MAX_BYTES)
                cur_sha = hashlib.sha256(cur).hexdigest() if cur is not None else None
            except (PermissionError, OSError):
                states.append("unknown")
                continue
            if cur_sha == it.get("sha256"):
                states.append("written")
            elif cur_sha == it.get("before_sha256"):
                states.append("unwritten")
            else:
                states.append("unknown")

        if states and all(s == "written" for s in states):
            self.ledger.mark_ok(aid, json.dumps({"written": [it["to"] for it in items]}, ensure_ascii=False))
            self._drop_payload(aid)
            await self._notify(
                action["task_id"],
                {
                    "text_key": "file.write_done",
                    "params": {
                        "n": len(items),
                        "names": ", ".join(Path(it["to"]).name for it in items),
                        "id": aid,
                    },
                },
            )
            return
        if states and all(s == "unwritten" for s in states):
            with transaction(self.conn):
                self.conn.execute(
                    "UPDATE actions SET status='approved', receipt=NULL, sent_at=NULL, updated_at=?"
                    " WHERE id=? AND status='sent'",
                    (now_iso(), aid),
                )
                self.conn.execute(
                    "UPDATE approvals SET status='approved' WHERE action_id=? AND status='used'",
                    (aid,),
                )
            return
        self.ledger.mark_unknown(aid, json.dumps({"states": states}, ensure_ascii=False))
        self._drop_payload(aid)
        await self._notify(
            action["task_id"],
            {
                "text_key": "file.write_partial",
                "params": {
                    "ok": sum(1 for s in states if s == "written"),
                    "failed": sum(1 for s in states if s != "written"),
                    "names": ", ".join(Path(it["to"]).name for it in items),
                },
            },
        )

    async def _reissue_changed(
        self,
        action: dict[str, Any],
        content: dict[str, Any],
        new_datas: list[bytes],
        drawer_val: str,
        changed_to: str,
    ) -> None:
        aid = int(action["id"])
        items = list(content.get("items") or ())
        rebuilt: list[tuple[dict[str, Any], bytes]] = []
        for it, raw_data in zip(items, new_datas, strict=True):
            try:
                root, rel = _resolve_writable_folder(self.settings, drawer_val, it["to"])
                cur = nofollow_read(root, rel, FILE_HELPER_MAX_BYTES)
            except (_WritePrepError, PermissionError, OSError):
                continue
            cur_sha = hashlib.sha256(cur).hexdigest() if cur is not None else None
            new_sha = hashlib.sha256(raw_data).hexdigest()
            if cur_sha == new_sha:
                continue
            rebuilt.append((
                {
                    **it,
                    "root": str(root),
                    "rel": rel,
                    "before_sha256": cur_sha,
                    "sha256": new_sha,
                    "size": len(raw_data),
                    "diff": _build_diff_detail(cur, raw_data),
                },
                raw_data,
            ))

        if rebuilt:
            rebuilt.sort(key=lambda pair: pair[0]["to"])
            new_items = [pair[0] for pair in rebuilt]
            new_files = {str(idx): pair[1] for idx, pair in enumerate(rebuilt)}
            new_content = {"items": new_items, "reason": content.get("reason", "")}
            new_target = {"items": [{"from": it["from"], "to": it["to"]} for it in new_items]}
            staged = self._payloads.stage(new_content, new_files)
            try:
                with transaction(self.conn):
                    new_aid = self.ledger.prepare_outbound(
                        action["task_id"],
                        int(action["generation"]),
                        "file_write",
                        drawer_val,
                        new_target,
                        new_content,
                        action["plan_step"],
                        "fs",
                        record_id=f"re{aid}",
                    )
                    self._payloads.promote(staged, new_aid)
                    cid = new_card_id()
                    ap_id = self.approvals.open_in_txn(new_aid, cid)
                    prompt = _render_file_card_prompt(new_content)
                    _, oid = self.cards.create_in_txn(
                        action["task_id"],
                        "file_write",
                        prompt,
                        _writeback_options(),
                        data={"drawer": drawer_val, "action_id": new_aid, "approval_id": ap_id},
                        card_id=cid,
                    )
            except BaseException:
                self._payloads.discard(staged)
                raise
            await self.notifier.announce(oid)
            await self.cards.push("home.changed", {})

        await self._notify(action["task_id"], {"text_key": "file.write_changed", "params": {"to": changed_to}})

    async def _execute(self, action: dict[str, Any], approval_id: int, pre: Any) -> str:
        aid = int(action["id"])
        task_id = action["task_id"]
        drawer_val = self._drawer_for(action)
        try:
            content = self._payloads.read(aid)
            items = list(content.get("items") or ())
            new_datas = [self._payloads.read_file(aid, str(idx)) for idx in range(len(items))]
        except PayloadMissing:
            self.ledger.mark_failed(aid, "changed")
            self._drop_payload(aid)
            await self._notify(
                task_id,
                {"text_key": "approval.void", "params": {"why": reason_text("changed")}},
            )
            return "failed"

        before_bytes_list: list[bytes | None] = []
        for it in items:
            try:
                root, rel = _resolve_writable_folder(self.settings, drawer_val, it["to"])
            except _WritePrepError:
                self.ledger.mark_failed(aid, "folder")
                self._drop_payload(aid)
                await self._notify(task_id, {"text_key": "file.write_folder_gone", "params": {"to": it["to"]}})
                return "failed"
            if str(root) != str(it["root"]) or rel != it["rel"]:
                self.ledger.mark_failed(aid, "folder")
                self._drop_payload(aid)
                await self._notify(task_id, {"text_key": "file.write_folder_gone", "params": {"to": it["to"]}})
                return "failed"

            try:
                cur_bytes = nofollow_read(root, rel, FILE_HELPER_MAX_BYTES)
                cur_sha = hashlib.sha256(cur_bytes).hexdigest() if cur_bytes is not None else None
            except (PermissionError, IsADirectoryError, OSError):
                self.ledger.mark_failed(aid, "changed")
                self._drop_payload(aid)
                await self._reissue_changed(action, content, new_datas, drawer_val, it["to"])
                return "failed"

            if cur_sha != it.get("before_sha256"):
                self.ledger.mark_failed(aid, "changed")
                self._drop_payload(aid)
                await self._reissue_changed(action, content, new_datas, drawer_val, it["to"])
                return "failed"
            before_bytes_list.append(cur_bytes)

        written: list[str] = []
        snap_dir = self._paths.file_snapshots_root / "writeback" / str(aid)
        for idx, it in enumerate(items):
            root = Path(it["root"])
            rel = it["rel"]
            before_bytes = before_bytes_list[idx]
            new_bytes = new_datas[idx]
            try:
                if before_bytes is not None:
                    snap_dir.mkdir(parents=True, exist_ok=True)
                    os.chmod(snap_dir, 0o700)
                    snap_file = snap_dir / str(idx)
                    snap_file.write_bytes(before_bytes)
                    os.chmod(snap_file, 0o600)
                nofollow_write(root, rel, new_bytes, dir_mode=0o755, file_mode=0o644)
                verify = nofollow_read(root, rel, FILE_HELPER_MAX_BYTES)
                if verify is None or hashlib.sha256(verify).hexdigest() != it["sha256"]:
                    raise OSError("written digest mismatch")
                written.append(it["to"])
            except (PermissionError, OSError) as exc:
                log.warning("file_write.failed aid=%s to=%s error=%s", aid, it["to"], exc)
                self.ledger.mark_failed(aid, json.dumps({"written": written, "failed": it["to"]}, ensure_ascii=False))
                self._drop_payload(aid)
                failed_names = [Path(x["to"]).name for x in items[idx:]]
                await self._notify(
                    task_id,
                    {
                        "text_key": "file.write_partial",
                        "params": {"ok": len(written), "failed": len(failed_names), "names": ", ".join(failed_names)},
                    },
                )
                return "failed"

        self.ledger.mark_ok(aid, json.dumps({"written": written}, ensure_ascii=False))
        self._drop_payload(aid)
        await self._notify(
            task_id,
            {
                "text_key": "file.write_done",
                "params": {"n": len(written), "names": ", ".join(Path(p).name for p in written), "id": aid},
            },
        )
        return "ok"


def undo(conn, paths: Paths, action_id: int) -> dict[str, list]:
    """Restore files written by an ok `file_write` action when untouched on disk since writeback."""
    ledger = ActionLedger(conn)
    action = ledger.get(action_id)
    if action["kind"] != "file_write" or action["status"] != "ok":
        raise ValueError(f"action {action_id} cannot be undone")
    items = list(ledger.content_of(action_id).get("items") or ())
    snap_dir = paths.file_snapshots_root / "writeback" / str(action_id)
    restored: list[str] = []
    skipped: list[dict[str, str]] = []

    for idx, it in enumerate(items):
        root = Path(it["root"])
        rel = it["rel"]
        to_path = str(it["to"])
        try:
            cur = nofollow_read(root, rel, FILE_HELPER_MAX_BYTES)
        except (PermissionError, OSError):
            skipped.append({"to": to_path, "why": "changed"})
            continue
        cur_sha = hashlib.sha256(cur).hexdigest() if cur is not None else None
        if cur_sha != it.get("sha256"):
            skipped.append({"to": to_path, "why": "changed"})
            continue
        if it.get("before_sha256") is None:
            try:
                nofollow_remove(root, rel)
                restored.append(to_path)
            except (PermissionError, OSError):
                skipped.append({"to": to_path, "why": "error"})
        else:
            snap_file = snap_dir / str(idx)
            if not snap_file.is_file():
                skipped.append({"to": to_path, "why": "missing_snapshot"})
                continue
            orig = snap_file.read_bytes()
            try:
                nofollow_write(root, rel, orig, dir_mode=0o755, file_mode=0o644)
                restored.append(to_path)
            except (PermissionError, OSError):
                skipped.append({"to": to_path, "why": "error"})

    old_receipt: dict[str, Any] = {}
    if action.get("receipt"):
        try:
            parsed = json.loads(action["receipt"])
            if isinstance(parsed, dict):
                old_receipt = parsed
        except ValueError:
            pass
    new_receipt = {**old_receipt, "undone_at": now_iso(), "restored": restored, "skipped": skipped}
    with transaction(conn):
        conn.execute(
            "UPDATE actions SET receipt=?, updated_at=? WHERE id=?",
            (json.dumps(new_receipt, ensure_ascii=False), now_iso(), action_id),
        )
    return {"restored": restored, "skipped": skipped}
