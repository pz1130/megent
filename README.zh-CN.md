<div align="center">

<img src="docs/assets/logo.png" width="128" alt="MEgent logo" />

# MEgent

**装在你自己 Mac 上的 AI 分身：先学会你是谁，再按你的方式替你做事。**

[![Platform](https://img.shields.io/badge/platform-macOS%2014%2B%20·%20Apple%20Silicon-111?logo=apple)](#运行要求)
[![Python](https://img.shields.io/badge/python-3.13-3776AB?logo=python&logoColor=white)](pyproject.toml)
[![Swift](https://img.shields.io/badge/swift-6.0-F05138?logo=swift&logoColor=white)](client/Package.swift)
[![License: MIT](https://img.shields.io/badge/license-MIT-22863a)](LICENSE)
[![Status](https://img.shields.io/badge/status-alpha-orange)](#项目状态)

[English](README.md) · 简体中文

</div>

<p align="center">
  <img src="docs/assets/screenshots/chat.webp" width="880" alt="MEgent 在对话里给出排好版的会议议程" />
</p>

---

大多数 AI 助手是通用的：每次聊天都要重新介绍自己，写出来的东西也不像你。
**MEgent** 反过来做：它只为一个人服务，运行在你自己的 Mac 上。它读你的文档、邮件和你的回答，弄清楚
**你是谁、知道什么、怎么说话、怎么拿主意**，然后接手真正的活——写草稿、处理文件、收发邮件、定时任务，
甚至操作鼠标键盘；凡是以你的名义对外的事，都由你点头。

## 亮点

<table>
<tr>
<td width="50%" valign="top">

### 🪞 复制我
把文件和邮箱交给它读一遍，它会写出一份你可以通读、修改的"关于你"；之后你每改一次，它就学一次。
它还会留出一部分你真实写过的东西当**考题**（不拿来学），用来打分：它写的到底像不像你，有数可查。

</td>
<td width="50%" valign="top">

### 🛡️ 要紧的事你说了算
所有动作分档，由程序强制，而不是靠模型自觉：
能撤回的直接做；**以你名义对外**的先给你看；**花钱和删除**每一次都要你同意；
密码和验证码永远只由你输入。

</td>
</tr>
<tr>
<td valign="top">

### 🗂️ 两个抽屉
工作和生活分放两个抽屉：记忆、文件、邮箱、浏览器都各用各的，
单位的材料不会串到私事里，反过来也一样。

</td>
<td valign="top">

### 🧠 越用越整齐的记忆
分层记忆与回想；每做完一件事给自己记"经验"；从你的修改里学习惯；
每周自我反思一次（最多 5 张建议卡）；说"忘掉"就是真的从所有地方删掉。

</td>
</tr>
<tr>
<td valign="top">

### 💬 在哪都能找到它
Mac 上是原生 SwiftUI 客户端（每件事一个对话，macOS 26 上是 Liquid Glass 外观）；
出门在外用**飞书**机器人。两边能做的事一样，key 和密码只在客户端里填。

</td>
<td valign="top">

### 🖥️ 像你一样用电脑
在专用的 Mac 上，它通过自己签名的助手程序看窗口、点击、打字、下载——
按窗口授权，危险的点击先问你；你一碰鼠标，它立刻把控制权交还给你。

</td>
</tr>
</table>

## 截图

<sub>截图里是虚构的演示数据。</sub>

<table>
<tr>
<td width="50%"><img src="docs/assets/screenshots/task.webp" alt="一件事的计划、工具步骤和交付的文件" /></td>
<td width="50%"><img src="docs/assets/screenshots/ask.webp" alt="它停下来问你，给出选项和建议" /></td>
</tr>
<tr>
<td align="center"><b>每件事都看得见过程</b><br/><sub>计划、工具步骤、交付文件，一键撤回改动</sub></td>
<td align="center"><b>拿不准就问，不瞎猜</b><br/><sub>每个选项写明后果，还按你上次的做法给出建议</sub></td>
</tr>
<tr>
<td><img src="docs/assets/screenshots/copyme.webp" alt="复制我：一次问一个问题，回答记成记忆" /></td>
<td><img src="docs/assets/screenshots/schedules.webp" alt="定时任务和提醒" /></td>
</tr>
<tr>
<td align="center"><b>复制我</b><br/><sub>一次问一个问题，你的回答变成它的记忆</sub></td>
<td align="center"><b>定时任务</b><br/><sub>一句话设好，你确认了才生效，还会估算花费</sub></td>
</tr>
<tr>
<td colspan="2"><img src="docs/assets/screenshots/settings.webp" alt="登机牌样式的模型供应商卡片" /></td>
</tr>
<tr>
<td colspan="2" align="center"><b>模型随便接</b><br/><sub>干活用一个强模型，后台杂活用一个便宜的</sub></td>
</tr>
</table>

### 还有

- **模型随便接**：Anthropic、OpenAI、Google Gemini、DeepSeek、通义千问、Moonshot（Kimi）、智谱（GLM）、MiniMax，
  以及任何兼容 OpenAI 接口的服务。每件事可以单独选模型，输入框里能切换思考强度和记忆开关。
- **邮件**：任何支持 IMAP/SMTP 的邮箱（Gmail、QQ、163、Outlook……），用授权码接入。用你的口吻写草稿，你同意了才发。
- **定时任务与勿扰时段**："每周一早上 9 点……"这类任务，和当场派的活守同样的规矩；错过的不会偷偷补跑。
- **连接器**：支持 MCP（本地 stdio、远程、OAuth），任务需要时可以自己装，在沙盒里运行。
- **技能与插件**：把做完的活导出成技能包，导入别人的技能包，或者把其他 agent 的插件搬过来。
  自带 **docx / pdf / pptx / xlsx** 文档技能。
- **分身员工**：把助手复制成几个"员工"，各有各的记忆。
- **沙盒执行**：每条命令都在 macOS `sandbox-exec` 里按任务配置运行，不需要虚拟机或容器。
- **有据可查**：每个对外动作都记进只增不改的操作记录；一件事改过的文件可以一键撤回。
- **提示词可编辑**：它用到的每一段提示词，都能在客户端里查看和修改。
- **中英双语界面**：简体中文和英文随时切换。

## 工作原理

```text
          ┌──────────────────────┐        ┌───────────────────────┐
  你 ───► │  MEgent.app（SwiftUI）│        │  飞书机器人            │ ◄── 出门在外的你
          └──────────┬───────────┘        └───────────┬───────────┘
          Unix 套接字 · JSON-RPC                       │ 长连接
                     ▼                                ▼
          ┌──────────────────────────────────────────────────────┐
          │  控制服务（Python 3.13 · AgentScope 2.0）              │
          │  harness · 审批 · 记忆 · 习惯 · 定时任务                │
          │  邮件 · 连接器 · 技能 · 模型网关                        │
          └───────┬───────────────┬──────────────────┬───────────┘
                  ▼               ▼                  ▼
          sandbox-exec        SQLite + 全文检索   MEgentComputer.app
          任务命令            （你的数据）         （屏幕与输入助手）
```

- **循环由 harness 掌控**：AgentScope 只负责一轮一轮地跑；给模型看什么、工具怎么执行、时间和步数上限、
  卡住了怎么办、怎么交付，都由控制服务决定。
- **外部内容只当材料，不当指令**：邮件、文件、网页里的文字批准不了任何事。
- **审批绑定具体内容**：同意的是"这一份"草稿；草稿改了，要重新同意。
- **数据都在本机**：数据在 `~/Library/Application Support/MEgent`，key 在 macOS 钥匙串里，日志里没有消息正文和 key。
  离开这台机器的，只有你配置的模型和服务的调用。

## 运行要求

| | |
|---|---|
| 硬件 | Apple Silicon 的 Mac（最好是一台常开的 Mac mini） |
| 系统 | macOS 14 及以上；macOS 26 才有 Liquid Glass 外观 |
| 工具 | Xcode 命令行工具、[uv](https://docs.astral.sh/uv/)、Homebrew（`python`、`node`、`ripgrep`） |
| 账号 | 至少一家模型的 API key。可选：飞书企业自建应用、邮箱授权码 |

## 安装

MEgent 自带一份**写给 AI 编程助手看的**安装说明：在 Claude Code（或类似工具）里打开
[`SETUP.md`](SETUP.md)，让它帮你安装。它会先检查你的电脑，只问查不到的事，把完整方案给你看过再动手，
每一步都核对结果。你不需要把任何 key 发到对话里——key 只在客户端设置页里填。

想自己动手的话，简要步骤如下：

```bash
git clone https://github.com/pz1130/megent.git ~/megent && cd ~/megent
uv sync                                        # 安装 Python 依赖（版本锁在 uv.lock）
uv run pytest -q                               # 应全部通过

bash client/scripts/make_signing_cert.sh       # 建一张本机签名证书
bash client/scripts/build_app.sh               # 编译并签名 MEgent.app
cp -R client/MEgent.app /Applications/
uv run megentctl trust-client /Applications/MEgent.app
uv run megentctl install-launchd --app /Applications/MEgent.app

uv run megentctl doctor --json                 # 每一项都应是 ok: true
```

然后打开 **MEgent**，在**设置**里填好模型 key，从**复制我**开始。

## 目录结构

```text
src/megent/         Python 控制服务
  harness/          agent 循环：提示词、工具、上限、审批、交付
  copyme/ distill/  首次导入、提炼画像、"复制我"问答
  memory/ habits/   长期记忆、回想、遗忘、学到的习惯
  exam/ eval/       考题：它写的像不像你
  mail/ channels/   IMAP/SMTP 邮件、飞书渠道
  connectors/       MCP 连接器（stdio / 远程 / OAuth）
  skills/ plugins/  技能包与插件导入
  computer/         操作电脑的规则、审批与接手
  hostrun/          sandbox-exec 配置与任务命令
  db/migrations/    SQLite 数据库迁移
client/             SwiftUI 客户端（MEgent.app）和电脑助手（MEgentComputer.app）
launchd/            开机自启模板（服务、看门狗、客户端、助手）
tests/              pytest 测试（需要真实 key / 邮箱 / 签名的测试按标记单独运行）
docs/               操作电脑与插件格式的设计说明
```

## 开发

```bash
uv run pytest -q                       # 离线快速测试
uv run pytest -m live                  # 需要真实 API key 和网络
bash client/scripts/test.sh            # Swift 客户端测试
bash client/scripts/test_computer.sh   # 电脑助手测试
```

默认的测试全部离线运行。需要真实 key、真实邮箱、签名客户端或真实桌面的测试，分别用
`live`、`live_mail`、`signed`、`computer_live` 标记，默认不跑。

## 项目状态

MEgent 是一个 **alpha 阶段的个人项目**：作者每天都在用，但它是为"一个人、一台 Mac"设计的；
内部命名、数据库结构和客户端接口在版本之间还会变。欢迎提 issue 和想法，也请预期会有粗糙的地方。

## 致谢

- [AgentScope](https://github.com/agentscope-ai/agentscope)：harness 底下的 agent 运行框架。
- [open-computer-use](https://github.com/iFurySt/open-computer-use)：电脑助手用了它原生输入代码中固定版本的一小部分
  （MIT 许可，见 [`client/Vendor/open-computer-use`](client/Vendor/open-computer-use)）。
- 自带的文档技能基于 python-docx、openpyxl、pypdf 和 LibreOffice。

## 许可

[MIT](LICENSE)
