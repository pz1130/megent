# tests/computer/test_browser.py
import json

from megent.computer.api import Window
from megent.computer.browser import POLICY, BrowserInstances
from tests.computer.fakes import FakeComputer


def test_policy_blocks_devtools_feishu_and_new_profiles():
    assert POLICY["DeveloperToolsAvailability"] == 2 and POLICY["ExtensionInstallBlocklist"] == ["*"]
    assert "javascript:*" in POLICY["URLBlocklist"] and "*.feishu.cn" in POLICY["URLBlocklist"]
    assert POLICY["BrowserAddPersonEnabled"] is False and POLICY["BrowserGuestModeEnabled"] is False


def test_prefs_written_only_when_not_running(home, settings):
    b = BrowserInstances(home, settings, FakeComputer())
    b.ensure_dirs()
    assert b.write_prefs("work") and b.prefs_ok("work")
    prefs = json.loads((home.browser_dir("work") / "Default" / "Preferences").read_text())
    assert prefs["download"] == {"default_directory": str(home.downloads_dir("work")), "prompt_for_download": False}
    (home.browser_dir("work") / "SingletonLock").write_text("")
    assert b.write_prefs("work") is False


async def test_open_records_pid_and_reuses_it(home, settings):
    c = FakeComputer()
    await c.set_token("t")
    b = BrowserInstances(home, settings, c)
    b.ensure_dirs()
    pid = await b.open("t", "work", "https://example.com/")
    assert c.opened[-1][2] is True and f"--user-data-dir={home.browser_dir('work')}" in c.opened[-1][1]
    b = BrowserInstances(home, settings, c, process_reader=lambda _: (
        "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome", [f"--user-data-dir={home.browser_dir('work')}"]))
    wins = [Window(1, pid, "com.google.Chrome", "x", "normal", 0, 0, 800, 600, 0)]
    assert b.instance_pid("work", wins) == pid and b.instance_pid("personal", wins) is None
    c.windows_list = wins
    pid2 = await b.open("t", "work", "https://example.com/2")
    assert pid2 == pid and c.opened[-1][2] is True


def test_policy_ok_and_profile_count(home, settings):
    b = BrowserInstances(home, settings, FakeComputer())
    b.ensure_dirs()
    assert set(b.policy_ok(lambda _: {})) == set(POLICY)
    assert b.policy_ok(lambda _: dict(POLICY)) == []
    assert b.profile_count("work") == 0
    (home.browser_dir("work") / "Local State").write_text(
        json.dumps({"profile": {"info_cache": {"Default": {}, "Profile 1": {}}}}),
        encoding="utf-8",
    )
    assert b.profile_count("work") == 2


def test_policy_command_opens_private_managed_profile(home, settings):
    import plistlib
    from pathlib import Path
    b = BrowserInstances(home, settings, FakeComputer())
    (command,) = b.policy_commands()
    op, name = command
    path = Path(name)
    assert op == "open" and path.parent == home.computer_dir
    assert path.stat().st_mode & 0o077 == 0
    profile = plistlib.loads(path.read_bytes())
    payload, = profile["PayloadContent"]
    assert payload["PayloadType"] == b.bundle_id
    assert all(payload[key] == value for key, value in POLICY.items())


def test_pid_requires_exact_owned_profile_and_browser_executable(home, settings):
    pid = 123
    windows = [Window(1, pid, "com.google.Chrome", "x", "normal", 0, 0, 800, 600, 0)]
    expected = f"--user-data-dir={home.browser_dir('work')}"
    chrome = "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"
    for exe, args in [
        ("/tmp/Google Chrome", [expected]),
        (chrome, [expected + "-other"]),
        (chrome, [expected, "--user-data-dir=/other"]),
        (chrome, [expected, "--type=renderer"]),
    ]:
        browser = BrowserInstances(home, settings, FakeComputer(), process_reader=lambda _: (exe, args))
        assert browser.instance_pid("work", windows) is None
