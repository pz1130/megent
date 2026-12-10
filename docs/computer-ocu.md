# OCU native backend

MEgent 的电脑助手使用 `open-computer-use` 的原生输入代码子集。
固定版本、原始文件哈希、MIT 许可及改动说明见
[`client/Vendor/open-computer-use/README.md`](../client/Vendor/open-computer-use/README.md)。

## 接入范围

`HelperComputer` → 私有 Unix 套接字 → `MEgentComputer.app` → `OCUInput`。
窗口授权、抽屉隔离、动作判定和审批由
阶段 4 的 Python 模块负责。原生助手只执行已传来的单个操作，不能交给模型
运行一个不受 MEgent 控制的 OCU 自主任务。

已实现协议里的窗口枚举、指定窗口 PNG 截图、AX 控件、焦点、网址读取、点击、
Unicode 输入、快捷键、滚动、拖动、移动、启动应用、标准文件面板、下载变化通知、
防休眠和清空剪贴板。无法可靠识别的 AX 窗口、地址栏或文件面板返回空/错误，
不猜测。截图仅拼接明确传入的窗口，不截整个桌面。

原生协议 `ocu-native-2` 还接收 Python 判定所用的窗口、控件、焦点及文件面板标识。
每个输入事件发送前，助手复核这些标识、令牌代次和最近 5 秒的真人输入。
绑定截图会检查窗口进程和窗口几何。撤权请求独立于
动作队列处理；连接断开也撤权。已开始的动作被打断返回 `interrupted`，不能当成
“没有发生”。只允许释放本动作已经按下的键或鼠标按钮，以免卡住输入。
只读诊断连接可以并存，不能夺取控制连接；诊断结束不会收回其他连接的令牌。

当前已接入 ComputerTools 的执行端。任务配置、审批执行器和控制服务全部接线后，
电脑工具才会在聊天中启用。升级时一起更新控制服务和 `MEgentComputer.app`。
控制服务使用 `HelperComputer(paths.computer_socket, on_file=..., on_connect=...)` 与助手通信。

没有启用 OCU 的自动解锁、虚拟显示器、私有 SkyLight 或普通 MCP 服务。
指针操作使用前台系统事件，必须经过 MEgent 的“目标窗口未被遮挡”判定。

## 构建和运行

浏览器可以使用专用实例，也可以由用户为任务授权一个已经登录的窗口。设置入口、授权边界和下载行为见[浏览器使用方式](computer-browser-modes.md)。

要求 macOS 14+、Swift 6+，不用安装 npm 包或拉取构建依赖。
用稳定的本机签名证书构建（默认与现有客户端相同的 `MEgent Local Signing`）：

```bash
cd megent/client
./scripts/build_computer.sh
```

其他证书可以通过 `MEGENT_SIGNING_IDENTITY` 指定。不要在日常升级时换成临时签名，
否则系统可能不再认可原有的隐私权限。此开发环境没有默认证书，本次构建使用了
本机现有的 `CyberGuard Dev`；没有创建证书、修改信任或改动系统隐私授权。

在有图形登录会话的终端里启动：

```bash
cd megent
.venv/bin/megentctl computer serve
```

到“系统设置 → 隐私与安全性”中，为 **MEgentComputer.app** 开启辅助功能、
屏幕与系统音频录制（旧版 macOS 为屏幕录制）、输入监控，然后重启助手。
这些权限必须由用户在系统界面授予，代码不自动修改 TCC。
另一个终端查看状态（不截图、不申请令牌、不输入）：

```bash
.venv/bin/megentctl computer doctor --json
```

可选开机启动（与现有控制服务/客户端一起安装，仅在图形登录会话里运行）：

```bash
.venv/bin/megentctl install-launchd --app /absolute/path/MEgent.app \
  --computer-app /absolute/path/MEgentComputer.app --dry-run
```

检查输出后去掉 `--dry-run` 才会安装。未传 `--computer-app` 时保持原有安装行为。
套接字沿用 `Paths.computer_socket`，父目录须属于当前用户且权限为 0700，
套接字自身为 0600；自定义路径也必须满足这些条件。

## 验证

```bash
cd megent
NO_PROXY='*' no_proxy='*' .venv/bin/python -m pytest -q tests/computer tests/test_launchd.py
cd client
./scripts/test_computer.sh
```

只验证原生 IPC/撤权、不发送真实输入的可选测试：

```bash
MEGENT_TEST_COMPUTER_BIN=/absolute/path/MEgentComputer.app/Contents/MacOS/MEgentComputer \
  .venv/bin/python -m pytest -q -m computer_live tests/computer/test_native_helper_live.py
```

本次执行环境禁止绑定 Unix 套接字，没有可访问的桌面和 TCC 授权：
Python 的 77 项非套接字检查通过；原有 5 项套接字检查被环境阻止；
原生 IPC 冒烟测试尚未执行。原生权限诊断实际返回屏幕 0×0、三项权限未就绪。
原生门控/输入测试 13 项通过，发行助手已编译并验证签名。
CLI-only Swift 工具链缺少 `xctest`，脚本会以独立 Swift Testing runner 运行同一批
原生测试源码；完整 Xcode 环境自动使用标准 `swift test` 命令。

正式开放电脑工具前仍须在实际桌面验收：Chrome/Beta 的独立 PID、
Retina/多屏坐标、中文与 emoji、控件/地址栏识别、文件面板、拖放、下载归属、
真人接手和对外动作审批。特别是不同 macOS/应用的标准面板 AX 标识可能不同，
当前实现遇到不认识的面板会拒绝，不能把它当作已经通过真机验收。
