"""认插件格式，找出技能、命令、子 agent 和连接器，标出搬不过来的部分。"""
from __future__ import annotations

import json
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

from megent.skills.pack import PackError, check_meta, check_tree, split_frontmatter

_NAME_RE = re.compile(r"[^a-z0-9]+")


def normalize_name(raw: str) -> str:
    name = _NAME_RE.sub("-", (raw or "").lower()).strip("-")[:64].strip("-")
    return name or "plugin"


@dataclass(frozen=True)
class Skip:
    part: str
    why: str


@dataclass(frozen=True)
class PluginLayout:
    root: Path
    name: str
    version: str
    description: str
    author: str
    fmt: str
    skill_dirs: list[Path]
    commands: list[tuple[str, Path]]
    agents: list[tuple[str, Path]]
    claude_md: Path | None
    readme: str | None
    mcp: dict[str, dict]
    skipped: list[Skip]


def detect_kind(root: Path) -> Literal["skills", "plugin", "marketplace"]:
    if (root / ".claude-plugin" / "plugin.json").is_file() or (root / ".codex-plugin" / "plugin.json").is_file():
        return "plugin"
    if (root / ".claude-plugin" / "marketplace.json").is_file():
        return "marketplace"
    if (root / "skills").is_dir() or (root / ".mcp.json").is_file():
        return "plugin"
    return "skills"


def _load_object(path: Path) -> dict[str, Any] | None:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    return data if isinstance(data, dict) else None


def _inside(root: Path, rel: str) -> Path | None:
    candidate = (root / rel).resolve()
    try:
        candidate.relative_to(root.resolve())
    except ValueError:
        return None
    return candidate


def _author(value: Any) -> str:
    if isinstance(value, dict):
        return str(value.get("name") or "")
    if isinstance(value, str):
        return value
    return ""


def _front_name(path: Path) -> str | None:
    try:
        text = path.read_text(encoding="utf-8")
    except OSError:
        return None
    if not text.startswith("---"):
        return None
    try:
        meta, _ = split_frontmatter(text)
    except PackError:
        return None
    name = meta.get("name")
    return name if isinstance(name, str) and name.strip() else None


def _locations(root: Path, manifest: dict | None, field: str, default: str, skipped: list[Skip]) -> list[Path]:
    raw = None if manifest is None else manifest.get(field)
    if raw is None:
        path = root / default
        return [path] if path.exists() else []
    items = [raw] if isinstance(raw, str) else raw if isinstance(raw, list) else None
    if items is None:
        skipped.append(Skip(field, "plugin.skip.unknown_format"))
        return []
    out: list[Path] = []
    for item in items:
        if not isinstance(item, str):
            skipped.append(Skip(str(item), "plugin.skip.unknown_format"))
            continue
        path = _inside(root, item)
        if path is None or not path.exists():
            skipped.append(Skip(item, "plugin.skip.unknown_format"))
            continue
        out.append(path)
    return out


def _skill_dirs(root: Path, places: list[Path], skipped: list[Skip]) -> list[Path]:
    found: list[Path] = []

    def walk(cur: Path) -> None:
        if (cur / "SKILL.md").is_file():
            found.append(cur)
        if not cur.is_dir():
            return
        for child in sorted(cur.iterdir(), key=lambda p: p.name):
            if child.is_dir() and not child.is_symlink():
                walk(child)

    for place in places:
        if place.is_dir():
            walk(place)
    kept: list[Path] = []
    for skill_root in found:
        rel = skill_root.relative_to(root).as_posix()
        try:
            check_tree(skill_root)
            meta, _ = split_frontmatter((skill_root / "SKILL.md").read_text(encoding="utf-8"))
            check_meta(meta)
        except PackError as exc:
            text = str(exc)
            why = "plugin.skip.too_big" if ("太多" in text or "太大" in text or "超过" in text) else "plugin.skip.bad_skill:" + text
            skipped.append(Skip(rel, why))
            continue
        kept.append(skill_root)
    return kept


def _markdown(place: Path) -> list[tuple[str, Path]]:
    if place.is_file() and place.suffix == ".md":
        files = [place]
        base = place.parent
    elif place.is_dir():
        files = sorted(p for p in place.rglob("*.md") if p.is_file() and not p.is_symlink())
        base = place
    else:
        return []
    out: list[tuple[str, Path]] = []
    for path in files:
        rel = path.relative_to(base).as_posix()
        stem = rel[:-3] if rel.endswith(".md") else rel
        out.append((normalize_name(stem.replace("/", "-")), path))
    return out


def _mcp(root: Path, manifest: dict | None, skipped: list[Skip]) -> dict[str, dict]:
    raw = None if manifest is None else manifest.get("mcpServers")
    if isinstance(raw, dict):
        return {str(k): v for k, v in raw.items() if isinstance(v, dict)}
    if isinstance(raw, str):
        path = _inside(root, raw)
        data = _load_object(path) if path and path.is_file() else None
        if data is None:
            skipped.append(Skip(raw, "plugin.skip.mcp_bad:不是 JSON"))
            return {}
        servers = data.get("mcpServers")
        return servers if isinstance(servers, dict) else {}
    path = root / ".mcp.json"
    if not path.is_file():
        return {}
    data = _load_object(path)
    if data is None:
        skipped.append(Skip(".mcp.json", "plugin.skip.mcp_bad:不是 JSON"))
        return {}
    servers = data.get("mcpServers")
    return {str(k): v for k, v in servers.items() if isinstance(v, dict)} if isinstance(servers, dict) else {}


def _mentions_bin(mcp: dict[str, dict]) -> bool:
    for cfg in mcp.values():
        bits = [str(cfg.get("command") or "")]
        args = cfg.get("args")
        if isinstance(args, list):
            bits.extend(str(a) for a in args)
        if any("bin/" in bit for bit in bits):
            return True
    return False


def read_plugin(root: Path) -> PluginLayout:
    skipped: list[Skip] = []
    claude = root / ".claude-plugin" / "plugin.json"
    codex = root / ".codex-plugin" / "plugin.json"
    manifest = _load_object(claude) if claude.is_file() else None
    fmt = "claude"
    if manifest is None and claude.is_file():
        fmt = "bare"
    if manifest is None:
        manifest = _load_object(codex) if codex.is_file() else None
        fmt = "codex" if manifest is not None else "bare"
    raw_name = manifest.get("name") if manifest else root.name
    readme_path = root / "README.md"
    readme = readme_path.read_text(encoding="utf-8")[:4000] if readme_path.is_file() else None
    claude_md = root / "CLAUDE.md"
    mcp = _mcp(root, manifest, skipped)
    skill_dirs = _skill_dirs(root, _locations(root, manifest, "skills", "skills", skipped), skipped)
    commands: list[tuple[str, Path]] = []
    for place in _locations(root, manifest, "commands", "commands", skipped):
        commands.extend(_markdown(place))
    agents: list[tuple[str, Path]] = []
    for place in _locations(root, manifest, "agents", "agents", skipped):
        for fallback, path in _markdown(place):
            agents.append((_front_name(path) or fallback, path))
    hooks = root / "hooks" / "hooks.json"
    if hooks.is_file():
        data = _load_object(hooks)
        body = data.get("hooks") if isinstance(data, dict) else None
        if body != {}:
            skipped.append(Skip("hooks/hooks.json", "plugin.skip.hooks"))
    if (root / "bin").is_dir() and not _mentions_bin(mcp):
        skipped.append(Skip("bin/", "plugin.skip.bin"))
    for name in ("output-styles", "monitors"):
        if (root / name).exists():
            skipped.append(Skip(f"{name}/", "plugin.skip.ui"))
    for name in ("settings.json", ".lsp.json"):
        if (root / name).is_file():
            skipped.append(Skip(name, "plugin.skip.ui"))
    for path in sorted(root.glob("statusline*")):
        skipped.append(Skip(path.name, "plugin.skip.ui"))
    return PluginLayout(
        root=root,
        name=normalize_name(str(raw_name or "")),
        version=str(manifest.get("version") or "") if manifest else "",
        description=str(manifest.get("description") or "") if manifest else "",
        author=_author(manifest.get("author")) if manifest else "",
        fmt=fmt,
        skill_dirs=skill_dirs,
        commands=commands,
        agents=agents,
        claude_md=claude_md if claude_md.is_file() else None,
        readme=readme,
        mcp=mcp,
        skipped=skipped,
    )
