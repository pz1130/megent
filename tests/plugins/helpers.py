import io
import json
import zipfile
from pathlib import Path


def make_tree(root: Path, files: dict[str, str]) -> Path:
    for rel, text in files.items():
        p = root / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text, encoding="utf-8")
    return root


def zip_bytes(files: dict[str, str]) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        for name, text in files.items():
            zf.writestr(name, text)
    return buf.getvalue()


SKILL = "---\nname: {name}\ndescription: {desc}\n---\n# 步骤\n照做。\n"

LEGAL = {
    ".claude-plugin/plugin.json": json.dumps(
        {"name": "Commercial Legal", "version": "1.0.2", "description": "审合同", "author": {"name": "Anthropic"}}
    ),
    "skills/nda-review/SKILL.md": SKILL.format(name="nda-review", desc="审 NDA"),
    "commands/review.md": "---\ndescription: 审一份合同\nallowed-tools: Read, Bash\n---\n审 $ARGUMENTS 这份合同。\n",
    "agents/renewal-watcher.md": "---\nname: renewal-watcher\ndescription: 每周看续约\ntools: [\"Read\", \"mcp__slack__send\"]\nmodel: sonnet\n---\n每周一检查续约，发到 Slack。读 ~/.claude/plugins/config/x.md。\n",
    "CLAUDE.md": "所有技能先读配置。\n",
    "README.md": "# Commercial Legal\n",
    "hooks/hooks.json": json.dumps({"hooks": {"PreToolUse": [{"matcher": "*", "hooks": [{"type": "command", "command": "x"}]}]}}),
    ".mcp.json": json.dumps({"mcpServers": {
        "Slack": {"type": "http", "url": "https://mcp.slack.com/mcp", "title": "Slack", "description": "发消息"},
        "Notes": {"command": "node", "args": ["${CLAUDE_PLUGIN_ROOT}/server/index.js"], "env": {"NOTES_KEY": "${NOTES_KEY}"}},
    }}),
    "server/index.js": "console.log('x')\n",
}
