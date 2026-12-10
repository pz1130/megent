"""Install pypi/npm packages or fetch GitHub sources into each task's own tools dir."""

from __future__ import annotations

import asyncio
import logging
import re
import sqlite3
from collections.abc import Callable
from typing import TYPE_CHECKING

from agentscope.message import ToolResultState
from agentscope.tool._builtin._backend import ExecResult

from megent.db import now_iso, transaction
from megent.harness.limits import INSTALL_MAX_PACKAGES, INSTALL_TIMEOUT_S
from megent.harness.plan import PlanStore
from megent.hostrun.backend import EXIT_TIMEOUT, SandboxUnavailable
from megent.i18n import t
from megent.paths import Paths
from megent.secrets.redact import Redactor
from megent.tasks.store import Lease, TaskConfig
from megent.tools.service_tools import ToolOutcome

if TYPE_CHECKING:
    from megent.hostrun.backend import HostTaskSandbox

log = logging.getLogger("megent.install")

SPEC_RE = {
    "pypi": re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,99}(==[A-Za-z0-9._+!-]{1,50})?"),
    "npm": re.compile(r"(@[a-z0-9~-][a-z0-9._~-]*/)?[a-z0-9~-][a-z0-9._~-]*(@[A-Za-z0-9._+-]{1,50})?"),
    "github": re.compile(r"[A-Za-z0-9-]{1,39}/[A-Za-z0-9._-]{1,100}(@[A-Za-z0-9._/-]{1,100})?"),
}

_GITHUB_FETCH_SH = 'mkdir -p "$1" && curl -fsSL "https://codeload.github.com/$2/tar.gz/$3" | tar -xz -C "$1"'


def validate(source: str, packages: list[str]) -> list[str]:
    """Validate installer source and package specifications against shell/argument injection."""
    pattern = SPEC_RE.get(source)
    if pattern is None:
        raise ValueError(source)
    if not 1 <= len(packages) <= INSTALL_MAX_PACKAGES:
        raise ValueError(f"一次填写 1–{INSTALL_MAX_PACKAGES} 个包")
    specs = [package.strip() for package in packages]
    for spec in specs:
        if not pattern.fullmatch(spec) or (source == "npm" and spec.rpartition("@")[2].startswith("-")):
            raise ValueError(spec)
        if source == "github":
            repo, _, ref = spec.partition("@")
            if repo.split("/")[1] in (".", "..") or (
                ref and any(part in ("", ".", "..") or part.startswith("-") for part in ref.split("/"))
            ):
                raise ValueError(spec)
    return specs


class Installer:
    """Installs requested packages inside a task's host sandbox into task_dirs.tools."""

    def __init__(
        self,
        conn: sqlite3.Connection,
        paths: Paths,
        plans: PlanStore,
        sandbox_for: Callable[[str], "HostTaskSandbox | object | None"],
        *,
        redactor: Redactor | None = None,
    ) -> None:
        self._conn = conn
        self._paths = paths
        self._plans = plans
        self._sandbox_for = sandbox_for
        self._redactor = redactor if redactor is not None else Redactor()
        self._locks: dict[str, asyncio.Lock] = {}

    @staticmethod
    async def _run(sandbox, cmd: list[str]) -> tuple[ExecResult, str]:
        try:
            res = await sandbox.backend.exec_shell(cmd, timeout=INSTALL_TIMEOUT_S)
            return res, ""
        except (OSError, SandboxUnavailable) as exc:
            return ExecResult(1, b"", type(exc).__name__.encode()), type(exc).__name__

    async def _run_install(self, task_id: str, sandbox, source: str, specs: list[str]) -> tuple[ExecResult, str | None]:
        dirs = self._paths.task_dirs(task_id)
        tools = dirs.tools
        task_home = dirs.home

        if source == "pypi":
            venv = tools / "venv"
            if not venv.exists():
                res, exc_name = await self._run(sandbox, ["python3", "-m", "venv", str(venv)])
                if res.exit_code != 0:
                    return res, ("python3" if res.exit_code == 127 else exc_name)
            res, exc_name = await self._run(
                sandbox,
                [
                    f"{tools}/venv/bin/pip",
                    "install",
                    "--only-binary",
                    ":all:",
                    "--disable-pip-version-check",
                    "--cache-dir",
                    f"{task_home}/.cache/pip",
                    *specs,
                ],
            )
            return res, ("python3" if res.exit_code == 127 else exc_name)

        if source == "npm":
            res, exc_name = await self._run(
                sandbox,
                [
                    "npm",
                    "install",
                    "--prefix",
                    str(tools),
                    "--ignore-scripts",
                    "--no-audit",
                    "--no-fund",
                    "--cache",
                    f"{task_home}/.npm",
                    *specs,
                ],
            )
            return res, ("npm" if res.exit_code == 127 else exc_name)

        # github: download and extract each repo/ref tarball into tools/src
        last = ExecResult(0, b"", b"")
        for spec_item in specs:
            repo, _, ref = spec_item.partition("@")
            last, exc_name = await self._run(
                sandbox,
                ["/bin/sh", "-c", _GITHUB_FETCH_SH, "_", str(tools / "src"), repo, ref or "HEAD"],
            )
            if last.exit_code != 0:
                return last, exc_name
        return last, None

    async def tool(self, lease: Lease, cfg: TaskConfig, args: dict, record_id: int | None) -> ToolOutcome:
        """Handle InstallPackages tool invocation."""
        del record_id
        source, step = args["source"], args["plan_step"]
        try:
            specs = validate(source, args["packages"])
        except ValueError as exc:
            return ToolOutcome("包名或来源不合格：" + self._redactor.redact(str(exc)).text, ToolResultState.ERROR)
        if any(self._redactor.redact(spec).hits for spec in specs):
            return ToolOutcome("包名不能包含密钥。", ToolResultState.ERROR)

        task_id = lease.task_id
        plan = self._plans.get(task_id)
        if cfg.mode != "fast" and (plan is None or not 1 <= step <= plan.total):   # 极速任务没有计划
            return ToolOutcome("plan_step 要写计划里的第几步；先用 Plan 列出计划。", ToolResultState.ERROR)
        sandbox = self._sandbox_for(task_id)
        if sandbox is None:
            return ToolOutcome("任务沙箱未启动。", ToolResultState.ERROR)

        spec = " ".join(specs)
        reason = self._redactor.redact(args["reason"]).text
        tools = self._paths.task_dirs(task_id).tools

        def outcome(text: str, code: int = 0, error: str | None = None) -> ToolOutcome:
            def commit() -> list[int]:
                self._conn.execute(
                    "INSERT INTO task_installs (task_id, source, spec, reason, plan_step, cache_key, ok, error, "
                    "created_at) VALUES (?,?,?,?,?,?,?,?,?)",
                    (task_id, source, spec, reason, step, "", int(code == 0), error, now_iso()),
                )
                return []

            state = ToolResultState.SUCCESS if code == 0 else ToolResultState.ERROR
            return ToolOutcome(text, state, commit=commit, exit_code=code)

        async with self._locks.setdefault(task_id, asyncio.Lock()):
            installed, missing_runtime = await self._run_install(task_id, sandbox, source, specs)

        code = installed.exit_code
        if code != 0:
            if missing_runtime in ("python3", "npm"):
                msg = f"本机没有 {missing_runtime}，装不了。请用户装上（Homebrew：brew install python / brew install node）。"
                return outcome(msg, code, msg)
            if code == EXIT_TIMEOUT:
                return outcome(f"没有装上：{specs}（安装超时）。", code, "超时")
            tail = self._redactor.redact(installed.stderr.decode(errors="replace")).text[-200:]
            error = f"退出码 {code}" + (f"：{tail}" if tail else "")
            return outcome(f"没有装上：{specs}（安装这一步失败，退出码 {code}）。{tail}", code, error)

        if source == "github":
            return outcome(f"下载好了：{specs}，源码在 {tools}/src/ 下，没有自动安装。")
        return outcome(f"装好了：{specs}。在 PATH 里（{tools}/venv/bin、{tools}/node_modules/.bin），这个任务后面一直能用。")

    async def reapply(self, task_id: str, sandbox: object) -> tuple[int, list[str]]:
        """No-op: packages live in the task's tools dir on disk across resumes."""
        del task_id, sandbox
        return 0, []

    def report_line(self, task_id: str) -> dict | None:
        with transaction(self._conn):
            rows = self._conn.execute(
                "SELECT spec, source, plan_step, reason FROM task_installs "
                "WHERE task_id=? AND ok=1 AND reported=0 ORDER BY id",
                (task_id,),
            ).fetchall()
            if not rows:
                return None
            items = "、".join(
                t("install.reported", spec=spec, source=source, step=step, reason=reason)
                for spec, source, step, reason in rows
            )
            self._conn.execute(
                "UPDATE task_installs SET reported=1 WHERE task_id=? AND ok=1 AND reported=0",
                (task_id,),
            )
        return {"text_key": "progress.installed", "params": {"items": items}}
