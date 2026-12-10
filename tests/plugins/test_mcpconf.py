import json

from megent.plugins.mcpconf import config_key, identity_of_item, identity_of_row, missing_deps, translate_mcp

WHICH = {"node": "/opt/homebrew/bin/node", "npx": "/opt/homebrew/bin/npx"}.get


def test_remote_with_title_and_no_vars(tmp_path):
    p = translate_mcp("Slack", {"type": "http", "url": "https://mcp.slack.com/mcp/", "title": "Slack", "description": "发消息"},
                      plugin_dir=tmp_path, fills={}, which=WHICH)
    assert p.item.kind == "remote" and p.title == "Slack" and p.description == "发消息" and p.slots == []
    assert identity_of_item(p) == "remote:mcp.slack.com/mcp"


def test_env_var_becomes_later_slot(tmp_path):
    (tmp_path / "server").mkdir()
    (tmp_path / "server/index.js").write_text("x")
    p = translate_mcp("Notes", {"command": "node", "args": ["${CLAUDE_PLUGIN_ROOT}/server/index.js"],
                                "env": {"NOTES_KEY": "${NOTES_KEY}", "MODE": "${MODE:-fast}"}},
                      plugin_dir=tmp_path, fills={}, which=WHICH)
    assert p.uses_plugin_root and p.item is not None
    assert [(s.name, s.where, s.required_now) for s in p.slots] == [("NOTES_KEY", "env", False)]
    assert p.item.argv[-1] == str(tmp_path / "server/index.js")
    assert identity_of_item(p) is None


def test_arg_var_required_now_then_filled_becomes_secret(tmp_path):
    cfg = {"command": "npx", "args": ["-y", "@acme/mcp@1.2.3", "--api-key", "${ACME_KEY}"]}
    p = translate_mcp("Acme", cfg, plugin_dir=tmp_path, fills={}, which=WHICH)
    assert p.item is None and p.slots[0].required_now and p.refused is None
    p2 = translate_mcp("Acme", cfg, plugin_dir=tmp_path, fills={"ACME_KEY": "k" * 32}, which=WHICH)
    assert p2.item.kind == "npm" and p2.item.package == "@acme/mcp"
    assert "k" * 32 not in json.dumps(p2.item.view())
    assert identity_of_item(p2) == "npm:@acme/mcp"


def test_bearer_header_slot(tmp_path):
    p = translate_mcp("X", {"type": "http", "url": "https://x.example/mcp",
                            "headers": {"Authorization": "Bearer ${X_TOKEN}"}}, plugin_dir=tmp_path, fills={}, which=WHICH)
    assert [(s.where, s.header) for s in p.slots] == [("header", "Authorization")] and p.item.header_names == []


def test_container_and_garbage_refused(tmp_path):
    p = translate_mcp("D", {"command": "docker", "args": ["run", "x"]}, plugin_dir=tmp_path, fills={}, which=WHICH)
    assert p.item is None and p.refused.startswith("plugin.skip.mcp_bad")
    q = translate_mcp("G", {"nothing": 1}, plugin_dir=tmp_path, fills={}, which=WHICH)
    assert q.refused.startswith("plugin.skip.mcp_bad")


def test_missing_deps(tmp_path):
    (tmp_path / "server").mkdir()
    (tmp_path / "server/index.js").write_text("x")
    (tmp_path / "package.json").write_text(json.dumps({"dependencies": {"zod": "^3"}}))
    argv = ["/opt/homebrew/bin/node", str(tmp_path / "server/index.js")]
    assert missing_deps(tmp_path, argv)
    (tmp_path / "node_modules").mkdir()
    assert not missing_deps(tmp_path, argv)
    p = translate_mcp("N", {"command": "node", "args": ["${CLAUDE_PLUGIN_ROOT}/server/index.js"]},
                      plugin_dir=tmp_path, fills={}, which=WHICH)
    assert p.refused is None
    (tmp_path / "node_modules").rmdir()
    p = translate_mcp("N", {"command": "node", "args": ["${CLAUDE_PLUGIN_ROOT}/server/index.js"]},
                      plugin_dir=tmp_path, fills={}, which=WHICH)
    assert p.refused == "plugin.skip.needs_deps"


def test_identity_of_row_matches_item(tmp_path):
    p = translate_mcp("Slack", {"type": "http", "url": "https://MCP.slack.com/mcp"}, plugin_dir=tmp_path, fills={}, which=WHICH)
    row = {"source": "remote", "url": "https://mcp.slack.com/mcp/", "plugin_root": None, "package": "", "argv": "[]"}
    assert identity_of_row(row) == identity_of_item(p)
    assert identity_of_row({**row, "plugin_root": "p_00000001"}) is None


def test_config_key_changes_with_tree(tmp_path):
    p = translate_mcp("Slack", {"type": "http", "url": "https://mcp.slack.com/mcp"}, plugin_dir=tmp_path, fills={}, which=WHICH)
    assert config_key(p, None) == config_key(p, None) != config_key(p, "abc")
