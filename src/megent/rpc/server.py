"""本机 JSON-RPC 服务端：unix 套接字，一行一个对象（第 3.1、10 节，附录 E）。"""
import asyncio
import logging
import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Awaitable, Callable, Protocol

from megent.logs import log_event
from megent.rpc.peer import PeerInfo, peer_info
from megent.rpc.protocol import (
    INTERNAL, INVALID_PARAMS, INVALID_REQUEST, MAX_LINE, METHOD_NOT_FOUND, STALE_LEASE, UNAUTHORIZED,
    RpcError, decode, encode, line_too_long,
)
from megent.tasks.store import StaleLease

log = logging.getLogger("megent.rpc")

MAX_SOCKET_PATH_BYTES = 103          # macOS 的 sun_path 是 104 字节，含结尾的 0
NOTIFY_DRAIN_TIMEOUT_S = 2.0         # [我的判断] 推送给一个对端最多等 2 秒，到点就关掉那条连接


@dataclass
class Principal:
    kind: str
    pid: int
    task_id: str | None = None
    data: dict = field(default_factory=dict)


class Authorizer(Protocol):
    async def authorize(self, peer: PeerInfo) -> Principal | None: ...


Handler = Callable[[Principal, dict], Awaitable[Any]]


class _Conn:
    def __init__(self, principal: Principal, writer: asyncio.StreamWriter):
        self.principal = principal
        self.writer = writer
        self.tasks: dict[asyncio.Task, str] = {}      # 处理器任务 -> 方法名

    def alive(self) -> bool:
        return not self.writer.is_closing()

    def abort(self) -> None:
        # 不等缓冲区写完：对方卡住不读时 close() 会一直挂着
        try:
            self.writer.transport.abort()
        except Exception:
            pass


class RpcServer:
    def __init__(self, socket_path: Path, handlers: dict[str, Handler], authorizer: Authorizer,
                 allowed: dict[str, frozenset[str]], peer_lookup=peer_info,
                 cancel_on_disconnect: frozenset[str] = frozenset()):
        self.socket_path = Path(socket_path)
        self.handlers = handlers
        self.authorizer = authorizer
        self.allowed = allowed
        self.peer_lookup = peer_lookup
        self.cancel_on_disconnect = cancel_on_disconnect
        self._server: asyncio.Server | None = None
        self._conns: set[_Conn] = set()
        self._all_writers: set[asyncio.StreamWriter] = set()   # 含还在授权中的连接，close() 时一并关
        self._handler_tasks: set[asyncio.Task] = set()

    async def start(self) -> None:
        n = len(os.fsencode(self.socket_path))
        if n > MAX_SOCKET_PATH_BYTES:
            raise ValueError(f"socket path too long: {n} bytes > {MAX_SOCKET_PATH_BYTES} (macOS limit): {self.socket_path}")
        parent = self.socket_path.parent
        parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        parent.chmod(0o700)
        self.socket_path.unlink(missing_ok=True)            # 上次留下的旧套接字
        self._server = await asyncio.start_unix_server(
            self._on_connect, path=str(self.socket_path), limit=MAX_LINE + 1)
        self.socket_path.chmod(0o600)

    def connection_count(self) -> int:
        return sum(1 for c in self._conns if c.alive())

    async def close(self) -> None:
        if self._server is not None:
            self._server.close()
        for w in list(self._all_writers):
            try:
                w.transport.abort()
            except Exception:
                pass
        self._conns.clear()
        # 控制服务要关了：还在跑的处理器一并取消
        tasks = list(self._handler_tasks)
        for t in tasks:
            t.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        if self._server is not None:
            try:
                await asyncio.wait_for(self._server.wait_closed(), 5)
            except Exception:
                pass
            self._server = None
        self.socket_path.unlink(missing_ok=True)

    async def notify(self, kinds: set[str], method: str, params: dict) -> None:
        """推给这几类已连接的对端。永远不抛、不卡：出错或 2 秒内写不出去，就关掉那一条连接。"""
        try:
            line = encode({"jsonrpc": "2.0", "method": method, "params": params})
        except Exception as e:
            log_event(log, "rpc.notify_dropped", pid="-", error_type=type(e).__name__)
            return
        if line_too_long(line):
            log_event(log, "rpc.notify_too_large", method=method, bytes=len(line) - 1)
            return
        targets = [c for c in self._conns if c.alive() and c.principal.kind in kinds]
        if targets:
            await asyncio.gather(*(self._notify_one(c, line) for c in targets), return_exceptions=True)

    async def _notify_one(self, conn: _Conn, line: bytes) -> None:
        try:
            conn.writer.write(line)
            await asyncio.wait_for(conn.writer.drain(), NOTIFY_DRAIN_TIMEOUT_S)
        except Exception as e:
            log_event(log, "rpc.notify_dropped", pid=conn.principal.pid, error_type=type(e).__name__)
            conn.abort()
            self._conns.discard(conn)

    # ---- 每个连接 ----

    async def _on_connect(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        self._all_writers.add(writer)
        conn: _Conn | None = None
        try:
            pid: Any = "-"
            try:
                peer = self.peer_lookup(writer.get_extra_info("socket"))
                pid = peer.pid
                principal = await self.authorizer.authorize(peer)
            except Exception as e:
                log_event(log, "rpc.rejected", pid=pid, error_type=type(e).__name__)
                return
            if principal is None:
                log_event(log, "rpc.rejected", pid=pid)
                return
            conn = _Conn(principal, writer)
            self._conns.add(conn)
            await self._read_loop(conn, reader)
        finally:
            if conn is not None:
                self._conns.discard(conn)
                for t, method in list(conn.tasks.items()):
                    if method in self.cancel_on_disconnect:
                        t.cancel()
            self._all_writers.discard(writer)
            try:
                writer.close()
            except Exception:
                pass

    async def _read_loop(self, conn: _Conn, reader: asyncio.StreamReader) -> None:
        while True:
            try:
                line = await reader.readline()
            except (asyncio.LimitOverrunError, ValueError):
                log_event(log, "rpc.line_too_long", pid=conn.principal.pid)
                return
            except (ConnectionError, OSError):
                return
            if not line:
                return
            if not line.strip():
                continue
            await self._dispatch(conn, line)

    async def _dispatch(self, conn: _Conn, line: bytes) -> None:
        try:
            msg = decode(line)
        except RpcError as e:
            await self._send(conn, {"jsonrpc": "2.0", "id": None, "error": e.to_dict()}, None)
            return
        if "id" not in msg:
            return                                         # 客户端发来的通知：忽略
        req_id = msg["id"]
        method = msg.get("method")
        params = msg.get("params", {})
        if params is None:
            params = {}
        if not isinstance(method, str):
            await self._send_error(conn, req_id, RpcError(INVALID_REQUEST, "invalid request"), None)
            return
        if method not in self.allowed.get(conn.principal.kind, frozenset()):
            await self._send_error(conn, req_id, RpcError(UNAUTHORIZED, "method not allowed"), method)
            return
        handler = self.handlers.get(method)
        if handler is None:
            await self._send_error(conn, req_id, RpcError(METHOD_NOT_FOUND, "method not found"), method)
            return
        if not isinstance(params, dict):
            await self._send_error(conn, req_id, RpcError(INVALID_PARAMS, "params must be an object"), method)
            return
        task = asyncio.create_task(self._run_handler(conn, req_id, method, handler, params))
        conn.tasks[task] = method
        self._handler_tasks.add(task)

        def _done(t: asyncio.Task) -> None:
            conn.tasks.pop(t, None)
            self._handler_tasks.discard(t)
        task.add_done_callback(_done)

    async def _run_handler(self, conn: _Conn, req_id, method: str, handler: Handler, params: dict) -> None:
        try:
            result = await handler(conn.principal, params)
        except asyncio.CancelledError:
            log_event(log, "rpc.handler_cancelled", method=method)
            return                                         # 不回响应
        except RpcError as e:
            await self._send_error(conn, req_id, e, method)
            return
        except StaleLease:
            await self._send_error(conn, req_id, RpcError(STALE_LEASE, "stale lease"), method)
            return
        except Exception as e:
            log_event(log, "rpc.handler_error", method=method, error_type=type(e).__name__)
            await self._send_error(conn, req_id, RpcError(INTERNAL, "internal error"), method)
            return
        await self._send(conn, {"jsonrpc": "2.0", "id": req_id, "result": result}, method)

    async def _send_error(self, conn: _Conn, req_id, err: RpcError, method: str | None) -> None:
        await self._send(conn, {"jsonrpc": "2.0", "id": req_id, "error": err.to_dict()}, method)

    async def _send(self, conn: _Conn, obj: dict, method: str | None) -> None:
        if not conn.alive():
            return                                         # 对方已经走了：结果不再回
        try:
            line = encode(obj)
        except (TypeError, ValueError) as e:
            log_event(log, "rpc.handler_error", method=method, error_type=type(e).__name__)
            line = encode({"jsonrpc": "2.0", "id": obj.get("id"),
                           "error": {"code": INTERNAL, "message": "internal error"}})
        if line_too_long(line):
            log_event(log, "rpc.response_too_large", method=method, bytes=len(line) - 1)
            line = encode({"jsonrpc": "2.0", "id": obj.get("id"),
                           "error": {"code": INTERNAL, "message": "response too large"}})
        try:
            conn.writer.write(line)
            await conn.writer.drain()
        except (ConnectionError, OSError):
            pass
