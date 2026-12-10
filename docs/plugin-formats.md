# 插件格式实记（阶段 5.1 Task 0）

2026-11-23 在这台 Mac 上读 `~/.claude/plugins/`。只记认法，不改产品代码。

## Claude Code 插件

清单在 `.claude-plugin/plugin.json`。看过的实例：

- `cache/claude-for-legal/commercial-legal/1.0.2`：只有 `name`、`version`、`description`、`author`。`author` 是对象 `{name: "Anthropic"}`。没有 `skills`、`commands`、`agents`、`mcpServers`、`hooks`。
- `cache/claude-plugins-official/superpowers/7.0.2`：同样没有这五个字段，另有 `homepage`、`repository`、`license`、`keywords`。
- `cache/claude-plugins-official/firecrawl/2.0.0`：`skills` 是字符串数组，每项一个技能目录，例如 `"./skills/firecrawl"`。

默认位置（清单没写时）：

| 部分 | 实际位置 | 本计划 |
|---|---|---|
| 技能 | `skills/<名>/SKILL.md` | `skill_dirs` |
| 命令 | 这台机器上带 `commands/` 的插件只有 4 个，文件都在 `commands/*.md`，没有 `commands/a/b.md` | 仍按计划：递归 `*.md`，路径里的 `/` 换成 `-` |
| 子 agent | `agents/<名>.md`，开头 YAML 有 `name`、`description`、`model`、`tools` | 取 `name`；`model` 和 `tools` 丢掉 |
| 总说明 | 根目录 `CLAUDE.md`（commercial-legal 有） | `claude_md` |
| 连接器 | 根目录 `.mcp.json` 的 `mcpServers` | 原样放进 `mcp` |

`.mcp.json` 还可以有清单外的键（commercial-legal 有 `recommendedCategories`），认的时候只读 `mcpServers`。

连接器两种写法都见过：

- 远程：`type: "http"`，加 `url`、`title`、`description`。commercial-legal 里 Ironclad、DocuSign、iManage 都是这种。
- 本机程序：`type: "stdio"`，加 `command`、`args`。有一条命令里写了 `${CLAUDE_PLUGIN_ROOT}` 和 `${CLAUDE_CONFIG_DIR:-$HOME/.claude}`。

`hooks/hooks.json`：commercial-legal 和 superpowers 都是 `{"hooks": {}}`。空对象不当成搬不过来。

`document-skills` 的缓存目录没有 `plugin.json`，`.claude-plugin/` 里只有 `marketplace.json`，技能在 `skills/<名>/SKILL.md`。这是市场仓库，不是单个插件。

## 插件市场

`marketplace.json` 在 `.claude-plugin/` 下。`plugins` 是数组。`source` 见过这些：

| 写法 | 例子 |
|---|---|
| 相对路径字符串 | `"./"`、`"./plugin"`、`"./plugins/agent-sdk-dev"` |
| `{source: "github", repo}` | `remotion-dev/claude-code-plugin` |
| `{source: "git-subdir", url, path, ref, sha}` | 官方市场里最多的一类之一 |
| `{source: "url", url, sha}` | git 仓库地址 |
| `{source: "local", path}` | `"./plugin"` |
| `{source: "command", command, mode}` | 官方市场里有 1 条，调本机命令 |

`../` 和绝对路径在抽到的官方市场条目里没有。Task 7 仍要拒绝跑出暂存目录的 `source`。`command` 这种不能在导入时执行。

## Codex

superpowers 7.0.2 带 `.codex-plugin/plugin.json`。字段：`name`、`version`、`description`、`author`（对象，含 `name`）、`skills`（字符串 `"./skills/"`）、`hooks`（空对象，不是文件路径）、`interface`、`keywords`、`homepage`、`repository`、`license`。没有 `.mcp.json`，没有 `commands` / `agents`。

没找到和「skills 文件夹 + MCP 配置」不一样的 Codex 技能或连接器写法。`interface`、`keywords`、清单里的空 `hooks` 对象不参与导入。若以后出现 Codex 专有的技能或连接器文件，按 `plugin.skip.unknown_format` 跳过。

## 和 Task 4 认法不一致的地方

实现 Task 4 时按下面改，并加一条按实际清单造的测试：

1. `commands` / `skills` 数组里可以是文件（`"./commands/setup.md"`），不只有目录。路径是文件时就认这一个文件，不要只对目录做递归。
2. Codex 清单是 `.codex-plugin/plugin.json`。`skills` 是目录字符串。清单里的 `hooks: {}` 不是 `hooks/hooks.json`，空对象不记入跳过。
3. `.mcp.json` 除了 `mcpServers` 还有别的键，忽略即可。`type: "http"` 的条目还有 `title`、`description`，原样留给后面的翻译。
