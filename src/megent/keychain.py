"""钥匙串访问：交给一个常驻、可以被杀掉的小助手进程（keychain_helper）。

不用线程：线程卡在 macOS 的"允许访问"对话框上没法结束，Python 退出时还会等它。
"""
import asyncio
import json
import logging
import sys
from collections.abc import Awaitable, Callable, Iterable

log = logging.getLogger("megent.keychain")

HELPER_ARGV = [sys.executable, "-m", "megent.keychain_helper"]


class KeychainLocked(Exception):
    """钥匙串现在用不了（要在 Mac mini 上点允许，或小助手出错）。"""


class KeychainPending(KeychainLocked):
    """这次请求已经交给小助手、等超时了，结果还不知道。"""


class Keychain:
    def __init__(self, service: str = "MEgent", timeout_s: float = 10.0,
                 on_value: Callable[[str], None] | None = None,
                 on_recovered: Callable[[], Awaitable[None]] | None = None,
                 helper_argv: list[str] | None = None):
        self.service = service
        self.timeout_s = timeout_s
        self.on_value = on_value
        self.on_recovered = on_recovered
        self.on_late: Callable[[str, str, bool], Awaitable[None]] | None = None
        self._argv = helper_argv or HELPER_ARGV
        self._proc: asyncio.subprocess.Process | None = None
        self._reader: asyncio.Task | None = None
        self._lock = asyncio.Lock()
        self._next_id = 0
        # id -> (future, op, name)；只记名字，不记值
        self._pending: dict[int, tuple[asyncio.Future, str, str]] = {}
        self._stuck: int | None = None
        self._locked_seen = False
        self._tasks: set[asyncio.Task] = set()

    @property
    def helper_pid(self) -> int | None:
        return self._proc.pid if self._proc is not None else None

    # ---- 小助手进程 ----
    async def _ensure_helper(self) -> None:
        if (self._proc is not None and self._proc.returncode is None
                and self._reader is not None and not self._reader.done()):
            return
        self._proc = await asyncio.create_subprocess_exec(
            *self._argv, stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL)
        self._reader = asyncio.create_task(self._read_loop(self._proc))

    async def _read_loop(self, proc: asyncio.subprocess.Process) -> None:
        try:
            while True:
                line = await proc.stdout.readline()
                if not line:
                    break
                try:
                    resp = json.loads(line)
                except ValueError:
                    continue
                self._on_response(resp)
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception("keychain.reader_failed")
        finally:
            if self._proc is proc:
                self._on_helper_gone()

    def _on_response(self, resp: dict) -> None:
        entry = self._pending.pop(resp.get("id"), None)
        if entry is None:
            return
        fut, op, name = entry
        if resp.get("id") == self._stuck:
            # 超时的那次后来有了结果：清掉卡住标记，再通知
            self._stuck = None
            ok = bool(resp.get("ok"))
            if ok and op == "get" and resp.get("value") is not None and self.on_value:
                self.on_value(resp["value"])
            if not ok:
                log.warning("keychain.error op=%s error_type=%s", op, resp.get("error"))
            if self.on_late:
                self._spawn(self.on_late(op, name, ok))
            if ok:
                self._note_ok()
            return
        if not fut.done():
            fut.set_result(resp)

    def _on_helper_gone(self) -> None:
        for fut, _op, _name in self._pending.values():
            if not fut.done():
                fut.set_exception(KeychainLocked("helper exited"))
        self._pending.clear()
        self._stuck = None
        self._proc = None

    def _spawn(self, coro: Awaitable[None]) -> None:
        async def run():
            try:
                await coro
            except Exception:
                log.exception("keychain.callback_failed")
        t = asyncio.create_task(run())
        self._tasks.add(t)
        t.add_done_callback(self._tasks.discard)

    def _note_ok(self) -> None:
        if self._locked_seen:
            self._locked_seen = False
            if self.on_recovered:
                self._spawn(self.on_recovered())

    def _locked(self, exc: KeychainLocked) -> KeychainLocked:
        self._locked_seen = True
        return exc

    # ---- 一次请求 ----
    async def _call(self, op: str, name: str, value: str | None = None) -> str | None:
        if self._stuck is not None:
            raise self._locked(KeychainLocked(f"{op}: previous request still waiting"))
        async with self._lock:
            if self._stuck is not None:   # 排队时前一个刚好超时了
                raise self._locked(KeychainLocked(f"{op}: previous request still waiting"))
            await self._ensure_helper()
            self._next_id += 1
            rid = self._next_id
            fut: asyncio.Future = asyncio.get_running_loop().create_future()
            fut.add_done_callback(lambda f: f.cancelled() or f.exception())
            self._pending[rid] = (fut, op, name)
            req = {"id": rid, "op": op, "service": self.service, "name": name}
            if value is not None:
                req["value"] = value
            try:
                self._proc.stdin.write((json.dumps(req) + "\n").encode())
                await self._proc.stdin.drain()
            except (BrokenPipeError, ConnectionResetError):
                self._pending.pop(rid, None)
                raise self._locked(KeychainLocked(f"{op}: helper not reachable"))
            try:
                resp = await asyncio.wait_for(asyncio.shield(fut), self.timeout_s)
            except TimeoutError:
                if rid in self._pending:
                    self._stuck = rid
                    raise self._locked(KeychainPending(f"{op}: timed out waiting for keychain"))
                # 回答恰好和超时同一拍到：读任务已经取走了条目并给了结果，当成功处理
                if fut.done() and not fut.cancelled() and fut.exception() is None:
                    resp = fut.result()
                else:
                    raise self._locked(KeychainLocked(f"{op}: helper exited"))
            except KeychainLocked as e:
                raise self._locked(e)
            if not resp.get("ok"):
                err = resp.get("error")
                log.warning("keychain.error op=%s error_type=%s", op, err)
                raise self._locked(KeychainLocked(f"{op}: {err}"))
            self._note_ok()
            return resp.get("value")

    # ---- 公开方法 ----
    async def set(self, name: str, value: str) -> None:
        if self.on_value:
            self.on_value(value)   # 结果还不知道也要脱敏：可能已经写进去了
        await self._call("set", name, value)

    async def get(self, name: str) -> str | None:
        v = await self._call("get", name)
        if v is not None and self.on_value:
            self.on_value(v)
        return v

    async def delete(self, name: str) -> None:
        await self._call("delete", name)

    async def contains(self, name: str) -> bool:
        return bool(await self._call("contains", name))

    async def values(self, names: Iterable[str]) -> list[str]:
        out = []
        for n in names:
            v = await self.get(n)
            if v is not None:
                out.append(v)
        return out

    async def aclose(self) -> None:
        proc, reader = self._proc, self._reader
        self._proc = None
        if proc is not None and proc.returncode is None:
            try:
                proc.kill()
            except ProcessLookupError:
                pass
            await proc.wait()
        if reader is not None:
            reader.cancel()
            try:
                await reader
            except (asyncio.CancelledError, Exception):
                pass
        self._reader = None
        for fut, _o, _n in self._pending.values():
            if not fut.done():
                fut.set_exception(KeychainLocked("closed"))
        self._pending.clear()
        self._stuck = None


class KnownSecrets:
    """内存里的"已知 key"清单，给 Redactor(known_values=…) 用。只增不减。"""

    def __init__(self) -> None:
        self._values: set[str] = set()

    def values(self) -> list[str]:
        return list(self._values)

    def add(self, value: str) -> None:
        if len(value) >= 8:
            self._values.add(value)

    async def refresh(self, keychain, names: Iterable[str]) -> bool:
        try:
            vals = await keychain.values(names)
        except KeychainLocked:
            return False
        for v in vals:
            self.add(v)
        return True
