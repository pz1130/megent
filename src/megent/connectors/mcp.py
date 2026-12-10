"""Async MCP stdio JSON-RPC session with server-request rejection, log skipping, and timeouts."""
from __future__ import annotations

import asyncio
import contextlib
import json
import logging
from pathlib import Path
from typing import Any

from megent.harness.limits import CONNECTOR_CALL_TIMEOUT_S, CONNECTOR_START_TIMEOUT_S
from megent.hostrun.profile import SANDBOX_EXEC
from megent.logs import log_event
from megent.secrets.redact import Redactor

log = logging.getLogger("megent.connectors.mcp")

PROTOCOL_VERSION = "2025-06-18"
_STDERR_KEEP_BYTES = 2000
_MAX_LIST_PAGES = 10


class McpError(Exception):
    """Raised when the MCP server returns a JSON-RPC error payload."""


class McpTimeout(Exception):
    """Raised when an MCP request exceeds its timeout and its process is killed."""


class McpGone(Exception):
    """Raised when the MCP server process exits unexpectedly or refuses I/O."""


class NotSent(Exception):
    """Blocked by pre-dispatch gate before a single byte was written."""

    def __init__(self, reason: str) -> None:
        self.reason = reason
        super().__init__(reason)


class McpUnauthorized(Exception):
    """Remote MCP server returned HTTP 401."""

    def __init__(self, www_authenticate: str = "") -> None:
        self.www_authenticate = www_authenticate
        super().__init__(www_authenticate or "HTTP 401")


class McpSession:
    """Manages one stdio JSON-RPC 2.0 MCP child process."""

    def __init__(
        self,
        start_timeout: float = CONNECTOR_START_TIMEOUT_S,
        redactor: Redactor | None = None,
    ) -> None:
        self._start_timeout = start_timeout
        self._redactor = redactor if redactor is not None else Redactor()
        self._proc: asyncio.subprocess.Process | None = None
        self._next_id = 1
        self._pending: dict[int, asyncio.Future[Any]] = {}
        self._reader_task: asyncio.Task[None] | None = None
        self._stderr_task: asyncio.Task[None] | None = None
        self._stderr_tail = bytearray()
        self._write_lock = asyncio.Lock()

    @property
    def returncode(self) -> int | None:
        return None if self._proc is None else self._proc.returncode

    def _stderr_snippet(self) -> str:
        text = bytes(self._stderr_tail).decode("utf-8", errors="replace").strip()
        return self._redactor.redact(text).text

    async def start(
        self,
        argv: list[str],
        env: dict[str, str],
        cwd: Path,
        profile: Path | None,
    ) -> dict[str, Any]:
        cmd = [SANDBOX_EXEC, "-f", str(profile), *argv] if profile is not None else list(argv)
        self._proc = await asyncio.create_subprocess_exec(
            *cmd,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            cwd=str(cwd),
            env=env,
            limit=4 * 1024 * 1024,
        )
        self._reader_task = asyncio.create_task(self._read_stdout())
        self._stderr_task = asyncio.create_task(self._read_stderr())

        try:
            result = await self._request(
                "initialize",
                {
                    "protocolVersion": PROTOCOL_VERSION,
                    "capabilities": {},
                    "clientInfo": {"name": "megent", "version": "3"},
                },
                timeout=self._start_timeout,
            )
            await self._write_line({"jsonrpc": "2.0", "method": "notifications/initialized"})
            return result
        except McpTimeout:
            await self._kill()
            raise
        except BaseException:
            await self._kill()
            raise

    async def _write_line(self, obj: dict[str, Any]) -> None:
        if self._proc is None or self._proc.stdin is None or self._proc.returncode is not None:
            raise McpGone("MCP process is not running")
        payload = (json.dumps(obj, ensure_ascii=False) + "\n").encode("utf-8")
        async with self._write_lock:
            try:
                self._proc.stdin.write(payload)
                await self._proc.stdin.drain()
            except (BrokenPipeError, ConnectionResetError, OSError) as exc:
                raise McpGone("MCP stdin closed") from exc

    async def _read_stderr(self) -> None:
        if self._proc is None or self._proc.stderr is None:
            return
        try:
            while True:
                chunk = await self._proc.stderr.read(4096)
                if not chunk:
                    break
                self._stderr_tail.extend(chunk)
                if len(self._stderr_tail) > _STDERR_KEEP_BYTES:
                    del self._stderr_tail[:-_STDERR_KEEP_BYTES]
        except Exception:
            pass

    async def _read_stdout(self) -> None:
        assert self._proc is not None and self._proc.stdout is not None
        try:
            while True:
                raw = await self._proc.stdout.readline()
                if not raw:
                    break
                line = raw.decode("utf-8", errors="replace").strip()
                if not line:
                    continue
                try:
                    msg = json.loads(line)
                except ValueError:
                    continue
                if not isinstance(msg, dict) or "jsonrpc" not in msg:
                    continue

                if "method" in msg:
                    if "id" in msg and msg["id"] is not None:
                        try:
                            await self._write_line({
                                "jsonrpc": "2.0",
                                "id": msg["id"],
                                "error": {"code": -32601, "message": "not supported"},
                            })
                        except McpGone:
                            break
                    continue

                if "id" in msg and msg["id"] in self._pending:
                    fut = self._pending.pop(msg["id"])
                    if fut.done():
                        continue
                    if "error" in msg and msg["error"] is not None:
                        err = msg["error"]
                        message = err.get("message") if isinstance(err, dict) else str(err)
                        fut.set_exception(McpError(str(message)))
                    else:
                        fut.set_result(msg.get("result") or {})
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            log_event(log, "mcp.stdout_error", error_type=type(exc).__name__)
        finally:
            self._fail_pending(McpGone("MCP process exited"))

    def _fail_pending(self, exc: Exception) -> None:
        while self._pending:
            _, fut = self._pending.popitem()
            if not fut.done():
                fut.set_exception(exc)

    async def _request(self, method: str, params: dict[str, Any], *, timeout: float) -> dict[str, Any]:
        if self._proc is None or self._proc.returncode is not None:
            raise McpGone("MCP process has exited")
        req_id = self._next_id
        self._next_id += 1
        fut: asyncio.Future[dict[str, Any]] = asyncio.get_running_loop().create_future()
        self._pending[req_id] = fut
        try:
            await self._write_line({"jsonrpc": "2.0", "id": req_id, "method": method, "params": params})
            return await asyncio.wait_for(fut, timeout=timeout)
        except TimeoutError as exc:
            self._pending.pop(req_id, None)
            await self._kill()
            snippet = self._stderr_snippet()
            log_event(log, "mcp.timeout", method=method, timeout=timeout, stderr=snippet[:400])
            raise McpTimeout(f"MCP {method} timed out") from exc
        except McpGone:
            self._pending.pop(req_id, None)
            snippet = self._stderr_snippet()
            if snippet:
                log_event(log, "mcp.gone", method=method, stderr=snippet[:400])
            raise
        finally:
            self._pending.pop(req_id, None)

    async def list_tools(self) -> list[dict[str, Any]]:
        tools: list[dict[str, Any]] = []
        cursor: str | None = None
        for _ in range(_MAX_LIST_PAGES):
            params = {"cursor": cursor} if cursor is not None else {}
            res = await self._request("tools/list", params, timeout=self._start_timeout)
            page = res.get("tools") or []
            tools.extend(page)
            cursor = res.get("nextCursor")
            if not cursor:
                break
        return tools

    async def call(
        self,
        name: str,
        arguments: dict[str, Any],
        timeout: float = CONNECTOR_CALL_TIMEOUT_S,
    ) -> dict[str, Any]:
        return await self._request(
            "tools/call",
            {"name": name, "arguments": arguments},
            timeout=timeout,
        )

    async def _kill(self) -> None:
        if self._proc is not None and self._proc.returncode is None:
            with contextlib.suppress(ProcessLookupError):
                self._proc.terminate()
            try:
                await asyncio.wait_for(self._proc.wait(), timeout=2.0)
            except TimeoutError:
                with contextlib.suppress(ProcessLookupError):
                    self._proc.kill()
                with contextlib.suppress(Exception):
                    await self._proc.wait()
        elif self._proc is not None:
            with contextlib.suppress(Exception):
                await self._proc.wait()
        self._fail_pending(McpGone("MCP process stopped"))
        for task in (self._reader_task, self._stderr_task):
            if task is not None and not task.done():
                task.cancel()
                with contextlib.suppress(asyncio.CancelledError, Exception):
                    await task

    async def stop(self) -> None:
        if self._proc is not None and self._proc.stdin is not None and not self._proc.stdin.is_closing():
            with contextlib.suppress(Exception):
                self._proc.stdin.close()
        await self._kill()
