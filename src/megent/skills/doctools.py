"""The document toolbox: the Python and Node libraries the preset docx/pdf/pptx/xlsx skills expect.

Built once in the background under <home>/doctools/v-<version>/ (a venv plus node_modules), then
marked ready with an `ok` file and pointed to by <home>/doctools/current. Task sandboxes read it
read-only: its venv/bin goes on PATH and its node_modules on NODE_PATH.
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import re
import shutil
import stat
import sys
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any
from xml.sax.saxutils import escape

from megent.logs import log_event
from megent.paths import Paths

log = logging.getLogger(__name__)

PY_PACKAGES = (
    "defusedxml==0.7.1",
    "lxml==6.2.0",
    "markitdown[docx,pdf,pptx,xlsx]==0.1.9",
    "openpyxl==3.1.5",
    "pandas==3.1.1",
    "pdf2image==1.17.1",
    "pdfplumber==0.11.11",
    "pillow==13.0.0",
    "pypandoc-binary==1.17",       # carries a pandoc binary; linked into venv/bin
    "pypdf==7.2.0",
    "pypdfium2==5.15.2",
    "pytesseract==0.3.13",
    "python-docx==1.2.0",
    "python-pptx==1.0.2",
    "reportlab==5.1.2",
)
NPM_PACKAGES = (
    "docx@9.16.1",
    "jszip@3.10.2",
    "pptxgenjs@4.0.1",
    "react@19.3.1",
    "react-dom@19.3.1",
    "react-icons@5.7.0",
    "sharp@0.35.5",
)
INSTALL_TIMEOUT_S = 1200.0
RETRY_S = 3600.0
RECHECK_S = 6 * 3600.0
LIBREOFFICE_APPS = ("/Applications/LibreOffice.app", "~/Applications/LibreOffice.app")

RunCmd = Callable[[list[str], Path, dict[str, str], float], Awaitable[tuple[int, str]]]


def version() -> str:
    spec = {"py": PY_PACKAGES, "npm": NPM_PACKAGES, "python": f"{sys.version_info.major}.{sys.version_info.minor}"}
    return hashlib.sha256(json.dumps(spec, sort_keys=True).encode()).hexdigest()[:12]


def root_of(paths: Paths) -> Path:
    return paths.home / "doctools"


def current_dir(paths: Paths) -> Path | None:
    """The ready toolbox folder, or None while it is still being built (or never was)."""
    root = root_of(paths)
    try:
        name = (root / "current").read_text(encoding="utf-8").strip()
    except OSError:
        return None
    if not name.startswith("v-") or "/" in name:
        return None
    folder = root / name
    return folder if (folder / "ok").is_file() else None


def libreoffice_app(home: Path | None = None) -> Path | None:
    home = home if home is not None else Path.home()
    for raw in LIBREOFFICE_APPS:
        app = home / raw[2:] if raw.startswith("~/") else Path(raw)
        if (app / "Contents" / "MacOS" / "soffice").exists():
            return app.resolve(strict=False)
    return None


def _private_dir(path: Path) -> bool:
    path.mkdir(mode=0o700, exist_ok=True)
    st = os.lstat(path)
    return stat.S_ISDIR(st.st_mode) and st.st_uid == os.getuid() and not st.st_mode & 0o077


def office_pipe_root() -> Path:
    return Path(f"/private/tmp/mg-{os.getuid()}")


def office_pipe_dir(task_id: str) -> Path | None:
    """A short private folder for LibreOffice's single-instance socket. It wants /tmp, which the
    sandbox blocks, and macOS caps socket paths at 104 bytes, so the task folders are too deep.
    None when it can't be made safely (someone else owns it, or it is a link)."""
    if not re.fullmatch(r"[A-Za-z0-9_-]{1,40}", task_id):
        return None
    parent = office_pipe_root()
    try:
        if not _private_dir(parent) or not _private_dir(parent / task_id):
            return None
    except OSError:
        return None
    return parent / task_id


def user_fonts_dir(home: Path | None = None) -> Path:
    return (home if home is not None else Path.home()) / "Library" / "Fonts"


def _fonts_conf(folder: Path, office: Path, home: Path | None) -> Path:
    """Headless LibreOffice finds fonts through fontconfig, whose built-in setup on a Mac only sees the
    fonts LibreOffice bundles: Chinese text comes out blank. Point it at the system and user fonts."""
    dirs = ["/System/Library/Fonts", "/System/Library/AssetsV2", "/Library/Fonts", str(user_fonts_dir(home)),
            str(office / "Contents" / "Resources" / "fonts")]
    text = ('<?xml version="1.0"?>\n<!DOCTYPE fontconfig SYSTEM "urn:fontconfig:fonts.dtd">\n<fontconfig>\n'
            + "".join(f"  <dir>{escape(d)}</dir>\n" for d in dirs)
            + '  <cachedir prefix="xdg">fontconfig</cachedir>\n</fontconfig>\n')
    conf = folder / "fonts.conf"
    try:
        if conf.read_text(encoding="utf-8") == text:
            return conf
    except OSError:
        pass
    tmp = folder / "fonts.conf.tmp"
    tmp.write_text(text, encoding="utf-8")
    os.replace(tmp, conf)
    return conf


def sandbox_env(paths: Paths, task_id: str | None = None, home: Path | None = None) -> tuple[list[str], dict[str, str]]:
    """PATH entries and extra variables a task command gets from the toolbox (nothing until it is ready)
    and, when LibreOffice is installed, where it may put its socket."""
    env: dict[str, str] = {}
    office = libreoffice_app(home) if task_id is not None else None
    pipe = office_pipe_dir(task_id) if office is not None and task_id is not None else None
    if office is not None and pipe is not None:
        env["OSL_SOCKET_PATH"] = str(pipe)
        env["FONTCONFIG_FILE"] = str(_fonts_conf(pipe, office, home))
    folder = current_dir(paths)
    if folder is None:
        return [], env
    modules = folder / "node" / "node_modules"
    if modules.is_dir():
        env["NODE_PATH"] = str(modules)
    return [str(folder / "venv" / "bin")], env


async def _run(argv: list[str], cwd: Path, env: dict[str, str], timeout: float) -> tuple[int, str]:
    proc = await asyncio.create_subprocess_exec(
        *argv, cwd=str(cwd), env=env, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT,
    )
    try:
        out, _ = await asyncio.wait_for(proc.communicate(), timeout=timeout)
    except TimeoutError:
        proc.kill()
        await proc.wait()
        return 124, f"timed out after {timeout:.0f}s"
    return int(proc.returncode or 0), out.decode("utf-8", errors="replace")


class DocToolsError(Exception):
    pass


class DocTools:
    def __init__(
        self,
        paths: Paths,
        runtime: Callable[[], dict[str, Path | None]],
        proxy: Callable[[], dict[str, str]] = dict,
        run_cmd: RunCmd | None = None,
        python: str = sys.executable,
    ) -> None:
        self._paths = paths
        self._runtime = runtime
        self._proxy = proxy
        self._run = run_cmd if run_cmd is not None else _run
        self._python = python
        self._lock = asyncio.Lock()
        self.building = False
        self.last_error: str | None = None

    @property
    def root(self) -> Path:
        return root_of(self._paths)

    def ready(self) -> bool:
        return current_dir(self._paths) is not None

    def status(self) -> dict[str, Any]:
        folder = current_dir(self._paths)
        info: dict[str, Any] = {}
        if folder is not None:
            try:
                info = json.loads((folder / "ok").read_text(encoding="utf-8"))
            except (OSError, ValueError):
                info = {}
        state = "ready" if folder is not None else "building" if self.building else "failed" if self.last_error else "missing"
        return {
            "state": state,
            "current": folder.name if folder is not None else None,
            "up_to_date": folder is not None and folder.name == f"v-{version()}",
            "node": bool(info.get("node")),
            "libreoffice": libreoffice_app() is not None,
            "error": self.last_error,
        }

    def _env(self, rt: dict[str, Path | None]) -> dict[str, str]:
        bins = [str(p.parent) for p in rt.values() if p is not None]
        env = dict(os.environ)
        env["PATH"] = ":".join(dict.fromkeys([*bins, "/usr/bin", "/bin", "/usr/sbin", "/sbin"]))
        env["LANG"] = "en_US.UTF-8"
        for scheme, url in self._proxy().items():
            env[f"{scheme.upper()}_PROXY"] = env[f"{scheme}_proxy"] = url
        return env

    async def _check(self, argv: list[str], cwd: Path, env: dict[str, str], what: str) -> None:
        rc, out = await self._run(argv, cwd, env, INSTALL_TIMEOUT_S)
        if rc != 0:
            raise DocToolsError(f"{what} failed (exit {rc}): {out.strip()[-600:]}")

    async def _build_python(self, target: Path, rt: dict[str, Path | None], env: dict[str, str]) -> None:
        venv = target / "venv"
        py = venv / "bin" / "python"
        if rt.get("uv") is not None:
            uv = str(rt["uv"])
            await self._check([uv, "venv", "--quiet", "--python", self._python, str(venv)], target, env, "uv venv")
            await self._check([uv, "pip", "install", "--quiet", "--python", str(py), *PY_PACKAGES], target, env,
                              "uv pip install")
        else:
            await self._check([self._python, "-m", "venv", str(venv)], target, env, "python -m venv")
            await self._check([str(py), "-m", "pip", "install", "--quiet", "--disable-pip-version-check",
                               *PY_PACKAGES], target, env, "pip install")
        pandoc = next(iter(sorted((venv / "lib").glob("python*/site-packages/pypandoc/files/pandoc"))), None)
        if pandoc is None:
            raise DocToolsError("pypandoc-binary has no pandoc binary")
        link = venv / "bin" / "pandoc"
        if link.is_symlink() or link.exists():
            link.unlink()
        link.symlink_to(os.path.relpath(pandoc, link.parent))

    async def _build_node(self, target: Path, rt: dict[str, Path | None], env: dict[str, str]) -> bool:
        if rt.get("npm") is None or rt.get("node") is None:
            return False
        node_dir = target / "node"
        node_dir.mkdir(parents=True, exist_ok=True)
        await self._check([str(rt["npm"]), "install", "--silent", "--no-audit", "--no-fund", "--prefix", str(node_dir),
                           *NPM_PACKAGES], node_dir, env, "npm install")
        return True

    def _write_ok(self, target: Path, node: bool) -> None:
        (target / "ok").write_text(json.dumps({"version": version(), "node": node}), encoding="utf-8")

    def _point_to(self, target: Path) -> None:
        tmp = self.root / "current.tmp"
        tmp.write_text(target.name, encoding="utf-8")
        os.replace(tmp, self.root / "current")

    async def ensure(self) -> bool:
        """Build the toolbox if it is missing or out of date; add the Node half once Node shows up.
        Returns True when something was built."""
        async with self._lock:
            target = self.root / f"v-{version()}"
            rt = self._runtime()
            env = self._env(rt)
            current = current_dir(self._paths)
            if current == target:
                try:
                    node = bool(json.loads((target / "ok").read_text(encoding="utf-8")).get("node"))
                except (OSError, ValueError):
                    node = False
                if node or rt.get("npm") is None or rt.get("node") is None:
                    return False
                self.building = True
                try:
                    built = await self._build_node(target, rt, env)
                    self._write_ok(target, built)
                    self.last_error = None
                except DocToolsError as exc:
                    self.last_error = str(exc)
                    raise
                finally:
                    self.building = False
                return True

            self.building = True
            try:
                if target.exists():
                    shutil.rmtree(target)
                target.mkdir(parents=True)
                await self._build_python(target, rt, env)
                node = await self._build_node(target, rt, env)
                self._write_ok(target, node)
                self._point_to(target)
                self.last_error = None
            except BaseException as exc:
                self.last_error = str(exc) if isinstance(exc, DocToolsError) else type(exc).__name__
                shutil.rmtree(target, ignore_errors=True)
                raise
            finally:
                self.building = False
            for old in self.root.glob("v-*"):
                if old != target:
                    shutil.rmtree(old, ignore_errors=True)
            log_event(log, "doctools.built", version=target.name, node=node)
            return True

    async def run_forever(self) -> None:
        while True:
            try:
                await self.ensure()
                delay = RECHECK_S
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                log_event(log, "doctools.build_failed", error_type=type(exc).__name__)
                delay = RETRY_S
            await asyncio.sleep(delay)
