from megent.paths import Paths

def test_layout_under_megent_home(home, tmp_path):
    assert home.db == tmp_path / "megent.db"
    assert home.run_dir == tmp_path / "run"
    assert home.lock_file == tmp_path / "run" / "control.lock"
    assert home.client_socket == tmp_path / "run" / "client.sock"
    assert home.agent_socket == tmp_path / "run" / "agent.sock"
    assert home.logs == tmp_path / "logs"
    assert home.tasks_root == tmp_path / "tasks"

def test_run_dir_is_private(home):
    assert home.run_dir.is_dir()
    assert home.run_dir.stat().st_mode & 0o777 == 0o700

def test_sockets_in_tests_fit_the_macos_limit_even_with_a_long_test_name(home):
    import os
    assert len(os.fsencode(home.client_socket.resolve())) <= 103      # conftest 把临时目录换到 /tmp 下了

def test_task_dirs_created_and_agent_cwd_private(home, tmp_path):
    d = home.task_dirs("t_1")
    assert d.work == tmp_path / "tasks" / "t_1" / "work" and d.work.is_dir()
    assert d.agent_cwd == tmp_path / "tasks" / "t_1" / "agent_cwd" and d.agent_cwd.is_dir()
    assert d.agent_cwd.stat().st_mode & 0o777 == 0o700

def test_default_home_without_env(monkeypatch, tmp_path):
    monkeypatch.delenv("MEGENT_HOME", raising=False)
    monkeypatch.setattr("pathlib.Path.home", classmethod(lambda cls: tmp_path))
    p = Paths.from_env()
    assert p.home == tmp_path / "Library" / "Application Support" / "MEgent"
    assert p.logs == tmp_path / "Library" / "Logs" / "MEgent"

import stat

def test_stage1_dirs_exist_and_private(home):
    for d in (home.import_dir, home.snapshots_dir, home.exports_dir):
        assert d.is_dir()
        assert stat.S_IMODE(d.stat().st_mode) == 0o700
    assert home.forget_list_file == home.home / "forget-list.jsonl"


def test_stage2_dirs(home):
    import stat
    assert home.file_snapshots_root.is_dir() and home.pkg_cache.is_dir() and home.delivered_root.is_dir()
    assert home.returned_root.is_dir()
    for d in (home.file_snapshots_root, home.pkg_cache, home.delivered_root, home.returned_root):
        assert stat.S_IMODE(d.stat().st_mode) == 0o700
    td = home.task_dirs("t_abc")
    assert td.jobs == home.tasks_root / "t_abc" / "jobs" and td.jobs.is_dir()
    assert stat.S_IMODE(td.jobs.stat().st_mode) == 0o700


def test_plugins_dir_outside_home(home):
    assert home.plugins_dir == home.home.parent / (home.home.name + "-plugins")
    assert not home.plugins_dir.is_relative_to(home.home)
