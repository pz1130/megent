import json

from megent.plugins.reader import normalize_name, read_plugin
from tests.plugins.helpers import LEGAL, SKILL, make_tree


def test_normalize_name():
    assert normalize_name("Commercial Legal") == "commercial-legal"
    assert normalize_name("__X__y!!") == "x-y"
    assert normalize_name("中文") == "plugin"
    assert len(normalize_name("a" * 80)) == 64


def test_reads_claude_plugin_defaults(tmp_path):
    lay = read_plugin(make_tree(tmp_path / "p", LEGAL))
    assert (lay.name, lay.version, lay.author, lay.fmt) == ("commercial-legal", "1.0.2", "Anthropic", "claude")
    assert [p.name for p in lay.skill_dirs] == ["nda-review"]
    assert [n for n, _ in lay.commands] == ["review"]
    assert [n for n, _ in lay.agents] == ["renewal-watcher"]
    assert lay.claude_md is not None and lay.readme.startswith("# Commercial Legal")
    assert set(lay.mcp) == {"Slack", "Notes"}
    assert [(s.part, s.why) for s in lay.skipped] == [("hooks/hooks.json", "plugin.skip.hooks")]


def test_empty_hooks_not_listed(tmp_path):
    files = {**LEGAL, "hooks/hooks.json": json.dumps({"hooks": {}})}
    assert read_plugin(make_tree(tmp_path / "p", files)).skipped == []


def test_custom_paths_and_inline_mcp(tmp_path):
    files = {
        ".claude-plugin/plugin.json": json.dumps({
            "name": "x", "commands": ["./extra/cmds"], "skills": "./my-skills",
            "mcpServers": {"Inline": {"type": "http", "url": "https://a.example/mcp"}},
        }),
        "extra/cmds/git/commit.md": "提交。\n",
        "my-skills/s1/SKILL.md": SKILL.format(name="s1", desc="d"),
    }
    lay = read_plugin(make_tree(tmp_path / "p", files))
    assert [n for n, _ in lay.commands] == ["git-commit"]
    assert [p.name for p in lay.skill_dirs] == ["s1"]
    assert set(lay.mcp) == {"Inline"}


def test_command_files_listed_in_manifest(tmp_path):
    files = {
        ".claude-plugin/plugin.json": json.dumps({"name": "x", "commands": ["./commands/setup.md"]}),
        "commands/setup.md": "装一下。\n",
    }
    lay = read_plugin(make_tree(tmp_path / "p", files))
    assert [n for n, _ in lay.commands] == ["setup"]


def test_bare_folder_and_other_parts_skipped(tmp_path):
    files = {
        "skills/s1/SKILL.md": SKILL.format(name="s1", desc="d"),
        "bin/tool": "#!/bin/sh\n",
        "output-styles/x.md": "x",
        "settings.json": "{}",
        ".lsp.json": "{}",
        "monitors/m.json": "{}",
    }
    lay = read_plugin(make_tree(tmp_path / "my plugin", files))
    assert lay.fmt == "bare" and lay.name == "my-plugin"
    assert {(s.part, s.why) for s in lay.skipped} == {
        ("bin/", "plugin.skip.bin"), ("output-styles/", "plugin.skip.ui"), ("settings.json", "plugin.skip.ui"),
        (".lsp.json", "plugin.skip.ui"), ("monitors/", "plugin.skip.ui"),
    }


def test_broken_skill_is_skipped_not_fatal(tmp_path):
    files = {**LEGAL, "skills/bad/SKILL.md": "no frontmatter"}
    lay = read_plugin(make_tree(tmp_path / "p", files))
    assert [p.name for p in lay.skill_dirs] == ["nda-review"]
    assert any(s.part == "skills/bad" and s.why.startswith("plugin.skip.bad_skill") for s in lay.skipped)


def test_bin_used_by_mcp_not_skipped(tmp_path):
    files = {".mcp.json": json.dumps({"mcpServers": {"T": {"command": "${CLAUDE_PLUGIN_ROOT}/bin/tool"}}}),
             "bin/tool": "#!/bin/sh\n"}
    assert read_plugin(make_tree(tmp_path / "p", files)).skipped == []
