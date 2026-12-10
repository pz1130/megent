"""写死不许碰的软件、被封的网址与协议、按键白名单与分类词表（设计 §5.3、§5.4、§5.6）。"""
from __future__ import annotations

from urllib.parse import unquote, urlsplit

from megent.connectors.tiers import (
    FORCED_THREE_EN,
    FORCED_THREE_ZH,
    PAYMENT_EN,
    PAYMENT_ZH,
    has_word,
)

NEVER_APPS: frozenset[str] = frozenset({
    "com.apple.Terminal", "com.googlecode.iterm2", "dev.warp.Warp-Stable", "net.kovidgoyal.kitty",
    "com.mitchellh.ghostty", "io.alacritty",
    "com.apple.ScriptEditor2", "com.apple.Automator", "com.apple.shortcuts",
    "com.apple.dt.Xcode", "com.microsoft.VSCode", "com.todesktop.230313mzl4w4u92",   # Cursor
    "com.jetbrains.pycharm", "com.jetbrains.intellij", "com.sublimetext.4",
    "com.apple.systempreferences", "com.apple.Settings", "com.apple.keychainaccess",
    "com.apple.ActivityMonitor", "com.apple.ScreenSharing", "com.apple.finder",
    "com.megent.client", "com.megent.computer",
    "com.bytedance.lark", "com.electron.lark", "com.larksuite.larkApp",           # 飞书/Lark 电脑版
})

FEISHU_HOST_SUFFIXES: tuple[str, ...] = ("feishu.cn", "feishu.net", "larksuite.com", "larkoffice.com", "feishucdn.com")

BLOCKED_SCHEMES: frozenset[str] = frozenset({
    "chrome", "devtools", "chrome-extension", "view-source", "file", "javascript", "shortcuts",
    "x-apple.systempreferences", "ssh", "vnc", "lark", "feishu", "applescript", "terminal", "x-man-page",
})

TYPE_PREFIXES: tuple[str, ...] = ("javascript:", "chrome:", "devtools:", "file:", "view-source:", "chrome-extension:")

DEV_KEYS: frozenset[str] = frozenset({"cmd+alt+i", "cmd+alt+j", "cmd+alt+c", "cmd+alt+u", "f12", "cmd+,"})
SYSTEM_KEYS: frozenset[str] = frozenset({"cmd+shift+q", "cmd+alt+shift+q", "cmd+ctrl+q", "cmd+alt+esc"})
CLIPBOARD_KEYS: frozenset[str] = frozenset({"cmd+c", "cmd+x", "cmd+v", "cmd+shift+v", "cmd+alt+shift+v"})
NAV_KEYS: frozenset[str] = frozenset({
    "tab", "shift+tab", "up", "down", "left", "right", "home", "end", "pageup", "pagedown", "esc",
})
FIELD_KEYS: frozenset[str] = frozenset({"cmd+a", "cmd+z", "delete", "forwarddelete", "space"})
BROWSER_KEYS: frozenset[str] = frozenset({"cmd+f", "cmd+l", "cmd+t", "cmd+w", "cmd+[", "cmd+]"})
ENTER_KEYS: frozenset[str] = frozenset({"return", "enter", "kp_enter"})

OUTWARD_EXTRA_EN: frozenset[str] = frozenset({
    "submit", "send", "post", "publish", "confirm", "save", "apply",
    "approve", "sign", "upload", "share", "invite", "unsubscribe",
})
OUTWARD_EXTRA_ZH: tuple[str, ...] = (
    "提交", "发送", "发布", "确认", "保存", "应用", "批准", "签署", "上传",
    "分享", "邀请", "退订",
)
PAYMENT_EXTRA_EN: frozenset[str] = frozenset({"checkout"})
PAYMENT_EXTRA_ZH: tuple[str, ...] = ("结账",)
BROWSER_BUNDLES: frozenset[str] = frozenset({"com.google.Chrome", "com.google.Chrome.beta"})

_MOD_ORDER = ("cmd", "ctrl", "alt", "shift")
_KEY_ALIASES: dict[str, str] = {
    "command": "cmd",
    "super": "cmd",
    "meta": "cmd",
    "⌘": "cmd",
    "option": "alt",
    "opt": "alt",
    "⌥": "alt",
    "control": "ctrl",
    "⌃": "ctrl",
    "⇧": "shift",
    "escape": "esc",
    "backspace": "delete",
}


def norm_combo(combo: str) -> str:
    """规范化按键组合写法：小写、去空格、统一修饰键别名并按 cmd/ctrl/alt/shift 排序。"""
    parts = [p.strip().lower() for p in combo.split("+") if p.strip()]
    mapped = [_KEY_ALIASES.get(p, p) for p in parts]
    mods = [m for m in _MOD_ORDER if m in mapped]
    keys = [k for k in mapped if k not in _MOD_ORDER]
    return "+".join(mods + keys)


def url_blocked(url: str) -> bool:
    """协议在 BLOCKED_SCHEMES 或主机名属于飞书/Lark 域名则封禁。"""
    if not url:
        return False
    parsed = urlsplit(url.strip().replace("\\", "/"))
    scheme = parsed.scheme.lower()
    if scheme in BLOCKED_SCHEMES:
        return True
    host = unquote(parsed.hostname or "").rstrip(".").lower()
    if host and ":" not in host:
        host = host.encode("idna").decode("ascii").rstrip(".")
    if host and any(host == suffix or host.endswith("." + suffix) for suffix in FEISHU_HOST_SUFFIXES):
        return True
    return False


def address_bar_status(value: str) -> str:
    """Recognize blocked hosts before treating an omnibox value as ambiguous."""
    value = value.strip()
    # Chrome accepts backslashes as URL separators for web navigation.
    candidate = value.replace("\\", "/")
    try:
        if url_blocked(candidate):
            return "blocked"
        parsed = urlsplit(candidate)
        # Schemes and host:port spellings overlap in urlsplit.
        bare_host = urlsplit("//" + candidate.lstrip("/")).hostname
        if bare_host and url_blocked("//" + bare_host):
            return "blocked"
        # Typed URLs must have a literal absolute web scheme and a valid hostname.
        if (value == candidate and parsed.scheme in {"http", "https"} and parsed.hostname
                and not parsed.username and "%" not in parsed.netloc
                and not any(ch.isspace() or ord(ch) < 32 for ch in value)):
            return "ok"
    except (ValueError, UnicodeError):
        pass
    return "ambiguous"


def classify_label(label: str) -> str:
    """按付款 > 对外动作 > 普通放行分类按钮或元素文字。"""
    if has_word(label, PAYMENT_EN | PAYMENT_EXTRA_EN, PAYMENT_ZH + PAYMENT_EXTRA_ZH):
        return "payment"
    if has_word(label, FORCED_THREE_EN | OUTWARD_EXTRA_EN, FORCED_THREE_ZH + OUTWARD_EXTRA_ZH):
        return "outward"
    return "ok"
