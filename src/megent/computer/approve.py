"""Human-approved computer actions, bound to the observed window and staged bytes."""
from __future__ import annotations

import hashlib
import json
import logging
import math
import os
import shutil
import time
from dataclasses import asdict, dataclass, replace
from functools import wraps
from pathlib import PurePosixPath
from typing import Any
from urllib.parse import urlsplit

from agentscope.message import ToolResultState

from megent.cards import CardOption, new_card_id
from megent.computer import shots
from megent.computer.api import ComputerApi, HelperError
from megent.computer.hold import ComputerHold
from megent.computer.judge import Verdict, authorized, blocks_changed, crop_similar, judge_act
from megent.computer.rules import BROWSER_BUNDLES, url_blocked
from megent.computer.tools import ComputerTools, _error
from megent.db import now_iso, transaction
from megent.files.writeback import _human_size
from megent.harness.actions import ActionLedger
from megent.harness.approvals import ApprovalStore
from megent.harness.executor_base import ApprovalExecutor, reason_text
from megent.harness.limits import (COMPUTER_ACT_MATCH_PX, COMPUTER_ELEMENTS_MAX,
                                   COMPUTER_FETCH_MAX_BYTES, COMPUTER_HUMAN_GRACE_S)
from megent.harness.payloads import PayloadMissing, Payloads
from megent.hostrun.nofollow import nofollow_read
from megent.i18n import t
from megent.paths import Paths
from megent.tasks.store import TERMINAL, TaskState
from megent.tools.service_tools import ToolOutcome, ToolResult


@dataclass
class ComputerCtx:
    conn: Any
    settings: Any
    ledger: ActionLedger
    approvals: ApprovalStore
    cards: Any
    notifier: Any
    payloads: Payloads
    paths: Paths
    api: ComputerApi
    hold: ComputerHold
    tools: ComputerTools
    clock: Any = time.time


def _digest(raw):
    return hashlib.sha256(raw).hexdigest()


def _fields(elements):
    fields = [[e.role, e.label, e.value] for e in sorted(elements, key=lambda e: (e.y, e.x)) if e.label or e.value]
    return fields, _digest(json.dumps(fields, ensure_ascii=False, sort_keys=True).encode())


def _box(e):
    return [e.x, e.y, e.w, e.h] if e else None


def _point(e):
    return {"label": e.label if e else "", "role": e.role if e else "", "box": _box(e)}


def _frame(shot):
    return [shot.origin_x, shot.origin_y, shot.scale, shot.width, shot.height]


def _masks(elements, shot):
    return [[round((e.x-shot.origin_x)*shot.scale), round((e.y-shot.origin_y)*shot.scale),
             round(e.w*shot.scale), round(e.h*shot.scale)] for e in elements if e.editable]


def _app(ctx, win):
    return next((v["name"] for v in ctx.settings.get("computer.apps") if v["bundle_id"] == win.bundle_id),
                {"com.google.Chrome": "Google Chrome", "com.google.Chrome.beta": "Google Chrome Beta"}.get(
                    win.bundle_id, win.bundle_id))


_ACTION_IDENTITY = ("app", "window_id", "url", "action", "keys", "label", "x", "y", "x2", "y2")


def _picture_failures(ctx, tid, content, before=None):
    rows = ctx.conn.execute(
        "SELECT content,receipt FROM actions WHERE task_id=? AND kind='computer_act' AND (? IS NULL OR id<?) "
        "ORDER BY id DESC LIMIT 2", (tid, before, before)).fetchall()
    count = 0
    for raw, receipt in rows:
        old = json.loads(raw)
        if receipt != "screen_changed" or not old.get("picture_changed"):
            break
        if any(old.get(k) != content.get(k) for k in _ACTION_IDENTITY):
            break
        count += 1
    return count


def _action_word(c):
    return t("computer.word." + c["action"], keys=c.get("keys") or "")


def _stage(ctx, lease, cfg, args, rid, token, kind, content, files):
    staged = ctx.payloads.stage(content, files)
    promoted = None
    oids = []
    params = {"app": content["app_name"], "reason": args["reason"],
              "where": t("computer.where", host=urlsplit(content["url"]).hostname or "") if content["url"] else ""}
    if kind == "computer_act":
        params.update(action=_action_word(content), label=content["label"] or t("computer.unreadable"))
    else:
        params.update(name=content["name"], size=_human_size(len(files["upload.bin"])))

    def run_in_txn():
        nonlocal promoted
        try:
            ctx.tools.require_token(lease, token)
        except HelperError:
            ctx.payloads.discard(staged)
            return ToolResult(t("computer.in_takeover"), ToolResultState.ERROR)
        if ctx.hold.pending_card(lease.task_id):
            ctx.payloads.discard(staged)
            return ToolResult(t("computer.waiting_card"), ToolResultState.ERROR)
        target = {k: content[k] for k in ("app", "url", "label", "file") if k in content}
        aid = ctx.ledger.prepare_outbound(lease.task_id, lease.generation, kind, str(cfg.drawer), target,
                                          content, args["plan_step"], "screen", record_id=rid)
        if ctx.conn.execute("SELECT 1 FROM approvals WHERE action_id=?", (aid,)).fetchone():
            ctx.payloads.discard(staged)
            return ToolResult(t("computer.existing_action", id=aid))
        ctx.payloads.promote(staged, aid)
        promoted = aid
        cid = new_card_id()
        apid = ctx.approvals.open_in_txn(aid, cid)
        _, oid = ctx.cards.create_in_txn(lease.task_id, kind, {"text_key": "approval.card." + kind, "params": params},
                                         [CardOption("approve", label_key="approval.option.run"),
                                          CardOption("decline", label_key="approval.option.decline")],
                                         data={"drawer": str(cfg.drawer), "action_id": aid, "approval_id": apid,
                                               "image": True}, card_id=cid)
        oids.append(oid)
        text = t("computer.prepared", id=aid)
        if kind == "computer_act" and _picture_failures(ctx, lease.task_id, content, aid) == 2:
            text += "\n" + t("computer.keeps_changing")
        return ToolResult(text)

    def discard():
        ctx.payloads.discard(staged)
        if promoted is not None:
            ctx.payloads.drop(promoted)

    async def after():
        if oids:
            await ctx.cards.push("home.changed", {})

    return ToolOutcome("", run_in_txn=run_in_txn, commit=lambda: oids, after=after, discard=discard)


def _prepare_errors(prepare):
    @wraps(prepare)
    async def wrapped(ctx, lease, cfg, args, record_id):
        try:
            return await prepare(ctx, lease, cfg, args, record_id)
        except HelperError as err:
            if err.human_input and ctx.tools.on_human:
                await ctx.tools.on_human(lease.task_id)
            if err.code == "not_found":
                ctx.tools.clear_shot(lease.task_id)
                return _error("computer.target_changed")
            return _error("computer.human_seen" if err.human_input else "computer.helper_down")
    return wrapped


@_prepare_errors
async def prepare_act(ctx, lease, cfg, args, record_id):
    token = await ctx.tools._begin(lease, cfg, block_card=True)
    if isinstance(token, ToolOutcome):
        return token
    scope, wins = await ctx.tools.scope(lease.task_id, str(cfg.drawer))
    if args.get("action") not in {"click", "double_click", "key", "drag"}:
        return _error("computer.action_args", fields="action")
    act = ctx.tools.screen_action(lease.task_id, args, scope, wins)
    if isinstance(act, ToolOutcome):
        return act
    state = await ctx.tools.act_context(scope, wins, act)
    verdict = state if isinstance(state, Verdict) else judge_act(act, state)
    if verdict.kind == "refuse":
        return ctx.tools._denied(lease.task_id, verdict)
    if state.panel:
        return _error("computer.panel_use_tool")
    target = ctx.tools.action_target(act, state)
    win = target.focus_window if target.focus_window else target.points[0].window
    if any(p.window != win for p in target.points):
        return _error("computer.drag_out")
    el = state.focus if target.focus_window else state.target
    if target.focus_window:
        target = replace(target, focus=state.focus)
    elems = await ctx.api.elements(win.id, COMPUTER_ELEMENTS_MAX, expected_window=win)
    if len(elems) >= COMPUTER_ELEMENTS_MAX:
        return _error("computer.too_many_elements")
    if any(e.window_id != win.id for e in elems):
        return _error("computer.target_changed")
    if target.focus_window and state.focus not in elems:
        return _error("computer.target_changed")
    shot = await ctx.api.capture([win.id], expected_windows=[win])
    fields, digest = _fields(elems)
    c = {k: act.get(k) for k in ("action", "keys", "x", "y", "x2", "y2")}
    c.update(_point(el), app=win.bundle_id, app_name=_app(ctx, win), window_id=win.id, url=state.url,
             drawer=str(cfg.drawer), reason=args["reason"], fields=fields, fields_sha256=digest,
             frame=_frame(shot), masks=_masks(elems, shot), native=target.wire(),
             focus_value=state.focus.value if target.focus_window else None)
    box = c["box"] or [c["x"]-8, c["y"]-8, 16, 16]
    files = {"shot.png": shots.draw_box(shot, tuple(box)), "raw.png": shot.png}
    for i, p in enumerate(target.points):
        if i:
            c["end"] = _point(p.element)
        if not p.element or not p.element.label:
            files["crop2.png" if i else "crop.png"] = shots.crop(shot, p.x, p.y)
    return _stage(ctx, lease, cfg, args, record_id, token, "computer_act", c, files)


async def _panel(ctx, tid, drawer):
    scope, wins = await ctx.tools.scope(tid, drawer)
    panel = await ctx.api.open_panel()
    if panel is None or panel.kind != "open":
        return None
    owner = next((w for w in authorized(wins, scope) if w.id == panel.owner), None)
    if owner is None:
        return None
    url = await ctx.api.browser_url(owner.id) if owner.bundle_id in BROWSER_BUNDLES else None
    if owner.bundle_id in BROWSER_BUNDLES:
        try:
            parsed = urlsplit(url or "")
            if not parsed.scheme or (parsed.scheme in {"http", "https"} and not parsed.hostname) or url_blocked(url):
                return None
        except (ValueError, UnicodeError):
            return None
    target = ctx.tools.panel_target(wins, panel)
    if target.panel_window.pid != owner.pid or target.panel_window.process_start != owner.process_start:
        return None
    if url:
        target = replace(target, browser_urls=((owner, url),))
    return owner, target, url


@_prepare_errors
async def prepare_upload(ctx, lease, cfg, args, record_id):
    token = await ctx.tools._begin(lease, cfg, block_card=True)
    if isinstance(token, ToolOutcome):
        return token
    panel = await _panel(ctx, lease.task_id, str(cfg.drawer))
    if panel is None:
        return _error("computer.no_panel")
    owner, target, url = panel
    file = args["file"]
    path = PurePosixPath(file)
    try:
        if path.is_absolute() or ".." in path.parts or not path.name:
            raise ValueError
        raw = nofollow_read(ctx.paths.task_dirs(lease.task_id).work, file, COMPUTER_FETCH_MAX_BYTES)
    except (ValueError, OSError):
        raw = None
    if raw is None:
        return _error("computer.file_outside", file=file)
    elems = await ctx.api.elements(owner.id, COMPUTER_ELEMENTS_MAX, expected_window=owner)
    if len(elems) >= COMPUTER_ELEMENTS_MAX:
        return _error("computer.too_many_elements")
    if any(e.window_id != owner.id for e in elems):
        return _error("computer.target_changed")
    fields, digest = _fields(elems)
    shot = await ctx.api.capture([owner.id], expected_windows=[owner])
    c = dict(app=owner.bundle_id, app_name=_app(ctx, owner), drawer=str(cfg.drawer), url=url,
             file=file, name=path.name, reason=args["reason"], panel_owner=owner.id, native=target.wire(),
             owner_window=asdict(owner), sha256=_digest(raw), size=len(raw),
             fields=fields, fields_sha256=digest, frame=_frame(shot), masks=_masks(elems, shot))
    return _stage(ctx, lease, cfg, args, record_id, token, "computer_upload", c,
                  {"shot.png": shot.png, "raw.png": shot.png, "upload.bin": raw})


class _Changed(Exception):
    pass


class _PictureChanged(_Changed):
    pass


def _require(condition):
    if not condition:
        raise _Changed


def _wire(target):
    return json.loads(json.dumps(target.wire()))


class _ComputerExecutor(ApprovalExecutor):
    def __init__(self, ctx, on_human):
        super().__init__(ctx.conn, ctx.settings, ctx.ledger, ctx.approvals, ctx.cards, ctx.notifier, clock=ctx.clock)
        self.ctx = ctx
        self.on_human = on_human
        self._payloads = ctx.payloads

    def _token(self, tid):
        task = self.ctx.tools.tasks.get(tid)
        if task.state in TERMINAL or not self.settings.get("computer.enabled") or self.settings.get("system.quarantine"):
            return None
        if self.settings.get("system.paused_all"):
            return None
        if task.state == TaskState.PAUSED and (task.pause_reason != "computer_takeover"
                                                or self.ctx.hold.row().state != "handing_back"):
            return None
        return self.ctx.hold.token(tid)

    async def _human(self, tid):
        row = self.ctx.hold.row()
        if row.task_id != tid:
            return
        if row.state == "handing_back":
            await self.ctx.hold.abort_handback(tid)
        elif row.state == "held":
            await self.on_human(tid)

    async def run(self, action_id):
        action = self.ledger.get(action_id)
        if action["status"] == "approved" and not self._token(action["task_id"]):
            return action["status"]
        return await super().run(action_id)

    async def _pre_claim(self, action, approval):
        tid = action["task_id"]
        token = self._token(tid)
        if token:
            try:
                idle = await self.ctx.api.human_idle()
            except HelperError:
                idle = None
            if idle is not None and idle >= COMPUTER_HUMAN_GRACE_S and self._token(tid) == token:
                return token
            if idle is not None and idle < COMPUTER_HUMAN_GRACE_S:
                await self._human(tid)
        return ("__halt__", action["status"])

    async def _send_nothing_sent(self, aid, apid, err, task_id):
        with transaction(self.conn):
            self.approvals.unuse_in_txn(apid)
        status = self.ledger.get(aid)["status"]
        if status == "void":
            self._drop_payload(aid)
        if err.human_input:
            await self._human(task_id)
        return status

    def _retry_due(self, now, *, resume=False):
        return [r[0] for r in self.conn.execute(
            "SELECT a.id FROM actions a WHERE a.kind=? AND a.status='approved' AND a.receipt='connect' "
            "AND EXISTS (SELECT 1 FROM approvals ap WHERE ap.action_id=a.id AND ap.status='approved') ORDER BY a.id",
            (self.kind,))]

    async def run_task(self, task_id):
        rows = self.conn.execute("SELECT id FROM actions WHERE task_id=? AND kind=? AND status='approved' "
                                 "AND (receipt IS NULL OR receipt='connect') ORDER BY id", (task_id, self.kind)).fetchall()
        completed = 0
        for aid, in rows:
            if await self.run(aid) == "ok":
                completed += 1
        return completed

    async def _recover_sent(self, action):
        await super()._recover_sent(action)
        await self._notify(action["task_id"], {"text_key": "computer.recovered_unknown"})

    async def _dispatch(self, tid, token, send, *args, target):
        self._check_dispatch(tid, token)
        try:
            await send(token, *args, target=target)
        except HelperError as exc:
            # A helper rejection during input obeys the helper's nothing-sent contract.
            exc.at_dispatch = True
            raise

    def _check_dispatch(self, tid, token):
        if self._token(tid) != token:
            raise HelperError("stale_token")

    async def _execute(self, action, approval_id, pre):
        aid, tid = action["id"], action["task_id"]
        try:
            c = self._payloads.read(aid)
            await self._perform(tid, aid, c, pre)
        except HelperError as exc:
            if exc.code == "not_found" and not getattr(exc, "at_dispatch", False):
                return await self._changed(action, False)
            if exc.nothing_sent:
                return await self._send_nothing_sent(aid, approval_id, exc, tid)
            self.ctx.tools.clear_shot(tid)
            self.ledger.mark_unknown(aid)
            self._drop_payload(aid)
            if exc.human_input:
                await self._human(tid)
            await self._notify(tid, {"text_key": "computer.unclear_result",
                                     "params": {"app": c["app_name"], "action": _action_word(c) if "action" in c else c["name"]}})
            return "unknown"
        except (_Changed, PayloadMissing, OSError, ValueError) as exc:
            return await self._changed(action, isinstance(exc, _PictureChanged))
        self.ctx.tools.clear_shot(tid)
        with transaction(self.conn):
            self.ledger.mark_ok(aid, json.dumps({"done_at": now_iso()}))
            if self.kind == "computer_act":
                self.ctx.tools.record_press(tid, c["app"], c["url"], c["label"], c["action"], "approved")
            self.ctx.hold.touch(tid)
        self._drop_payload(aid)
        msg = {"text_key": "computer.approved_done", "params": {"app": c["app_name"], "action": _action_word(c),
               "label": c["label"] or t("computer.unreadable")}} if "action" in c else {
            "text_key": "ledger.kind.computer_upload", "params": {"app": c["app_name"], "file": c["name"]}}
        await self._notify(tid, msg)
        return "ok"

    async def _changed(self, action, picture):
        aid, tid = action["id"], action["task_id"]
        self.ledger.mark_failed(aid, "screen_changed")
        self._drop_payload(aid)
        self.ctx.tools.clear_shot(tid)
        why = reason_text("screen_changed")
        if picture:
            if _picture_failures(self.ctx, tid, action["content"], aid):
                why += " " + t("computer.keeps_changing")
            self.conn.execute("UPDATE actions SET content=json_set(content,'$.picture_changed',1) WHERE id=?", (aid,))
        await self._notify(tid, {"text_key": "approval.void", "params": {"why": why}})
        return "failed"


class ComputerActExecutor(_ComputerExecutor):
    kind = "computer_act"

    async def _perform(self, tid, aid, c, token):
        ctx = self.ctx
        scope, wins = await ctx.tools.scope(tid, c["drawer"])
        win = next((w for w in authorized(wins, scope) if w.id == c["window_id"] and w.bundle_id == c["app"]), None)
        _require(win is not None)
        elems = await ctx.api.elements(win.id, COMPUTER_ELEMENTS_MAX, expected_window=win)
        _require(len(elems) < COMPUTER_ELEMENTS_MAX and all(e.window_id == win.id for e in elems))
        act = {k: c[k] for k in ("action", "keys", "x", "y", "x2", "y2")}
        expected = c["native"]
        for i, point in enumerate(expected["points"]):
            bound = c["end"] if i else c
            if not bound["label"]:
                continue
            x, y, w, h = bound["box"]
            candidates = [e for e in elems if e.label == bound["label"] and e.role == bound["role"]]
            def distance(e):
                return math.hypot(e.x + e.w/2 - x - w/2, e.y + e.h/2 - y - h/2)
            selected = min(candidates, key=distance, default=None)
            _require(selected and distance(selected) <= COMPUTER_ACT_MATCH_PX)
            xkey, ykey = ("x2", "y2") if i else ("x", "y")
            point["x"] = act[xkey] = selected.x + selected.w//2
            point["y"] = act[ykey] = selected.y + selected.h//2
            point["element"].update(x=selected.x, y=selected.y)
        state = await ctx.tools.act_context(scope, wins, act)
        _require(not isinstance(state, Verdict) and state.url == c["url"] and not state.panel)
        _require(judge_act(act, state).kind != "refuse")
        target = ctx.tools.action_target(act, state)
        if act["action"] == "key":
            _require(state.focus and state.focus.value == c["focus_value"])
            target = replace(target, focus=state.focus)
        _require(_wire(target) == expected)
        elems = await ctx.api.elements(win.id, COMPUTER_ELEMENTS_MAX, expected_window=win)
        _require(len(elems) < COMPUTER_ELEMENTS_MAX and all(e.window_id == win.id for e in elems))
        _require(act["action"] != "key" or state.focus in elems)
        _require(_fields(elems)[1] == c["fields_sha256"])
        shot = await ctx.api.capture([win.id], expected_windows=[win])
        _require(_frame(shot) == c["frame"])
        for i, point in enumerate(target.points):
            if not (c["end"] if i else c)["label"]:
                original = self._payloads.read_file(aid, "crop2.png" if i else "crop.png")
                _require(crop_similar(original, shots.crop(shot, point.x, point.y)))
        masks = [m for m in _masks(elems, shot) if m in c["masks"]]
        if blocks_changed(self._payloads.read_file(aid, "raw.png"), shot.png, masks):
            raise _PictureChanged
        await self._dispatch(tid, token, ctx.tools.send_action, act, target=target)


def drop_stopped_payloads(ctx, task_id=None):
    """After stop commits, erase its voided computer payloads, preserving in-flight actions."""
    if ctx.conn.in_transaction:
        raise RuntimeError("computer payload cleanup requires a committed stop")
    rows = ctx.conn.execute(
        "SELECT id FROM actions WHERE kind IN ('computer_act','computer_upload') "
        "AND status='void' AND receipt='task_stopped' AND (? IS NULL OR task_id=?)",
        (task_id, task_id))
    for aid, in rows:
        ctx.payloads.drop(aid)


def cleanup_uploads(paths):
    root = paths.computer_dir / "uploads"
    if root.exists():
        shutil.rmtree(root)


class ComputerUploadExecutor(_ComputerExecutor):
    kind = "computer_upload"

    async def _pre_claim(self, action, approval):
        gate = await super()._pre_claim(action, approval)
        if isinstance(gate, str) and action["receipt"] == "connect":
            # A proven-unsent attempt may have left its private copy behind.
            # Keep using the same exclusive directory, and leave consent unused
            # until the residue can be removed.
            directory = self.ctx.paths.computer_dir / "uploads" / str(action["id"])
            try:
                shutil.rmtree(directory)
            except FileNotFoundError:
                pass
            except OSError:
                return ("__halt__", action["status"])
        return gate

    async def _perform(self, tid, aid, c, token):
        panel = await _panel(self.ctx, tid, c["drawer"])
        _require(panel is not None)
        owner, target, url = panel
        _require(asdict(owner) == c["owner_window"] and url == c["url"] and _wire(target) == c["native"])
        raw = self._payloads.read_file(aid, "upload.bin")
        # Compare against the immutable digest in the prepared ledger record.
        digest = self.ledger.get(aid)["content"]["sha256"]
        _require(_digest(raw) == digest and PurePosixPath(c["name"]).name == c["name"])
        root = self.ctx.paths.computer_dir / "uploads"
        root.mkdir(mode=0o700, parents=True, exist_ok=True)
        directory = root / str(aid)
        directory.mkdir(mode=0o700)
        try:
            path = directory / c["name"]
            with os.fdopen(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600), "wb") as f:
                f.write(raw)
            _require(_digest(path.read_bytes()) == digest)
            elems = await self.ctx.api.elements(owner.id, COMPUTER_ELEMENTS_MAX, expected_window=owner)
            _require(len(elems) < COMPUTER_ELEMENTS_MAX and all(e.window_id == owner.id for e in elems))
            _require(_fields(elems)[1] == c.get("fields_sha256"))
            shot = await self.ctx.api.capture([owner.id], expected_windows=[owner])
            _require(_frame(shot) == c.get("frame"))
            masks = [mask for mask in _masks(elems, shot) if mask in c["masks"]]
            _require(not blocks_changed(self._payloads.read_file(aid, "raw.png"), shot.png, masks))
            await self._dispatch(tid, token, self.ctx.api.choose_file, str(path), target=target)
        finally:
            try:
                shutil.rmtree(directory)
            except OSError:
                # The action-specific directory is also the durable startup cleanup list.
                logging.getLogger(__name__).warning("Upload %d still has private files to clean up", aid, exc_info=True)
