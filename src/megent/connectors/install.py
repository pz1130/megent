"""Safe local installation of npm and PyPI MCP connectors without executing untrusted install hooks."""
from __future__ import annotations

import asyncio
import configparser
import json
import os
import re
import secrets
import shutil
import time
from collections.abc import Awaitable, Callable, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from megent.connectors.host import tree_sha256
from megent.connectors.registry import Registry, RegistryEntry
from megent.connectors.store import ConnectorStore
from megent.db import transaction
from megent.harness.limits import CONNECTOR_INSTALL_TIMEOUT_S, RUNTIME_SEARCH
from megent.paths import Paths

RunCmd = Callable[[list[str], Path, dict[str, str], float], Awaitable[tuple[int, str]]]


class ConnectorInstallError(Exception):
    """Raised when runtime prerequisites or package installation fail."""


def _norm_pkg(name: str) -> str:
    return re.sub(r"[-_.]+", "_", name).lower()


def entry_point_script(venv: Path, package: str) -> str | None:
    """Statically inspect dist-info/entry_points.txt for a console_scripts entry without launching Python."""
    lib_dir = venv / "lib"
    if not lib_dir.is_dir():
        return None
    target_norm = _norm_pkg(package)
    for py_dir in sorted(lib_dir.glob("python*")):
        site = py_dir / "site-packages"
        if not site.is_dir():
            continue
        for dist_dir in sorted(site.glob("*.dist-info")):
            stem = dist_dir.name[: -len(".dist-info")]
            pkg_part = stem.split("-", 1)[0]
            if _norm_pkg(pkg_part) != target_norm:
                continue
            ep_file = dist_dir / "entry_points.txt"
            if not ep_file.is_file():
                continue
            cfg = configparser.ConfigParser()
            cfg.optionxform = str  # preserve case of script name
            cfg.read_string(ep_file.read_text(encoding="utf-8", errors="replace"))
            if not cfg.has_section("console_scripts"):
                continue
            items = list(cfg.items("console_scripts"))
            if not items:
                continue
            for script_name, _ in items:
                if _norm_pkg(script_name) == target_norm:
                    return script_name
            return items[0][0]
    return None


async def _default_run_cmd(argv: list[str], cwd: Path, env: dict[str, str], timeout: float) -> tuple[int, str]:
    proc = await asyncio.create_subprocess_exec(
        *argv,
        cwd=str(cwd),
        env=env,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.STDOUT,
    )
    try:
        out_bytes, _ = await asyncio.wait_for(proc.communicate(), timeout=timeout)
    except TimeoutError:
        proc.kill()
        await proc.wait()
        return 124, f"command timed out after {timeout}s"
    return int(proc.returncode or 0), out_bytes.decode("utf-8", errors="replace")


def _iso(ts: float) -> str:
    return datetime.fromtimestamp(ts, tz=UTC).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"


class Installer:
    """Installs pinned npm/PyPI connectors into isolated directories and records integrity hashes."""

    def __init__(
        self,
        conn,
        paths: Paths,
        settings,
        store: ConnectorStore,
        host,
        registry: Registry,
        run_cmd: RunCmd | None = None,
        clock=time.time,
        *,
        keychain=None,
        cards=None,
        approvals=None,
        cards_flow=None,
    ) -> None:
        self._conn = conn
        self._paths = paths
        self._settings = settings
        self._store = store
        self._host = host
        self._registry = registry
        self._run_cmd = run_cmd if run_cmd is not None else _default_run_cmd
        self._clock = clock
        self._keychain = keychain
        self._cards = cards
        self._approvals = approvals
        self._cards_flow = cards_flow
        self._search: Sequence[str] = RUNTIME_SEARCH

    def runtime(self) -> dict[str, Path | None]:
        """Locate executable absolute paths for node, npm, and uv from settings or search dirs."""
        cfg = self._settings.get("connectors.runtime") or {}
        found: dict[str, Path | None] = {}
        home_dir = Path.home()
        for name in ("node", "npm", "uv"):
            raw = cfg.get(name)
            picked: Path | None = None
            if raw:
                cand = Path(raw)
                if cand.is_absolute() and cand.is_file() and os.access(cand, os.X_OK):
                    picked = cand
            if picked is None:
                for root in self._search:
                    root_path = home_dir / root[2:] if root.startswith("~/") else Path(root)
                    cand = root_path / name
                    if cand.is_file() and os.access(cand, os.X_OK):
                        picked = cand
                        break
            found[name] = picked
        return found

    def health_problems(self) -> list[dict[str, Any]]:
        """Report missing Node/npm or uv runtimes required by live connectors."""
        rt = self.runtime()
        live = self._store.all_non_removed()
        problems: list[dict[str, Any]] = []
        if any(c["source"] == "npm" for c in live) and (rt["node"] is None or rt["npm"] is None):
            problems.append({
                "kind": "connector_runtime",
                "message_key": "health.connector_runtime",
                "params": {"what": "Node.js / npm"},
            })
        if any(c["source"] == "pypi" for c in live) and rt["uv"] is None:
            problems.append({
                "kind": "connector_runtime",
                "message_key": "health.connector_runtime",
                "params": {"what": "uv"},
            })
        return problems

    def _require_runtime(self, source: str) -> dict[str, Path | None]:
        rt = self.runtime()
        if source == "npm":
            if rt["node"] is None or rt["npm"] is None:
                raise ConnectorInstallError("本机没有 Node.js / npm，装不了。请用户在设置里填路径或装上。")
        elif source == "pypi":
            if rt["uv"] is None:
                raise ConnectorInstallError("本机没有 uv，装不了。请用户在设置里填路径或装上。")
        else:
            raise ConnectorInstallError(f"不支持的安装源：{source}")
        return rt

    async def _build_in_dir(
        self,
        entry: RegistryEntry,
        stage_dir: Path,
        final_dir: Path,
        rt: dict[str, Path | None],
    ) -> list[str]:
        """Install npm/PyPI package into `stage_dir` and return launch argv rooted under `final_dir`."""
        stage_dir.mkdir(parents=True, exist_ok=True)
        os.chmod(stage_dir, 0o700)
        (stage_dir / "home").mkdir(exist_ok=True)
        (stage_dir / "tmp").mkdir(exist_ok=True)

        path_dirs = [str(p.parent) for p in rt.values() if p is not None]
        install_env = {
            "PATH": ":".join([*dict.fromkeys(path_dirs), "/usr/bin", "/bin"]),
            "HOME": str(stage_dir / "home"),
            "TMPDIR": str(stage_dir / "tmp"),
            "LANG": "en_US.UTF-8",
        }

        if entry.source == "npm":
            rc, out = await self._run_cmd(
                [
                    str(rt["npm"]),
                    "install",
                    "--prefix",
                    str(stage_dir),
                    "--ignore-scripts",
                    "--no-audit",
                    "--no-fund",
                    "--no-package-lock",
                    f"{entry.package}@{entry.version}",
                ],
                stage_dir,
                install_env,
                CONNECTOR_INSTALL_TIMEOUT_S,
            )
            if rc != 0:
                raise ConnectorInstallError(f"{entry.package} 没装上：{out[-500:]}")
            pkg_dir = stage_dir / "node_modules" / Path(entry.package)
            pkg_json_path = pkg_dir / "package.json"
            if not pkg_json_path.is_file():
                raise ConnectorInstallError(f"{entry.package} 没找到 package.json。")
            pkg_meta = json.loads(pkg_json_path.read_text(encoding="utf-8"))
            bin_field = pkg_meta.get("bin")
            bin_rel: str | None = None
            if isinstance(bin_field, str):
                bin_rel = bin_field
            elif isinstance(bin_field, dict) and bin_field:
                short_pkg = entry.package.rsplit("/", 1)[-1]
                bin_rel = (
                    (bin_field.get(entry.bin) if entry.bin else None)
                    or bin_field.get(short_pkg)
                    or next(iter(bin_field.values()))
                )
            if not bin_rel:
                raise ConnectorInstallError(f"{entry.package} 没有可启动的 bin。")
            script_stage = (pkg_dir / bin_rel).resolve(strict=False)
            if not script_stage.is_relative_to(stage_dir.resolve(strict=False)):
                raise ConnectorInstallError(f"{entry.package} 的启动文件不在它自己的目录里。")
            rel_to_stage = script_stage.relative_to(stage_dir.resolve(strict=False))
            return [str(rt["node"]), str(final_dir / rel_to_stage), *entry.args]

        venv_dir = stage_dir / "venv"
        rc1, out1 = await self._run_cmd(
            [str(rt["uv"]), "venv", str(venv_dir)],
            stage_dir,
            install_env,
            CONNECTOR_INSTALL_TIMEOUT_S,
        )
        if rc1 != 0:
            raise ConnectorInstallError(f"{entry.package} 建环境失败：{out1[-500:]}")
        rc2, out2 = await self._run_cmd(
            [
                str(rt["uv"]),
                "pip",
                "install",
                "--python",
                str(venv_dir / "bin" / "python"),
                "--only-binary",
                ":all:",
                f"{entry.package}=={entry.version}",
            ],
            stage_dir,
            install_env,
            CONNECTOR_INSTALL_TIMEOUT_S,
        )
        if rc2 != 0:
            raise ConnectorInstallError(f"{entry.package} 没装上：{out2[-500:]}")
        script_name = entry_point_script(venv_dir, entry.package)
        if not script_name:
            raise ConnectorInstallError(f"{entry.package} 没有可启动的命令。")
        script_stage = (venv_dir / "bin" / script_name).resolve(strict=False)
        if not script_stage.is_relative_to(stage_dir.resolve(strict=False)):
            raise ConnectorInstallError(f"{entry.package} 的启动文件不在它自己的目录里。")
        return [str(final_dir / "venv" / "bin" / script_name), *entry.args]

    def _bump_epoch_in_txn(self) -> None:
        if self._approvals is not None:
            self._approvals.bump_epoch_in_txn()
        else:
            nxt = int(self._settings.get("approval.epoch") or 0) + 1
            self._settings.set("approval.epoch", nxt)

    async def _try_inspect_functions(self, connector_id: str, env_list: list[dict[str, Any]]) -> None:
        if self._host is not None and not any(v.get("required") and not v.get("filled") for v in env_list):
            try:
                tools = await self._host.list_functions(connector_id)
                with transaction(self._conn):
                    self._store.set_functions_in_txn(connector_id, _with_suggested_tiers(tools))
            except Exception:
                pass

    async def install(
        self,
        entry: RegistryEntry,
        drawer: str,
        task_id: str | None,
        step: int | None,
        reason: str,
    ) -> dict[str, Any]:
        """Install a connector into `<connectors_dir>/<id>` and insert its DB row."""
        existing = self._store.by_name(entry.name, drawer)
        if existing is not None:
            if existing["version"] == entry.version:
                return existing
            return await self.upgrade(entry, drawer, task_id, step, reason)

        rt = self._require_runtime(entry.source)
        cid = "k_" + secrets.token_hex(4)
        conn_dir = self._paths.connectors_dir / cid

        try:
            argv = await self._build_in_dir(entry, conn_dir, conn_dir, rt)
            digest = tree_sha256(conn_dir)
            created_at = _iso(self._clock())
            with transaction(self._conn):
                self._conn.execute(
                    "INSERT INTO connectors"
                    " (id, name, title, source, package, version, drawer, status, env, argv,"
                    "  tree_sha256, installed_by_task, installed_for_step, reason, created_at)"
                    " VALUES (?, ?, ?, ?, ?, ?, ?, 'installed', ?, ?, ?, ?, ?, ?, ?)",
                    (
                        cid,
                        entry.name,
                        entry.title,
                        entry.source,
                        entry.package,
                        entry.version,
                        drawer,
                        json.dumps(entry.env, ensure_ascii=False),
                        json.dumps(argv, ensure_ascii=False),
                        digest,
                        task_id,
                        step,
                        reason,
                        created_at,
                    ),
                )
        except BaseException:
            shutil.rmtree(conn_dir, ignore_errors=True)
            raise

        await self._try_inspect_functions(cid, entry.env)
        return self._store.get(cid)

    async def remove(self, connector_id: str) -> None:
        """Stop process, erase files and keychain tokens, void open approvals/cards, mark removed."""
        row = self._store.get(connector_id)
        if row["status"] == "removed":
            return

        if (stop_fn := getattr(self._host, "stop", None)) is not None:
            await stop_fn(connector_id)

        if row.get("kind") != "remote":
            base = self._paths.connectors_dir.resolve(strict=False)
            target = (self._paths.connectors_dir / connector_id).resolve(strict=False)
            if target != base and target.is_relative_to(base):
                shutil.rmtree(target, ignore_errors=True)

        secret_names: list[str] = []
        for col in ("env", "headers"):
            raw = row.get(col)
            items = json.loads(raw) if isinstance(raw, str) and raw else (raw if isinstance(raw, list) else [])
            for var in items:
                name = str(var.get("name") or "") if isinstance(var, dict) else str(var)
                if name and name not in secret_names:
                    secret_names.append(name)
        for extra_name in ("client_secret", "oauth"):
            if extra_name not in secret_names:
                secret_names.append(extra_name)

        for name in secret_names:
            secret_key = f"connector:{connector_id}:{name}"
            if self._keychain is not None:
                await self._keychain.delete(secret_key)
            self._settings.unmark_secret(secret_key)

        voided_cids: list[str] = []
        with transaction(self._conn):
            self._store.set_status_in_txn(connector_id, "removed")
            ap_rows = self._conn.execute(
                "SELECT ap.id, ap.card_id, ap.action_id FROM approvals ap"
                " JOIN actions a ON a.id = ap.action_id"
                " WHERE a.kind='connector_call' AND a.account=? AND ap.status IN ('pending', 'approved')",
                (connector_id,),
            ).fetchall()
            if self._approvals is not None:
                for apid, _, _ in ap_rows:
                    voided_cids.extend(self._approvals.void_in_txn(int(apid), "connector_removed"))
            else:
                for apid, card_id, aid in ap_rows:
                    self._conn.execute(
                        "UPDATE approvals SET status='void', void_reason='connector_removed' WHERE id=?",
                        (int(apid),),
                    )
                    self._conn.execute(
                        "UPDATE actions SET status='void', receipt='connector_removed' WHERE id=?",
                        (int(aid),),
                    )
                    if card_id:
                        voided_cids.append(card_id)

            conn_cards = [
                r[0]
                for r in self._conn.execute(
                    "SELECT id FROM cards WHERE kind IN ('connector_installed', 'connector_authorize')"
                    " AND status='open' AND json_extract(data, '$.connector_id')=?",
                    (connector_id,),
                ).fetchall()
            ]
            voided_cids.extend(conn_cards)
            voided_cids = list(dict.fromkeys(voided_cids))

            if self._cards is not None and voided_cids:
                voided_cids = self._cards.void_ids_in_txn(voided_cids)
            elif voided_cids:
                ph = ",".join("?" for _ in voided_cids)
                self._conn.execute(f"UPDATE cards SET status='void' WHERE id IN ({ph}) AND status='open'", voided_cids)

            self._bump_epoch_in_txn()

        if self._cards is not None:
            if voided_cids:
                await self._cards.announce_void(voided_cids)
            await self._cards.push("home.changed", {})

    async def upgrade(
        self,
        entry: RegistryEntry,
        drawer: str,
        task_id: str | None,
        step: int | None,
        reason: str,
    ) -> dict[str, Any]:
        """Stage a new version; only replace files/DB once install succeeds, preserving kept tokens."""
        old = self._store.by_name(entry.name, drawer)
        if old is None:
            return await self.install(entry, drawer, task_id, step, reason)
        if old["version"] == entry.version:
            return old

        cid = old["id"]
        rt = self._require_runtime(entry.source)
        conn_dir = self._paths.connectors_dir / cid
        stage_dir = self._paths.connectors_dir / f".upgrade-{cid}-{secrets.token_hex(3)}"

        try:
            argv = await self._build_in_dir(entry, stage_dir, conn_dir, rt)
        except BaseException:
            shutil.rmtree(stage_dir, ignore_errors=True)
            raise

        if (stop_fn := getattr(self._host, "stop", None)) is not None:
            await stop_fn(cid)

        backup_dir = self._paths.connectors_dir / f".old-{cid}-{secrets.token_hex(3)}"
        shutil.rmtree(backup_dir, ignore_errors=True)
        old_home = conn_dir / "home"
        if conn_dir.exists():
            os.replace(conn_dir, backup_dir)
        os.replace(stage_dir, conn_dir)
        if (backup_dir / "home").is_dir():
            shutil.rmtree(conn_dir / "home", ignore_errors=True)
            shutil.move(str(backup_dir / "home"), str(conn_dir / "home"))
        shutil.rmtree(backup_dir, ignore_errors=True)

        # Rewrite shebangs in PyPI console scripts if stage_dir appeared in them.
        if entry.source == "pypi":
            bin_dir = conn_dir / "venv" / "bin"
            if bin_dir.is_dir():
                old_prefix = f"#!{stage_dir}".encode("utf-8")
                new_prefix = f"#!{conn_dir}".encode("utf-8")
                for fp in bin_dir.iterdir():
                    if fp.is_file() and not fp.is_symlink():
                        try:
                            raw = fp.read_bytes()
                        except OSError:
                            continue
                        if old_prefix in raw:
                            fp.write_bytes(raw.replace(old_prefix, new_prefix))

        old_env_list = json.loads(old["env"] or "[]")
        old_filled = {str(v["name"]): bool(v.get("filled")) for v in old_env_list if v.get("name")}
        merged_env: list[dict[str, Any]] = []
        new_names: set[str] = set()
        for var in entry.env:
            vname = str(var["name"])
            new_names.add(vname)
            filled = old_filled.get(vname, False)
            if not filled and self._keychain is not None:
                filled = bool(await self._keychain.get(f"connector:{cid}:{vname}"))
            merged_env.append({**var, "filled": filled})

        for old_name in set(old_filled) - new_names:
            secret_key = f"connector:{cid}:{old_name}"
            if self._keychain is not None:
                await self._keychain.delete(secret_key)
            self._settings.unmark_secret(secret_key)

        digest = tree_sha256(conn_dir)
        with transaction(self._conn):
            self._conn.execute(
                "UPDATE connectors SET title=?, version=?, env=?, argv=?, tree_sha256=?, status='installed',"
                " installed_by_task=?, installed_for_step=?, reason=?, authorized_at=NULL WHERE id=?",
                (
                    entry.title,
                    entry.version,
                    json.dumps(merged_env, ensure_ascii=False),
                    json.dumps(argv, ensure_ascii=False),
                    digest,
                    task_id,
                    step,
                    reason,
                    cid,
                ),
            )
            self._store.set_functions_in_txn(cid, [])
            self._bump_epoch_in_txn()

        await self._try_inspect_functions(cid, merged_env)
        if self._cards_flow is not None:
            await self._cards_flow.installed(cid)
        return self._store.get(cid)


def _with_suggested_tiers(tools: list[dict[str, Any]]) -> list[dict[str, Any]]:
    try:
        from megent.connectors.tiers import suggest_tier
    except ImportError:
        suggest_tier = None
    enriched: list[dict[str, Any]] = []
    for tool in tools:
        hints = tool.get("annotations") or tool.get("hints") or {}
        if suggest_tier is not None:
            tier = suggest_tier(str(tool.get("name") or ""), str(tool.get("description") or ""), hints)
        else:
            tier = 2
        enriched.append({**tool, "hints": hints, "suggested_tier": tier})
    return enriched
