"""Python 侧的电脑接口、数据结构和 Unix 套接字客户端（设计 §5.1）。"""
from __future__ import annotations

import asyncio
import base64
import json
import logging
from collections.abc import Awaitable, Callable
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any, Protocol

from megent.harness.limits import COMPUTER_HELPER_TIMEOUT_S, COMPUTER_HUMAN_GRACE_S

_log = logging.getLogger(__name__)
BOUND_TARGET_HELPER_VERSION = "ocu-native-2"
_READER_LIMIT = 16 * 1024 * 1024  # 截屏 base64 一行可能远超默认的 64 KiB
_NOTHING_SENT_CODES = frozenset({"stale_token", "human_active", "no_permission", "not_found", "down"})


@dataclass(frozen=True)
class Window:
    id: int
    pid: int
    bundle_id: str
    title: str
    layer: str              # "normal" | "popup" | "panel" | "menubar" | "other"
    x: int
    y: int
    w: int
    h: int                  # 屏幕点坐标
    z: int                  # 0 = 最上面
    owner: int | None = None
    process_start: str = ""


@dataclass(frozen=True)
class Element:
    role: str
    label: str
    x: int
    y: int
    w: int
    h: int
    window_id: int
    editable: bool = False
    multiline: bool = False
    default_button: bool = False
    address_bar: bool = False
    value: str = ""
    identity: str = ""


@dataclass(frozen=True)
class Shot:
    png: bytes
    width: int
    height: int             # 像素
    scale: float            # 像素 / 点
    origin_x: int
    origin_y: int           # 这张图左上角对应的屏幕点坐标


@dataclass(frozen=True)
class Panel:
    kind: str               # "open" | "save"
    window_id: int
    owner: int | None
    identity: str = ""


@dataclass(frozen=True)
class PointTarget:
    x: int
    y: int
    window: Window
    element: Element | None


@dataclass(frozen=True)
class InputTarget:
    points: tuple[PointTarget, ...] = ()
    focus: Element | None = None
    focus_window: Window | None = None
    panel: Panel | None = None
    panel_window: Window | None = None
    browser_urls: tuple[tuple[Window, str], ...] = ()

    def wire(self) -> dict:
        windows = [p.window for p in self.points] + [w for w, _ in self.browser_urls]
        windows.extend(w for w in (self.focus_window, self.panel_window) if w is not None)
        if not windows or any(not w.process_start for w in windows):
            raise HelperError("not_found", "helper did not supply the expected target identity")
        return asdict(self)


@dataclass(frozen=True)
class HelperInfo:
    version: str
    instance: str
    screen_w: int
    screen_h: int
    scale: float
    accessibility: bool
    screen_recording: bool
    input_monitoring: bool | None


class HelperError(Exception):
    """电脑助手返回或通信失败。"""

    def __init__(self, code: str, detail: str = "") -> None:
        self.code = code
        self.detail = detail
        super().__init__(f"{code}: {detail}" if detail else code)

    @property
    def human_input(self) -> bool:
        return self.code == "human_active" or (self.code == "interrupted" and self.detail == "human_active")

    @property
    def nothing_sent(self) -> bool:
        # interrupted / lost / timeout / failed 都不算：可能已经发出了事件
        return self.code in _NOTHING_SENT_CODES


class ComputerApi(Protocol):
    async def ping(self) -> HelperInfo: ...
    async def request_permissions(self) -> None: ...
    async def set_token(self, token: str) -> None: ...
    async def revoke(self) -> None: ...
    async def windows(self) -> list[Window]: ...
    async def capture(self, window_ids: list[int], *, expected_windows: list[Window] | None = None) -> Shot: ...
    async def click(self, token: str, x: int, y: int, button: str = "left", count: int = 1, *, target: InputTarget | None = None) -> None: ...
    async def type_text(self, token: str, text: str, *, target: InputTarget | None = None) -> None: ...
    async def key(self, token: str, combo: str, *, target: InputTarget | None = None) -> None: ...
    async def scroll(self, token: str, x: int, y: int, dx: int, dy: int, *, target: InputTarget | None = None) -> None: ...
    async def drag(self, token: str, x1: int, y1: int, x2: int, y2: int, *, target: InputTarget | None = None) -> None: ...
    async def move(self, token: str, x: int, y: int, *, target: InputTarget | None = None) -> None: ...
    async def element_at(self, x: int, y: int) -> Element | None: ...
    async def focused(self) -> Element | None: ...
    async def elements(self, window_id: int, max_n: int, *, expected_window: Window | None = None) -> list[Element]: ...
    async def open_panel(self) -> Panel | None: ...
    async def choose_file(self, token: str, path: str, *, target: InputTarget | None = None) -> None: ...
    async def save_to(self, token: str, directory: str, name: str, *, target: InputTarget | None = None) -> None: ...
    async def open_app(self, token: str, bundle_id: str, args: list[str], new_instance: bool) -> int: ...
    async def browser_url(self, window_id: int) -> str | None: ...
    async def human_idle(self) -> float: ...
    async def hold_awake(self, on: bool) -> None: ...
    async def clear_pasteboard(self) -> None: ...
    async def watch(self, dirs: list[str]) -> None: ...


def _parse_window(d: dict[str, Any]) -> Window:
    return Window(
        id=int(d["id"]),
        pid=int(d["pid"]),
        bundle_id=str(d.get("bundle_id") or ""),
        title=str(d.get("title") or ""),
        layer=str(d.get("layer") or "other"),
        x=int(d["x"]),
        y=int(d["y"]),
        w=int(d["w"]),
        h=int(d["h"]),
        z=int(d["z"]),
        owner=int(d["owner"]) if d.get("owner") is not None else None,
        process_start=str(d.get("process_start") or ""),
    )


def _parse_element(d: dict[str, Any] | None) -> Element | None:
    if d is None:
        return None
    return Element(
        role=str(d.get("role") or "other"),
        label=str(d.get("label") or ""),
        x=int(d["x"]),
        y=int(d["y"]),
        w=int(d["w"]),
        h=int(d["h"]),
        window_id=int(d["window_id"]),
        editable=bool(d.get("editable", False)),
        multiline=bool(d.get("multiline", False)),
        default_button=bool(d.get("default_button", False)),
        address_bar=bool(d.get("address_bar", False)),
        value=str(d.get("value") or ""),
        identity=str(d.get("identity") or ""),
    )


def _parse_panel(d: dict[str, Any] | None) -> Panel | None:
    if d is None:
        return None
    return Panel(
        kind=str(d["kind"]),
        window_id=int(d["window_id"]),
        owner=int(d["owner"]) if d.get("owner") is not None else None,
        identity=str(d.get("identity") or ""),
    )


def _parse_info(d: dict[str, Any]) -> HelperInfo:
    screen = d.get("screen") or {}
    perms = d.get("perms") or {}
    im = perms.get("input_monitoring")
    return HelperInfo(
        version=str(d.get("version") or ""),
        instance=str(d.get("instance") or ""),
        screen_w=int(screen.get("w") or 0),
        screen_h=int(screen.get("h") or 0),
        scale=float(screen.get("scale") or 1.0),
        accessibility=bool(perms.get("accessibility", False)),
        screen_recording=bool(perms.get("screen_recording", False)),
        input_monitoring=bool(im) if im is not None else None,
    )


class HelperComputer:
    """经 Unix 套接字连接 MEgentComputer.app（按需懒连接）。"""

    def __init__(
        self,
        socket_path: Path,
        on_file: Callable[[str, str, int], None] | None = None,
        timeout: float = COMPUTER_HELPER_TIMEOUT_S,
        on_connect: Callable[[HelperInfo], Awaitable[None]] | None = None,
    ) -> None:
        self._socket_path = Path(socket_path)
        self._on_file = on_file
        self._timeout = timeout
        self._on_connect = on_connect
        self._reader: asyncio.StreamReader | None = None
        self._writer: asyncio.StreamWriter | None = None
        self._reader_task: asyncio.Task[None] | None = None
        self._pending: dict[int, asyncio.Future[dict[str, Any]]] = {}
        self._next_id = 0
        self._connect_lock = asyncio.Lock()
        self._write_lock = asyncio.Lock()
        self._handshake_task: asyncio.Task[Any] | None = None

    async def _connect(self) -> None:
        """建立套接字连接并启动读循环；连不上抛 HelperError('down')。"""
        try:
            reader, writer = await asyncio.open_unix_connection(
                str(self._socket_path), limit=_READER_LIMIT,
            )
        except OSError as exc:
            raise HelperError("down", str(exc)) from exc
        self._reader = reader
        self._writer = writer
        self._reader_task = asyncio.create_task(self._read_loop(reader))

    async def _ensure_ready(self) -> None:
        if self._handshake_task is asyncio.current_task():
            return
        async with self._connect_lock:
            if self._writer is not None and not self._writer.is_closing():
                return
            await self._connect()
            if self._on_connect is not None:
                self._handshake_task = asyncio.current_task()
                try:
                    info = _parse_info(await self._call("ping"))
                    try:
                        await self._on_connect(info)
                    except Exception:
                        _log.warning("computer on_connect failed", exc_info=True)
                finally:
                    self._handshake_task = None

    async def _read_loop(self, reader: asyncio.StreamReader) -> None:
        try:
            while True:
                raw = await reader.readline()
                if not raw:
                    break
                try:
                    msg = json.loads(raw.decode("utf-8"))
                except (UnicodeDecodeError, json.JSONDecodeError):
                    _log.warning("malformed line from computer helper")
                    continue
                if "event" in msg:
                    if msg.get("event") == "file" and self._on_file is not None:
                        try:
                            self._on_file(str(msg["dir"]), str(msg["name"]), int(msg["inode"]))
                        except Exception:
                            _log.warning("computer on_file callback failed", exc_info=True)
                    continue
                req_id = msg.get("id")
                fut = self._pending.pop(req_id, None)
                if fut is not None and not fut.done():
                    fut.set_result(msg)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            _log.debug("computer reader stopped: %s", exc)
        finally:
            self._drop_connection(HelperError("lost", "helper connection closed"))

    def _drop_connection(self, err: HelperError) -> None:
        writer = self._writer
        self._reader = None
        self._writer = None
        if writer is not None and not writer.is_closing():
            writer.close()
        pending = list(self._pending.values())
        self._pending.clear()
        for fut in pending:
            if not fut.done():
                fut.set_exception(err)

    async def _call(self, op: str, **params: Any) -> dict[str, Any]:
        await self._ensure_ready()
        loop = asyncio.get_running_loop()
        self._next_id += 1
        req_id = self._next_id
        payload = (json.dumps({"id": req_id, "op": op, **params}, ensure_ascii=False) + "\n").encode("utf-8")
        fut: asyncio.Future[dict[str, Any]] = loop.create_future()
        self._pending[req_id] = fut
        maybe_sent = False
        try:
            async with self._write_lock:
                writer = self._writer
                if writer is None or writer.is_closing():
                    raise HelperError("down", "helper not connected")
                maybe_sent = True
                writer.write(payload)
                await writer.drain()
        except HelperError:
            self._pending.pop(req_id, None)
            raise
        except Exception as exc:
            self._pending.pop(req_id, None)
            err = HelperError("lost" if maybe_sent else "down", str(exc))
            self._drop_connection(err)
            raise err from exc

        try:
            rep = await asyncio.wait_for(fut, timeout=self._timeout)
        except TimeoutError as exc:
            self._pending.pop(req_id, None)
            raise HelperError("timeout", f"{op} timed out") from exc
        if not rep.get("ok"):
            raise HelperError(str(rep.get("error") or "failed"), str(rep.get("detail") or ""))
        return rep

    async def aclose(self) -> None:
        task = self._reader_task
        self._reader_task = None
        if task is not None and not task.done():
            task.cancel()
            try:
                await task
            except (asyncio.CancelledError, Exception):
                pass
        self._drop_connection(HelperError("down", "closed"))

    async def ping(self) -> HelperInfo:
        return _parse_info(await self._call("ping"))

    async def request_permissions(self) -> None:
        """让助手向 macOS 申请三项权限：系统弹出询问框，并把助手加进各权限列表。"""
        await self._call("request_permissions")

    async def set_token(self, token: str) -> None:
        await self._call("set_token", token=token)

    async def revoke(self) -> None:
        await self._call("revoke")

    async def windows(self) -> list[Window]:
        rep = await self._call("windows")
        return [_parse_window(w) for w in (rep.get("windows") or ())]

    async def capture(self, window_ids: list[int], *, expected_windows: list[Window] | None = None) -> Shot:
        params = {}
        if expected_windows is not None:
            if [w.id for w in expected_windows] != window_ids or any(not w.process_start for w in expected_windows):
                raise HelperError("not_found", "helper did not supply the expected capture identity")
            params["expected_windows"] = [asdict(w) for w in expected_windows]
        rep = await self._call("capture", window_ids=list(window_ids), **params)
        return Shot(
            png=base64.b64decode(rep["png"]),
            width=int(rep["width"]),
            height=int(rep["height"]),
            scale=float(rep["scale"]),
            origin_x=int(rep["origin_x"]),
            origin_y=int(rep["origin_y"]),
        )

    async def click(self, token: str, x: int, y: int, button: str = "left", count: int = 1, *, target: InputTarget | None = None) -> None:
        await self._call("click", token=token, x=x, y=y, button=button, count=count, **({"target": target.wire()} if target else {}))

    async def type_text(self, token: str, text: str, *, target: InputTarget | None = None) -> None:
        await self._call("type", token=token, text=text, **({"target": target.wire()} if target else {}))

    async def key(self, token: str, combo: str, *, target: InputTarget | None = None) -> None:
        await self._call("key", token=token, combo=combo, **({"target": target.wire()} if target else {}))

    async def scroll(self, token: str, x: int, y: int, dx: int, dy: int, *, target: InputTarget | None = None) -> None:
        await self._call("scroll", token=token, x=x, y=y, dx=dx, dy=dy, **({"target": target.wire()} if target else {}))

    async def drag(self, token: str, x1: int, y1: int, x2: int, y2: int, *, target: InputTarget | None = None) -> None:
        await self._call("drag", token=token, x1=x1, y1=y1, x2=x2, y2=y2, **({"target": target.wire()} if target else {}))

    async def move(self, token: str, x: int, y: int, *, target: InputTarget | None = None) -> None:
        await self._call("move", token=token, x=x, y=y, **({"target": target.wire()} if target else {}))

    async def element_at(self, x: int, y: int) -> Element | None:
        rep = await self._call("element_at", x=x, y=y)
        return _parse_element(rep.get("element"))

    async def focused(self) -> Element | None:
        rep = await self._call("focused")
        return _parse_element(rep.get("element"))

    async def elements(self, window_id: int, max_n: int, *, expected_window: Window | None = None) -> list[Element]:
        params = {}
        if expected_window is not None:
            if expected_window.id != window_id or not expected_window.process_start:
                raise HelperError("not_found", "helper did not supply the expected AX window identity")
            params["expected_window"] = asdict(expected_window)
        rep = await self._call("elements", window_id=window_id, max=max_n, **params)
        out: list[Element] = []
        for item in (rep.get("elements") or ()):
            el = _parse_element(item)
            if el is not None:
                out.append(el)
        return out

    async def open_panel(self) -> Panel | None:
        rep = await self._call("open_panel")
        return _parse_panel(rep.get("panel"))

    async def choose_file(self, token: str, path: str, *, target: InputTarget | None = None) -> None:
        await self._call("choose_file", token=token, path=path, **({"target": target.wire()} if target else {}))

    async def save_to(self, token: str, directory: str, name: str, *, target: InputTarget | None = None) -> None:
        await self._call("save_to", token=token, dir=directory, name=name, **({"target": target.wire()} if target else {}))

    async def open_app(self, token: str, bundle_id: str, args: list[str], new_instance: bool) -> int:
        rep = await self._call("open_app", token=token, bundle_id=bundle_id, args=list(args),
                               new_instance=new_instance)
        return int(rep["pid"])

    async def browser_url(self, window_id: int) -> str | None:
        rep = await self._call("browser_url", window_id=window_id)
        url = rep.get("url")
        return str(url) if url else None

    async def human_idle(self) -> float:
        rep = await self._call("human_idle")
        return float(rep["seconds"])

    async def hold_awake(self, on: bool) -> None:
        await self._call("hold_awake", on=bool(on))

    async def clear_pasteboard(self) -> None:
        await self._call("clear_pasteboard")

    async def watch(self, dirs: list[str]) -> None:
        await self._call("watch", dirs=list(dirs))
