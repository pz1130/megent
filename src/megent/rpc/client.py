"""本机 JSON-RPC 客户端：agent 进程和测试都用它（Task 15）。"""
import asyncio
import contextlib
import itertools
from pathlib import Path
from typing import Any

from megent.rpc.protocol import INVALID_REQUEST, MAX_LINE, RpcError, decode, encode, line_too_long


class RpcClient:
    def __init__(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter):
        self._reader = reader
        self._writer = writer
        self._ids = itertools.count(1)
        self._pending: dict[int, asyncio.Future] = {}
        self.notifications: asyncio.Queue = asyncio.Queue()
        self.closed = asyncio.Event()
        self._read_task = asyncio.create_task(self._read_loop())

    @classmethod
    async def connect(cls, path: Path) -> "RpcClient":
        # 和服务端同样的一行上限；Python 默认只有 64 KiB
        reader, writer = await asyncio.open_unix_connection(str(path), limit=MAX_LINE + 1)
        return cls(reader, writer)

    async def call(self, method: str, params: dict | None = None, timeout: float | None = None) -> Any:
        if self.closed.is_set():
            raise ConnectionError("rpc connection closed")
        req_id = next(self._ids)
        line = encode({"jsonrpc": "2.0", "id": req_id, "method": method, "params": params or {}})
        if line_too_long(line):
            # 不发：发出去服务端会把整条连接断掉
            raise RpcError(INVALID_REQUEST, "request too large")
        fut = asyncio.get_running_loop().create_future()
        self._pending[req_id] = fut
        try:
            try:
                self._writer.write(line)
                await self._writer.drain()
            except (ConnectionError, OSError) as e:
                self._shutdown()
                raise ConnectionError("rpc connection closed") from e
            return await asyncio.wait_for(fut, timeout)
        finally:
            self._pending.pop(req_id, None)

    async def _read_loop(self) -> None:
        try:
            while True:
                try:
                    line = await self._reader.readline()
                except (asyncio.LimitOverrunError, ValueError):
                    return                                  # 一行超长：关掉连接
                except (ConnectionError, OSError):
                    return
                if not line:
                    return
                if not line.strip():
                    continue
                try:
                    msg = decode(line)
                except RpcError:
                    return                                  # 对方不守格式：关掉连接
                if "id" in msg and ("result" in msg or "error" in msg):
                    fut = self._pending.get(msg["id"])
                    if fut is None or fut.done():
                        continue
                    err = msg.get("error")
                    if err is not None:
                        if isinstance(err, dict):
                            fut.set_exception(RpcError(err.get("code", 0), str(err.get("message", "")), err.get("data")))
                        else:
                            fut.set_exception(RpcError(0, str(err)))
                    else:
                        fut.set_result(msg.get("result"))
                elif isinstance(msg.get("method"), str):
                    self.notifications.put_nowait({"method": msg["method"], "params": msg.get("params", {})})
        finally:
            self._shutdown()

    def _shutdown(self) -> None:
        """设 closed，所有还在等的调用抛 ConnectionError，关掉写端。可重复调用。"""
        self.closed.set()
        for fut in list(self._pending.values()):
            if not fut.done():
                fut.set_exception(ConnectionError("rpc connection closed"))
        try:
            self._writer.close()
        except Exception:
            pass

    async def close(self) -> None:
        self._read_task.cancel()
        with contextlib.suppress(asyncio.CancelledError, Exception):
            await self._read_task
        self._shutdown()
        with contextlib.suppress(Exception):
            await self._writer.wait_closed()
