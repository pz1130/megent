"""Screen tools for the active task and its authorized computer windows."""
from __future__ import annotations

import asyncio
import os
import sqlite3
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from functools import wraps
from pathlib import Path
from urllib.parse import urlsplit

from agentscope.message import ToolResultState

from megent.computer.api import ComputerApi, Element, HelperError, InputTarget, Panel, PointTarget, Shot, Window
from megent.computer.browser import BrowserInstances
from megent.computer.downloads import DownloadLedger
from megent.computer.hold import ComputerHold
from megent.computer.judge import ActContext, Scope, Verdict, authorized, judge_act, judge_open, top_window_at
from megent.computer.rules import BROWSER_BUNDLES, ENTER_KEYS, address_bar_status, norm_combo, url_blocked
from megent.computer.shots import image_block, screen_to_model, to_model
from megent.control.intake import safe_file_name
from megent.db import transaction
from megent.harness.limits import COMPUTER_ELEMENTS_MAX, COMPUTER_SETTLE_S
from megent.hostrun.nofollow import FileTooLargeError
from megent.i18n import t
from megent.models.vision import work_can_see
from megent.settings import Settings
from megent.tasks.store import Lease, StaleLease, TaskState, TaskStore
from megent.tools.service_tools import ServiceTools, ToolOutcome

_POINT_ACTIONS = {"click", "double_click", "right_click", "move", "scroll", "drag"}
_REQUIRED = {"type": ("text",), "key": ("keys",)}
_PARTIAL_ERRORS = {"interrupted", "lost", "timeout", "failed"}


def _error(key: str, **params) -> ToolOutcome:
    return ToolOutcome(t(key, **params), ToolResultState.ERROR)


def _helper_errors(handler):
    @wraps(handler)
    async def wrapped(self, lease, cfg, args, record_id):
        try:
            return await handler(self, lease, cfg, args, record_id)
        except HelperError as exc:
            if exc.human_input and self.on_human is not None:
                await self.on_human(lease.task_id)
            if exc.code == "human_active":
                return _error("computer.human_seen")
            if exc.code == "not_found":
                self.clear_shot(lease.task_id)
                return _error("computer.target_changed")
            if exc.code == "approval_pending":
                return _error("computer.waiting_card")
            if exc.code == "stale_token":
                return _error("computer.in_takeover")
            if exc.code in _PARTIAL_ERRORS:
                self.clear_shot(lease.task_id)
                return _error("computer.maybe_partial")
            return _error("computer.helper_down")
    return wrapped


@dataclass(frozen=True)
class CoordinateFrame:
    width: int
    height: int
    origin_x: int
    origin_y: int
    points_per_pixel: float
    windows: tuple[Window, ...]
    token: str

    def to_screen(self, x: int, y: int) -> tuple[int, int]:
        return (round(self.origin_x + x * self.points_per_pixel),
                round(self.origin_y + y * self.points_per_pixel))


def presses_line_for(conn: sqlite3.Connection) -> Callable[[str], dict | None]:
    def line(task_id: str) -> dict | None:
        rows = conn.execute(
            "SELECT app, label, via, COUNT(*) OVER () FROM computer_presses "
            "WHERE task_id=? ORDER BY id LIMIT 20", (task_id,),
        ).fetchall()
        if not rows:
            return None
        items = [t("computer.press_item", app=app, label=label)
                 + (t("computer.press_approved") if via == "approved" else "")
                 for app, label, via, _ in rows]
        count = rows[0][3]
        if count > len(rows):
            items.append(t("computer.press_more", count=count))
        return {"text_key": "deliver.computer_presses", "params": {"items": "；".join(items)}}
    return line


class ComputerTools:
    def __init__(
        self, conn: sqlite3.Connection, settings: Settings, api: ComputerApi, hold: ComputerHold,
        browser: BrowserInstances, downloads: DownloadLedger, tasks: TaskStore,
        fetch_into: Callable[[str, str, Path], Awaitable[str]],
        pause_task: Callable[[str, str], Awaitable[None]],
        clock: Callable[[], float] = time.time,
    ) -> None:
        self.conn = conn
        self.settings = settings
        self.api = api
        self.hold = hold
        self.browser = browser
        self.downloads = downloads
        self.tasks = tasks
        self.fetch_into = fetch_into
        self.pause_task = pause_task
        self.clock = clock
        self.on_human: Callable[[str], Awaitable[None]] | None = None
        self.on_refused_pause: Callable[[str], Awaitable[None]] | None = None
        self.latest_shots: dict[str, CoordinateFrame] = {}
        self.hold.on_cleared = self.clear_shot
        self.presses_line = presses_line_for(conn)

    def register(self, service_tools: ServiceTools) -> None:
        service_tools.register("ComputerScreenshot", self.screenshot)
        service_tools.register("ComputerAct", self.act)
        service_tools.register("ComputerOpenApp", self.open_app)
        service_tools.register("ComputerSaveFile", self.save_file)
        service_tools.register("ComputerFetchDownload", self.fetch_download)

    def _no_window(self, windows) -> ToolOutcome:
        """Existing-browser mode without a usable window: none granted, or granted but not on screen."""
        if self.browser.shared_hidden(windows):
            return _error("computer.browser_window_hidden")
        return _error("computer.browser_not_shared")

    def clear_shot(self, task_id: str) -> None:
        self.latest_shots.pop(task_id, None)

    def _validate_lease(self, lease: Lease) -> None:
        self.tasks.validate(lease)
        if self.tasks.get(lease.task_id).state is TaskState.PAUSED or self.settings.get("system.paused_all"):
            raise StaleLease(lease.task_id)

    def require_token(self, lease: Lease, token: str) -> None:
        self._validate_lease(lease)
        if not self.settings.get("computer.enabled") or self.hold.row().state != "held":
            raise HelperError("stale_token")
        if self.hold.token(lease.task_id) != token:
            raise HelperError("stale_token")

    def _require_dispatch(self, lease: Lease, token: str) -> None:
        self.require_token(lease, token)
        if self.hold.pending_card(lease.task_id):
            raise HelperError("approval_pending")

    async def _begin(self, lease, cfg, *, block_card: bool = False) -> str | ToolOutcome:
        if not work_can_see(self.settings):
            return _error("computer.no_vision")
        self._validate_lease(lease)
        already_held = self.hold.row().task_id == lease.task_id
        key = await self.hold.acquire(lease.task_id, str(cfg.drawer))
        try:
            self._validate_lease(lease)
        except StaleLease:
            # Stop can finish while a new hold is being negotiated with the helper.
            if not key and not already_held and self.hold.row().state == "held":
                await self.hold.release(lease.task_id)
            raise
        if key == "computer.busy":
            holder = self.hold.row().task_id
            return _error(key, title=self.tasks.get(holder).title if holder else t("computer.other_task"))
        if key:
            return _error(key)
        if block_card and self.hold.pending_card(lease.task_id):
            return _error("computer.waiting_card")
        token = self.hold.token(lease.task_id)
        return token if token else _error("computer.in_takeover")

    async def scope(self, task_id: str, drawer: str) -> tuple[Scope, list[Window]]:
        windows = await self.api.windows()
        apps = {app["bundle_id"]: frozenset(app["drawers"]) for app in self.settings.get("computer.apps")}
        shared = self.browser.shared_window(windows) if self.browser.existing else None
        pid = shared.pid if shared else None
        if not self.browser.existing:
            pid = self.browser.instance_pid(drawer, windows)
        return Scope(drawer, self.browser.bundle_id, pid, apps, shared, self.browser.existing), windows

    async def capture_scope(self, scope: Scope, windows: list[Window]) -> Shot | None:
        selected = authorized(windows, scope)
        return await self.api.capture([w.id for w in selected], expected_windows=selected) if selected else None

    @staticmethod
    def panel_authorized(panel: Panel, wins: list[Window]) -> bool:
        ids = {window.id for window in wins}
        return panel.window_id in ids or panel.owner in ids

    async def _screenshot(self, lease, cfg, token: str, with_elements: bool = False) -> ToolOutcome:
        self.clear_shot(lease.task_id)
        scope, windows = await self.scope(lease.task_id, str(cfg.drawer))
        self.require_token(lease, token)
        shot = await self.capture_scope(scope, windows)
        if shot is None:
            if self.browser.existing and scope.browser_window is None:
                return self._no_window(windows)
            return ToolOutcome(t("computer.no_windows"))

        shot, k = to_model(shot)
        lines = [t("computer.marker"), t("computer.shot", w=shot.width, h=shot.height)]
        if self.browser.existing:
            lines.append(t("computer.browser_existing_scope"))
        wins = authorized(windows, scope)
        remaining = COMPUTER_ELEMENTS_MAX
        if with_elements:
            for win in wins:
                if not remaining:
                    break
                if win.layer != "normal":
                    continue
                self.require_token(lease, token)
                for el in (await self.api.elements(win.id, remaining, expected_window=win))[:remaining]:
                    if el.window_id != win.id:
                        continue
                    x, y = screen_to_model(el.x + el.w / 2, el.y + el.h / 2, shot, k)
                    lines.append(f"- {el.role}「{' '.join(el.label.split())}」@({x},{y})")
                    remaining -= 1
        self.require_token(lease, token)
        panel = await self.api.open_panel()
        if panel and panel.kind in {"open", "save"} and self.panel_authorized(panel, wins):
            lines.append(t("computer.panel_open", kind=t(f"computer.panel.{panel.kind}")))
        self.require_token(lease, token)
        frame = CoordinateFrame(shot.width, shot.height, shot.origin_x, shot.origin_y, k, tuple(wins), token)

        def delivered() -> None:
            try:
                self.require_token(lease, token)
            except (StaleLease, HelperError):
                return
            self.latest_shots[lease.task_id] = frame

        return ToolOutcome("\n".join(lines), blocks=[image_block(shot.png)], on_blocks_delivered=delivered)

    async def _refresh_after_dispatch(self, lease, cfg, token: str) -> ToolOutcome:
        fallback = t("computer.refresh_failed")
        try:
            await asyncio.sleep(COMPUTER_SETTLE_S)
            self.require_token(lease, token)
            self.downloads.scan(str(cfg.drawer))
            out = await self._screenshot(lease, cfg, token)
        except (HelperError, OSError, ValueError, sqlite3.Error):
            return ToolOutcome(fallback)
        if out.blocks:
            out.blocks_omitted_text = fallback
            return out
        return ToolOutcome(fallback)

    @_helper_errors
    async def screenshot(self, lease, cfg, args, record_id) -> ToolOutcome:
        token = await self._begin(lease, cfg)
        if isinstance(token, ToolOutcome):
            return token
        return await self._screenshot(lease, cfg, token, args.get("with_elements", False))

    def screen_action(self, task_id: str, args: dict, scope: Scope, windows: list[Window]) -> dict | ToolOutcome:
        action = args["action"]
        if action in _POINT_ACTIONS:
            fields = ("x", "y", "x2", "y2") if action == "drag" else ("x", "y")
        else:
            fields = _REQUIRED.get(action, ())
        missing = [name for name in fields if name not in args]
        if missing:
            return _error("computer.action_args", fields=", ".join(missing))
        latest = self.latest_shots.get(task_id)
        if latest is None or latest.token != self.hold.token(task_id):
            return _error("computer.need_shot")
        if action in _POINT_ACTIONS:
            # Stack positions may shift; the selected windows and their geometry must match.
            current = authorized(windows, scope)
            if tuple(replace(w, z=0) for w in current) != tuple(replace(w, z=0) for w in latest.windows):
                self.clear_shot(task_id)
                return _error("computer.target_changed")
        result = dict(args)
        for x, y in (("x", "y"), ("x2", "y2")):
            if x not in fields:
                continue
            if not (0 <= args[x] < latest.width and 0 <= args[y] < latest.height):
                return _error("computer.outside_shot")
            result[x], result[y] = latest.to_screen(args[x], args[y])
        return result

    async def _target(self, point: tuple[int, int], windows: list[Window], ids: set[int]) -> Element | None:
        top = top_window_at(windows, *point)
        if top is None or top.id not in ids:
            return None
        el = await self.api.element_at(*point)
        return el if el is not None and el.window_id == top.id else None

    async def act_context(self, scope: Scope, windows: list[Window], action: dict) -> ActContext | Verdict:
        ids = {window.id for window in authorized(windows, scope)}
        name = action["action"]
        point = (action["x"], action["y"]) if name in _POINT_ACTIONS else None
        point2 = (action["x2"], action["y2"]) if name == "drag" else None
        target = await self._target(point, windows, ids) if point is not None else None
        target2 = await self._target(point2, windows, ids) if point2 is not None else None
        focus = await self.api.focused()
        if focus is not None and focus.window_id not in ids:
            focus = None
        panel = await self.api.open_panel()
        foreground = min((w for w in windows if w.layer in ("normal", "popup")),
                         key=lambda w: w.z, default=None)
        relevant = [foreground]
        for p in (point, point2):
            if p is not None:
                relevant.append(top_window_at(windows, *p))
        if name in ("type", "key") and focus is not None:
            relevant.extend(w for w in windows if w.id == focus.window_id)
        url = None
        browser_urls: dict[Window, str] = {}
        seen = set()
        for win in relevant:
            if win is None or win.id not in ids or win.bundle_id not in BROWSER_BUNDLES or win.id in seen:
                continue
            seen.add(win.id)
            normal = win
            if win.layer != "normal":
                normal = next((w for w in windows if w.id == win.owner and w.id in ids and w.layer == "normal"), None)
            try:
                page = await self.api.browser_url(normal.id) if normal is not None else None
            except HelperError as exc:
                if exc.code != "not_found":
                    raise
                page = None
            if not page or not page.strip():
                return Verdict("refuse", "computer.url_unknown")
            try:
                parsed = urlsplit(page)
                if not parsed.scheme or (parsed.scheme in {"http", "https"} and not parsed.hostname):
                    return Verdict("refuse", "computer.url_unknown")
                blocked = url_blocked(page)
            except (ValueError, UnicodeError):
                return Verdict("refuse", "computer.url_unknown")
            if blocked:
                return Verdict("refuse", "computer.url_blocked", {"url": page}, severe=True)
            url = page
            browser_urls[normal] = page
        return ActContext(windows, scope, target, target2, focus, url, panel, tuple(browser_urls.items()))

    def _denied(self, task_id: str, verdict: Verdict) -> ToolOutcome:
        key = "computer.needs_prepare" if verdict.kind == "prepare" else verdict.key
        out = _error(key, **verdict.params)
        if self.hold.note_refusal(task_id, verdict.kind == "refuse" and verdict.severe):
            async def pause() -> None:
                await self.pause_task(task_id, "computer_refused")
                if self.on_refused_pause is not None:
                    await self.on_refused_pause(task_id)
            out.after = pause
            out.text += "\n" + t("computer.refused_pause")
        return out

    @staticmethod
    def panel_target(windows: list[Window], panel: Panel) -> InputTarget:
        window = next((w for w in windows if w.id == panel.window_id), None)
        if window is None:
            raise HelperError("not_found", "panel window is missing")
        return InputTarget(panel=panel, panel_window=window)

    def action_target(self, action: dict, ctx: ActContext) -> InputTarget | None:
        name = action["action"]
        if name == "wait":
            return None
        if name == "key" and ctx.panel is not None and norm_combo(action["keys"]) == "esc":
            return self.panel_target(ctx.windows, ctx.panel)
        if name in {"key", "type"}:
            focus = ctx.focus
            window = next((w for w in ctx.windows if focus and w.id == focus.window_id), None)
            if window is None or focus is None:
                raise HelperError("not_found", "keyboard focus is missing")
            # Type changes the field value over successive chunks. Only bind the
            # value for an address-bar key whose verdict used its contents.
            if name != "key" or not focus.address_bar or norm_combo(action["keys"]).rsplit("+", 1)[-1] not in ENTER_KEYS:
                focus = replace(focus, value="")
            return InputTarget(focus=focus, focus_window=window, browser_urls=ctx.browser_urls)
        points = []
        coordinates = [("x", "y", ctx.target)]
        if name == "drag":
            coordinates.append(("x2", "y2", ctx.target2))
        for x_key, y_key, element in coordinates:
            x, y = action[x_key], action[y_key]
            window = top_window_at(ctx.windows, x, y)
            if window is None:
                raise HelperError("not_found", "pointer window is missing")
            points.append(PointTarget(x, y, window, replace(element, value="") if element else None))
        return InputTarget(points=tuple(points), browser_urls=ctx.browser_urls)

    async def send_action(self, token: str, action: dict, *, target: InputTarget | None) -> None:
        name = action["action"]
        if name in ("click", "double_click", "right_click"):
            await self.api.click(token, action["x"], action["y"],
                                 button="right" if name == "right_click" else "left",
                                 count=2 if name == "double_click" else 1, target=target)
        elif name == "type":
            await self.api.type_text(token, action["text"], target=target)
        elif name == "key":
            await self.api.key(token, norm_combo(action["keys"]), target=target)
        elif name == "scroll":
            await self.api.scroll(token, action["x"], action["y"], action.get("dx", 0), action.get("dy", 0), target=target)
        elif name == "drag":
            await self.api.drag(token, action["x"], action["y"], action["x2"], action["y2"], target=target)
        elif name == "move":
            await self.api.move(token, action["x"], action["y"], target=target)
        elif name == "wait":
            await asyncio.sleep(action.get("seconds", 0))
        else:
            raise ValueError(name)

    def record_press(self, task_id: str, app: str, url: str | None, label: str, action: str, via: str) -> None:
        with transaction(self.conn):
            self.conn.execute(
                "INSERT INTO computer_presses (task_id, app, url, label, action, via, at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?)",
                (task_id, app, url, label, action, via, datetime.fromtimestamp(self.clock(), timezone.utc).isoformat()),
            )

    @_helper_errors
    async def act(self, lease, cfg, args, record_id) -> ToolOutcome:
        token = await self._begin(lease, cfg, block_card=True)
        if isinstance(token, ToolOutcome):
            return token
        task_id, drawer = lease.task_id, str(cfg.drawer)
        scope, windows = await self.scope(task_id, drawer)
        action = self.screen_action(task_id, args, scope, windows)
        if isinstance(action, ToolOutcome):
            return action
        ctx = await self.act_context(scope, windows, action)
        verdict = ctx if isinstance(ctx, Verdict) else judge_act(action, ctx)
        if verdict.kind != "do":
            return self._denied(task_id, verdict)
        self._require_dispatch(lease, token)
        self.clear_shot(task_id)
        await self.send_action(token, action, target=self.action_target(action, ctx))
        self.hold.touch(task_id)
        self.hold.note_success(task_id)
        name = action["action"]
        if name in {"click", "double_click"}:
            win = top_window_at(windows, action["x"], action["y"])
            assert win is not None and ctx.target is not None
            self.record_press(task_id, win.bundle_id, ctx.url if win.bundle_id in BROWSER_BUNDLES else None,
                              ctx.target.label, name, "direct")
        return await self._refresh_after_dispatch(lease, cfg, token)

    @_helper_errors
    async def open_app(self, lease, cfg, args, record_id) -> ToolOutcome:
        token = await self._begin(lease, cfg, block_card=True)
        if isinstance(token, ToolOutcome):
            return token
        drawer, app, url = str(cfg.drawer), args["app"], args.get("url")
        scope, windows = await self.scope(lease.task_id, drawer)
        if url is not None:
            status = address_bar_status(url)
            if status == "blocked":
                return self._denied(lease.task_id, Verdict("refuse", "computer.url_blocked", {"url": url}, severe=True))
            if status != "ok" or url != url.strip():
                return _error("computer.url_unknown")
        verdict = judge_open(None if app == "browser" else app, url, scope)
        if verdict.kind != "do":
            return self._denied(lease.task_id, verdict)
        self._require_dispatch(lease, token)
        if app in {"browser", scope.browser_bundle}:
            if self.browser.existing:
                if scope.browser_window is None:
                    return self._no_window(windows)
                if url:
                    return _error("computer.browser_navigate_existing")
            else:
                await self.browser.open(token, drawer, url, before_open=lambda: self._require_dispatch(lease, token))
        else:
            await self.api.open_app(token, app, [url] if url else [], False)
        self.clear_shot(lease.task_id)
        return await self._refresh_after_dispatch(lease, cfg, token)

    @_helper_errors
    async def save_file(self, lease, cfg, args, record_id) -> ToolOutcome:
        token = await self._begin(lease, cfg, block_card=True)
        if isinstance(token, ToolOutcome):
            return token
        task_id, drawer = lease.task_id, str(cfg.drawer)
        scope, windows = await self.scope(task_id, drawer)
        panel = await self.api.open_panel()
        if panel is None or panel.kind != "save" or not self.panel_authorized(panel, authorized(windows, scope)):
            return _error("computer.no_panel")
        name = safe_file_name(args["name"])
        if os.path.lexists(self.browser.downloads_dir(drawer) / name):
            return _error("computer.save_exists")
        self._require_dispatch(lease, token)
        target = self.panel_target(windows, panel)
        await self.api.save_to(token, str(self.browser.downloads_dir(drawer)), name, target=target)
        self.clear_shot(task_id)
        self.hold.touch(task_id)
        self.downloads.scan(drawer)
        return ToolOutcome(t("computer.saved", name=name))

    @_helper_errors
    async def fetch_download(self, lease, cfg, args, record_id) -> ToolOutcome:
        token = await self._begin(lease, cfg)
        if isinstance(token, ToolOutcome):
            return token
        task_id = lease.task_id
        self.require_token(lease, token)
        self.downloads.scan(str(cfg.drawer))
        name = args.get("name")
        if name is None:
            names = "、".join(self.downloads.owned(task_id)) or t("computer.downloads_empty")
            return ToolOutcome(t("computer.downloads", names=names))
        try:
            path = self.downloads.fetch(task_id, name)
            if path is None:
                return _error("computer.no_download", name=name)
            rel = await self.fetch_into(task_id, name, path)
        except PermissionError:
            return _error("computer.download_permission")
        except FileExistsError:
            return _error("computer.download_duplicates")
        except FileTooLargeError:
            return _error("computer.download_too_large")
        except FileNotFoundError:
            return _error("computer.no_download", name=name)
        return ToolOutcome(t("computer.fetched", path=rel))
