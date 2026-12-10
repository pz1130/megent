"""Host execution backend running task commands and file operations under macOS sandbox-exec."""

from __future__ import annotations

import asyncio
import logging
import os
import posixpath
import shutil
import sys
from collections.abc import Awaitable, Callable, Sequence
from pathlib import Path
from typing import TYPE_CHECKING

from agentscope.tool._builtin._backend import BackendBase, ExecResult

from megent.drawers import Drawer
from megent.harness import limits
from megent.hostrun.procs import MARKER_ENV, ProcRegistry
from megent.hostrun.profile import (
    SANDBOX_EXEC,
    SCRIPTS_DIR,
    ProfileSpec,
    build_profile,
    expand,
    task_proxy,
    task_spec,
)
from megent.paths import LEGACY_WORKDIR, Paths
from megent.skills.doctools import office_pipe_root
from megent.skills.doctools import sandbox_env as doctools_env

if TYPE_CHECKING:
    from megent.settings import Settings

log = logging.getLogger("megent.hostrun")

EXIT_TIMEOUT = -1
EXIT_OUTPUT_TOO_LARGE = -2
OUTPUT_MAX_BYTES = 16 * 1024 * 1024
_READ_CHUNK = 65536

FILE_HELPER = SCRIPTS_DIR / "file_helper.py"
_HELPER_NOT_FOUND = 3
_HELPER_SYMLINK = 4
_HELPER_TOO_LARGE = 5


class SandboxUnavailable(Exception):
    """Raised when the host sandbox cannot start or has already been stopped."""


async def confirm_within(aw: Awaitable[bool], timeout_s: float, what: str) -> bool:
    """Wait for cleanup/stop confirmation within timeout_s; timeout or error counts as unconfirmed."""
    try:
        return await asyncio.wait_for(aw, timeout_s)
    except Exception as exc:
        log.warning("sandbox.unconfirmed what=%s error_type=%s", what, type(exc).__name__)
        return False


def _match_root(
    raw_path: str,
    roots: list[tuple[str, Path]],
    workdir_str: str,
    user_home: Path,
    verb: str,
) -> tuple[Path, str]:
    p = raw_path
    if p == LEGACY_WORKDIR or p.startswith(LEGACY_WORKDIR + "/"):
        rest = p[len(LEGACY_WORKDIR) :].lstrip("/")
        p = posixpath.join(workdir_str, rest) if rest else workdir_str
    elif p == "~" or p.startswith("~/"):
        rest = p[2:] if p.startswith("~/") else ""
        home_str = str(user_home).rstrip("/") or "/"
        p = posixpath.join(home_str, rest) if rest else home_str
    elif not posixpath.isabs(p):
        p = posixpath.join(workdir_str, p)

    norm = posixpath.normpath(p)
    best: tuple[str, Path] | None = None
    for prefix, open_root in roots:
        clean_prefix = prefix.rstrip("/") or "/"
        sep_prefix = "/" if clean_prefix == "/" else clean_prefix + "/"
        if norm.startswith(sep_prefix) and (best is None or len(clean_prefix) > len(best[0])):
            best = (clean_prefix, open_root)

    if best is None:
        raise PermissionError(f"{raw_path} 不在你能{verb}的范围里")

    prefix, open_root = best
    rel = norm[1:] if prefix == "/" else norm[len(prefix) + 1 :]
    if not rel or any(seg in ("", ".", "..") for seg in rel.split("/")):
        raise PermissionError(f"{raw_path} 不在你能{verb}的范围里")
    return open_root, rel


def _drain_stream(stream: asyncio.StreamReader | None) -> Awaitable[None]:
    async def _drain() -> None:
        while stream is not None and await stream.read(_READ_CHUNK):
            pass

    return _drain()


class HostTaskSandbox:
    """Per-task sandbox lifecycle managing SBPL profile generation and HostBackend."""

    def __init__(
        self,
        paths: Paths,
        settings: Settings,
        registry: ProcRegistry,
        task_id: str,
        generation: int,
        host_workdir: Path,
        drawer: str,
        *,
        user_home: Path = Path.home(),
        extra_read: Sequence[Path] = (),
        spec_factory: Callable[[], ProfileSpec] | None = None,
    ) -> None:
        self.paths = paths
        self.settings = settings
        self._registry = registry
        self.task_id = task_id
        self.generation = generation
        self.host_workdir = Path(host_workdir)
        self.drawer = drawer
        self.user_home = Path(user_home)
        self.extra_read = tuple(extra_read)
        self.spec_factory = spec_factory
        self.stopped = False
        self._started = False
        self._backend: HostBackend | None = None

    def profile_path(self) -> Path:
        """Return the task's SBPL profile path under tasks/<task_id>/sandbox.sb."""
        return self.paths.tasks_root / self.task_id / "sandbox.sb"

    def write_profile(self) -> Path:
        """Regenerate and atomically persist the SBPL profile for the task."""
        import secrets

        spec = (
            self.spec_factory()
            if self.spec_factory is not None
            else task_spec(
                self.paths,
                self.settings,
                self.task_id,
                self.drawer,
                user_home=self.user_home,
                extra_read=self.extra_read,
            )
        )
        text = build_profile(self.paths, self.user_home, spec)
        prof = self.profile_path()
        prof.parent.mkdir(parents=True, exist_ok=True)
        tmp = prof.parent / f".sandbox-{secrets.token_hex(6)}.sb"
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        try:
            os.write(fd, text.encode("utf-8"))
        finally:
            os.close(fd)
        os.replace(tmp, prof)
        return prof

    async def start(self, ready_timeout_s: float = 30.0) -> None:
        """Verify sandbox-exec availability and write the initial sandbox profile."""
        del ready_timeout_s
        if not Path(SANDBOX_EXEC).exists():
            raise SandboxUnavailable(f"{SANDBOX_EXEC} not found")
        if self.stopped:
            raise SandboxUnavailable("sandbox already stopped")
        self.host_workdir.mkdir(parents=True, exist_ok=True)
        self.write_profile()
        self._backend = HostBackend(self)
        self._started = True

    @property
    def backend(self) -> HostBackend:
        """Return the active HostBackend or raise SandboxUnavailable if not running."""
        if self.stopped or not self._started or self._backend is None:
            raise SandboxUnavailable("sandbox not started")
        return self._backend

    async def stop(self) -> bool:
        """Mark sandbox stopped and terminate every registered process of this task."""
        self.stopped = True
        stopped = await self._registry.stop(task_id=self.task_id)
        pipe = office_pipe_root() / self.task_id
        if pipe.is_dir() and not pipe.is_symlink():
            shutil.rmtree(pipe, ignore_errors=True)
        return stopped


class HostBackend(BackendBase):
    """BackendBase implementation executing commands via sandbox-exec and files via file_helper."""

    def __init__(self, sandbox: HostTaskSandbox) -> None:
        self._sandbox = sandbox
        self.workdir = str(sandbox.host_workdir.resolve())

    async def getcwd(self) -> str:
        return self.workdir

    def _resolve_cwd(self, cwd: str | None) -> str:
        if cwd is None or cwd == LEGACY_WORKDIR:
            return self.workdir
        if cwd.startswith(LEGACY_WORKDIR + "/"):
            return posixpath.normpath(posixpath.join(self.workdir, cwd[len(LEGACY_WORKDIR) + 1 :]))
        if not posixpath.isabs(cwd):
            return posixpath.normpath(posixpath.join(self.workdir, cwd))
        return posixpath.normpath(cwd)

    def _build_env(self, *, job: str | None = None) -> dict[str, str]:
        dirs = self._sandbox.paths.task_dirs(self._sandbox.task_id)
        doc_bins, doc_env = doctools_env(self._sandbox.paths, self._sandbox.task_id, self._sandbox.user_home)
        path_parts: list[str] = [
            str((dirs.tools / "venv" / "bin").resolve(strict=False)),
            str((dirs.tools / "node_modules" / ".bin").resolve(strict=False)),
            *doc_bins,
        ]
        for root in self._sandbox.settings.get("host.tool_roots") or ():
            bin_dir = expand(str(root), self._sandbox.user_home) / "bin"
            if bin_dir.is_dir():
                path_parts.append(str(bin_dir))
        path_parts.extend(["/usr/bin", "/bin", "/usr/sbin", "/sbin"])

        env = {
            "PATH": ":".join(dict.fromkeys(path_parts)),
            "HOME": str(dirs.home.resolve()),
            "TMPDIR": str(dirs.tmp.resolve()),
            "LANG": "en_US.UTF-8",
            MARKER_ENV: self._sandbox._registry.marker(self._sandbox.task_id, self._sandbox.generation, job=job),
            **doc_env,
        }
        proxy = task_proxy(self._sandbox.settings)
        for scheme, url in proxy.items():
            env[f"{scheme.upper()}_PROXY"] = url
            env[f"{scheme}_proxy"] = url
        if proxy:                               # 本机地址不走代理（也让 Python 不再去读系统代理设置）
            env["NO_PROXY"] = env["no_proxy"] = "localhost,127.0.0.1,::1"
        return env

    async def _run_sandboxed(
        self,
        command: list[str],
        *,
        cwd: str | None = None,
        timeout: float | None = None,
        stdin: bytes | None = None,
        max_output_bytes: int = OUTPUT_MAX_BYTES,
        job: str | None = None,
    ) -> ExecResult:
        if self._sandbox.stopped:
            raise SandboxUnavailable("sandbox stopped")

        prof = self._sandbox.write_profile()
        argv = [SANDBOX_EXEC, "-f", str(prof), *command]
        resolved_cwd = self._resolve_cwd(cwd)
        env = self._build_env(job=job)

        try:
            proc = await asyncio.create_subprocess_exec(
                *argv,
                cwd=resolved_cwd,
                env=env,
                stdin=asyncio.subprocess.PIPE if stdin is not None else asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                start_new_session=True,
            )
        except FileNotFoundError as exc:
            if not Path(SANDBOX_EXEC).exists():
                raise SandboxUnavailable(f"{SANDBOX_EXEC} not found") from exc
            return ExecResult(1, b"", f"{exc}".encode())
        except OSError as exc:
            return ExecResult(1, b"", f"{exc}".encode())

        root = self._sandbox._registry.note_root(self._sandbox.task_id, proc.pid, job=job)
        watcher = asyncio.create_task(self._sandbox._registry.watch(self._sandbox.task_id, root, job=job))

        out, err = bytearray(), bytearray()
        over = asyncio.Event()

        async def pump(stream: asyncio.StreamReader | None, buf: bytearray) -> None:
            if stream is None:
                return
            while True:
                chunk = await stream.read(_READ_CHUNK)
                if not chunk:
                    return
                room = max_output_bytes - len(out) - len(err)
                if len(chunk) > room:
                    buf += chunk[:room]
                    over.set()
                    return
                buf += chunk

        async def feed() -> None:
            assert proc.stdin is not None
            try:
                proc.stdin.write(stdin or b"")
                await proc.stdin.drain()
            except (BrokenPipeError, ConnectionResetError):
                pass
            finally:
                try:
                    proc.stdin.close()
                except (BrokenPipeError, ConnectionResetError):
                    pass

        async def finish() -> int:
            await asyncio.gather(pump(proc.stdout, out), pump(proc.stderr, err))
            if over.is_set():
                return EXIT_OUTPUT_TOO_LARGE
            code = await proc.wait()
            return 128 - code if code < 0 else code

        helpers = [asyncio.create_task(feed())] if stdin is not None else []
        finishing = asyncio.create_task(finish())
        overflowed = asyncio.create_task(over.wait())

        async def stop_helpers() -> None:
            pending = [t for t in (finishing, overflowed, *helpers) if not t.done()]
            for t in pending:
                t.cancel()
            if pending:
                await asyncio.gather(*pending, return_exceptions=True)

        async def stop_watcher() -> None:
            if not watcher.done():
                watcher.cancel()
            await asyncio.gather(watcher, return_exceptions=True)

        async def reap_proc() -> None:
            try:
                await asyncio.wait_for(
                    asyncio.gather(_drain_stream(proc.stdout), _drain_stream(proc.stderr), proc.wait()),
                    timeout=2.0,
                )
            except TimeoutError:
                try:
                    proc.kill()
                except ProcessLookupError:
                    pass

        stopping = False
        try:
            done, _ = await asyncio.wait(
                {finishing, overflowed},
                timeout=timeout,
                return_when=asyncio.FIRST_COMPLETED,
            )
            if finishing in done and not over.is_set():
                await stop_helpers()
                await asyncio.sleep(0)
                await stop_watcher()
                return ExecResult(finishing.result(), bytes(out), bytes(err))

            stopping = True
            await stop_helpers()
            await self._sandbox._registry.stop(task_id=self._sandbox.task_id, job=job)
            await reap_proc()
            await stop_watcher()
            if over.is_set():
                note = f"\nmegent: output exceeded {max_output_bytes} bytes; the command was stopped".encode()
                return ExecResult(EXIT_OUTPUT_TOO_LARGE, bytes(out), bytes(err) + note)
            return ExecResult(EXIT_TIMEOUT, b"", b"timeout")
        except asyncio.CancelledError:
            if not stopping:
                await stop_helpers()
                await self._sandbox._registry.stop(task_id=self._sandbox.task_id, job=job)
                await reap_proc()
                await stop_watcher()
            raise

    async def exec_shell(
        self,
        command: list[str],
        *,
        cwd: str | None = None,
        timeout: float | None = None,
        stdin: bytes | None = None,
    ) -> ExecResult:
        """Execute a command inside the task's sandbox-exec profile."""
        from megent.harness.jobs import JOB_KEY

        return await self._run_sandboxed(command, cwd=cwd, timeout=timeout, stdin=stdin, job=JOB_KEY.get())

    def _writable_roots(self) -> list[tuple[str, Path]]:
        resolved = self._sandbox.host_workdir.resolve(strict=False)
        roots = [(str(self._sandbox.host_workdir), resolved)]
        if str(resolved) != str(self._sandbox.host_workdir):
            roots.append((str(resolved), resolved))
        return roots

    def _readable_roots(self) -> list[tuple[str, Path]]:
        roots = self._writable_roots()
        parsed_drawer = Drawer.parse(self._sandbox.drawer)
        for item in self._sandbox.settings.get("files.folders") or ():
            if Drawer.parse(str(item.get("drawer") or "")) != parsed_drawer:
                continue
            raw_cfg = str(item.get("path") or "")
            if not raw_cfg:
                continue
            if raw_cfg == "~":
                lit = str(self._sandbox.user_home)
            elif raw_cfg.startswith("~/"):
                lit = posixpath.join(str(self._sandbox.user_home), raw_cfg[2:])
            else:
                lit = raw_cfg
            lit_norm = posixpath.normpath(lit)
            open_root = expand(raw_cfg, self._sandbox.user_home).resolve(strict=False)
            roots.append((lit_norm, open_root))
            res_str = str(open_root)
            if res_str != lit_norm:
                roots.append((res_str, open_root))
        return roots

    async def read_file(self, path: str) -> bytes:
        """Read a regular file within readable roots via sandboxed file_helper (no symlinks)."""
        if self._sandbox.stopped:
            raise SandboxUnavailable("sandbox stopped")
        root, rel = _match_root(path, self._readable_roots(), self.workdir, self._sandbox.user_home, "读")
        res = await self._run_sandboxed(
            [sys.executable, "-I", str(FILE_HELPER), "read", str(root), rel, str(limits.FILE_HELPER_MAX_BYTES)],
            timeout=limits.FILE_HELPER_TIMEOUT_S,
            max_output_bytes=limits.FILE_HELPER_MAX_BYTES,
        )
        if res.exit_code == 0:
            return res.stdout
        if res.exit_code == _HELPER_NOT_FOUND:
            raise FileNotFoundError(path)
        if res.exit_code == _HELPER_SYMLINK:
            raise PermissionError("路径里有符号链接，不跟随")
        if res.exit_code in (_HELPER_TOO_LARGE, EXIT_OUTPUT_TOO_LARGE):
            raise OSError(
                f"{path}: file too large to read in one go (over 16 MiB); "
                "use Bash with head, tail, sed -n or grep"
            )
        err = res.stderr.decode(errors="replace").strip()
        raise OSError(f"{path}: read failed (exit {res.exit_code}){': ' + err if err else ''}")

    async def write_file(self, path: str, data: bytes) -> None:
        """Atomically write data under task workdir via sandboxed file_helper (no symlinks)."""
        if self._sandbox.stopped:
            raise SandboxUnavailable("sandbox stopped")
        root, rel = _match_root(path, self._writable_roots(), self.workdir, self._sandbox.user_home, "写")
        if len(data) > limits.FILE_HELPER_MAX_BYTES:
            raise OSError(f"{path}: file too large (over 16 MiB)")
        res = await self._run_sandboxed(
            [sys.executable, "-I", str(FILE_HELPER), "write", str(root), rel, str(limits.FILE_HELPER_MAX_BYTES)],
            timeout=limits.FILE_HELPER_TIMEOUT_S,
            stdin=data,
        )
        if res.exit_code == 0:
            return
        if res.exit_code == _HELPER_SYMLINK:
            raise PermissionError("路径里有符号链接，不跟随")
        if res.exit_code == _HELPER_TOO_LARGE:
            raise OSError(f"{path}: file too large (over 16 MiB)")
        err = res.stderr.decode(errors="replace").strip()
        raise OSError(f"{path}: write failed (exit {res.exit_code}){': ' + err if err else ''}")
