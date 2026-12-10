"""把插件里的 MCP 配置译成阶段 5 能接的粘贴项。"""
from __future__ import annotations

import copy
import hashlib
import json
import re
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import parse_qsl, urlsplit

from megent.connectors.paste import PastedItem, default_which, parse_one

_VAR = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)(?::-([^}]*))?\}")
_EXACT = re.compile(r"^\$\{([A-Za-z_][A-Za-z0-9_]*)\}$")
_BEARER = re.compile(r"^Bearer \$\{([A-Za-z_][A-Za-z0-9_]*)\}$")
_ROOT = "${CLAUDE_PLUGIN_ROOT}"


@dataclass(frozen=True)
class VarSlot:
    name: str
    where: str
    header: str | None
    default: str | None
    required_now: bool


@dataclass
class McpPlan:
    orig_name: str
    title: str
    description: str
    item: PastedItem | None
    slots: list[VarSlot]
    uses_plugin_root: bool
    refused: str | None


def _fill(name: str, default: str | None, fills: Mapping[str, str]) -> str | None:
    if name in fills and fills[name] is not None:
        return fills[name]
    return default


def _replace_known(text: str, fills: Mapping[str, str]) -> tuple[str, list[tuple[str, str | None]]]:
    missing: list[tuple[str, str | None]] = []

    def repl(match: re.Match[str]) -> str:
        name, default = match.group(1), match.group(2)
        value = _fill(name, default, fills)
        if value is None:
            missing.append((name, default))
            return match.group(0)
        return value

    return _VAR.sub(repl, text), missing


def _slot_for(text: str, where: str, header: str | None, fills: Mapping[str, str]) -> tuple[str | None, list[VarSlot]]:
    """返回 (替换后的文本或 None 表示删掉这一项, 槽位)。"""
    replaced, missing = _replace_known(text, fills)
    if not missing:
        return replaced, []
    exact = _EXACT.fullmatch(text)
    bearer = _BEARER.fullmatch(text) if where == "header" else None
    if where == "env" and exact:
        return None, [VarSlot(exact.group(1), "env", None, None, False)]
    if where == "header" and (exact or bearer):
        name = (exact or bearer).group(1)
        return None, [VarSlot(name, "header", header, None, False)]
    return replaced, [VarSlot(name, where, header, default, True) for name, default in missing]


def translate_mcp(
    orig_name: str,
    cfg: dict,
    *,
    plugin_dir: Path,
    fills: Mapping[str, str],
    which: Callable[[str], str | None] = default_which,
) -> McpPlan:
    data = copy.deepcopy(cfg)
    title = str(data.pop("title", "") or orig_name)
    description = str(data.pop("description", "") or "")
    root = str(plugin_dir)
    used_root = False
    slots: list[VarSlot] = []

    def take(text: str, where: str, header: str | None = None) -> str | None:
        nonlocal used_root
        if _ROOT in text:
            used_root = True
            text = text.replace(_ROOT, root)
        new, found = _slot_for(text, where, header, fills)
        slots.extend(found)
        return new

    if isinstance(data.get("command"), str):
        data["command"] = take(data["command"], "arg") or data["command"]
    if isinstance(data.get("args"), list):
        kept = []
        for arg in data["args"]:
            if not isinstance(arg, str):
                kept.append(arg)
                continue
            new = take(arg, "arg")
            kept.append(arg if new is None else new)
        data["args"] = kept
    if isinstance(data.get("url"), str):
        data["url"] = take(data["url"], "url") or data["url"]
    env = data.get("env")
    if isinstance(env, dict):
        cleaned = {}
        for key, value in env.items():
            if not isinstance(value, str):
                cleaned[key] = value
                continue
            new = take(value, "env")
            if new is not None:
                cleaned[key] = new
        data["env"] = cleaned
    headers = data.get("headers")
    if isinstance(headers, dict):
        cleaned_h = {}
        for key, value in headers.items():
            if not isinstance(value, str):
                cleaned_h[key] = value
                continue
            new = take(value, "header", str(key))
            if new is not None:
                cleaned_h[key] = new
        data["headers"] = cleaned_h

    if any(slot.required_now for slot in slots):
        return McpPlan(orig_name, title, description, None, slots, used_root, None)

    try:
        item = parse_one(orig_name, data, which)
    except ValueError as exc:
        return McpPlan(orig_name, title, description, None, slots, used_root, "plugin.skip.mcp_bad:" + str(exc))
    if item.refused:
        return McpPlan(orig_name, title, description, None, slots, used_root, "plugin.skip.mcp_bad:" + item.refused[0])
    if used_root and missing_deps(plugin_dir, item.argv):
        return McpPlan(orig_name, title, description, None, slots, used_root, "plugin.skip.needs_deps")
    return McpPlan(orig_name, title, description, item, slots, used_root, None)


def _remote_identity(url: str) -> str:
    parts = urlsplit(url.strip())
    host = (parts.hostname or "").lower()
    path = (parts.path or "").rstrip("/")
    pairs = []
    for key, value in parse_qsl(parts.query, keep_blank_values=True):
        if "${secret:" in value:
            continue
        pairs.append((key, value))
    query = "&".join(f"{key}={value}" for key, value in sorted(pairs))
    return "remote:" + host + path + (("?" + query) if query else "")


def identity_of_item(plan: McpPlan) -> str | None:
    if plan.uses_plugin_root or plan.item is None:
        return None
    item = plan.item
    if item.kind == "remote" and item.url:
        return _remote_identity(item.url)
    if item.kind in ("npm", "pypi") and item.package:
        return f"{item.kind}:{item.package}"
    if item.kind == "command":
        return "command:" + json.dumps([arg for arg in item.argv if "${secret:" not in arg])
    return None


def identity_of_row(row: dict) -> str | None:
    if row.get("plugin_root"):
        return None
    source = row.get("source")
    if source == "remote" and row.get("url"):
        return _remote_identity(str(row["url"]))
    if source in ("npm", "pypi"):
        return f"{source}:{row.get('package') or ''}"
    if source == "command":
        argv = json.loads(row.get("argv") or "[]")
        return "command:" + json.dumps([arg for arg in argv if "${secret:" not in arg])
    return None


def config_key(plan: McpPlan, plugin_tree_sha: str | None) -> str:
    view = None
    if plan.item is not None:
        view = plan.item.view()
        view.pop("warnings", None)
    payload = {
        "view": view,
        "slots": [(slot.name, slot.where, slot.header) for slot in plan.slots],
        "tree": plugin_tree_sha,
    }
    raw = json.dumps(payload, sort_keys=True, ensure_ascii=False).encode()
    return hashlib.sha256(raw).hexdigest()


def _layer_needs_install(directory: Path) -> bool:
    package = directory / "package.json"
    if package.is_file():
        try:
            data = json.loads(package.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            data = {}
        deps = data.get("dependencies") if isinstance(data, dict) else None
        if isinstance(deps, dict) and deps and not (directory / "node_modules").is_dir():
            return True
    requirements = directory / "requirements.txt"
    if requirements.is_file():
        for line in requirements.read_text(encoding="utf-8").splitlines():
            text = line.strip()
            if text and not text.startswith("#"):
                return True
    pyproject = directory / "pyproject.toml"
    if pyproject.is_file():
        import tomllib
        try:
            parsed = tomllib.loads(pyproject.read_text(encoding="utf-8"))
        except (OSError, tomllib.TOMLDecodeError):
            parsed = {}
        deps = (parsed.get("project") or {}).get("dependencies") if isinstance(parsed, dict) else None
        if isinstance(deps, list) and deps:
            return True
    return False


def missing_deps(plugin_dir: Path, argv: list[str]) -> bool:
    root = plugin_dir.resolve()
    start: Path | None = None
    for arg in argv:
        path = Path(arg)
        if not path.is_file():
            continue
        resolved = path.resolve()
        try:
            resolved.relative_to(root)
        except ValueError:
            continue
        start = resolved
        break
    if start is None:
        return False
    current = start.parent
    while True:
        if _layer_needs_install(current):
            return True
        if current == root:
            return False
        if root not in current.parents:
            return False
        current = current.parent
