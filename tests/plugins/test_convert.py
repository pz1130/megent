from megent.plugins.convert import convert_all, scan_mentions
from megent.plugins.reader import read_plugin
from megent.skills.pack import find_packs
from tests.plugins.helpers import LEGAL, make_tree


def test_converts_command_agent_guide(tmp_path):
    lay = read_plugin(make_tree(tmp_path / "p", LEGAL))
    out = {c.key: c for c in convert_all(lay, tmp_path / "out")}
    assert set(out) == {"skill:nda-review", "command:review", "agent:renewal-watcher", "guide"}
    cmd = out["command:review"]
    assert cmd.pack.name == "commercial-legal-review" and cmd.pack.description == "审一份合同"
    assert cmd.pack.body.startswith("（说明：这原来是插件 commercial-legal 里的一条 /review 命令。")
    assert "审 $ARGUMENTS 这份合同。" in cmd.pack.body
    assert cmd.dropped == ["allowed-tools: Read, Bash"]
    agent = out["agent:renewal-watcher"]
    assert agent.pack.name == "commercial-legal-renewal-watcher"
    assert sorted(agent.dropped) == ["model: sonnet", "tools: ['Read', 'mcp__slack__send']"]
    guide = out["guide"]
    assert guide.pack.name == "commercial-legal-guide"
    assert guide.pack.description == "插件 commercial-legal 的总体说明；用这个插件的其他技能前先读一下"
    for c in out.values():
        assert find_packs(c.pack.root)[0].name == c.pack.name


def test_command_without_or_with_broken_frontmatter(tmp_path):
    files = {".claude-plugin/plugin.json": "{\"name\": \"x\"}",
             "commands/a.md": "# 标题\n\n第一句话。\n第二句。\n",
             "commands/b.md": "---\n: : bad\n---\n正文。\n"}
    out = {c.key: c for c in convert_all(read_plugin(make_tree(tmp_path / "p", files)), tmp_path / "o")}
    assert out["command:a"].pack.description == "第一句话。"
    assert out["command:b"].pack.description in ("正文。", "---")
    assert "正文。" in out["command:b"].pack.body


def test_guide_and_command_guide_get_different_names(tmp_path):
    files = {
        ".claude-plugin/plugin.json": "{\"name\": \"x\"}",
        "commands/guide.md": "---\ndescription: 一条命令\n---\n正文。\n",
        "CLAUDE.md": "总说明。\n",
    }
    names = [c.pack.name for c in convert_all(read_plugin(make_tree(tmp_path / "p", files)), tmp_path / "o")]
    assert len(names) == 2 and len(set(names)) == 2
    assert "x-guide" in names


def test_description_with_colon_round_trips(tmp_path):
    files = {
        ".claude-plugin/plugin.json": "{\"name\": \"x\"}",
        "agents/deal.md": "---\ndescription: 'Trigger phrases: \"deal debrief\"'\n---\n正文。\n",
    }
    out = convert_all(read_plugin(make_tree(tmp_path / "p", files)), tmp_path / "o")
    assert "deal debrief" in out[0].pack.description
    assert find_packs(out[0].pack.root)[0].description == out[0].pack.description


def test_scan_mentions():
    text = "读 ~/.claude/x.md\n调 mcp__Slack__send\n调 mcp__Notes__get\n用 $CLAUDE_PLUGIN_ROOT/a\n普通一行"
    hits = scan_mentions(text, own_mcp={"Slack": "Slack", "Notes": "x-Notes"})
    assert [h["kind"] for h in hits] == ["path", "renamed", "path"]
    assert hits[1]["note"] == "在 MEgent 里叫 x-Notes"
