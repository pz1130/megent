"""授权窗口过滤、每个输入动作的事前判定与截图块比对（设计 §5.3、§5.6、§5.8）。"""
from __future__ import annotations

import io
from dataclasses import dataclass, field
from typing import Any

from PIL import Image, ImageChops

from megent.computer.api import Element, Panel, Window
from megent.computer.rules import (
    BROWSER_BUNDLES,
    BROWSER_KEYS,
    CLIPBOARD_KEYS,
    DEV_KEYS,
    ENTER_KEYS,
    FIELD_KEYS,
    NAV_KEYS,
    NEVER_APPS,
    SYSTEM_KEYS,
    TYPE_PREFIXES,
    address_bar_status,
    classify_label,
    norm_combo,
    url_blocked,
)
from megent.i18n import t
from megent.harness.limits import (
    COMPUTER_ACT_BLOCK_CHANGED,
    COMPUTER_ACT_BLOCK_PX,
    COMPUTER_CROP_LEVEL,
    COMPUTER_CROP_MAX_DIFF,
)

_DRAG_ROLES = frozenset({"textfield", "textarea", "searchfield", "slider"})


@dataclass(frozen=True)
class Scope:
    """这个任务当前能看见和操作的软件范围。"""
    drawer: str
    browser_bundle: str
    browser_pid: int | None
    apps: dict[str, frozenset[str]]
    browser_window: Window | None = None
    restrict_browser_window: bool = False


@dataclass(frozen=True)
class Verdict:
    kind: str                       # "do" | "prepare" | "refuse"
    key: str = ""
    params: dict[str, Any] = field(default_factory=dict)
    severe: bool = False


@dataclass(frozen=True)
class ActContext:
    windows: list[Window]
    scope: Scope
    target: Element | None
    target2: Element | None
    focus: Element | None
    url: str | None
    panel: Panel | None
    browser_urls: tuple[tuple[Window, str], ...] = ()


def app_status(bundle_id: str, pid: int, scope: Scope) -> str:
    """返回 'never' | 'ok' | 'not_allowed'；浏览器只认本抽屉的实例进程。"""
    if bundle_id in NEVER_APPS:
        return "never"
    if bundle_id in BROWSER_BUNDLES:
        if bundle_id == scope.browser_bundle and scope.browser_pid is not None and pid == scope.browser_pid:
            return "ok"
        return "not_allowed"
    if scope.drawer in scope.apps.get(bundle_id, frozenset()):
        return "ok"
    return "not_allowed"


def authorized(windows: list[Window], scope: Scope) -> list[Window]:
    """筛出授权窗口：授权进程的 normal/popup、归属它的 panel、以及前台是它时的 menubar。"""
    def selected(w):
        if not scope.restrict_browser_window or w.bundle_id not in BROWSER_BUNDLES:
            return True
        target = scope.browser_window
        return bool(target and w.layer == "normal" and
                    (w.id, w.pid, w.bundle_id, w.process_start) ==
                    (target.id, target.pid, target.bundle_id, target.process_start))

    ok_ids = {
        w.id for w in windows
        if w.layer in ("normal", "popup") and app_status(w.bundle_id, w.pid, scope) == "ok" and selected(w)
    }
    fg_candidates = [w for w in windows if w.layer in ("normal", "popup")]
    fg = min(fg_candidates, key=lambda w: w.z) if fg_candidates else None
    fg_ok_pid = fg.pid if fg is not None and fg.id in ok_ids else None

    out: list[Window] = []
    for w in windows:
        if w.id in ok_ids:
            out.append(w)
        elif w.layer == "panel" and w.owner in ok_ids:
            out.append(w)
        elif (w.layer == "menubar" and fg_ok_pid is not None and w.pid == fg_ok_pid
              and not (scope.restrict_browser_window and w.bundle_id in BROWSER_BUNDLES)):
            out.append(w)
    return out


def top_window_at(windows: list[Window], x: int, y: int) -> Window | None:
    """返回覆盖 (x, y) 且 z 最小（最靠前）的窗口。"""
    hits = [w for w in windows if w.x <= x < w.x + w.w and w.y <= y < w.y + w.h]
    return min(hits, key=lambda w: w.z) if hits else None


def _refuse_covered(top: Window | None, scope: Scope) -> Verdict:
    if top is not None and app_status(top.bundle_id, top.pid, scope) == "never":
        return Verdict("refuse", "computer.app_never", {"app": top.bundle_id}, severe=True)
    severe = top is not None and top.bundle_id in BROWSER_BUNDLES
    return Verdict("refuse", "computer.covered", severe=severe)


def _judge_click(act_name: str, action: dict[str, Any], ctx: ActContext, auth_ids: set[int]) -> Verdict:
    top = top_window_at(ctx.windows, int(action["x"]), int(action["y"]))
    if top is None or top.id not in auth_ids:
        return _refuse_covered(top, ctx.scope)
    if act_name == "right_click":
        return Verdict("do")
    if ctx.target is None or not ctx.target.label.strip():
        return Verdict("prepare", params={"why": t("computer.prepare_reason.unreadable_target")})
    cls = classify_label(ctx.target.label)
    if cls == "payment":
        return Verdict("refuse", "computer.payment_blocked")
    if cls == "outward":
        return Verdict("prepare", params={"why": ctx.target.label.strip()})
    if ctx.target.default_button:
        return Verdict("prepare", params={"why": t("computer.prepare_reason.default_button")})
    return Verdict("do")


def _judge_type(action: dict[str, Any], ctx: ActContext, auth_ids: set[int]) -> Verdict:
    if ctx.focus is None or not ctx.focus.editable or ctx.focus.window_id not in auth_ids:
        return Verdict("refuse", "computer.type_not_field")
    text = str(action.get("text") or "")
    if "\n" in text or "\r" in text:
        return Verdict("refuse", "computer.type_newline")
    if ctx.focus.address_bar:
        low = text.lstrip().lower()
        for prefix in TYPE_PREFIXES:
            if low.startswith(prefix):
                return Verdict("refuse", "computer.type_prefix", {"prefix": prefix}, severe=True)
    return Verdict("do")


def _judge_key(action: dict[str, Any], ctx: ActContext, auth_ids: set[int]) -> Verdict:
    combo = norm_combo(str(action.get("keys") or ""))
    if combo in DEV_KEYS:
        return Verdict("refuse", "computer.key_refused", {"keys": combo}, severe=True)
    if combo in SYSTEM_KEYS or combo in CLIPBOARD_KEYS:
        return Verdict("refuse", "computer.key_refused", {"keys": combo})
    if combo == "esc" and ctx.panel is not None and (
        ctx.panel.window_id in auth_ids or ctx.panel.owner in auth_ids
    ):
        return Verdict("do")
    if ctx.focus is None or ctx.focus.window_id not in auth_ids:
        return Verdict("refuse", "computer.not_focused")
    if combo in NAV_KEYS:
        return Verdict("do")
    if combo in FIELD_KEYS:
        if ctx.focus.editable:
            return Verdict("do")
        if combo == "space":
            return Verdict("prepare", params={"why": t("computer.prepare_reason.space")})
        if combo in ("delete", "forwarddelete"):
            return Verdict("prepare", params={"why": t("computer.prepare_reason.delete")})
        return Verdict("refuse", "computer.key_refused", {"keys": combo})
    if combo in BROWSER_KEYS:
        win = next((w for w in ctx.windows if w.id == ctx.focus.window_id), None)
        if win is not None and win.bundle_id in BROWSER_BUNDLES:
            return Verdict("do")
        return Verdict("prepare", params={"why": t("computer.prepare_reason.browser_shortcut")})
    if combo.rsplit("+", 1)[-1] in ENTER_KEYS:
        if ctx.focus.address_bar:
            status = address_bar_status(ctx.focus.value)
            if status == "blocked":
                return Verdict("refuse", "computer.url_blocked", {"url": ctx.focus.value}, severe=True)
            if status != "ok":
                return Verdict("refuse", "computer.address_ambiguous")
            if combo in ENTER_KEYS:
                return Verdict("do")
        elif combo in ENTER_KEYS and ctx.focus.role == "searchfield":
            return Verdict("do")
        return Verdict("prepare", params={"why": t("computer.prepare_reason.enter")})
    return Verdict("prepare", params={"why": t("computer.prepare_reason.shortcut")})


def _judge_drag(action: dict[str, Any], ctx: ActContext, auth_ids: set[int]) -> Verdict:
    top1 = top_window_at(ctx.windows, int(action["x"]), int(action["y"]))
    top2 = top_window_at(ctx.windows, int(action["x2"]), int(action["y2"]))
    if top1 is None or top1.id not in auth_ids or top2 is None or top2.id not in auth_ids:
        return Verdict("refuse", "computer.drag_out")
    if (
        top1.id == top2.id
        and ctx.target is not None
        and ctx.target2 is not None
        and ctx.target.role in _DRAG_ROLES
        and ctx.target2.role in _DRAG_ROLES
    ):
        return Verdict("do")
    return Verdict("prepare", params={"why": t("computer.prepare_reason.drag")})


def judge_act(action: dict[str, Any], ctx: ActContext) -> Verdict:
    """对单个屏幕输入动作做事前判定：do / prepare / refuse。"""
    if ctx.url is not None and url_blocked(ctx.url):
        return Verdict("refuse", "computer.url_blocked", {"url": ctx.url}, severe=True)

    act_name = str(action.get("action") or "")
    if ctx.panel is not None:
        is_esc = act_name == "key" and norm_combo(str(action.get("keys") or "")) == "esc"
        if act_name not in ("wait", "move") and not is_esc:
            return Verdict("refuse", "computer.panel_use_tool")

    auth_ids = {w.id for w in authorized(ctx.windows, ctx.scope)}

    if act_name in ("scroll", "move", "wait"):
        if act_name in ("scroll", "move") and "x" in action and "y" in action:
            top = top_window_at(ctx.windows, int(action["x"]), int(action["y"]))
            if top is None or top.id not in auth_ids:
                return Verdict("refuse", "computer.covered")
        return Verdict("do")
    if act_name in ("click", "double_click", "right_click"):
        return _judge_click(act_name, action, ctx, auth_ids)
    if act_name == "type":
        return _judge_type(action, ctx, auth_ids)
    if act_name == "key":
        return _judge_key(action, ctx, auth_ids)
    if act_name == "drag":
        return _judge_drag(action, ctx, auth_ids)
    return Verdict("refuse", "computer.needs_prepare", {"why": act_name})


def judge_open(bundle_id: str | None, url: str | None, scope: Scope) -> Verdict:
    """ComputerOpenApp 的事前判定。"""
    if url is not None and url_blocked(url):
        return Verdict("refuse", "computer.url_blocked", {"url": url}, severe=True)
    if bundle_id is not None:
        if bundle_id in NEVER_APPS:
            return Verdict("refuse", "computer.app_never", {"app": bundle_id}, severe=True)
        if bundle_id in BROWSER_BUNDLES:
            if bundle_id != scope.browser_bundle:
                return Verdict("refuse", "computer.app_not_allowed", {"app": bundle_id})
        elif scope.drawer not in scope.apps.get(bundle_id, frozenset()):
            return Verdict("refuse", "computer.app_not_allowed", {"app": bundle_id})
    return Verdict("do")


def _max_channel_diff(a_png: bytes, b_png: bytes) -> tuple[Image.Image, int, int] | None:
    im_a = Image.open(io.BytesIO(a_png)).convert("RGB")
    im_b = Image.open(io.BytesIO(b_png)).convert("RGB")
    if im_a.size != im_b.size:
        return None
    diff = ImageChops.difference(im_a, im_b)
    return diff, im_a.width, im_a.height


def blocks_changed(
    a_png: bytes,
    b_png: bytes,
    mask: list[tuple[int, int, int, int]],
    block: int = COMPUTER_ACT_BLOCK_PX,
    level: int = COMPUTER_CROP_LEVEL,
    changed: int = COMPUTER_ACT_BLOCK_CHANGED,
) -> bool:
    """按 block×block 小格比对两张图；跳过 mask 矩形（x, y, w, h）；任何一格超阈值即 True。"""
    res = _max_channel_diff(a_png, b_png)
    if res is None:
        return True
    diff, w, h = res
    for mx, my, mw, mh in mask:
        if mw <= 0 or mh <= 0:
            continue
        x0 = max(0, int(mx))
        y0 = max(0, int(my))
        x1 = min(w, int(mx + mw))
        y1 = min(h, int(my + mh))
        if x1 > x0 and y1 > y0:
            diff.paste((0, 0, 0), (x0, y0, x1, y1))

    if all(hi <= level for _, hi in diff.getextrema()):
        return False

    r, g, b = diff.split()
    mono = ImageChops.lighter(ImageChops.lighter(r, g), b)
    binary = mono.point(lambda v: 1 if v > level else 0)
    bbox = binary.getbbox()
    if bbox is None:
        return False

    raw = binary.tobytes()
    bx_start = (bbox[0] // block) * block
    by_start = (bbox[1] // block) * block
    for by in range(by_start, bbox[3], block):
        y_end = min(h, by + block)
        for bx in range(bx_start, bbox[2], block):
            x_end = min(w, bx + block)
            count = 0
            for y in range(by, y_end):
                row_off = y * w
                count += sum(raw[row_off + bx : row_off + x_end])
                if count > changed:
                    return True
    return False


def crop_similar(
    a_png: bytes,
    b_png: bytes,
    level: int = COMPUTER_CROP_LEVEL,
    max_diff: float = COMPUTER_CROP_MAX_DIFF,
) -> bool:
    """两块图尺寸相同且逐像素最大通道差 > level 的比例 <= max_diff。"""
    res = _max_channel_diff(a_png, b_png)
    if res is None:
        return False
    diff, w, h = res
    total = w * h
    if total == 0:
        return True
    r, g, b = diff.split()
    mono = ImageChops.lighter(ImageChops.lighter(r, g), b)
    hist = mono.histogram()
    diff_pixels = sum(hist[level + 1 :])
    return (diff_pixels / total) <= max_diff
