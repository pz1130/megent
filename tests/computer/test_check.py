# tests/computer/test_check.py
from types import SimpleNamespace

from megent.computer.browser import POLICY, BrowserInstances
from megent.computer.check import ComputerCheck
from megent.computer.downloads import DownloadLedger
from megent.computer.hold import ComputerHold
from megent.control.client_api import ClientApi
from megent.drawers import Drawer
from megent.tasks.store import TaskState as S
from tests.computer.fakes import FakeComputer


def make(home, settings, conn, tasks, **api_kw):
    api = FakeComputer(**api_kw)
    b = BrowserInstances(home, settings, api)
    b.ensure_dirs()
    for d in ("work", "personal"):
        b.write_prefs(d)
    dl = DownloadLedger(conn, home, ComputerHold(conn, settings, api, tasks))
    return ComputerCheck(settings, api, b, dl, installed_apps=lambda: set(), read_policy=lambda _: dict(POLICY)), api


async def test_quick_flags_missing_permission_and_small_screen(home, settings, conn, tasks):
    c, api = make(home, settings, conn, tasks, screen_w=1024)
    api.perms["screen_recording"] = False
    whats = [p.what for p in await c.quick()]
    assert any("屏幕录制" in w for w in whats) and any("1280" in w for w in whats)


async def test_full_flags_feishu_desktop(home, settings, conn, tasks):
    c, api = make(home, settings, conn, tasks)
    c._installed_apps = lambda: {"com.bytedance.lark"}
    c._browser.policy_ok = lambda read=None: []
    assert any("飞书" in p.what for p in await c.full())


async def test_helper_down(home, settings, conn, tasks):
    c, api = make(home, settings, conn, tasks)
    api.down = True
    assert [p.key for p in await c.quick()] == ["computer.helper_down"]


async def test_quick_catches_unmanaged_browser(home, settings, conn, tasks, history):
    c, api = make(home, settings, conn, tasks)
    c._read_policy = lambda _: {}
    assert any(p.key == "computer.policy_missing" for p in await c.quick())

    settings.set("computer.enabled", True)
    hold = ComputerHold(conn, settings, api, tasks, check=c)
    t = tasks.create(history.new_session("x"), "a", "client", drawer=Drawer.WORK, prompt_version="stage4-1")
    tasks.transition(t.id, S.RUNNING, "s")
    assert await hold.acquire(t.id, "work") == "computer.disabled"
    assert settings.get("computer.enabled") is False


async def test_switch_browser_revokes_and_rechecks(home, settings, conn, tasks, history):
    from megent.cards import CardOption, CardService
    from megent.outbox import Notifier
    from tests.fakes import FakeClock

    async def push(*a):
        pass

    notifier = Notifier(conn, lambda: ["client"], push, clock=FakeClock())
    cards = CardService(conn, notifier, push)
    api = FakeComputer()
    b = BrowserInstances(home, settings, api)
    b.ensure_dirs()
    for d in ("work", "personal"):
        b.write_prefs(d)
    hold = ComputerHold(conn, settings, api, tasks)
    dl = DownloadLedger(conn, home, hold)
    # 只有 com.google.Chrome 有策略；com.google.Chrome.beta 没有策略
    check = ComputerCheck(
        settings, api, b, dl,
        installed_apps=lambda: set(),
        read_policy=lambda bid: dict(POLICY) if bid == "com.google.Chrome" else {},
    )
    settings.set("computer.enabled", True)
    t = tasks.create(history.new_session("x"), "a", "client", drawer=Drawer.WORK, prompt_version="stage4-1")
    tasks.transition(t.id, S.RUNNING, "s")
    assert await hold.acquire(t.id, "work") == ""
    assert api.token is not None

    cid = await cards.create(t.id, "computer_act", {"text": "点提交"}, [CardOption("approve", label="同意")])
    conn.execute(
        "INSERT INTO actions (task_id, generation, kind, account, target, idem_key, status, created_at, updated_at) "
        "VALUES (?, 1, 'computer_act', 'work', '{}', 'k1', 'prepared', 'x', 'x')",
        (t.id,),
    )
    aid = conn.execute("SELECT max(id) FROM actions").fetchone()[0]
    conn.execute(
        "INSERT INTO approvals (action_id, card_id, status, binding_sha256, epoch, created_at) "
        "VALUES (?, ?, 'pending', 'b', 0, 'x')",
        (aid, cid),
    )

    capi = ClientApi(
        conn, settings, None, cards, notifier, None, lambda *a: None, None,
        lambda: None, lambda *a: None, None, tasks=tasks, paths=home,
        computer=SimpleNamespace(hold=hold, takeover=None, check=check, browser=b, card_png=None),
    )
    res = await capi.call("computer.set_browser", {"bundle_id": "com.google.Chrome.beta"})
    assert res["ok"] is False and res["problems"]
    assert api.token is None and hold.row().state == "free"
    assert settings.get("computer.enabled") is False
    assert conn.execute("SELECT status FROM approvals WHERE action_id=?", (aid,)).fetchone()[0] == "void"


def test_only_forced_preferences_are_effective(monkeypatch):
    import sys
    from megent.computer.check import _read_macos_policy
    prefs = SimpleNamespace(
        CFPreferencesAppValueIsForced=lambda key, bundle: key == "URLBlocklist",
        CFPreferencesCopyAppValue=lambda key, bundle: tuple(POLICY[key]),
    )
    monkeypatch.setitem(sys.modules, "CoreFoundation", prefs)
    assert _read_macos_policy("com.google.Chrome") == {"URLBlocklist": POLICY["URLBlocklist"]}


async def test_full_ignores_personal_window_and_reports_capture_failure(home, settings, conn, tasks):
    from megent.computer.api import HelperError, Window
    check, api = make(home, settings, conn, tasks)
    win = Window(1, 100, "com.google.Chrome", "x", "normal", 0, 0, 100, 100, 0)
    api.windows_list = [win]
    captures = []
    async def failed(ids, *, expected_windows):
        captures.append(expected_windows)
        raise HelperError("not_found")
    api.capture = failed
    check._browser._process_reader = lambda pid: None
    assert "computer.capture_unavailable" in [p.key for p in await check.full()]
    assert not captures
    check._browser._process_reader = lambda pid: (
        "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome", [f"--user-data-dir={home.browser_dir('work')}"])
    assert "computer.capture_unavailable" in [p.key for p in await check.full()]
    assert captures == [[win]]
