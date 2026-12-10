from dataclasses import replace
from types import SimpleNamespace

import pytest

from megent.computer.api import HelperError, Window
from megent.computer.browser import BrowserInstances
from megent.computer.judge import Scope, authorized
from tests.computer.fakes import FakeComputer

CHROME = '/Applications/Google Chrome.app/Contents/MacOS/Google Chrome'

@pytest.fixture
def shared(home, settings):
    api = FakeComputer()
    a = Window(1, 100, 'com.google.Chrome', 'Already signed in', 'normal', 0, 0, 800, 600, 0, process_start='100:1')
    b = replace(a, id=2, title='Private window', x=800, z=1)
    api.windows_list = [a, b]
    browser = BrowserInstances(home, settings, api, process_reader=lambda pid: (CHROME, []))
    settings.set('computer.browser_mode', 'existing')
    return browser, api, a, b

async def grant(browser, index=0):
    choices = await browser.window_choices()
    return browser.share(choices[index]['id'], await browser._api.windows())

async def test_one_window_for_every_task_and_never_its_sibling(shared):
    browser, api, a, b = shared
    await grant(browser)
    assert browser.shared_window(api.windows_list) == a
    assert browser.grant['title'] == 'Already signed in'
    scope = Scope('work', browser.bundle_id, a.pid, {}, browser_window=a, restrict_browser_window=True)
    panel = replace(a, id=3, layer='panel', owner=1)
    foreign_panel = replace(panel, id=4, owner=2)
    menubar = replace(a, id=5, layer='menubar')
    assert [w.id for w in authorized([a, b, panel, foreign_panel, menubar], scope)] == [1, 3]

async def test_grant_is_saved_and_survives_a_new_browser_object_and_helper(shared, home, settings):
    browser, api, a, b = shared
    await grant(browser)
    again = BrowserInstances(home, settings, api, process_reader=lambda pid: (CHROME, []))
    again.helper_connected('first'); again.helper_connected('restarted-helper')
    assert again.shared_window(api.windows_list) == a

async def test_hidden_window_keeps_grant_but_is_not_usable(shared):
    browser, api, a, b = shared
    await grant(browser)
    assert browser.shared_window([b]) is None          # minimized / other desktop: Chrome still shows b
    assert browser.shared_hidden([b]) and browser.grant is not None
    assert browser.shared_window([a, b]) == a          # back on screen: same grant works again

async def test_closed_browser_ends_grant_and_new_process_is_never_matched(shared):
    browser, api, a, b = shared
    await grant(browser)
    browser._process_reader = lambda pid: None          # Chrome quit
    assert browser.shared_window([]) is None and browser.grant is None
    browser._process_reader = lambda pid: (CHROME, [])
    await grant(browser)
    reborn = replace(a, process_start='100:2')          # same pid and window id, new process
    assert browser.shared_window([reborn]) is None and browser.grant is None

async def test_selection_revalidates_window(shared):
    browser, api, a, b = shared
    choice = (await browser.window_choices())[0]['id']
    with pytest.raises(ValueError):
        browser.share(choice, [replace(a, process_start='100:2')])
    assert browser.grant is None

async def test_cannot_select_spoofed_browser_process(shared):
    browser, api, a, b = shared
    browser._process_reader = lambda pid: ('/tmp/imposter', [])
    assert await browser.window_choices() == []

async def test_grant_for_another_browser_is_dropped(shared, settings):
    browser, api, a, b = shared
    await grant(browser)
    settings.set('computer.browser', 'com.google.Chrome.beta')
    assert browser.shared_window(api.windows_list) is None and browser.grant is None

async def test_existing_mode_does_not_require_managed_policy_or_scan_personal_apps(home, settings, conn, tasks):
    from megent.computer.check import ComputerCheck
    from megent.computer.downloads import DownloadLedger
    from megent.computer.hold import ComputerHold
    settings.set('computer.browser_mode', 'existing')
    api = FakeComputer()
    browser = BrowserInstances(home, settings, api)
    hold = ComputerHold(conn, settings, api, tasks)
    check = ComputerCheck(settings, api, browser, DownloadLedger(conn, home, hold),
                          installed_apps=lambda: {'com.bytedance.lark'}, read_policy=lambda _: {})
    assert await check.full() == []
    api.perms['screen_recording'] = False
    assert any(p.key == 'computer.perm_screen_recording' for p in await check.quick())
    settings.set('computer.browser_mode', 'isolated')
    assert any(p.key == 'computer.policy_missing' for p in await check.quick())

async def test_tools_capture_only_selected_window_and_do_not_launch_profile(tools_env):
    tools, api, _, _, lease, cfg, *_ = tools_env
    tools.settings.set('computer.browser_mode', 'existing')
    a = Window(1, 100, 'com.google.Chrome', 'Signed in', 'normal', 0, 0, 800, 600, 0, process_start='100:1')
    b = replace(a, id=2, title='Private', z=1)
    api.windows_list = [a, b]
    tools.browser._process_reader = lambda _: (CHROME, [])
    await grant(tools.browser)
    out = await tools.screenshot(lease, cfg, {}, 1)
    assert out.blocks and api.captured[-1] == [1]
    out = await tools.open_app(lease, cfg, {'app':'browser','url':'https://example.com'}, 2)
    assert not api.opened and '地址栏' in out.text
    api.windows_list = [b]                                # granted window not on this desktop
    captured = len(api.captured)
    out = await tools.screenshot(lease, cfg, {}, 3)
    assert not out.blocks and len(api.captured) == captured and '当前桌面' in out.text
    tools.browser.unshare()
    api.windows_list = [a, b]
    scope, windows = await tools.scope(lease.task_id, str(cfg.drawer))
    assert not authorized(windows, scope)
    out = await tools.screenshot(lease, cfg, {}, 4)
    assert not out.blocks and len(api.captured) == captured
    assert 'agent 用的窗口' in out.text

async def test_task_end_keeps_the_grant(tools_env):
    tools, api, _, _, lease, cfg, *_ = tools_env
    tools.settings.set('computer.browser_mode','existing')
    window=Window(1,100,'com.google.Chrome','Signed in','normal',0,0,800,600,0,process_start='100:1')
    api.windows_list=[window]
    tools.browser._process_reader=lambda _: (CHROME,[])
    await grant(tools.browser)
    tools.conn.execute("UPDATE tasks SET state='done' WHERE id=?",(lease.task_id,))
    tools.clear_shot(lease.task_id)
    assert tools.browser.shared_window(api.windows_list) == window


CLONE = ('/private/var/folders/6g/abc/X/com.google.Chrome.code_sign_clone/code_sign_clone.g5WAHW/'
         'Google Chrome.app.bundle/Contents/MacOS/Google Chrome')


async def test_updated_chrome_running_from_signed_clone_is_listed(shared):
    browser, api, a, b = shared
    checked = []
    browser._process_reader = lambda pid: (CLONE, [CHROME, '--restart'])
    browser._signature_check = lambda pid, bid: checked.append((pid, bid)) or True
    assert [c['title'] for c in await browser.window_choices()] == ['Already signed in', 'Private window']
    assert checked == [(100, 'com.google.Chrome')]  # one check per process, then cached


async def test_clone_without_google_signature_or_not_launched_from_applications_is_refused(shared):
    browser, api, a, b = shared
    browser._process_reader = lambda pid: (CLONE, [CHROME])
    browser._signature_check = lambda pid, bid: False
    assert await browser.window_choices() == []
    browser._signed.clear()
    browser._signature_check = lambda pid, bid: True
    browser._process_reader = lambda pid: (CLONE, ['/tmp/other'])
    assert await browser.window_choices() == []
    browser._process_reader = lambda pid: ('/tmp/x.code_sign_clone/evil', [CHROME])
    assert await browser.window_choices() == []
