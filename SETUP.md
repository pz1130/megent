# MEgent 安装说明（写给 AI 安装助手）

## agent 的电脑（阶段 4，专用 Mac mini）

先完成原有安装，再按这一节配置电脑操作。详细状态和验收项目见
阶段 4 验收记录（保存在本机验收记录中）；OCU 来源、构建与诊断见
[电脑助手说明](docs/computer-ocu.md)。没有通过电脑巡检前，保持总开关关闭。

1. Mac mini 插上 HDMI 假显示器插头，分辨率约设为 1440×900；至少需要 1280 点宽。
   登录图形桌面后再运行助手。若开着文件保险箱，重启后先到机器前解锁并登录；
   不自动关闭文件保险箱，也不使用 OCU 自动解锁。专用机器按设计保持登录、不进入
   锁屏或屏保，并关闭通知横幅；是否启用系统自动登录由本机现有安全设置决定。
2. 专用 Mac mini 安装 Google Chrome 正式版。MacBook 开发验收只用 Google Chrome
   Beta，避免影响个人 Chrome。此专用机器不安装飞书桌面版，浏览器也不登录飞书。
 用户若要远程查看，可自行开启 macOS“屏幕共享”。
3. 构建 `client/MEgentComputer.app`，使用稳定的本机签名证书。运行
   `megentctl install-launchd --app <MEgent.app绝对路径> --computer-app <MEgentComputer.app绝对路径>`
   安装图形登录会话中的启动项；可先加 `--dry-run` 检查路径。
4. 在“系统设置 → 隐私与安全性”中，给 **MEgentComputer** 开启辅助功能、屏幕录制
   （新版系统为屏幕与系统音频录制）、输入监控，再重启助手。这些授权由用户在系统
   界面完成，不由安装脚本修改系统隐私数据库。
5. 客户端“agent 的电脑”中选定浏览器，按“管控设置”提供的指引安装该浏览器的
   管理配置。运行界面提供的打开命令，然后在系统设置中检查并安装描述文件。该配置影响选定浏览器的全部实例，所以 MacBook 必须选 Beta。
   普通用户级 `defaults write` 不是强制管控；巡检不应把推荐设置当成已受管理。
6. 打开工作、个人两个独立浏览器实例，各自登录各自的测试网站。下载目录分别位于
   MEgent 数据目录的 `computer/downloads/work` 和 `computer/downloads/personal`，
   不使用个人 `~/Downloads`。登录、验证码和两步验证由用户接手完成。
7. `megentctl computer doctor --json` 和整体 `megentctl doctor` 的电脑检查都通过后，
   才打开“agent 的电脑”总开关。依次验收下载、提交审批、上传副本、窗口隔离、
   接手/交还、全部停下和撤回权限；把实际结果填入验收记录，未运行的项保留待验收。

## 0. 这份文件写给谁

你是帮用户在用户的 Mac 上安装 MEgent 的 AI 助手（例如 Claude Code）。用户不是程序员，跟用户说话用大白话：不说内部代号，不贴大段命令输出，一件事一句话说清楚"做了什么、结果怎样、下一步是什么"。

**跑命令时注意**：你每次调用终端，当前目录和 shell 变量不一定留到下一次。所以下面的命令都自带 `cd ~/megent &&`，要用的值（镜像名、旧版本号）在同一条命令里现算，不要拆成几次跑。

## 1. 规矩

1. 先查后问：能自己查到的（系统版本、芯片、装了什么、已经做到哪一步），先查，不问用户。
2. 一次只问一个问题，每个问题带一个推荐答案和一句为什么；用户回一个"好"就算接受。有合适默认值的不问，直接写进方案。
3. 问完再做：所有问题问完后，把完整的安装方案一次给用户看，用户同意了才动手。每做完一步，用给定的命令核对结果，核对通过再往下走。
4. 只有用户能做的步骤，集中在一处一次说完，写明去哪里点、点什么；用户做完说一声，你逐项核对。
5. 你不经手任何 key、授权码、密码：不在对话里要，不写进任何文件，不放进命令行参数。它们只由用户在 MEgent 客户端的设置页里填。

## 2. 先查

依次运行下面的命令，记下结果：

```bash
sw_vers
uname -m                                   # 应为 arm64
sysctl -n hw.model hw.memsize
fdesetup status                            # 文件保险箱开没开
pmset -g | grep -E "sleep|displaysleep"
xcode-select -p                            # 开发者工具（git、swift）装没装
which uv brew git
ls ~/megent 2>/dev/null                    # 以前装过没有
~/megent/.venv/bin/megentctl doctor --json 2>/dev/null
```

- 芯片应为 `arm64`（Apple Silicon）；本机用 macOS 自带的 `/usr/bin/sandbox-exec` 隔离开命令，不需要苹果 `container` 或虚拟机镜像。
- `~/megent` 已经在、`doctor` 也能跑：说明以前装过，按第 8 节"升级"走，不要从头装。
- 整个安装过程中**不要设置 `MEGENT_HOME` 环境变量**：开机自启的后台程序用的是默认数据目录（`~/Library/Application Support/MEgent`），设了的话前台和后台各用各的，对不上。

## 3. 要问的问题

每个都已经有推荐答案；只有查不出来、又没有默认值的才问：

- 代码放在哪？推荐 `~/megent`（下面的命令都按这个写）。
- 要开飞书吗？推荐开，这样出门也能用。
- 先接哪几家模型？推荐用户手上有 key 的都接，干活位置先用 Claude。
- 阶段 0 要核实邮箱，用哪两个邮箱？推荐一个 QQ 或 163 邮箱、一个 Gmail。

## 4. 方案的样子

一张表，列出要做的每一步、谁来做（你还是用户）、怎么核对。例如：

| 步骤 | 谁来做 | 怎么核对 |
|---|---|---|
| 装 uv | 你 | `uv --version` 有输出 |
| 装 Homebrew 与常用工具 | 你 | `which python3 node rg` 都有输出 |
| …… | …… | …… |
| 在客户端设置页填 key |用户| `megentctl doctor --json` 里 `models`、`keychain` 两项 `ok: true` |

## 5. 安装步骤（你来做）

0. **装开发者工具**（取代码要 `git`，打包客户端要 `swift`；新 Mac 上 `/usr/bin/git` 只是个会弹安装框的空壳）：`xcode-select --install`，用户在弹出的窗口里点"安装"（归到第 6 节一起说）；核对 `xcode-select -p && swift --version`。
1. **装 uv**：`curl -LsSf https://astral.sh/uv/install.sh | sh`；它装在 `~/.local/bin`，这个终端可能还找不到，先 `export PATH="$HOME/.local/bin:$PATH"`（之后每条用到 `uv` 的命令前都带上），连接器的 PyPI 包也靠它在本机运行，核对 `uv --version`。
2. **装本机工具（Homebrew）**：先确认 `brew` 在；装 Python、Node.js（含 `npm`，给连接器用）和 ripgrep（搜索文件内容：`Grep`）：
   ```bash
   brew install python node ripgrep
   ```
   如果要读老式 Word（`.doc`），顺便 `brew install antiword`（可选）。核对 `rg --version && python3 --version && node --version && npm --version`。
3. **取代码**：`git clone https://github.com/pz1130/megent.git ~/megent`；核对 `git -C ~/megent log -1`。
4. **装依赖**：`cd ~/megent && uv sync`；核对 `uv run pytest -q` 全部通过。
5. **给客户端加上要读的本机文件夹权限（如需要）**：如果用户之后在设置页加了"文稿 / 桌面 / 下载 / iCloud"下的文件夹，macOS 会拦截控制服务读它们；`doctor` 或首页会给出 Python 路径（通常是 `~/.local/share/uv/python/.../bin/python3.13`），请用户到"系统设置 → 隐私与安全性 → 完全磁盘访问权限"里加上它（归到第 6 节说明）。
6. **签名并安装客户端**（建证书时用户输一次密码，第一次签名时弹窗点"始终允许"，见第 6 节）：
   ```bash
   cd ~/megent
   bash client/scripts/make_signing_cert.sh
   bash client/scripts/build_app.sh
   cp -R client/MEgent.app /Applications/
   uv run megentctl trust-client /Applications/MEgent.app
   ```
   核对：最后一条打印"已信任：identifier "com.megent.client" and certificate leaf = H"……""。
7. **开机自启**：`cd ~/megent && uv run megentctl install-launchd --app /Applications/MEgent.app`（报 `bootstrap … failed` 时直接再运行一次）；核对：
   - `launchctl print gui/$(id -u)/com.megent.control | grep state` 是 `running`；
   - 另外三项也装上了：`launchctl print gui/$(id -u)/com.megent.watchdog`、`…/com.megent.client`、`…/com.megent.screen-observe` 都有输出。
8. **等用户做完第 6 节**，再 `cd ~/megent && uv run megentctl doctor --json`，全部 `ok: true` 才算装完。

## 6. 只有用户能做的（一次说完）

- 装开发者工具：弹出"是否要安装命令行开发者工具"时点"安装"，等它装完。
- 系统设置 → 隐私与安全性 → 文件保险箱：打开。
- 系统设置 → 锁定屏幕："屏幕保护程序启动或显示器关闭后需要密码"选"永不"。
- 系统设置 → 能源（或"电池"）：打开"防止显示器关闭时自动进入睡眠"。
- 开机自启装好后，每天 03:00 和 15:00 会自动试截一次屏（为以后"看屏幕"的功能做的观察，记在 `~/Library/Logs/MEgent/screen-observe.log`，截图看完就删）。第一次时 macOS 会问要不要给它"屏幕录制"权限：点"允许"，并告诉我是哪一天，我记下来——之后哪天日志里开始出现 `"ok": false` 或 `"screen_access": false`，就是系统要求重新授权的时候。
- 建签名证书时输一次 Mac 密码；第一次给客户端签名时，弹窗问 codesign 能不能用"MEgent Local Signing"这把钥匙，点"始终允许"，再输一次登录密码。
- 如果在设置页中添加了"文稿 / 桌面 / 下载 / iCloud"里的文件夹，且首页或 `doctor` 提示读不到，按提示路径把对应的 Python 加进"系统设置 → 隐私与安全性 → 完全磁盘访问权限"。
- 飞书开放平台（open.feishu.cn）：
  1. 建"企业自建应用"，开"机器人"能力。
  2. "权限管理"里开 所需的消息、卡片及菜单权限。
  3. "事件与回调"里，事件和回调都选"使用长连接接收"；订阅事件 `im.message.receive_v1`、卡片回调 `card.action.trigger`、`application.bot.menu_v6`。
  4. 机器人自定义菜单加五项，`event_key` 依次是 `copy_me`、`my_profile`、`pause_all`、`continue`、`stop`。
  5. "版本管理与发布"里建版本时，"可用范围"要包括用户自己（不然飞书里找不到这个机器人），然后发布。
  6. 飞书账号开两步验证。
- 打开 MEgent 客户端的设置页：
  - 填各家模型的 key，选干活用的模型，点"保存"；
  - 填飞书 App ID 和 App Secret、打开飞书开关，点"绑定飞书账号"，10 分钟内用手机飞书给机器人发一句话，在客户端首页的卡片上点"是我"；
  - 填两个邮箱和授权码（账户名只用小写字母、数字、`-`、`_`）。

## 7. 核对：`megentctl doctor --json` 每一项是什么意思

| 项 | 查的是什么 | 不通过时怎么办 |
|---|---|---|
| `sandbox_exec` | 找得到 `/usr/bin/sandbox-exec` 并确认能按配置挡住私人文件 | 不应缺失或失效；停下来排查 macOS 环境或文件权限 |
| `ripgrep` | 能找到 `rg`（任务里的文件内容搜索） | 运行 `brew install ripgrep` |
| `host_folders` | 配置过的本机文件夹都可以被 Python 读到 | 按提示把给出的 Python 路径加到"完全磁盘访问权限" |
| `sqlite` | 数据库够新、功能齐 | 一般不会出现；出现了把这一行原样告诉用户，停下 |
| `disk_space` | 磁盘剩余至少 5 GB | 请用户清理磁盘 |
| `models` | 选了干活用的模型，而且选的供应商存在 | 请用户在客户端设置页"模型"一块选好、保存 |
| `keychain` | 要用的 key 都在钥匙串里、取得到 | 报"缺少 ……"：请用户在设置页填那个 key；报"钥匙串要你在 Mac mini 上点允许"：请用户在 Mac mini 屏幕上点"允许" |
| `connectors_runtime` | 连接器所需的 `node`、`npm`、`uv` 各自找得到哪个路径（只是信息，不影响通过与否；真的装过对应来源的连接器才会在首页报缺失） | 若要用连接器而缺了：`brew install node` 或装 `uv`，也可在连接器设置里配置路径 |
| `service_running` | 控制服务在不在跑（只是信息，不影响结果） | `not running`：`launchctl kickstart -k gui/$(id -u)/com.megent.control` |

（运行方式：`cd ~/megent && uv run megentctl doctor --json`。）

某一项报"自检的……一项出错了"：说明检查本身出了错，不是那一项坏了；把那一行和 `~/Library/Logs/MEgent/megent.log` 最后几十行给用户看，停下。

## 8. 升级

新版可能同时改了 Python 代码、客户端和开机自启的模板；只更新代码、重启控制服务的话，跑着的还是旧客户端。按下面的顺序做，每一步核对通过再往下；**任何一步核对不过，停下来告诉用户，不要自己退回旧版**。

1. 先确认 `git -C ~/megent status --short` 没有本地改动（有的话停下来问用户）。
2. 取代码，并记下改了哪些（**一条命令跑完**，拆开跑的话 `$OLD` 会丢，列表就是空的，后面该做的几步会被跳过）：
   ```bash
   OLD=$(git -C ~/megent rev-parse HEAD) && git -C ~/megent pull --ff-only \
     && echo "旧版本 $OLD" && git -C ~/megent diff --name-only "$OLD" HEAD
   ```
   把打印出来的旧版本号和文件列表记在你的回复里，后面几步要看。
3. `cd ~/megent && uv sync && uv run pytest -q`；核对全部通过。
4. 客户端：第 2 步的列表里有 `client/` 下的文件，就
   ```bash
   cd ~/megent
   bash client/scripts/build_app.sh            # 重新编译、用同一张证书重新签名
   osascript -e 'quit app "MEgent"'
   rm -rf /Applications/MEgent.app && cp -R client/MEgent.app /Applications/
   uv run megentctl trust-client /Applications/MEgent.app    # 证书没换的话签名要求不变，再写一次也无妨
   ```
5. 开机自启：第 2 步的列表里有 `launchd/` 下的文件，就 `cd ~/megent && uv run megentctl install-launchd --app /Applications/MEgent.app`（报 `bootstrap … failed` 时直接再运行一次）。
6. 重启控制服务：`launchctl kickstart -k gui/$(id -u)/com.megent.control`；核对 `launchctl print gui/$(id -u)/com.megent.control | grep state` 是 `running`。
7. 配套核对，三样都要过：
   - `cd ~/megent && uv run megentctl doctor --json` 全部 `ok: true`；
   - `/Applications/MEgent.app/Contents/MacOS/MEgent --probe` 退出码 0（客户端签名对、和控制服务的接口版本对得上）。退出码 2：版本对不上，回到第 5 步重装客户端；退出码 1：连不上或签名不被接受，回到第 5 步重新 `trust-client`；
   - `open -a /Applications/MEgent.app`，首页显示"一切正常"；顺便在“设置 → 每周小结”里看一眼每周运行时间（默认周日 20:00）。

## 9. 出问题时

先看 `cd ~/megent && uv run megentctl doctor --json` 和 `~/Library/Logs/MEgent/megent.log`（看门狗的在 `watchdog.log`）；日志里不会有消息正文和 key，可以放心贴给你看。
