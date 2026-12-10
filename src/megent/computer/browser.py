"""Isolated Chrome instances and explicit, ephemeral grants for already-open windows."""
from __future__ import annotations

import json
import os
import plistlib
import tempfile
import uuid
import secrets
import time
import asyncio
import subprocess

import psutil
from collections.abc import Callable
from pathlib import Path
from typing import Any

from megent.computer.api import ComputerApi, Window
from megent.computer.rules import BLOCKED_SCHEMES, FEISHU_HOST_SUFFIXES
from megent.paths import Paths

POLICY: dict[str, Any] = {
    "DeveloperToolsAvailability": 2,
    "URLBlocklist": (
        [f"{s}:*" for s in sorted(BLOCKED_SCHEMES)]
        + [f"*.{h}" for h in FEISHU_HOST_SUFFIXES]
        + list(FEISHU_HOST_SUFFIXES)
    ),
    "ExtensionInstallBlocklist": ["*"],
    "BrowserAddPersonEnabled": False,
    "BrowserGuestModeEnabled": False,
}


def _mkdir_0700(path: Path) -> None:
    path.mkdir(parents=True, exist_ok=True, mode=0o700)
    os.chmod(path, 0o700)


def _process_args(pid: int) -> tuple[str, list[str]] | None:
    try:
        proc = psutil.Process(pid)
        return proc.exe(), proc.cmdline()
    except (psutil.Error, OSError):
        return None


GOOGLE_TEAM_ID = "EQHXZ8M8AV"
_APPS = {"com.google.Chrome": "Google Chrome", "com.google.Chrome.beta": "Google Chrome Beta"}


def _google_signed(pid: int, bundle_id: str) -> bool:
    """The running process (checked by pid, not by file) carries Google's signature for this bundle id."""
    req = f'anchor apple generic and identifier "{bundle_id}" and certificate leaf[subject.OU] = "{GOOGLE_TEAM_ID}"'
    try:
        res = subprocess.run(["/usr/bin/codesign", "--verify", f"-R={req}", str(pid)],
                             capture_output=True, timeout=5, check=False)
    except (OSError, subprocess.SubprocessError):
        return False
    return res.returncode == 0


class BrowserInstances:
    def __init__(self, paths: Paths, settings: Any, api: ComputerApi, process_reader=_process_args,
                 signature_check: Callable[[int, str], bool] = _google_signed) -> None:
        self._paths = paths
        self._settings = settings
        self._api = api
        self._process_reader = process_reader
        self._signature_check = signature_check
        self._signed: dict[tuple[int, str], bool] = {}
        self._choices: dict[str, tuple[float, Window]] = {}
        self.selection_lock = asyncio.Lock()
        self._helper_instance: str | None = None

    def helper_connected(self, instance: str) -> None:
        # Picker snapshots belong to one helper; the saved grant names an OS window, not a helper.
        if self._helper_instance is not None and instance != self._helper_instance:
            self._choices.clear()
        self._helper_instance = instance

    @property
    def existing(self) -> bool:
        return self._settings.get("computer.browser_mode") == "existing"

    @staticmethod
    def _identity(window: Window):
        return window.id, window.pid, window.bundle_id, window.process_start

    def _real_browser(self, pid: int, exe: str, args: list[str]) -> bool:
        """Chrome started from /Applications. After an update Chrome runs from a temporary signed copy
        ("code_sign_clone"); that copy counts only if it was launched as the /Applications app and the
        running process carries Google's signature."""
        app = _APPS.get(self.bundle_id)
        if not app:
            return False
        trusted = f"/Applications/{app}.app/Contents/MacOS/{app}"
        if exe == trusted:
            return True
        if ".code_sign_clone/" not in exe or not exe.endswith(f"/Contents/MacOS/{app}") or args[:1] != [trusted]:
            return False
        key = (pid, exe)
        if key not in self._signed:
            self._signed[key] = self._signature_check(pid, self.bundle_id)
        return self._signed[key]

    def _trusted(self, window: Window) -> bool:
        identity = self._process_reader(window.pid)
        return bool(window.bundle_id == self.bundle_id and window.layer == "normal"
                    and window.process_start and identity
                    and self._real_browser(window.pid, identity[0], identity[1])
                    and not any(arg.startswith("--type=") for arg in identity[1]))

    async def window_choices(self) -> list[dict]:
        self.helper_connected((await self._api.ping()).instance)
        now = time.monotonic()
        # Each refresh replaces the picker snapshot; old choices cannot silently target a new window.
        self._choices.clear()
        result = []
        for window in await self._api.windows():
            if not self._trusted(window):
                continue
            key = "bw_" + secrets.token_hex(16)
            self._choices[key] = (now, window)
            result.append({"id": key, "title": window.title, "bundle_id": window.bundle_id})
        return result

    # ---- the one window every task may use (existing-browser mode) ----
    # Saved in settings so it survives restarts. It ends when the browser process that owns it is
    # gone; a window that is only minimized or on another desktop keeps its grant.

    @property
    def grant(self) -> dict | None:
        raw = self._settings.get("computer.shared_window")
        return raw if isinstance(raw, dict) else None

    @staticmethod
    def _grant_identity(grant: dict):
        return grant.get("id"), grant.get("pid"), grant.get("bundle_id"), grant.get("process_start")

    def share(self, choice: str, windows: list[Window]) -> Window:
        cached = self._choices.pop(choice, None)
        if not self.existing or cached is None or time.monotonic() - cached[0] >= 300:
            raise ValueError("computer.browser_selection_expired")
        chosen = next((w for w in windows if self._identity(w) == self._identity(cached[1]) and self._trusted(w)), None)
        if chosen is None:
            raise ValueError("computer.browser_selection_expired")
        self._settings.set("computer.shared_window", {
            "id": chosen.id, "pid": chosen.pid, "bundle_id": chosen.bundle_id,
            "process_start": chosen.process_start, "title": chosen.title[:500],
        })
        return chosen

    def shared_window(self, windows: list[Window]) -> Window | None:
        """The granted window if it is on screen now; None otherwise (also when nothing is granted)."""
        grant = self.grant
        if not self.existing or grant is None:
            return None
        if grant.get("bundle_id") != self.bundle_id:
            self.unshare()
            return None
        ident = self._grant_identity(grant)
        current = next((w for w in windows if self._identity(w) == ident and self._trusted(w)), None)
        if current is None and self._owner_gone(grant, windows):
            self.unshare()
        return current

    def shared_hidden(self, windows: list[Window]) -> bool:
        """A window is granted but not on the current desktop (minimized, other desktop, full screen)."""
        if self.shared_window(windows) is not None:
            return False
        return self.grant is not None   # shared_window() drops the grant when its browser has exited

    def _owner_gone(self, grant: dict, windows: list[Window]) -> bool:
        pid, start = grant.get("pid"), grant.get("process_start")
        if any(w.pid == pid and w.process_start == start for w in windows):
            return False            # that browser still shows other windows
        if not isinstance(pid, int) or self._process_reader(pid) is None:
            return True             # the browser process has exited
        # The pid is alive. If it still shows windows, they would carry its start time; another
        # start time on the same pid means the pid was reused by a new process.
        return any(w.pid == pid and w.process_start != start for w in windows)

    def unshare(self) -> None:
        if self._settings.get("computer.shared_window") is not None:
            self._settings.set("computer.shared_window", None)

    def clear_shared(self) -> None:
        self.unshare()
        self._choices.clear()

    @property
    def bundle_id(self) -> str:
        return str(self._settings.get("computer.browser"))

    def downloads_dir(self, drawer: str) -> Path:
        return self._paths.downloads_dir(drawer)

    def ensure_dirs(self) -> None:
        _mkdir_0700(self._paths.computer_dir)
        for drawer in ("work", "personal"):
            _mkdir_0700(self._paths.browser_dir(drawer))
            _mkdir_0700(self._paths.downloads_dir(drawer))

    def _prefs_path(self, drawer: str) -> Path:
        return self._paths.browser_dir(drawer) / "Default" / "Preferences"

    def write_prefs(self, drawer: str) -> bool:
        bdir = self._paths.browser_dir(drawer)
        if os.path.lexists(bdir / "SingletonLock"):
            return False
        prefs_path = self._prefs_path(drawer)
        _mkdir_0700(prefs_path.parent)
        data: dict[str, Any] = {}
        if prefs_path.is_file():
            try:
                loaded = json.loads(prefs_path.read_text(encoding="utf-8"))
                if isinstance(loaded, dict):
                    data = loaded
            except (OSError, json.JSONDecodeError):
                data = {}
        dl = data.get("download")
        if not isinstance(dl, dict):
            dl = {}
        dl["default_directory"] = str(self._paths.downloads_dir(drawer))
        dl["prompt_for_download"] = False
        data["download"] = dl
        prefs_path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
        return True

    def prefs_ok(self, drawer: str) -> bool:
        prefs_path = self._prefs_path(drawer)
        if not prefs_path.is_file():
            return False
        try:
            data = json.loads(prefs_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return False
        dl = data.get("download") if isinstance(data, dict) else None
        if not isinstance(dl, dict):
            return False
        return (
            dl.get("default_directory") == str(self._paths.downloads_dir(drawer))
            and dl.get("prompt_for_download") is False
        )

    def policy_commands(self) -> list[list[str]]:
        bundle = self.bundle_id
        identifier = f"com.megent.managed.{bundle}"
        def uid(name):
            return str(uuid.uuid5(uuid.NAMESPACE_DNS, name)).upper()
        profile = {
            "PayloadType": "Configuration", "PayloadVersion": 1,
            "PayloadIdentifier": identifier, "PayloadUUID": uid(identifier),
            "PayloadDisplayName": f"MEgent managed policies for {bundle}",
            "PayloadContent": [{
                "PayloadType": bundle, "PayloadVersion": 1,
                "PayloadIdentifier": identifier + ".policy", "PayloadUUID": uid(identifier + ".policy"),
                **POLICY,
            }],
        }
        self.ensure_dirs()
        path = self._paths.computer_dir / "browser-policy.mobileconfig"
        with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as f:
            plistlib.dump(profile, f)
        os.replace(f.name, path)
        return [["open", str(path)]]

    def policy_ok(self, read_policy: Callable[[str], dict[str, Any]]) -> list[str]:
        got = read_policy(self.bundle_id) or {}
        bad: list[str] = []
        for k, expected in POLICY.items():
            if k not in got:
                bad.append(k)
                continue
            val = got[k]
            if isinstance(expected, bool):
                if type(val) is not bool or val != expected:
                    bad.append(k)
            elif isinstance(expected, list):
                if not isinstance(val, list) or not all(item in val for item in expected):
                    bad.append(k)
            elif val != expected:
                bad.append(k)
        return bad

    def instance_pid(self, drawer: str, windows: list[Window]) -> int | None:
        if not _APPS.get(self.bundle_id):
            return None
        profile = f"--user-data-dir={self._paths.browser_dir(drawer)}"
        matches = set()
        for pid in {w.pid for w in windows if w.bundle_id == self.bundle_id}:
            identity = self._process_reader(pid)
            if identity is None:
                continue
            exe, args = identity
            profile_args = [arg for arg in args if arg.startswith("--user-data-dir")]
            if self._real_browser(pid, exe, args) and profile_args == [profile] and not any(arg.startswith("--type=") for arg in args):
                matches.add(pid)
        return next(iter(matches)) if len(matches) == 1 else None

    async def open(
        self, token: str, drawer: str, url: str | None, *, before_open: Callable[[], None] | None = None,
    ) -> int:
        wins = await self._api.windows()
        pid = self.instance_pid(drawer, wins)
        args = [f"--user-data-dir={self._paths.browser_dir(drawer)}"]
        if url:
            args.append(url)
        if before_open is not None:
            before_open()
        if pid is not None:
            await self._api.open_app(token, self.bundle_id, args, new_instance=True)
            return pid
        self.write_prefs(drawer)
        new_pid = await self._api.open_app(token, self.bundle_id, args, new_instance=True)
        return self.instance_pid(drawer, await self._api.windows()) or new_pid

    def profile_count(self, drawer: str) -> int:
        local_state = self._paths.browser_dir(drawer) / "Local State"
        if not local_state.is_file():
            return 0
        try:
            data = json.loads(local_state.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return 0
        cache = ((data.get("profile") or {}).get("info_cache")) if isinstance(data, dict) else None
        return len(cache) if isinstance(cache, dict) else 0
