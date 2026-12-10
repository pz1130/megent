"""启动自检（第 9.2 节、Stage 2.5 §5.8）：每项出一条结果，首页"它正常吗"和 `megentctl doctor` 都用它。"""
from __future__ import annotations

import asyncio
import logging
import shutil
import sqlite3
import sys
import tempfile
import stat
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from pathlib import Path

from megent.db import capabilities
from megent.hostrun import folders as host_folders
from megent.hostrun.procs import ProcRegistry
from megent.hostrun.profile import (
    SANDBOX_EXEC,
    ProfileSpec,
    build_profile,
    expand,
    megent_python_roots,
)
from megent.keychain import KeychainLocked
from megent.logs import log_event
from megent.models.catalog import Slot, load_providers
from megent.paths import Paths

log = logging.getLogger("megent.selfcheck")

MIN_FREE_BYTES = 5 * 1024**3          # [我的判断] 磁盘剩余不到 5 GB 就提醒
MIN_SQLITE = (3, 43, 0)
CHECK_INTERVAL_S = 600.0


@dataclass(frozen=True)
class CheckResult:
    name: str
    ok: bool
    text_key: str
    params: dict = field(default_factory=dict)


@dataclass
class CheckContext:
    paths: Paths
    conn: sqlite3.Connection
    settings: object
    keychain: object
    registry: ProcRegistry | None = None
    computer_check: object | None = None


def _ok(name: str) -> CheckResult:
    return CheckResult(name, True, "health.ok", {})


def task_path(settings, *, user_home: Path | None = None) -> str:
    """Task command PATH: configured host.tool_roots/*/bin dirs followed by system dirs."""
    home_dir = user_home if user_home is not None else Path.home()
    parts: list[str] = []
    for root in settings.get("host.tool_roots") or ():
        bin_dir = expand(str(root), home_dir) / "bin"
        if bin_dir.is_dir():
            parts.append(str(bin_dir))
    parts.extend(["/usr/bin", "/bin", "/usr/sbin", "/sbin"])
    return ":".join(dict.fromkeys(parts))


def _sqlite_problem(conn: sqlite3.Connection) -> str | None:
    caps = capabilities(conn)
    if caps.version < MIN_SQLITE:
        return "version " + ".".join(map(str, caps.version))
    if not caps.fts5:
        return "fts5"
    if not caps.secure_delete:
        return "secure_delete"
    return None


def _set_slots(settings) -> list[tuple[str, str]]:
    """干活位置，以及设了的后台、屏幕位置：[(provider_id, model)]。不用 slot_choice（后台会回退到干活）。"""
    slots = settings.get("models.slots") or {}
    out = []
    for slot in (Slot.WORK, Slot.BACKGROUND):
        v = slots.get(slot.value)
        if v:
            out.append((v.get("provider", ""), v.get("model", "")))
    return out


def _models_check(settings) -> CheckResult:
    slots = settings.get("models.slots") or {}
    if not slots.get(Slot.WORK.value):
        return CheckResult("models", False, "health.models_unset", {})
    providers = load_providers(settings)
    for provider_id, model in _set_slots(settings):
        if provider_id not in providers:
            return CheckResult("models", False, "health.provider_missing", {"id": provider_id})
        if not model:
            return CheckResult("models", False, "health.models_unset", {})
    return _ok("models")


def _needed_keys(settings) -> list[str]:
    providers = load_providers(settings)
    names: list[str] = []
    for provider_id, _model in _set_slots(settings):
        name = f"model:{provider_id}"
        if provider_id in providers and name not in names:      # 不存在的那家由 models 一项报
            names.append(name)
    if settings.get("channels.feishu.enabled"):
        names.append("feishu:app_secret")
    return names


async def _keychain_check(ctx: CheckContext) -> CheckResult:
    for name in _needed_keys(ctx.settings):
        try:
            value = await ctx.keychain.get(name)
        except KeychainLocked:
            return CheckResult("keychain", False, "health.keychain_locked", {})
        if not value:
            return CheckResult("keychain", False, "health.key_missing", {"name": name})
    return _ok("keychain")


async def _sandbox_exec(ctx: CheckContext) -> CheckResult:
    if not Path(SANDBOX_EXEC).exists():
        return CheckResult("sandbox_exec", False, "health.sandbox_exec_missing", {})
    with tempfile.TemporaryDirectory(prefix="megent-sb-check-") as td:
        user_dir = Path(td) / "u"
        (user_dir / ".ssh").mkdir(parents=True)
        secret = user_dir / ".ssh" / "id_check"
        secret.write_text("check", encoding="utf-8")
        prof = Path(td) / "check.sb"
        spec = ProfileSpec(read=megent_python_roots(), write=(), network="none")
        prof.write_text(build_profile(ctx.paths, user_dir, spec), encoding="utf-8")
        proc = await asyncio.create_subprocess_exec(
            SANDBOX_EXEC,
            "-f",
            str(prof),
            sys.executable,
            "-I",
            "-c",
            f"open({str(secret)!r}).read()",
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            env={"PATH": "/usr/bin:/bin"},
        )
        try:
            await asyncio.wait_for(proc.communicate(), timeout=10.0)
        except TimeoutError:
            try:
                proc.kill()
            except ProcessLookupError:
                pass
            await proc.communicate()
            return CheckResult("sandbox_exec", False, "health.sandbox_exec_broken", {})
        if proc.returncode == 0:
            return CheckResult("sandbox_exec", False, "health.sandbox_exec_broken", {})
    return _ok("sandbox_exec")


async def _ripgrep(ctx: CheckContext) -> CheckResult:
    if shutil.which("rg", path=task_path(ctx.settings)) is None:
        return CheckResult("ripgrep", False, "health.ripgrep_missing", {})
    return _ok("ripgrep")


async def _host_folders(ctx: CheckContext) -> CheckResult:
    py = host_folders.python_path()
    for folder in host_folders.load(ctx.settings):
        if host_folders.readable(folder.path) == "denied":
            return CheckResult("host_folders", False, "health.folder_unreadable", {"path": str(folder.path), "python": py})
    return _ok("host_folders")


async def _sqlite(ctx: CheckContext) -> CheckResult:
    reason = _sqlite_problem(ctx.conn)
    return _ok("sqlite") if reason is None else CheckResult("sqlite", False, "health.sqlite_too_old", {"reason": reason})


def _fts5_secure_delete() -> None:
    """建一张临时 FTS5 无内容表，打开 secure-delete（第 8.8 节）。用不了就抛 sqlite3.Error。
    用一个单独的内存库：和数据库是同一个 SQLite，不碰数据库本身。"""
    c = sqlite3.connect(":memory:")
    try:
        c.execute("CREATE VIRTUAL TABLE t USING fts5(x, content='', contentless_delete=1)")
        c.execute("INSERT INTO t(t, rank) VALUES ('secure-delete', 1)")
    finally:
        c.close()


async def _sqlite_fts5_secure(ctx: CheckContext) -> CheckResult:
    try:
        _fts5_secure_delete()
    except sqlite3.Error:
        return CheckResult("sqlite_fts5_secure", False, "health.sqlite_too_old", {"reason": "fts5 secure-delete"})
    return _ok("sqlite_fts5_secure")


async def _disk_space(ctx: CheckContext) -> CheckResult:
    return (_ok("disk_space") if shutil.disk_usage(ctx.paths.home).free >= MIN_FREE_BYTES
            else CheckResult("disk_space", False, "health.disk_low", {}))


async def _models(ctx: CheckContext) -> CheckResult:
    return _models_check(ctx.settings)


async def _computer(ctx: CheckContext) -> CheckResult:
    if not ctx.settings.get("computer.enabled"):
        return _ok("computer")
    if ctx.computer_check is None:
        return _ok("computer")
    problems = await ctx.computer_check.full()
    if problems:
        return CheckResult("computer", False, "computer.check_failed", {"what": "；".join(p.what for p in problems)})
    return _ok("computer")


async def _skills(ctx: CheckContext) -> CheckResult:
    from megent.skills.fingerprint import skill_tree_sha256
    root = ctx.paths.skills_dir
    if not root.is_dir() or stat.S_IMODE(root.stat().st_mode) != 0o700:
        return CheckResult("skills", False, "health.skills_permissions", {})
    bad = []
    for sid, name, expected in ctx.conn.execute("SELECT id,name,tree_sha256 FROM skills WHERE enabled=1"):
        try:
            if skill_tree_sha256(root / sid) != expected:
                bad.append(name)
        except (ValueError, OSError):
            bad.append(name)
    if bad:
        return CheckResult("skills", False, "health.skills_changed", {"names": "、".join(bad)})
    return _ok("skills")


async def _connectors_remote(ctx: CheckContext) -> CheckResult:
    for cid, title in ctx.conn.execute("SELECT id,title FROM connectors WHERE auth='oauth' AND status='authorized'"):
        try:
            present = await ctx.keychain.contains(f"connector:{cid}:oauth")
        except KeychainLocked:
            return CheckResult("connectors_remote", False, "health.keychain_locked", {})
        if not present:
            return CheckResult("connectors_remote", False, "health.connector_oauth_missing", {"title": title})
    return _ok("connectors_remote")


_CHECKS: list[tuple[str, Callable[[CheckContext], Awaitable[CheckResult]]]] = [
    ("sandbox_exec", _sandbox_exec),
    ("ripgrep", _ripgrep),
    ("host_folders", _host_folders),
    ("sqlite", _sqlite),
    ("sqlite_fts5_secure", _sqlite_fts5_secure),
    ("disk_space", _disk_space),
    ("models", _models),
    ("computer", _computer),
    ("keychain", _keychain_check),
    ("skills", _skills),
    ("connectors_remote", _connectors_remote),
]


async def run_checks(ctx: CheckContext) -> list[CheckResult]:
    """固定顺序，每项都出一条。某一项自己出错也只算这一项没通过，后面的照常查（不然首页会误报一切正常）。"""
    out: list[CheckResult] = []
    for name, check in _CHECKS:
        try:
            out.append(await check(ctx))
        except Exception as e:     # CancelledError 不是 Exception，照常往外抛
            log_event(log, "selfcheck.check_failed", name=name, error_type=type(e).__name__)
            out.append(CheckResult(name, False, "health.check_failed", {"name": name, "error": type(e).__name__}))
    return out


class CheckLoop:
    """起来就跑一次；之后每 interval_s 秒、或者有人 request() 时重跑。跑的时候来的几次 request() 只多跑一次。"""

    def __init__(self, run: Callable[[], Awaitable[list[CheckResult]]],
                 on_result: Callable[[list[CheckResult]], None], interval_s: float = CHECK_INTERVAL_S):
        self._run, self._on_result, self.interval_s = run, on_result, interval_s
        self._wanted = asyncio.Event()

    def request(self) -> None:
        self._wanted.set()

    async def run_forever(self) -> None:
        while True:
            self._wanted.clear()
            try:
                self._on_result(await self._run())
            except Exception as e:     # CancelledError 不是 Exception，照常往外抛
                log_event(log, "selfcheck.error", error_type=type(e).__name__)
            try:
                await asyncio.wait_for(self._wanted.wait(), self.interval_s)
            except TimeoutError:
                pass
