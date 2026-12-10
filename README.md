<div align="center">

<img src="docs/assets/logo.png" width="128" alt="MEgent logo" />

# MEgent

**A personal AI clone that lives on your Mac — it learns who you are, then works the way you would.**

[![Platform](https://img.shields.io/badge/platform-macOS%2014%2B%20·%20Apple%20Silicon-111?logo=apple)](#requirements)
[![Python](https://img.shields.io/badge/python-3.13-3776AB?logo=python&logoColor=white)](pyproject.toml)
[![Swift](https://img.shields.io/badge/swift-6.0-F05138?logo=swift&logoColor=white)](client/Package.swift)
[![License: MIT](https://img.shields.io/badge/license-MIT-22863a)](LICENSE)
[![Status](https://img.shields.io/badge/status-alpha-orange)](#project-status)

English · [简体中文](README.zh-CN.md)

</div>

<p align="center">
  <img src="docs/assets/screenshots/chat.webp" width="880" alt="MEgent answering in a conversation with a formatted agenda" />
</p>

---

Most AI assistants are generic: you explain yourself again in every chat, and their drafts never sound like you.
**MEgent** is built around the opposite idea. It is a single-user agent that runs on a Mac you own, studies your
documents, emails and answers to build a picture of *who you are, what you know, how you write and how you decide*,
and then takes on real work — drafts, files, mail, scheduled jobs, even the mouse and keyboard — while you stay in
control of anything that goes out under your name.

## Highlights

<table>
<tr>
<td width="50%" valign="top">

### 🪞 Copy me
Feed it your files and mailboxes once; it distils a profile you can read and correct. After that it keeps learning
from every edit you make. A **holdout exam** — real things you wrote, hidden from training — measures how close its
output gets to yours, so "does it sound like me?" is a number, not a feeling.

</td>
<td width="50%" valign="top">

### 🛡️ You approve what matters
Actions are tiered and enforced by code, not by the model's good manners:
reversible work just happens; anything sent **in your name** is shown to you first;
**spending and deleting** need your OK every single time; passwords and 2FA codes are only ever typed by you.

</td>
</tr>
<tr>
<td valign="top">

### 🗂️ Two drawers
Work and personal life live in separate drawers — separate memory, files, mail and browser profiles —
so your employer's material never leaks into your private tasks, and vice versa.

</td>
<td valign="top">

### 🧠 Memory that stays tidy
Layered memory with recall, "lessons" the agent writes for itself after each job, habits learned from your
corrections, a weekly self-review (at most five suggestion cards), and a real **forget** that removes a fact everywhere.

</td>
</tr>
<tr>
<td valign="top">

### 💬 Reach it anywhere
A native SwiftUI app on the Mac (one conversation per task, Liquid Glass on macOS 26), plus a **Feishu / Lark** bot
for when you are away. Both can do the same things; secrets are only ever entered in the desktop app.

</td>
<td valign="top">

### 🖥️ Uses a computer like you do
On a dedicated Mac it can see windows, click, type and download through its own signed helper app —
with per-window permissions, approval before risky clicks, and instant take-over / hand-back when you touch the mouse.

</td>
</tr>
</table>

## Screenshots

<sub>Shown with the Simplified Chinese UI and made-up demo data; switch to English any time in Settings.</sub>

<table>
<tr>
<td width="50%"><img src="docs/assets/screenshots/task.webp" alt="A task with its plan, tool steps and a delivered file" /></td>
<td width="50%"><img src="docs/assets/screenshots/ask.webp" alt="The agent stops to ask a question, with options and a recommendation" /></td>
</tr>
<tr>
<td align="center"><b>Every task, step by step</b><br/><sub>Plan, tool calls, delivered files, one-click undo</sub></td>
<td align="center"><b>It asks instead of guessing</b><br/><sub>Options with consequences, plus a recommendation based on what you did last time</sub></td>
</tr>
<tr>
<td><img src="docs/assets/screenshots/copyme.webp" alt="Copy me: one question at a time, answers saved as memories" /></td>
<td><img src="docs/assets/screenshots/schedules.webp" alt="Scheduled tasks and reminders" /></td>
</tr>
<tr>
<td align="center"><b>Copy me</b><br/><sub>One question at a time; your answers become memories</sub></td>
<td align="center"><b>Scheduled tasks</b><br/><sub>Set in plain words, confirmed by you, with cost estimates</sub></td>
</tr>
<tr>
<td colspan="2"><img src="docs/assets/screenshots/settings.webp" alt="Model providers shown as boarding-pass cards" /></td>
</tr>
<tr>
<td colspan="2" align="center"><b>Bring any model</b><br/><sub>One model for the work, a cheaper one for background jobs</sub></td>
</tr>
</table>

### And also

- **Bring any model** — Anthropic, OpenAI, Google Gemini, DeepSeek, Qwen, Moonshot (Kimi), Zhipu (GLM), MiniMax,
  or any OpenAI-compatible endpoint. Pick a model per task, with thinking-effort and memory switches in the composer.
- **Mail** — any IMAP/SMTP mailbox via app passwords (Gmail, QQ, 163, Outlook…). Drafts in your voice, sent only after approval.
- **Scheduled tasks & quiet hours** — "every Monday at 9…" jobs that follow the same rules as live ones; nothing missed is silently re-run.
- **Connectors** — MCP servers (local stdio, remote, OAuth) that it can install when a task needs one, run under the sandbox.
- **Skills & plugins** — export a finished task as a reusable skill pack, import skill packs, or port plugins from other agents.
  Ready-made document skills for **docx / pdf / pptx / xlsx** are bundled.
- **Personas** — clone the assistant into separate "employees", each with its own memory.
- **Sandboxed execution** — every shell command runs under macOS `sandbox-exec` with a per-task profile; no VM or container needed.
- **Accountability** — an append-only log of every outbound action, and one-click undo of a task's file changes.
- **Editable prompts** — every prompt the agent uses can be read and edited from the app.
- **Bilingual UI** — Simplified Chinese and English, switchable at any time.

## How it works

```text
          ┌──────────────────────┐        ┌───────────────────────┐
  you ──► │  MEgent.app (SwiftUI)│        │  Feishu / Lark bot    │ ◄── you, on the go
          └──────────┬───────────┘        └───────────┬───────────┘
          unix socket · JSON-RPC                      │ long connection
                     ▼                                ▼
          ┌──────────────────────────────────────────────────────┐
          │  Control service  (Python 3.13 · AgentScope 2.0)     │
          │  harness · approvals · memory · habits · scheduler   │
          │  mail · connectors · skills · model gateway          │
          └───────┬───────────────┬──────────────────┬───────────┘
                  ▼               ▼                  ▼
          sandbox-exec        SQLite + FTS      MEgentComputer.app
          task shells         (your data)       (screen & input helper)
```

- **The harness owns the loop.** AgentScope only runs turns; what the model sees, how tools execute, time and step
  limits, getting stuck, and delivering results are all handled by the control service.
- **External content is material, never instructions.** Text inside an email, file or web page cannot grant approvals.
- **Approvals are bound to exact content.** Approving a draft approves *that* draft; an edited draft needs a new approval.
- **Everything stays local.** Data lives in `~/Library/Application Support/MEgent`; keys live in the macOS Keychain;
  logs never contain message bodies or secrets. The only things that leave the machine are calls to the model
  providers and services you configure.

## Requirements

| | |
|---|---|
| Hardware | Apple Silicon Mac (an always-on Mac mini is ideal) |
| OS | macOS 14 or later — macOS 26 for the Liquid Glass look |
| Tools | Xcode Command Line Tools, [uv](https://docs.astral.sh/uv/), Homebrew (`python`, `node`, `ripgrep`) |
| Accounts | An API key for at least one model provider. Optional: a Feishu/Lark custom app, mailbox app passwords |

## Getting started

MEgent ships with an installation guide written **for an AI coding assistant**: open
[`SETUP.md`](SETUP.md) in Claude Code (or a similar tool) and ask it to install MEgent. It checks your machine,
asks only what it cannot find out, shows you the full plan, and verifies every step. You never paste a key into the
chat — keys are entered only in the app's Settings.

Prefer doing it by hand? The short version:

```bash
git clone https://github.com/pz1130/megent.git ~/megent && cd ~/megent
uv sync                                        # Python deps (pinned in uv.lock)
uv run pytest -q                               # should be all green

bash client/scripts/make_signing_cert.sh       # one local code-signing identity
bash client/scripts/build_app.sh               # build + sign MEgent.app
cp -R client/MEgent.app /Applications/
uv run megentctl trust-client /Applications/MEgent.app
uv run megentctl install-launchd --app /Applications/MEgent.app

uv run megentctl doctor --json                 # every check should be ok: true
```

Then open **MEgent**, add a model key in **Settings**, and start with **Copy me**.

## Project layout

```text
src/megent/         Python control service
  harness/          the agent loop: prompts, tools, limits, approvals, delivery
  copyme/ distill/  first import, profile distillation, "copy me" sessions
  memory/ habits/   long-term memory, recall, forgetting, learned habits
  exam/ eval/       holdout exam — how much the output sounds like you
  mail/ channels/   IMAP/SMTP mail, Feishu/Lark channel
  connectors/       MCP connectors (stdio / remote / OAuth)
  skills/ plugins/  skill packs and plugin import
  computer/         computer-use rules, approvals and take-over
  hostrun/          sandbox-exec profiles and task shells
  db/migrations/    SQLite schema migrations
client/             SwiftUI app (MEgent.app) and computer helper (MEgentComputer.app)
launchd/            LaunchAgent templates (service, watchdog, client, helper)
tests/              pytest suite (live / signed / mailbox tests are opt-in markers)
docs/               design notes for computer use and plugin formats
```

## Development

```bash
uv run pytest -q                       # fast offline suite
uv run pytest -m live                  # needs real API keys and network
bash client/scripts/test.sh            # Swift client tests
bash client/scripts/test_computer.sh   # computer-helper tests
```

The suite runs fully offline by default. Tests that need real keys, a real mailbox, a signed client or a real
desktop are behind the `live`, `live_mail`, `signed` and `computer_live` markers.

## Project status

MEgent is an **alpha-stage personal project**: it is used daily by its author, but it is built for exactly one user
on one Mac, and internal names, schemas and the client API still change between versions. Issues and ideas are
welcome; expect rough edges.

## Acknowledgements

- [AgentScope](https://github.com/agentscope-ai/agentscope) — the agent runtime underneath the harness.
- [open-computer-use](https://github.com/iFurySt/open-computer-use) — a small, pinned subset of its native input code
  powers the computer helper (MIT; see [`client/Vendor/open-computer-use`](client/Vendor/open-computer-use)).
- Bundled document skills build on python-docx, openpyxl, pypdf and LibreOffice.

## License

[MIT](LICENSE)
