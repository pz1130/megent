# tests/test_stage25_shared.py
import json
import os
from pathlib import Path
import pytest
from megent.harness import limits
from megent.settings import CLIENT_WRITABLE_KEYS, InvalidSetting


def test_limits():
    assert limits.PROC_SCAN_EVERY_S == 0.5 and limits.PROC_KILL_ROUNDS == 3
    assert limits.FILE_HELPER_MAX_BYTES == 16 * 1024 * 1024 and limits.FOLDERS_MAX == 30


def test_settings_defaults(settings):
    assert settings.get("files.folders") == [] and settings.get("host.proxy") is None
    assert "/opt/homebrew" in settings.get("host.tool_roots")
    assert {"files.folders", "host.tool_roots", "host.proxy"} <= CLIENT_WRITABLE_KEYS
    settings.set("files.folders", [{"path": "/tmp/x", "drawer": "work", "access": "read"}])
    with pytest.raises(InvalidSetting):
        settings.set("files.folders", [{"path": "/tmp/x", "drawer": "bank", "access": "read"}])
    with pytest.raises(InvalidSetting):
        settings.set("host.proxy", {"http": "socks://x"})


def test_task_dirs(home):
    d = home.task_dirs("t_1")
    for p in (d.work, d.home, d.tmp, d.tools):
        assert p.is_dir()
    assert oct(os.stat(d.home).st_mode & 0o777) == "0o700"
    assert home.procs_dir.parent == home.run_dir


def test_i18n_keys_in_both_languages():
    root = Path(__file__).parents[1] / "src/megent/i18n"
    zh, en = (json.loads((root / f).read_text()) for f in ("zh-Hans.json", "en.json"))
    for key in ("drawer.work", "health.sandbox_exec_missing", "health.folder_unreadable", "health.procs_unclean",
                "folders.err.nested_drawers", "task.folders_note", "task.workdir_moved"):
        assert key in zh and key in en, key
