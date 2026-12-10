"""Host runner for local stdio MCP connectors with sandbox-exec profiles, code integrity checks, and clean env."""
from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import re
import sys
import time
from collections.abc import Awaitable, Callable, Sequence
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import httpx

from megent.connectors.mcp import McpGone, McpSession, McpTimeout, McpUnauthorized, NotSent
from megent.connectors.remote import RemoteSession
from megent.harness.limits import (
    CONNECTOR_CALL_TIMEOUT_S,
    CONNECTOR_IDLE_STOP_S,
    CONNECTOR_RESULT_MAX_CHARS,
    CONNECTOR_START_TIMEOUT_S,
)
from megent.hostrun.profile import build_profile, connector_spec
from megent.logs import log_event
from megent.net.fetch import SafeFetch
from megent.paths import Paths
from megent.secrets.redact import Redactor

log = logging.getLogger("megent.connectors.host")
_IGNORED_TOP = frozenset({"home", "tmp", "sandbox.sb"})
_SECRET_PLACEHOLDER = re.compile(r"\$\{secret:([A-Za-z0-9_.-]+)\}")


class ConnectorTampered(Exception):
    """Raised when a connector's on-disk code tree no longer matches its recorded install digest."""


def sandbox_profile(
    paths: Paths,
    user_home: Path,
    own_dir: Path,
    runtime_roots: Sequence[Path],
    extra_read: Sequence[Path] = (),
) -> str:
    """Build SBPL profile using shared hostrun deny-by-default rules and own-dir write scoping."""
    return build_profile(
        paths,
        user_home,
        connector_spec(paths, own_dir, runtime_roots, extra_read=extra_read),
    )


def tree_sha256(conn_dir: Path) -> str:
    """Hash regular files and unfollowed symlinks under `conn_dir`, excluding `home/`, `tmp/`, and `sandbox.sb`."""
    digest = hashlib.sha256()

    def _walk(cur: Path, rel_prefix: str, *, top: bool = False) -> None:
        if not cur.exists() and not cur.is_symlink():
            return
        with os.scandir(cur) as it:
            entries = sorted(it, key=lambda e: e.name)
        for entry in entries:
            if top and entry.name in _IGNORED_TOP:
                continue
            rel = f"{rel_prefix}/{entry.name}" if rel_prefix else entry.name
            if entry.is_symlink():
                target = os.readlink(entry.path)
                digest.update(f"L{rel}\0{target}\n".encode("utf-8"))
            elif entry.is_dir(follow_symlinks=False):
                digest.update(f"D{rel}\n".encode("utf-8"))
                _walk(Path(entry.path), rel, top=False)
            elif entry.is_file(follow_symlinks=False):
                f_hash = hashlib.sha256()
                with open(entry.path, "rb") as fh:
                    while chunk := fh.read(65536):
                        f_hash.update(chunk)
                digest.update(f"F{rel}\0{f_hash.hexdigest()}\n".encode("utf-8"))

    _walk(conn_dir, "", top=True)
    return digest.hexdigest()


def connector_env(runtime_dirs: Sequence[Path], conn_dir: Path, secrets: dict[str, str]) -> dict[str, str]:
    """Construct the minimal clean environment passed to a connector subprocess."""
    parts = [str(p) for p in runtime_dirs if p]
    path_val = ":".join([*parts, "/usr/bin", "/bin"])
    return {
        "PATH": path_val,
        "HOME": str(conn_dir / "home"),
        "LANG": "en_US.UTF-8",
        "TMPDIR": str(conn_dir / "tmp"),
        **secrets,
    }


def _truncate_result(result: dict[str, Any]) -> dict[str, Any]:
    content = result.get("content")
    if not isinstance(content, list):
        return result
    remaining = CONNECTOR_RESULT_MAX_CHARS
    changed = False
    new_items: list[Any] = []
    suffix = "\n…（结果过长，已截断）"
    for item in content:
        if isinstance(item, dict) and item.get("type") == "text" and isinstance(item.get("text"), str):
            text = item["text"]
            if remaining <= 0:
                changed = True
                continue
            if len(text) > remaining:
                keep = max(0, remaining - len(suffix))
                new_items.append({**item, "text": text[:keep] + suffix})
                remaining = 0
                changed = True
            else:
                new_items.append(item)
                remaining -= len(text)
        else:
            new_items.append(item)
    return {**result, "content": new_items} if changed else result


class ConnectorHost:
    """Manages on-demand execution, sandboxing, credentials, and idle reaping of MCP connectors."""

    def __init__(
        self,
        conn,
        paths: Paths,
        keychain,
        settings,
        *,
        user_home: Path = Path.home(),
        use_sandbox: bool = sys.platform == "darwin",
        extra_read: Sequence[Path] = (),
        clock=time.monotonic,
        fetch: SafeFetch | None = None,
    ) -> None:
        self._conn = conn
        self._paths = paths
        self._keychain = keychain
        self._settings = settings
        self._user_home = user_home
        self._use_sandbox = use_sandbox
        self._extra_read = tuple(extra_read)
        self._clock = clock
        self._fetch = fetch
        self.remote_headers: Callable[[str], Awaitable[dict[str, str]]] | None = None
        self.oauth: Any = None
        self._redactor = Redactor()
        self._sessions: dict[str, McpSession] = {}
        self._remote: dict[str, RemoteSession] = {}
        self._locks: dict[str, asyncio.Lock] = {}
        self._last_used: dict[str, float] = {}
        self._tampered: dict[str, str] = {}

    def _lock_for(self, connector_id: str) -> asyncio.Lock:
        lock = self._locks.get(connector_id)
        if lock is None:
            lock = asyncio.Lock()
            self._locks[connector_id] = lock
        return lock

    def _runtime_dirs_and_roots(self) -> tuple[list[Path], list[Path]]:
        cfg = self._settings.get("connectors.runtime") or {}
        bins: list[Path] = []
        roots: list[Path] = [
            Path("/opt/homebrew"),
            Path("/usr/local"),
            self._user_home / ".local" / "share" / "uv",
            self._user_home / ".local" / "bin",
        ]
        for key in ("node", "npm", "uv"):
            raw = cfg.get(key)
            if not raw:
                continue
            p = Path(raw)
            bins.append(p.parent)
            roots.append(p.parent)
            roots.append(p.resolve(strict=False).parent.parent)
        dedup_bins = list(dict.fromkeys(bins))
        dedup_roots = list(dict.fromkeys(roots))
        return dedup_bins, dedup_roots

    def health_problems(self) -> list[dict[str, Any]]:
        return [
            {
                "kind": "connector_tampered",
                "connector_id": cid,
                "title": title,
                "message_key": "health.connector_tampered",
                "params": {"title": title},
            }
            for cid, title in self._tampered.items()
        ]

    async def launch_argv(self, connector_id: str) -> tuple[list[str], list[Path]]:
        row = self._conn.execute(
            "SELECT kind, argv FROM connectors WHERE id=?",
            (connector_id,),
        ).fetchone()
        if row is None:
            raise McpGone(f"connector {connector_id} removed")
        kind, argv_raw = row
        raw_argv = json.loads(argv_raw or "[]")
        if not raw_argv:
            raise McpGone(f"connector {connector_id} has empty argv")

        resolved_argv: list[str] = []
        for part in raw_argv:
            s = str(part)
            if "${secret:" in s:
                for ref in _SECRET_PLACEHOLDER.findall(s):
                    val = await self._keychain.get(f"connector:{connector_id}:{ref}")
                    if val is None:
                        raise McpGone(f"connector secret missing: {ref}")
                    s = s.replace(f"${{secret:{ref}}}", val)
            resolved_argv.append(s)

        extra_dirs: list[Path] = []
        if kind == "local_command" and resolved_argv:
            extra_dirs.append(Path(resolved_argv[0]).parent)
            for a in resolved_argv[1:]:
                p = Path(a)
                if p.is_absolute() and p.is_file():
                    if p.parent not in extra_dirs:
                        extra_dirs.append(p.parent)
                    break
        return resolved_argv, extra_dirs

    async def _ensure_started(self, connector_id: str) -> McpSession:
        existing = self._sessions.get(connector_id)
        if existing is not None and existing.returncode is None:
            return existing
        if existing is not None:
            self._sessions.pop(connector_id, None)

        row = self._conn.execute(
            "SELECT title, status, env, argv, tree_sha256, plugin_root FROM connectors WHERE id=?",
            (connector_id,),
        ).fetchone()
        if row is None or row[1] == "removed":
            raise McpGone(f"connector {connector_id} removed")
        title, _, env_raw, _argv_raw, expected_sha, plugin_root = row

        conn_dir = self._paths.connectors_dir / connector_id
        conn_dir.mkdir(parents=True, exist_ok=True)
        (conn_dir / "home").mkdir(exist_ok=True)
        (conn_dir / "tmp").mkdir(exist_ok=True)

        if expected_sha is not None:
            actual_sha = tree_sha256(conn_dir)
            if actual_sha != expected_sha:
                self._tampered[connector_id] = str(title)
                log_event(log, "connector.tampered", connector_id=connector_id)
                raise ConnectorTampered(f"connector {title} integrity mismatch")
        plugin_read: list[Path] = []
        if plugin_root:
            from megent.skills.fingerprint import skill_tree_sha256
            stored = self._conn.execute("SELECT tree_sha256 FROM plugins WHERE id=?", (plugin_root,)).fetchone()
            folder = self._paths.plugins_dir / str(plugin_root)
            actual = skill_tree_sha256(folder) if folder.is_dir() else ""
            if stored is None or actual != stored[0]:
                self._tampered[connector_id] = str(title)
                log_event(log, "connector.tampered", connector_id=connector_id)
                raise ConnectorTampered(f"connector {title} plugin integrity mismatch")
            plugin_read = [folder]
        self._tampered.pop(connector_id, None)

        argv, cmd_extra = await self.launch_argv(connector_id)

        env_defs = json.loads(env_raw or "[]")
        secrets: dict[str, str] = {}
        for var in env_defs:
            if var.get("kind") == "arg":
                continue
            name = str(var.get("name") or "")
            if not name:
                continue
            val = await self._keychain.get(f"connector:{connector_id}:{name}")
            if val is not None:
                secrets[name] = val

        runtime_bins, runtime_roots = self._runtime_dirs_and_roots()
        env = connector_env(runtime_bins, conn_dir, secrets)
        profile_path: Path | None = None
        if self._use_sandbox:
            profile_text = sandbox_profile(
                self._paths,
                self._user_home,
                conn_dir,
                runtime_roots,
                extra_read=(*self._extra_read, *cmd_extra, *plugin_read),
            )
            profile_path = conn_dir / "sandbox.sb"
            profile_path.write_text(profile_text, encoding="utf-8")

        sess = McpSession(start_timeout=CONNECTOR_START_TIMEOUT_S)
        await sess.start(argv, env, conn_dir, profile_path)
        self._sessions[connector_id] = sess
        self._last_used[connector_id] = self._clock()
        return sess

    def _record_call_outcome(self, connector_id: str, error: str | None) -> None:
        now = datetime.now(timezone.utc).isoformat(timespec="seconds")
        err_val = self._redactor.redact(error).text[:300] if error is not None else None
        with self._conn:
            self._conn.execute(
                "UPDATE connectors SET last_called_at=?, last_error=? WHERE id=?",
                (now, err_val, connector_id),
            )

    def _kind_of(self, connector_id: str) -> str:
        row = self._conn.execute("SELECT kind FROM connectors WHERE id=?", (connector_id,)).fetchone()
        return str(row[0]) if row is not None and row[0] else "local"

    async def _expand_url_secrets(self, connector_id: str, url: str) -> str:
        if "${secret:" not in url:
            return url
        out = url
        for name in _SECRET_PLACEHOLDER.findall(url):
            val = await self._keychain.get(f"connector:{connector_id}:{name}")
            if val is not None:
                out = out.replace(f"${{secret:{name}}}", val)
        return out

    async def _ensure_remote(self, connector_id: str) -> RemoteSession:
        existing = self._remote.get(connector_id)
        if existing is not None and existing.alive:
            return existing
        if existing is not None:
            self._remote.pop(connector_id, None)

        row = self._conn.execute(
            "SELECT title, status, url, local_ok FROM connectors WHERE id=?",
            (connector_id,),
        ).fetchone()
        if row is None or row[1] == "removed":
            raise McpGone(f"connector {connector_id} removed")
        _title, _status, raw_url, local_ok = row
        if not raw_url:
            raise McpGone(f"connector {connector_id} has empty url")

        url = await self._expand_url_secrets(connector_id, str(raw_url))
        allow_local: tuple[str, int] | None = None
        if local_ok:
            u = httpx.URL(url)
            if u.host:
                port = u.port if u.port is not None else (443 if u.scheme.lower() == "https" else 80)
                allow_local = (u.host.lower(), port)

        fetch = self._fetch
        if fetch is None:
            fetch = SafeFetch()
            self._fetch = fetch

        async def _headers() -> dict[str, str]:
            if self.remote_headers is None:
                return {}
            return await self.remote_headers(connector_id)

        sess = RemoteSession(url, fetch, _headers, allow_local=allow_local)
        await sess.start()
        self._remote[connector_id] = sess
        self._last_used[connector_id] = self._clock()
        return sess

    async def call(
        self,
        connector_id: str,
        function: str,
        arguments: dict[str, Any],
        *,
        gate: Callable[[], str | None] | None = None,
    ) -> dict[str, Any]:
        lock = self._lock_for(connector_id)
        async with lock:
            kind = self._kind_of(connector_id)
            if kind == "remote":
                for attempt in range(2):
                    try:
                        sess = await self._ensure_remote(connector_id)
                        result = await sess.call(function, arguments, gate=gate)
                        break
                    except McpUnauthorized as exc:
                        self._remote.pop(connector_id, None)
                        if attempt == 0 and self.oauth is not None and await self.oauth.refresh(connector_id):
                            continue
                        if self.oauth is not None:
                            await self.oauth.mark_expired(connector_id)
                        self._record_call_outcome(connector_id, str(exc))
                        raise
                    except NotSent:
                        raise
                    except (McpTimeout, McpGone) as exc:
                        self._remote.pop(connector_id, None)
                        self._record_call_outcome(connector_id, str(exc))
                        raise
                    except Exception as exc:
                        self._record_call_outcome(connector_id, str(exc))
                        raise
                self._last_used[connector_id] = self._clock()
                self._record_call_outcome(connector_id, None)
                return _truncate_result(result)

            sess = await self._ensure_started(connector_id)
            if gate is not None:
                why = gate()
                if why is not None:
                    raise NotSent(why)
            try:
                result = await sess.call(function, arguments, timeout=CONNECTOR_CALL_TIMEOUT_S)
            except (McpTimeout, McpGone) as exc:
                self._sessions.pop(connector_id, None)
                self._record_call_outcome(connector_id, str(exc))
                raise
            except Exception as exc:
                self._record_call_outcome(connector_id, str(exc))
                raise
            self._last_used[connector_id] = self._clock()
            self._record_call_outcome(connector_id, None)
            return _truncate_result(result)

    async def list_functions(self, connector_id: str) -> list[dict[str, Any]]:
        lock = self._lock_for(connector_id)
        async with lock:
            kind = self._kind_of(connector_id)
            if kind == "remote":
                for attempt in range(2):
                    try:
                        sess = await self._ensure_remote(connector_id)
                        tools = await sess.list_tools()
                        break
                    except McpUnauthorized:
                        self._remote.pop(connector_id, None)
                        if attempt == 0 and self.oauth is not None and await self.oauth.refresh(connector_id):
                            continue
                        if self.oauth is not None:
                            await self.oauth.mark_expired(connector_id)
                        raise
                    except (McpTimeout, McpGone):
                        self._remote.pop(connector_id, None)
                        raise
                self._last_used[connector_id] = self._clock()
                return tools

            sess = await self._ensure_started(connector_id)
            try:
                tools = await sess.list_tools()
            except (McpTimeout, McpGone):
                self._sessions.pop(connector_id, None)
                raise
            self._last_used[connector_id] = self._clock()
            return tools

    def is_running(self, connector_id: str) -> bool:
        local = self._sessions.get(connector_id)
        if local is not None and local.returncode is None:
            return True
        remote = self._remote.get(connector_id)
        return remote is not None and remote.alive

    async def stop(self, connector_id: str) -> None:
        lock = self._lock_for(connector_id)
        async with lock:
            sess = self._sessions.pop(connector_id, None)
            rsess = self._remote.pop(connector_id, None)
            self._last_used.pop(connector_id, None)
            if sess is not None:
                await sess.stop()
            if rsess is not None:
                await rsess.stop()

    async def stop_all(self) -> None:
        cids = list(dict.fromkeys([*self._sessions, *self._remote]))
        for cid in cids:
            await self.stop(cid)

    async def reap_idle(self) -> int:
        now = self._clock()
        stopped = 0
        for cid, last_t in list(self._last_used.items()):
            if now - last_t > CONNECTOR_IDLE_STOP_S and (cid in self._sessions or cid in self._remote):
                await self.stop(cid)
                stopped += 1
        return stopped
