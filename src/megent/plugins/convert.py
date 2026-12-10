"""把插件里的命令、子 agent 和总说明写成技能包，并标出还指向 Claude 那边的句子。"""
from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path

import yaml

from megent.harness.limits import SKILL_DESCRIPTION_MAX
from megent.plugins.reader import PluginLayout, normalize_name
from megent.skills.pack import PackError, PackInfo, find_packs, split_frontmatter

COMMAND_PREAMBLE = "（说明：这原来是插件 {plugin} 里的一条 /{command} 命令。正文里的 $ARGUMENTS 或 $1、$2 指的是派活时用户说的话。）"
AGENT_PREAMBLE = "（说明：这原来是插件 {plugin} 里的一个子 agent 的说明。按里面的做法做事，但分身不会另开一个 agent，也不会自动按时间运行。）"
GUIDE_PREAMBLE = "（说明：这是插件 {plugin} 的总体说明，写给这个插件里的各个技能看的。）"
GUIDE_DESCRIPTION = "插件 {plugin} 的总体说明；用这个插件的其他技能前先读一下"

_DROP_KEYS = ("allowed-tools", "tools", "model")


@dataclass(frozen=True)
class Converted:
    key: str
    source: str
    pack: PackInfo
    dropped: list[str]


def _body_description(body: str, plugin: str, label: str) -> str:
    for line in body.splitlines():
        text = line.strip()
        if text and not text.startswith("#"):
            return text[:200]
    return f"插件 {plugin} 的 /{label}"


def _split(text: str) -> tuple[dict, str, list[str]]:
    try:
        meta, body = split_frontmatter(text)
    except PackError:
        return {}, text, []
    dropped = []
    for key in _DROP_KEYS:
        if key in meta:
            dropped.append(f"{key}: {meta[key]}")
    return meta, body, dropped


def _description(meta: dict, body: str, plugin: str, label: str) -> str:
    raw = meta.get("description")
    if isinstance(raw, str) and raw.strip():
        text = raw.strip()
    else:
        text = _body_description(body, plugin, label)
    return text[:SKILL_DESCRIPTION_MAX]


def _write_pack(out_dir: Path, key: str, name: str, description: str, plugin: str, body: str) -> PackInfo:
    folder = out_dir / key.replace(":", "-")
    folder.mkdir(parents=True, exist_ok=True)
    # 说明里常有冒号。直接拼进 YAML 会把后半句当成新的键，写成的技能包就读不回来。
    meta = yaml.safe_dump(
        {"name": name, "description": description, "metadata": {"from_plugin": plugin}},
        allow_unicode=True, sort_keys=False,
    ).rstrip()
    text = f"---\n{meta}\n---\n{body}"
    (folder / "SKILL.md").write_text(text, encoding="utf-8")
    return find_packs(folder)[0]


def _claim(used: set[str], name: str) -> str:
    base = name
    candidate = name
    n = 2
    while candidate.casefold() in used:
        candidate = normalize_name(f"{base}-{n}")
        n += 1
    used.add(candidate.casefold())
    return candidate


def convert_all(layout: PluginLayout, out_dir: Path) -> list[Converted]:
    plugin = layout.name
    out: list[Converted] = []
    used: set[str] = set()
    for skill_dir in layout.skill_dirs:
        pack = find_packs(skill_dir)[0]
        name = _claim(used, pack.name)
        if name != pack.name:
            pack = _write_pack(out_dir, f"skill-{skill_dir.name}", name, pack.description, plugin, pack.body)
        out.append(Converted(f"skill:{skill_dir.name}", "skill", pack, []))
    for command, path in layout.commands:
        meta, body, dropped = _split(path.read_text(encoding="utf-8"))
        name = _claim(used, normalize_name(f"{plugin}-{command}"))
        description = _description(meta, body, plugin, command)
        preamble = COMMAND_PREAMBLE.format(plugin=plugin, command=command)
        pack = _write_pack(out_dir, f"command:{command}", name, description, plugin, f"{preamble}\n\n{body}")
        out.append(Converted(f"command:{command}", "command", pack, dropped))
    for agent, path in layout.agents:
        meta, body, dropped = _split(path.read_text(encoding="utf-8"))
        label = normalize_name(agent)
        name = _claim(used, normalize_name(f"{plugin}-{label}"))
        description = _description(meta, body, plugin, label)
        preamble = AGENT_PREAMBLE.format(plugin=plugin)
        pack = _write_pack(out_dir, f"agent:{label}", name, description, plugin, f"{preamble}\n\n{body}")
        out.append(Converted(f"agent:{agent}", "agent", pack, dropped))
    if layout.claude_md is not None:
        text = layout.claude_md.read_text(encoding="utf-8")
        name = _claim(used, normalize_name(f"{plugin}-guide"))
        preamble = GUIDE_PREAMBLE.format(plugin=plugin)
        description = GUIDE_DESCRIPTION.format(plugin=plugin)
        pack = _write_pack(out_dir, "guide", name, description, plugin, f"{preamble}\n\n{text}")
        out.append(Converted("guide", "guide", pack, []))
    return out


def scan_mentions(text: str, *, own_mcp: dict[str, str]) -> list[dict[str, str]]:
    hits: list[dict[str, str]] = []
    for line in text.splitlines():
        mcp = re.search(r"mcp__([A-Za-z0-9_-]+)__", line)
        if mcp:
            original = mcp.group(1)
            final = own_mcp.get(original)
            if final is None:
                hits.append({"kind": "tool", "text": line[:200]})
            elif final != original:
                hits.append({"kind": "renamed", "text": line[:200], "note": f"在 MEgent 里叫 {final}"})
            continue
        if (
            "~/.claude/" in line
            or "${CLAUDE_PLUGIN_ROOT}" in line
            or "$CLAUDE_PLUGIN_ROOT" in line
            or re.search(r"\bCLAUDE_[A-Z_]+\b", line)
        ):
            hits.append({"kind": "path", "text": line[:200]})
    return hits
