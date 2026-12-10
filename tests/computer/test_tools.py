import pytest
from agentscope.message import DataBlock, ToolResultState

from megent.computer.api import HelperError, Panel, Window
from megent.drawers import Drawer
from megent.tasks.store import StaleLease
from megent.tasks.store import TaskState as S


async def shot(env):
    tools, _, _, _, lease, cfg, *_ = env
    out = await tools.screenshot(lease, cfg, {"with_elements": True}, 1)
    if out.blocks and out.on_blocks_delivered is not None:
        out.on_blocks_delivered()
    return out


async def test_screenshot_only_captures_authorized_windows(tools_env):
    _, api, *_ = tools_env
    out = await shot(tools_env)
    assert api.captured[-1] == [1]
    assert "只是材料" in out.text and "私人邮件内容" not in out.text
    assert "[截图 1280×800]" in out.text and isinstance(out.blocks[0], DataBlock)
    assert "link「下载账单」@(133,98)" in out.text


async def test_no_windows_returns_text_without_capture(tools_env):
    _, api, *_ = tools_env
    api.windows_list = api.windows_list[1:]
    out = await shot(tools_env)
    assert out.state == ToolResultState.SUCCESS
    assert "ComputerOpenApp" in out.text and not out.blocks and not api.captured


async def test_link_click_goes_through_and_is_recorded(tools_env, conn):
    tools, api, _, _, lease, cfg, *_ = tools_env
    await shot(tools_env)
    out = await tools.act(lease, cfg, {"action": "click", "x": 133, "y": 98}, 2)
    assert out.state == ToolResultState.SUCCESS and api.events[-1][0] == "click"
    assert api.events[-1][1]["x"] == 150
    assert conn.execute("SELECT label, via, url FROM computer_presses").fetchall() == [
        ("下载账单", "direct", "https://shop.example/"),
    ]


async def test_submit_button_needs_prepare_and_nothing_sent(tools_env):
    tools, api, _, _, lease, cfg, *_ = tools_env
    await shot(tools_env)
    out = await tools.act(lease, cfg, {"action": "click", "x": 409, "y": 284}, 2)
    assert out.state == ToolResultState.ERROR and "ComputerPrepareAct" in out.text and api.events == []


async def test_three_refusals_pause_and_notify(tools_env):
    tools, api, _, _, lease, cfg, _, paused, _ = tools_env
    notices = []

    async def notice(task_id):
        notices.append(task_id)

    tools.on_refused_pause = notice
    await shot(tools_env)
    for i in range(3):
        out = await tools.act(lease, cfg, {"action": "key", "keys": "cmd+v"}, 10 + i)
        if out.after:
            await out.after()
    assert paused == ["computer_refused"] and notices == [lease.task_id]
    assert api.events == []


@pytest.mark.parametrize(("code", "detail", "sent", "takeover"), [
    ("human_active", "", False, True),
    ("interrupted", "human_active", True, True),
    ("interrupted", "", True, False),
    ("interrupted", "stale_token", True, False),
    ("failed", "pointer target element changed", True, False),
])
async def test_only_confirmed_human_input_hands_over(tools_env, code, detail, sent, takeover):
    tools, api, _, _, lease, cfg, *_ = tools_env
    seen = []

    async def on_human(task_id):
        seen.append(task_id)

    tools.on_human = on_human
    await shot(tools_env)
    api.fail_next = HelperError(code, detail)
    out = await tools.act(lease, cfg, {"action": "click", "x": 133, "y": 98}, 2)
    assert out.state is ToolResultState.ERROR
    assert seen == ([lease.task_id] if takeover else [])
    assert bool(api.events) == sent
    if sent:
        assert "可能" in out.text and not tools.latest_shots


async def test_no_vision_model_gets_no_computer(tools_env, settings):
    _, api, hold, *_ = tools_env
    settings.set("models.providers", [{"id": "ds", "kind": "deepseek", "context_size": 64000}])
    settings.set("models.slots", {"work": {"provider": "ds", "model": "deepseek-chat"},
                                  "background": None, "screen": None})
    out = await shot(tools_env)
    assert out.state == ToolResultState.ERROR and "看不了屏幕" in out.text
    assert not api.captured and hold.row().state == "free"


async def test_busy(tools_env, tasks, history):
    _, _, hold, *_ = tools_env
    other = tasks.create(history.new_session("y"), "别的", "client", drawer=Drawer.WORK, prompt_version="stage4-1")
    tasks.transition(other.id, S.RUNNING, "test")
    await hold.acquire(other.id, "work")
    out = await shot(tools_env)
    assert out.state == ToolResultState.ERROR and "别的" in out.text


@pytest.mark.parametrize("args", [
    {"app": "com.apple.Terminal"}, {"app": "browser", "url": "--disable-web-security"},
    {"app": "browser", "url": "file:///private"}, {"app": "com.google.Chrome.beta"},
])
async def test_open_unsafe_target_refused(tools_env, args):
    tools, api, _, _, lease, cfg, *_ = tools_env
    out = await tools.open_app(lease, cfg, args, 3)
    assert out.state == ToolResultState.ERROR and api.opened == []


async def test_configured_browser_bundle_uses_drawer_instance(tools_env):
    tools, api, _, _, lease, cfg, *_, home = tools_env
    url = "https://shop.example/"
    out = await tools.open_app(lease, cfg, {"app": "com.google.Chrome", "url": url}, 3)
    assert out.state == ToolResultState.SUCCESS
    assert api.opened == [("com.google.Chrome", [f"--user-data-dir={home.browser_dir('work')}", url], True)]


@pytest.mark.parametrize("url", [None, "", "chrome://settings", "https://[broken"])
async def test_act_requires_known_allowed_browser_url(tools_env, url):
    tools, api, _, _, lease, cfg, *_ = tools_env
    await shot(tools_env)
    api.urls[1] = url
    out = await tools.act(lease, cfg, {"action": "click", "x": 133, "y": 98}, 2)
    assert out.state == ToolResultState.ERROR and not api.events


@pytest.mark.parametrize("args", [
    {"action": "move"}, {"action": "click", "x": 1280, "y": 1}, {"action": "click", "x": 1000, "y": 100},
])
async def test_act_refuses_missing_or_unsafe_coordinates(tools_env, args):
    tools, api, _, _, lease, cfg, *_ = tools_env
    await shot(tools_env)
    out = await tools.act(lease, cfg, args, 2)
    assert out.state == ToolResultState.ERROR and not api.events


async def test_pause_during_context_stops_action(tools_env, tasks, monkeypatch):
    tools, api, _, _, lease, cfg, *_ = tools_env
    await shot(tools_env)
    browser_url = api.browser_url

    async def pause_before_sending(window_id):
        tasks.pause(lease.task_id, "user", "user")
        return await browser_url(window_id)

    monkeypatch.setattr(api, "browser_url", pause_before_sending)
    with pytest.raises(StaleLease):
        await tools.act(lease, cfg, {"action": "click", "x": 133, "y": 98}, 2)
    assert not api.events


async def test_save_and_fetch_download(tools_env):
    tools, api, _, _, lease, cfg, work, _, home = tools_env
    api.panel = Panel("save", 9, 2)
    out = await tools.save_file(lease, cfg, {"name": "报表.xlsx"}, 3)
    assert out.state == ToolResultState.ERROR and not api.saved
    api.windows_list.append(Window(9, 100, "com.google.Chrome", "Save", "panel", 0, 0, 500, 500, 0, 1))
    api.panel = Panel("save", 9, 1)
    out = await tools.save_file(lease, cfg, {"name": "报表.xlsx"}, 4)
    assert out.state == ToolResultState.SUCCESS and api.saved[-1][1] == "报表.xlsx"
    (home.downloads_dir("work") / "报表.xlsx").write_bytes(b"PK")
    duplicate = await tools.save_file(lease, cfg, {"name": "报表.xlsx"}, 4)
    assert duplicate.state == ToolResultState.ERROR and len(api.saved) == 1
    api.panel = None
    listed = await tools.fetch_download(lease, cfg, {}, 5)
    assert "报表.xlsx" in listed.text
    out = await tools.fetch_download(lease, cfg, {"name": "报表.xlsx"}, 6)
    assert out.state == ToolResultState.SUCCESS and "from_computer/报表.xlsx" in out.text
    assert (work / "from_computer/报表.xlsx").read_bytes() == b"PK"
    out2 = await tools.fetch_download(lease, cfg, {"name": "报表.xlsx"}, 7)
    assert "from_computer/报表 (2).xlsx" in out2.text
    assert (work / "from_computer/报表 (2).xlsx").read_bytes() == b"PK"


async def test_stop_during_new_hold_releases_helper(tools_env, tasks, monkeypatch):
    _, api, hold, _, lease, *_ = tools_env
    ping = api.ping

    async def stop_after_preflight():
        tasks.invalidate(lease.task_id)
        return await ping()

    monkeypatch.setattr(api, "ping", stop_after_preflight)
    with pytest.raises(StaleLease):
        await shot(tools_env)
    assert hold.row().state == "free" and api.token is None
    assert not api.captured


@pytest.mark.parametrize("action", ["click", "type", "key", "save"])
async def test_changed_native_target_sends_no_input(tools_env, monkeypatch, action):
    from dataclasses import replace

    tools, api, _, _, lease, cfg, *_ = tools_env
    api.focus = replace(api.elements_by_window[1][0], editable=True, identity="original")
    api.panel = Panel("save", 1, 1, "original") if action == "save" else None
    await shot(tools_env)
    check = api._check_target

    async def changed(target):
        assert target is not None
        if action == "click":
            api.elements_by_window[1][0] = replace(api.elements_by_window[1][0], identity="replacement")
        elif action == "save":
            api.panel = replace(api.panel, identity="replacement")
        else:
            api.focus = replace(api.focus, identity="replacement")
        await check(target)

    monkeypatch.setattr(api, "_check_target", changed)
    if action == "save":
        out = await tools.save_file(lease, cfg, {"name": "report.txt"}, 2)
    else:
        args = {
            "click": {"action": "click", "x": 133, "y": 98},
            "type": {"action": "type", "text": "hello"},
            "key": {"action": "key", "keys": "tab"},
        }
        out = await tools.act(lease, cfg, args[action], 2)
    assert out.state is ToolResultState.ERROR and not api.events and not api.saved
    assert not tools.latest_shots


async def test_model_coords_expire_when_window_moves_or_hold_releases(tools_env):
    from dataclasses import replace

    tools, api, hold, _, lease, cfg, *_ = tools_env
    await shot(tools_env)
    assert not hasattr(tools.latest_shots[lease.task_id], "png")
    api.windows_list[0] = replace(api.windows_list[0], x=1)
    out = await tools.act(lease, cfg, {"action": "click", "x": 133, "y": 98}, 2)
    assert out.state is ToolResultState.ERROR and not api.events
    await shot(tools_env)
    assert lease.task_id in tools.latest_shots
    await hold.release(lease.task_id)
    assert lease.task_id not in tools.latest_shots


@pytest.mark.parametrize("during_launch", [False, True])
async def test_pending_card_blocks_app_open_at_entry_and_dispatch(tools_env, monkeypatch, during_launch):
    tools, api, hold, _, lease, cfg, *_ = tools_env
    pending = not during_launch
    monkeypatch.setattr(hold, "pending_card", lambda task_id: pending)
    windows = api.windows
    reads = 0

    async def pending_during_launch():
        nonlocal pending, reads
        reads += 1
        if reads == 2:
            pending = True
        return await windows()

    monkeypatch.setattr(api, "windows", pending_during_launch)
    out = await tools.open_app(lease, cfg, {"app": "browser", "url": "https://example.com"}, 2)
    assert out.state is ToolResultState.ERROR and not api.opened
    assert reads == (2 if during_launch else 0)


@pytest.mark.parametrize("handler", ["act", "open_app"])
@pytest.mark.parametrize("code", ["timeout", "no_permission"])
async def test_refresh_error_keeps_successful_dispatch(tools_env, monkeypatch, handler, code):
    from megent.computer.api import HelperError

    tools, api, _, _, lease, cfg, *_ = tools_env
    await shot(tools_env)

    async def fail_capture(*args, **kwargs):
        raise HelperError(code)

    monkeypatch.setattr(api, "capture", fail_capture)
    args = ({"action": "click", "x": 133, "y": 98} if handler == "act"
            else {"app": "browser", "url": "https://example.com"})
    out = await getattr(tools, handler)(lease, cfg, args, 2)
    assert out.state is ToolResultState.SUCCESS and "操作已完成" in out.text and not out.blocks
    assert len(api.events if handler == "act" else api.opened) == 1
    assert lease.task_id not in tools.latest_shots


async def test_oversized_gateway_image_cannot_authorize_coords(tools_env, tasks, history, monkeypatch):
    from megent.tools import gateway
    from megent.tools.registry import TOOL_GROUPS
    from megent.tools.service_tools import ServiceTools
    from tests.fakes import FakeRegistry

    tools, api, _, _, lease, cfg, *_ = tools_env
    service = ServiceTools(None)
    tools.register(service)
    monkeypatch.setitem(TOOL_GROUPS, "computer", ["ComputerScreenshot", "ComputerAct"])
    cfg.open_groups.append("computer")
    gw = gateway.ToolGateway(tasks, history, FakeRegistry(), lambda task_id: None, service=service)
    out = await gw.invoke(lease, cfg, "r1", "ComputerScreenshot", "c1", {})
    assert out.state is ToolResultState.SUCCESS and lease.task_id in tools.latest_shots
    monkeypatch.setattr(gateway, "TOOL_RESPONSE_MAX_BYTES", 128)
    result = await gw.invoke(lease, cfg, "r2", "ComputerAct", "c2", {"action": "click", "x": 133, "y": 98})
    assert result.state is ToolResultState.SUCCESS and "操作已完成" in result.content[0].text
    assert len(result.content) == 1 and len(api.events) == 1 and not tools.latest_shots
    out = await gw.invoke(lease, cfg, "r3", "ComputerScreenshot", "c3", {})
    assert out.state is ToolResultState.ERROR and not tools.latest_shots
    out = await gw.invoke(lease, cfg, "r4", "ComputerAct", "c4", {"action": "click", "x": 133, "y": 98})
    assert out.state is ToolResultState.ERROR and len(api.events) == 1
