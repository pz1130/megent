"""Remote MCP transport: Streamable HTTP with legacy SSE fallback, idle/size limits, and no-resend semantics."""
from __future__ import annotations

import asyncio
import contextlib
import json
import logging
from collections.abc import AsyncIterator, Awaitable, Callable
from typing import Any

import httpx

from megent.connectors.mcp import (
    McpError,
    McpGone,
    McpTimeout,
    McpUnauthorized,
    NotSent,
)
from megent.harness.limits import (
    CONNECTOR_CALL_TIMEOUT_S,
    SSE_IDLE_TIMEOUT_S,
    SSE_MESSAGE_MAX_BYTES,
)
from megent.net.fetch import Cred, FetchRefused, Policy, SafeFetch

log = logging.getLogger("megent.connectors.remote")

REMOTE_PROTOCOL_VERSION = "2025-06-18"
_MAX_LIST_PAGES = 10
_CANCEL_TIMEOUT_S = 2.0

HeadersFn = Callable[[], Awaitable[dict[str, str]]]


class _SessionExpired(Exception):
    """Internal sentinel when server returns 404 with an existing Mcp-Session-Id."""


class _LegacyFallback(Exception):
    """Internal sentinel when initialize POST returns 404 or 405."""


def _origin_of(url: str) -> tuple[str, str, int]:
    u = httpx.URL(url)
    scheme = u.scheme.lower()
    host = (u.host or "").lower()
    port = u.port if u.port is not None else (443 if scheme == "https" else 80)
    return (scheme, host, port)


async def _iter_sse_events(
    resp: httpx.Response,
    *,
    idle_s: float,
    message_max: int,
) -> AsyncIterator[tuple[str | None, str | None]]:
    """Yield `(event_name, data)` tuples from an SSE stream with per-chunk idle timeout and per-event byte cap."""
    ait = resp.aiter_bytes().__aiter__()
    buf = bytearray()
    event_name: str | None = None
    data_lines: list[str] = []
    event_bytes = 0

    def _finish_event() -> tuple[str | None, str | None] | None:
        nonlocal event_name, data_lines, event_bytes
        if not data_lines and event_name is None:
            event_bytes = 0
            return None
        ev = (event_name, "\n".join(data_lines) if data_lines else None)
        event_name = None
        data_lines = []
        event_bytes = 0
        return ev

    while True:
        try:
            async with asyncio.timeout(idle_s):
                chunk = await anext(ait)
        except StopAsyncIteration:
            break
        except TimeoutError as exc:
            raise McpTimeout("SSE idle timeout") from exc
        except (httpx.HTTPError, OSError) as exc:
            raise McpGone(f"SSE stream error: {exc}") from exc

        if not chunk:
            continue
        buf.extend(chunk)
        if len(buf) + event_bytes > message_max:
            raise McpGone(f"SSE event exceeded {message_max} bytes")

        while True:
            nl = buf.find(b"\n")
            if nl == -1:
                break
            raw_line = bytes(buf[:nl])
            del buf[: nl + 1]
            if raw_line.endswith(b"\r"):
                raw_line = raw_line[:-1]
            line = raw_line.decode("utf-8", errors="replace")

            if line == "":
                ev = _finish_event()
                if ev is not None:
                    yield ev
                continue
            if line.startswith(":"):
                continue

            event_bytes += len(raw_line) + 1
            if event_bytes > message_max:
                raise McpGone(f"SSE event exceeded {message_max} bytes")

            if ":" in line:
                field, val = line.split(":", 1)
                if val.startswith(" "):
                    val = val[1:]
            else:
                field, val = line, ""

            if field == "event":
                event_name = val
            elif field == "data":
                data_lines.append(val)

    if buf:
        raw_line = bytes(buf)
        if raw_line.endswith(b"\r"):
            raw_line = raw_line[:-1]
        line = raw_line.decode("utf-8", errors="replace")
        if line and not line.startswith(":"):
            event_bytes += len(raw_line) + 1
            if event_bytes > message_max:
                raise McpGone(f"SSE event exceeded {message_max} bytes")
            if ":" in line:
                field, val = line.split(":", 1)
                if val.startswith(" "):
                    val = val[1:]
            else:
                field, val = line, ""
            if field == "event":
                event_name = val
            elif field == "data":
                data_lines.append(val)

    ev = _finish_event()
    if ev is not None:
        yield ev


class RemoteSession:
    """One remote MCP session over Streamable HTTP (or legacy SSE fallback)."""

    def __init__(
        self,
        url: str,
        fetch: SafeFetch,
        headers: HeadersFn,
        *,
        allow_local: tuple[str, int] | None = None,
        call_timeout_s: float = CONNECTOR_CALL_TIMEOUT_S,
        idle_s: float = SSE_IDLE_TIMEOUT_S,
        message_max: int = SSE_MESSAGE_MAX_BYTES,
    ) -> None:
        self._url = url
        self._fetch = fetch
        self._headers = headers
        self._allow_local = allow_local
        self._call_timeout_s = call_timeout_s
        self._idle_s = idle_s
        self._message_max = message_max

        self._session_id: str | None = None
        self._protocol_version: str | None = None
        self._next_id = 1
        self._alive = False

        self._legacy_endpoint: str | None = None
        self._legacy_task: asyncio.Task[None] | None = None
        self._legacy_pending: dict[int, asyncio.Future[Any]] = {}
        self._legacy_ready: asyncio.Future[str] | None = None

    @property
    def alive(self) -> bool:
        return self._alive

    def _policy(self, extra: dict[str, str], *, total_timeout_s: float | None = None) -> Policy:
        cred = Cred.RESOURCE if extra else Cred.NONE
        return Policy(
            cred=cred,
            total_timeout_s=total_timeout_s,
            max_bytes=self._message_max,
            allow_local=self._allow_local,
        )

    def _build_headers(
        self,
        extra: dict[str, str],
        *,
        include_protocol: bool = True,
        accept: str = "application/json, text/event-stream",
        content_type: str | None = "application/json",
    ) -> dict[str, str]:
        hdrs: dict[str, str] = {"Accept": accept}
        if content_type is not None:
            hdrs["Content-Type"] = content_type
        if include_protocol and self._protocol_version:
            hdrs["MCP-Protocol-Version"] = self._protocol_version
        if self._session_id:
            hdrs["Mcp-Session-Id"] = self._session_id
        hdrs.update(extra)
        return hdrs

    def _post_url(self) -> str:
        return self._legacy_endpoint or self._url

    async def _send_notification(self, method: str, params: dict[str, Any] | None = None, *, timeout_s: float = _CANCEL_TIMEOUT_S) -> None:
        body: dict[str, Any] = {"jsonrpc": "2.0", "method": method}
        if params is not None:
            body["params"] = params
        try:
            extra = await self._headers()
            hdrs = self._build_headers(extra)
            await self._fetch.request(
                "POST",
                self._post_url(),
                policy=self._policy(extra, total_timeout_s=timeout_s),
                headers=hdrs,
                json_body=body,
            )
        except Exception:
            pass

    async def _reject_server_request(self, server_id: Any) -> None:
        body = {
            "jsonrpc": "2.0",
            "id": server_id,
            "error": {"code": -32601, "message": "not supported"},
        }
        try:
            extra = await self._headers()
            hdrs = self._build_headers(extra)
            await self._fetch.request(
                "POST",
                self._post_url(),
                policy=self._policy(extra, total_timeout_s=_CANCEL_TIMEOUT_S),
                headers=hdrs,
                json_body=body,
            )
        except Exception:
            pass

    async def _handle_payload(self, payload: Any, req_id: int) -> tuple[bool, Any]:
        items = payload if isinstance(payload, list) else [payload]
        for msg in items:
            if not isinstance(msg, dict):
                continue
            if "method" in msg:
                if "id" in msg and msg["id"] is not None:
                    await self._reject_server_request(msg["id"])
                continue
            if msg.get("id") == req_id:
                if "error" in msg and msg["error"] is not None:
                    err = msg["error"]
                    text = err.get("message", str(err)) if isinstance(err, dict) else str(err)
                    raise McpError(text)
                return True, msg.get("result")
        return False, None

    async def _read_json_body(self, resp: httpx.Response) -> Any:
        chunks: list[bytes] = []
        total = 0
        try:
            async for chunk in resp.aiter_bytes():
                total += len(chunk)
                if total > self._message_max:
                    raise McpGone(f"JSON response exceeded {self._message_max} bytes")
                chunks.append(chunk)
        except McpGone:
            raise
        except (httpx.TimeoutException, TimeoutError) as exc:
            raise McpTimeout(str(exc)) from exc
        except (httpx.HTTPError, OSError) as exc:
            raise McpGone(str(exc)) from exc
        try:
            return json.loads(b"".join(chunks).decode("utf-8"))
        except Exception as exc:
            raise McpGone(f"invalid JSON response: {exc}") from exc

    async def _legacy_loop(self) -> None:
        assert self._legacy_ready is not None
        try:
            extra = await self._headers()
            hdrs = self._build_headers(
                extra,
                include_protocol=False,
                accept="text/event-stream",
                content_type=None,
            )
            async with self._fetch.stream(
                "GET",
                self._url,
                policy=self._policy(extra, total_timeout_s=None),
                headers=hdrs,
            ) as resp:
                if resp.status_code == 401:
                    raise McpUnauthorized(resp.headers.get("www-authenticate", ""))
                if resp.status_code >= 400:
                    raise McpError(f"HTTP {resp.status_code}")

                async for ev_name, data in _iter_sse_events(resp, idle_s=self._idle_s, message_max=self._message_max):
                    if data is None:
                        continue
                    if ev_name == "endpoint" and not self._legacy_ready.done():
                        endpoint_url = str(httpx.URL(self._url).join(data.strip()))
                        if _origin_of(endpoint_url) != _origin_of(self._url):
                            self._legacy_ready.set_exception(McpError("endpoint on another origin"))
                            return
                        self._legacy_ready.set_result(endpoint_url)
                        continue
                    try:
                        payload = json.loads(data)
                    except json.JSONDecodeError:
                        continue
                    items = payload if isinstance(payload, list) else [payload]
                    for msg in items:
                        if not isinstance(msg, dict):
                            continue
                        if "method" in msg:
                            if "id" in msg and msg["id"] is not None:
                                asyncio.create_task(self._reject_server_request(msg["id"]))
                            continue
                        mid = msg.get("id")
                        if mid in self._legacy_pending:
                            fut = self._legacy_pending.pop(mid)
                            if not fut.done():
                                if "error" in msg and msg["error"] is not None:
                                    err = msg["error"]
                                    text = err.get("message", str(err)) if isinstance(err, dict) else str(err)
                                    fut.set_exception(McpError(text))
                                else:
                                    fut.set_result(msg.get("result"))
            err: Exception = McpGone("legacy SSE stream closed")
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            err = exc if isinstance(exc, (McpError, McpGone, McpTimeout, McpUnauthorized)) else McpGone(str(exc))

        self._alive = False
        if not self._legacy_ready.done():
            self._legacy_ready.set_exception(err)
        for fut in list(self._legacy_pending.values()):
            if not fut.done():
                fut.set_exception(err)
        self._legacy_pending.clear()

    async def _start_legacy(self) -> None:
        loop = asyncio.get_running_loop()
        self._legacy_ready = loop.create_future()
        self._legacy_task = asyncio.create_task(self._legacy_loop())
        try:
            async with asyncio.timeout(self._idle_s):
                self._legacy_endpoint = await self._legacy_ready
        except TimeoutError as exc:
            await self.stop()
            raise McpTimeout("timed out waiting for legacy SSE endpoint") from exc
        except Exception:
            await self.stop()
            raise

    async def _rpc(
        self,
        method: str,
        params: dict[str, Any] | None = None,
        *,
        is_call: bool = False,
        gate: Callable[[], str | None] | None = None,
        allow_legacy_fallback: bool = False,
        include_protocol: bool = True,
    ) -> Any:
        extra = await self._headers()
        if gate is not None:
            why = gate()
            if why is not None:
                raise NotSent(why)

        req_id = self._next_id
        self._next_id += 1
        body: dict[str, Any] = {"jsonrpc": "2.0", "id": req_id, "method": method}
        if params is not None:
            body["params"] = params

        if self._legacy_endpoint is not None:
            loop = asyncio.get_running_loop()
            fut: asyncio.Future[Any] = loop.create_future()
            self._legacy_pending[req_id] = fut
            try:
                async with asyncio.timeout(self._call_timeout_s):
                    hdrs = self._build_headers(extra, include_protocol=include_protocol)
                    resp = await self._fetch.request(
                        "POST",
                        self._legacy_endpoint,
                        policy=self._policy(extra, total_timeout_s=None),
                        headers=hdrs,
                        json_body=body,
                    )
                    if resp.status == 401:
                        raise McpUnauthorized(resp.headers.get("www-authenticate", ""))
                    if 400 <= resp.status < 500:
                        raise McpError(f"HTTP {resp.status}")
                    if resp.status >= 500:
                        if is_call:
                            raise McpGone(f"HTTP {resp.status} after send")
                        raise McpError(f"HTTP {resp.status}")
                    return await fut
            except FetchRefused as exc:
                self._legacy_pending.pop(req_id, None)
                if exc.reason in ("address", "scheme", "redirect"):
                    err = McpGone(str(exc))
                    err.not_sent = True  # type: ignore[attr-defined]
                    raise err from exc
                if exc.reason == "timeout":
                    if is_call:
                        await self._send_notification("notifications/cancelled", {"requestId": req_id, "reason": "timeout"})
                    raise McpTimeout(str(exc)) from exc
                if is_call:
                    await self._send_notification("notifications/cancelled", {"requestId": req_id, "reason": "error"})
                raise McpGone(str(exc)) from exc
            except (TimeoutError, McpTimeout) as exc:
                self._legacy_pending.pop(req_id, None)
                if is_call:
                    await self._send_notification("notifications/cancelled", {"requestId": req_id, "reason": "timeout"})
                raise McpTimeout("call timed out") from exc
            except McpGone:
                self._legacy_pending.pop(req_id, None)
                raise
            finally:
                self._legacy_pending.pop(req_id, None)

        hdrs = self._build_headers(extra, include_protocol=include_protocol)
        try:
            async with asyncio.timeout(self._call_timeout_s):
                async with self._fetch.stream(
                    "POST",
                    self._url,
                    policy=self._policy(extra, total_timeout_s=None),
                    headers=hdrs,
                    json_body=body,
                ) as resp:
                    if resp.status_code == 401:
                        raise McpUnauthorized(resp.headers.get("www-authenticate", ""))
                    if allow_legacy_fallback and resp.status_code in (404, 405):
                        raise _LegacyFallback()
                    if resp.status_code == 404 and self._session_id:
                        raise _SessionExpired()
                    if 400 <= resp.status_code < 500:
                        raise McpError(f"HTTP {resp.status_code}")
                    if resp.status_code >= 500:
                        if is_call:
                            raise McpGone(f"HTTP {resp.status_code} after send")
                        raise McpError(f"HTTP {resp.status_code}")

                    sid = resp.headers.get("mcp-session-id")
                    if sid:
                        self._session_id = sid

                    ctype = resp.headers.get("content-type", "").lower()
                    if "text/event-stream" in ctype:
                        async for _ev_name, data in _iter_sse_events(
                            resp, idle_s=self._idle_s, message_max=self._message_max
                        ):
                            if data is None:
                                continue
                            try:
                                payload = json.loads(data)
                            except json.JSONDecodeError:
                                continue
                            found, res = await self._handle_payload(payload, req_id)
                            if found:
                                return res
                        raise McpGone("SSE stream ended before reply")
                    else:
                        payload = await self._read_json_body(resp)
                        found, res = await self._handle_payload(payload, req_id)
                        if not found:
                            raise McpGone("JSON response missing matching id")
                        return res
        except (_LegacyFallback, _SessionExpired, McpUnauthorized, McpError, NotSent):
            raise
        except FetchRefused as exc:
            if exc.reason in ("address", "scheme", "redirect"):
                err = McpGone(str(exc))
                err.not_sent = True  # type: ignore[attr-defined]
                raise err from exc
            if exc.reason == "timeout":
                if is_call:
                    await self._send_notification("notifications/cancelled", {"requestId": req_id, "reason": "timeout"})
                raise McpTimeout(str(exc)) from exc
            if is_call:
                await self._send_notification("notifications/cancelled", {"requestId": req_id, "reason": "error"})
            raise McpGone(str(exc)) from exc
        except (TimeoutError, McpTimeout) as exc:
            if is_call:
                await self._send_notification("notifications/cancelled", {"requestId": req_id, "reason": "timeout"})
            raise McpTimeout("call timed out") from exc
        except McpGone as exc:
            if is_call and not getattr(exc, "not_sent", False):
                await self._send_notification("notifications/cancelled", {"requestId": req_id, "reason": "error"})
            raise

    async def start(self) -> dict[str, Any]:
        init_params = {
            "protocolVersion": REMOTE_PROTOCOL_VERSION,
            "capabilities": {},
            "clientInfo": {"name": "megent", "version": "5"},
        }
        try:
            result = await self._rpc(
                "initialize",
                init_params,
                allow_legacy_fallback=True,
                include_protocol=False,
            )
        except _LegacyFallback:
            await self._start_legacy()
            result = await self._rpc("initialize", init_params, include_protocol=False)
        except _SessionExpired:
            self._session_id = None
            result = await self._rpc(
                "initialize",
                init_params,
                allow_legacy_fallback=True,
                include_protocol=False,
            )

        if not isinstance(result, dict):
            result = {}
        srv_ver = str(result.get("protocolVersion") or REMOTE_PROTOCOL_VERSION)
        self._protocol_version = srv_ver
        await self._send_notification("notifications/initialized")
        self._alive = True
        return result

    async def list_tools(self) -> list[dict[str, Any]]:
        for attempt in range(2):
            try:
                tools: list[dict[str, Any]] = []
                cursor: str | None = None
                for _ in range(_MAX_LIST_PAGES):
                    params: dict[str, Any] = {"cursor": cursor} if cursor is not None else {}
                    res = await self._rpc("tools/list", params)
                    if isinstance(res, dict):
                        page = res.get("tools") or []
                        if isinstance(page, list):
                            tools.extend(page)
                        cursor = res.get("nextCursor")
                    else:
                        cursor = None
                    if not cursor:
                        break
                return tools
            except _SessionExpired:
                if attempt == 0:
                    self._session_id = None
                    await self.start()
                    continue
                raise McpError("session expired")
        raise McpError("session expired")

    async def call(
        self,
        name: str,
        arguments: dict[str, Any],
        *,
        gate: Callable[[], str | None] | None = None,
    ) -> dict[str, Any]:
        try:
            res = await self._rpc(
                "tools/call",
                {"name": name, "arguments": arguments},
                is_call=True,
                gate=gate,
            )
        except _SessionExpired as exc:
            self._session_id = None
            raise McpError("session expired") from exc
        return res if isinstance(res, dict) else {"content": [{"type": "text", "text": str(res)}]}

    async def stop(self) -> None:
        self._alive = False
        task = self._legacy_task
        self._legacy_task = None
        if task is not None and not task.done():
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await task
        for fut in list(self._legacy_pending.values()):
            if not fut.done():
                fut.set_exception(McpGone("session stopped"))
        self._legacy_pending.clear()
        self._legacy_endpoint = None

        sid = self._session_id
        self._session_id = None
        if sid:
            try:
                extra = await self._headers()
                hdrs = self._build_headers(extra, content_type=None)
                hdrs["Mcp-Session-Id"] = sid
                await self._fetch.request(
                    "DELETE",
                    self._url,
                    policy=self._policy(extra, total_timeout_s=_CANCEL_TIMEOUT_S),
                    headers=hdrs,
                )
            except Exception:
                pass
