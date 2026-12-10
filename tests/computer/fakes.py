"""测试用的假电脑（实现 ComputerApi，内存态，不碰屏幕和系统）。"""
from __future__ import annotations

import io
from dataclasses import replace
from pathlib import Path
from typing import Any

from PIL import Image

from megent.computer.api import Element, HelperError, HelperInfo, InputTarget, Panel, Shot, Window
from megent.computer.judge import top_window_at
from megent.harness.limits import COMPUTER_HUMAN_GRACE_S

_PRE_EVENT_FAILS = frozenset({"stale_token", "human_active", "down", "no_permission", "not_found"})


def png_of(w: int, h: int, color: tuple[int, int, int] = (240, 240, 240)) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (max(1, w), max(1, h)), color).save(buf, format="PNG")
    return buf.getvalue()


class FakeComputer:
    def __init__(
        self,
        *,
        screen_w: int = 1440,
        screen_h: int = 900,
        scale: float = 2.0,
        version: str = "ocu-native-2",
        instance: str = "i1",
        accessibility: bool = True,
        screen_recording: bool = True,
        input_monitoring: bool | None = True,
    ) -> None:
        self.screen_w = screen_w
        self.screen_h = screen_h
        self.scale = scale
        self.version = version
        self.instance = instance
        self.accessibility = accessibility
        self.screen_recording = screen_recording
        self.input_monitoring = input_monitoring
        self.perms: dict[str, bool | None] = {
            "accessibility": accessibility,
            "screen_recording": screen_recording,
            "input_monitoring": input_monitoring,
        }

        self.windows_list: list[Window] = []
        self.elements_by_window: dict[int, list[Element]] = {}
        self.focus: Element | None = None
        self.urls: dict[int, str] = {}
        self.panel: Panel | None = None
        self.token: str | None = None
        self.idle: float = 999.0
        self.events: list[tuple[str, dict[str, Any]]] = []
        self.bound_targets: list[InputTarget] = []
        self.captured: list[list[int]] = []
        self.pasteboard_cleared: int = 0
        self.awake: bool = False
        self.opened: list[tuple[str, list[str], bool]] = []
        self.chosen: list[str] = []
        self.chosen_bytes: list[bytes] = []
        self.saved: list[tuple[str, str]] = []
        self.watched_dirs: list[str] = []
        self.down: bool = False
        self.fail_next: str | HelperError | None = None
        self.shot_color: tuple[int, int, int] = (240, 240, 240)
        self._next_pid = 1000

    def _check_down(self) -> None:
        if self.down:
            raise HelperError("down", "fake helper down")

    def _check_screen_gate(self, token: str) -> None:
        self._check_down()
        if not self.token or token != self.token:
            raise HelperError("stale_token", "token mismatch")
        if self.idle < COMPUTER_HUMAN_GRACE_S:
            raise HelperError("human_active", "human recently active")

    def _record_screen_event(self, op: str, args: dict[str, Any], token: str) -> None:
        self._check_screen_gate(token)
        failure = self.fail_next
        self.fail_next = None
        if isinstance(failure, str):
            failure = HelperError(failure, f"fake fail_next={failure}")
        if failure is not None and failure.code in _PRE_EVENT_FAILS:
            raise failure
        self.events.append((op, dict(args)))
        if failure is not None:
            raise failure

    async def request_permissions(self) -> None:
        self._check_down()
        self.events.append(("request_permissions", {}))

    async def ping(self) -> HelperInfo:
        self._check_down()
        return HelperInfo(
            version=self.version,
            instance=self.instance,
            screen_w=self.screen_w,
            screen_h=self.screen_h,
            scale=self.scale,
            accessibility=bool(self.perms["accessibility"]),
            screen_recording=bool(self.perms["screen_recording"]),
            input_monitoring=self.perms["input_monitoring"],
        )

    async def set_token(self, token: str) -> None:
        self._check_down()
        self.token = token

    async def revoke(self) -> None:
        self._check_down()
        self.token = None

    async def windows(self) -> list[Window]:
        self._check_down()
        return list(self.windows_list)

    async def capture(self, window_ids: list[int], *, expected_windows: list[Window] | None = None) -> Shot:
        self._check_down()
        ids = list(window_ids)
        selected = [w for w in self.windows_list if w.id in ids]
        if expected_windows is not None and selected != expected_windows:
            raise HelperError("not_found", "capture window changed")
        if selected:
            min_x = min(w.x for w in selected)
            min_y = min(w.y for w in selected)
            max_x = max(w.x + w.w for w in selected)
            max_y = max(w.y + w.h for w in selected)
        else:
            min_x, min_y, max_x, max_y = 0, 0, self.screen_w, self.screen_h
        w_pt = max(1, max_x - min_x)
        h_pt = max(1, max_y - min_y)
        w_px = max(1, int(round(w_pt * self.scale)))
        h_px = max(1, int(round(h_pt * self.scale)))
        buf = io.BytesIO()
        Image.new("RGB", (w_px, h_px), self.shot_color).save(buf, format="PNG")
        self.captured.append(ids)
        return Shot(png=buf.getvalue(), width=w_px, height=h_px, scale=self.scale,
                    origin_x=min_x, origin_y=min_y)

    async def _check_target(self, target: InputTarget | None) -> None:
        if target is None:
            return
        for point in target.points:
            current = await self.element_at(point.x, point.y)
            if current and (not point.element or current != point.element):
                current = replace(current, value="")
            if top_window_at(self.windows_list, point.x, point.y) != point.window or current != point.element:
                raise HelperError("not_found", "pointer target changed")
        if target.focus_window is not None:
            focus = self.focus
            if focus and target.focus and not target.focus.value:
                focus = replace(focus, value="")
            if target.focus_window not in self.windows_list or focus != target.focus:
                raise HelperError("not_found", "keyboard focus changed")
        if target.panel_window is not None and (target.panel_window not in self.windows_list or self.panel != target.panel):
            raise HelperError("not_found", "panel changed")
        if any(self.urls.get(w.id) != url or w not in self.windows_list for w, url in target.browser_urls):
            raise HelperError("not_found", "browser page changed")
        self.bound_targets.append(target)

    async def click(self, token: str, x: int, y: int, button: str = "left", count: int = 1, *, target: InputTarget | None = None) -> None:
        await self._check_target(target)
        self._record_screen_event("click", {"x": x, "y": y, "button": button, "count": count}, token)

    async def type_text(self, token: str, text: str, *, target: InputTarget | None = None) -> None:
        await self._check_target(target)
        self._record_screen_event("type", {"text": text}, token)

    async def key(self, token: str, combo: str, *, target: InputTarget | None = None) -> None:
        await self._check_target(target)
        self._record_screen_event("key", {"combo": combo}, token)

    async def scroll(self, token: str, x: int, y: int, dx: int, dy: int, *, target: InputTarget | None = None) -> None:
        await self._check_target(target)
        self._record_screen_event("scroll", {"x": x, "y": y, "dx": dx, "dy": dy}, token)

    async def drag(self, token: str, x1: int, y1: int, x2: int, y2: int, *, target: InputTarget | None = None) -> None:
        await self._check_target(target)
        self._record_screen_event("drag", {"x1": x1, "y1": y1, "x2": x2, "y2": y2}, token)

    async def move(self, token: str, x: int, y: int, *, target: InputTarget | None = None) -> None:
        await self._check_target(target)
        self._record_screen_event("move", {"x": x, "y": y}, token)

    async def element_at(self, x: int, y: int) -> Element | None:
        self._check_down()
        hits: list[Element] = []
        for els in self.elements_by_window.values():
            for el in els:
                if el.x <= x < el.x + el.w and el.y <= y < el.y + el.h:
                    hits.append(el)
        if not hits:
            return None
        return min(hits, key=lambda el: el.w * el.h)

    async def focused(self) -> Element | None:
        self._check_down()
        return self.focus

    async def elements(self, window_id: int, max_n: int, *, expected_window: Window | None = None) -> list[Element]:
        self._check_down()
        if expected_window is not None and expected_window not in self.windows_list:
            raise HelperError("not_found", "AX window changed")
        return list((self.elements_by_window.get(window_id) or ())[:max_n])

    async def open_panel(self) -> Panel | None:
        self._check_down()
        return self.panel

    async def choose_file(self, token: str, path: str, *, target: InputTarget | None = None) -> None:
        await self._check_target(target)
        self._record_screen_event("choose_file", {"path": path}, token)
        self.chosen.append(path)
        try:
            self.chosen_bytes.append(Path(path).read_bytes())
        except OSError:
            self.chosen_bytes.append(b"")

    async def save_to(self, token: str, directory: str, name: str, *, target: InputTarget | None = None) -> None:
        await self._check_target(target)
        self._record_screen_event("save_to", {"dir": directory, "name": name}, token)
        self.saved.append((directory, name))

    async def open_app(self, token: str, bundle_id: str, args: list[str], new_instance: bool) -> int:
        self._check_screen_gate(token)
        self.opened.append((bundle_id, list(args), new_instance))
        self._next_pid += 1
        return self._next_pid

    async def browser_url(self, window_id: int) -> str | None:
        self._check_down()
        return self.urls.get(window_id)

    async def human_idle(self) -> float:
        self._check_down()
        return self.idle

    async def hold_awake(self, on: bool) -> None:
        self._check_down()
        self.awake = bool(on)

    async def clear_pasteboard(self) -> None:
        self._check_down()
        self.pasteboard_cleared += 1

    async def watch(self, dirs: list[str]) -> None:
        self._check_down()
        self.watched_dirs = list(dirs)
