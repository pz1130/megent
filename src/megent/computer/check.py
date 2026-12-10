"""电脑助手、权限、屏幕分辨率与浏览器管控设置的巡检（设计 §5.11）。"""
from __future__ import annotations

import io
import plistlib
import subprocess
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from PIL import Image

from megent.computer.api import ComputerApi, HelperError
from megent.computer.browser import POLICY, BrowserInstances
from megent.computer.downloads import DownloadLedger
from megent.harness.limits import COMPUTER_MIN_SCREEN_W

FEISHU_DESKTOP_BUNDLES: tuple[str, ...] = (
    "com.bytedance.lark",
    "com.electron.lark",
    "com.larksuite.larkApp",
)


PERM_KEYS: tuple[str, ...] = (
    "computer.perm_accessibility",
    "computer.perm_screen_recording",
    "computer.perm_input_monitoring",
)


@dataclass(frozen=True)
class Problem:
    what: str
    key: str


def _read_macos_policy(bundle_id: str) -> dict[str, Any]:
    try:
        from CoreFoundation import CFPreferencesAppValueIsForced, CFPreferencesCopyAppValue
        out = {}
        for key, expected in POLICY.items():
            if CFPreferencesAppValueIsForced(key, bundle_id):
                value = CFPreferencesCopyAppValue(key, bundle_id)
                if isinstance(expected, list) and not isinstance(value, str) and value is not None:
                    value = list(value)
                out[key] = value
        return out
    except Exception:
        return {}


def _installed_bundle_ids() -> set[str] | None:
    try:
        res = subprocess.run(
            ["mdfind", "kMDItemContentType == 'com.apple.application-bundle'"],
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if res.returncode != 0:
        return None
    out: set[str] = set()
    for line in res.stdout.splitlines():
        app = Path(line.strip())
        plist = app / "Contents" / "Info.plist"
        if not plist.is_file():
            continue
        try:
            info = plistlib.loads(plist.read_bytes())
        except Exception:
            continue
        bid = info.get("CFBundleIdentifier") if isinstance(info, dict) else None
        if isinstance(bid, str) and bid:
            out.add(bid)
    return out


class ComputerCheck:
    def __init__(
        self,
        settings: Any,
        api: ComputerApi,
        browser: BrowserInstances,
        downloads: DownloadLedger,
        installed_apps: Callable[[], set[str] | None] = _installed_bundle_ids,
        read_policy: Callable[[str], dict[str, Any]] = _read_macos_policy,
    ) -> None:
        self._settings = settings
        self._api = api
        self._browser = browser
        self._downloads = downloads
        self._installed_apps = installed_apps
        self._read_policy = read_policy

    async def permissions(self) -> dict[str, bool] | None:
        """三项权限现在的状态；助手没在运行时回 None。"""
        try:
            info = await self._api.ping()
        except HelperError:
            return None
        return {
            "accessibility": bool(info.accessibility),
            "screen_recording": bool(info.screen_recording),
            "input_monitoring": info.input_monitoring is True,
        }

    async def request_permissions(self) -> bool:
        """请助手向系统申请权限；旧版助手不认这个命令时回 False。"""
        try:
            await self._api.request_permissions()
        except HelperError:
            return False
        return True

    async def quick(self) -> list[Problem]:
        """每次拿占用前检查：助手存活、三项权限、屏幕宽度、当前浏览器管控策略。"""
        try:
            info = await self._api.ping()
        except HelperError:
            return [Problem("电脑助手没在运行", "computer.helper_down")]

        problems: list[Problem] = []
        if info.version != "ocu-native-2":
            problems.append(Problem("电脑助手需要支持绑定目标的版本", "computer.helper_version"))
        if not info.accessibility:
            problems.append(Problem("缺少“辅助功能”权限", "computer.perm_accessibility"))
        if not info.screen_recording:
            problems.append(Problem("缺少“屏幕录制”权限", "computer.perm_screen_recording"))
        if not info.input_monitoring:
            problems.append(Problem("缺少“输入监控”权限", "computer.perm_input_monitoring"))
        if info.screen_w < COMPUTER_MIN_SCREEN_W:
            problems.append(
                Problem(
                    f"屏幕宽度 {info.screen_w} 低于 {COMPUTER_MIN_SCREEN_W}（请检查显示器或假插头）",
                    "computer.screen_too_small",
                )
            )
        bad_policy = [] if self._browser.existing else self._browser.policy_ok(self._read_policy)
        if bad_policy:
            problems.append(
                Problem(
                    f"浏览器管控设置未生效（缺：{', '.join(bad_policy)}）",
                    "computer.policy_missing",
                )
            )
        return problems

    async def full(self) -> list[Problem]:
        """完整巡检：quick + 非全黑截屏 + 浏览器下载目录与配置文件数 + 未安装飞书电脑版。"""
        problems = await self.quick()
        if any(p.key == "computer.helper_down" for p in problems):
            return problems

        try:
            wins = await self._api.windows()
            owned = {self._browser.instance_pid(d, wins) for d in ("work", "personal")} if not self._browser.existing else set()
            target = next(
                (w for w in wins if w.layer == "normal" and w.pid in owned and w.bundle_id == self._browser.bundle_id),
                None,
            )
            if self._browser.existing:
                target = self._browser.shared_window(wins)
            if target is None and not self._browser.existing:
                problems.append(Problem("没有可验证的抽屉浏览器窗口", "computer.capture_unavailable"))
            elif target is not None:
                shot = await self._api.capture([target.id], expected_windows=[target])
                im = Image.open(io.BytesIO(shot.png)).convert("RGB")
                if all(hi == 0 for _, hi in im.getextrema()):
                    problems.append(Problem("截屏画面全黑，请检查屏幕录制权限或显示器", "computer.black_screen"))
        except (HelperError, OSError, ValueError):
            problems.append(Problem("无法验证抽屉浏览器截屏", "computer.capture_unavailable"))

        for drawer in (() if self._browser.existing else ("work", "personal")):
            if not self._browser.prefs_ok(drawer):
                problems.append(Problem(f"{drawer} 浏览器下载位置未配置好", "computer.browser_prefs"))
            if self._browser.profile_count(drawer) > 1:
                problems.append(Problem(f"{drawer} 浏览器存在多个配置文件", "computer.browser_profiles"))

        if self._browser.existing:
            return problems
        installed = self._installed_apps()
        if installed is None:
            problems.append(Problem("无法检查已安装的应用", "computer.app_inventory_unavailable"))
        elif any(b in installed for b in FEISHU_DESKTOP_BUNDLES):
            problems.append(Problem("本机安装了飞书电脑版，请卸载后再开启 agent 的电脑", "computer.feishu_installed"))

        return problems
