import asyncio
import sys
from pathlib import Path
import pytest
from megent.hostrun.backend import EXIT_TIMEOUT, HostTaskSandbox, SandboxUnavailable
from megent.hostrun.procs import ProcRegistry

PY = (Path(sys.prefix).resolve(), Path(sys.base_prefix).resolve())


@pytest.fixture
async def sb(home, settings, tmp_path):
    reg = ProcRegistry(home, "boot1")
    user_home = tmp_path / "u"
    user_home.mkdir()
    s = HostTaskSandbox(
        home,
        settings,
        reg,
        "t1",
        1,
        home.task_dirs("t1").work,
        "work",
        user_home=user_home,
        extra_read=PY,
    )
    await s.start()
    yield s
    await s.stop()


async def test_env_carries_system_proxy(sb, monkeypatch):
    import megent.hostrun.profile as prof
    assert "HTTPS_PROXY" not in sb.backend._build_env()
    monkeypatch.setattr(prof, "system_proxy", lambda: {"http": "http://127.0.0.1:1082", "https": "http://127.0.0.1:1082"})
    env = sb.backend._build_env()
    assert env["HTTPS_PROXY"] == env["http_proxy"] == "http://127.0.0.1:1082"
    assert env["NO_PROXY"] == "localhost,127.0.0.1,::1"


@pytest.mark.hostsandbox
async def test_runs_in_workdir_with_clean_env(sb, monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-should-not-leak")
    r = await sb.backend.exec_shell(["/bin/sh", "-c", "pwd; env"])
    out = r.stdout.decode()
    assert r.exit_code == 0 and out.splitlines()[0] == str(sb.host_workdir.resolve())
    assert "sk-should-not-leak" not in out and "MEGENT_EXEC=boot1:t1:1" in out
    assert f"HOME={(sb.host_workdir.parent / 'home').resolve()}" in out.splitlines()


@pytest.mark.hostsandbox
async def test_read_write_inside_workdir(sb):
    await sb.backend.write_file("notes/a.txt", "你好".encode())
    assert (sb.host_workdir / "notes" / "a.txt").read_text() == "你好"
    assert await sb.backend.read_file(str(sb.host_workdir / "notes" / "a.txt")) == "你好".encode()
    assert await sb.backend.read_file("/workspace/notes/a.txt") == "你好".encode()


@pytest.mark.hostsandbox
async def test_read_through_swapped_symlink_is_refused(sb, tmp_path):
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "secret.txt").write_text("不该读到")
    (sb.host_workdir / "a").symlink_to(outside)
    with pytest.raises(PermissionError):
        await sb.backend.read_file(str(sb.host_workdir / "a" / "secret.txt"))
    with pytest.raises(PermissionError):
        await sb.backend.write_file("a/new.txt", b"x")
    assert not (outside / "new.txt").exists()


@pytest.mark.hostsandbox
async def test_write_outside_workdir_refused(sb, tmp_path):
    with pytest.raises(PermissionError):
        await sb.backend.write_file(str(tmp_path / "x.txt"), b"x")


@pytest.mark.hostsandbox
async def test_folder_of_own_drawer_readable_other_not(home, settings, tmp_path_factory):
    base = tmp_path_factory.mktemp("folders")
    w, p = base / "w", base / "p"
    w.mkdir()
    p.mkdir()
    (w / "f.txt").write_text("工作")
    (p / "f.txt").write_text("个人")
    settings.set(
        "files.folders",
        [
            {"path": str(w), "drawer": "work", "access": "read"},
            {"path": str(p), "drawer": "personal", "access": "read"},
        ],
    )
    s = HostTaskSandbox(
        home,
        settings,
        ProcRegistry(home, "b"),
        "t1",
        1,
        home.task_dirs("t1").work,
        "work",
        user_home=base,
        extra_read=PY,
    )
    await s.start()
    try:
        assert await s.backend.read_file(str(w / "f.txt")) == "工作".encode()
        with pytest.raises(PermissionError):
            await s.backend.read_file(str(p / "f.txt"))
        r = await s.backend.exec_shell(["/bin/cat", str(p / "f.txt")])
        assert r.exit_code != 0
        with pytest.raises(PermissionError):
            await s.backend.write_file(str(w / "g.txt"), b"x")
    finally:
        await s.stop()


@pytest.mark.hostsandbox
async def test_timeout_kills_the_whole_tree(sb):
    r = await sb.backend.exec_shell(["/bin/sh", "-c", "sleep 30 & sleep 30"], timeout=1.0)
    assert r.exit_code == EXIT_TIMEOUT
    await asyncio.sleep(0.5)
    assert sb._registry.find(task_id="t1") == set()


async def test_stopped_sandbox_refuses(home, settings, tmp_path):
    s = HostTaskSandbox(
        home,
        settings,
        ProcRegistry(home, "b"),
        "t1",
        1,
        home.task_dirs("t1").work,
        "work",
        user_home=tmp_path,
    )
    with pytest.raises(SandboxUnavailable):
        _ = s.backend
