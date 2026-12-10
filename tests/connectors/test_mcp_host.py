# tests/connectors/test_mcp_host.py
import json
import sys
from pathlib import Path
import pytest
from megent.connectors.host import ConnectorHost, ConnectorTampered, connector_env, sandbox_profile, tree_sha256
from megent.connectors.mcp import McpError, McpGone, McpSession, McpTimeout
from tests.fakes import FakeKeychain

SERVER = str(Path(__file__).with_name("fake_mcp_server.py"))


def argv():
    return [sys.executable, SERVER]


async def session(tmp_path, mode="normal", timeout=5.0):
    s = McpSession(start_timeout=timeout)
    await s.start(argv(), {"FAKE_MODE": mode, "PATH": "/usr/bin:/bin"}, tmp_path, None)
    return s


async def test_initialize_list_and_call(tmp_path):
    s = await session(tmp_path)
    tools = await s.list_tools()
    assert [t["name"] for t in tools] == ["search_pages", "create_page", "delete_page"]
    r = await s.call("create_page", {"title": "周报"}, timeout=5)
    assert r["content"][0]["text"] == 'ok {"title": "周报"}'
    await s.stop()


async def test_server_request_gets_not_supported_and_server_survives(tmp_path):
    """服务器在 initialize 以后发来 roots/list：客户端回"不支持"，服务器收到这个响应不能崩。"""
    s = await session(tmp_path)
    await s.list_tools()
    replies = json.loads((await s.call("responses", {}, timeout=5))["content"][0]["text"])
    assert replies == [{"jsonrpc": "2.0", "id": 99, "error": {"code": -32601, "message": "not supported"}}]
    assert (await s.call("create_page", {"title": "还活着"}, timeout=5))["content"][0]["text"].startswith("ok")
    await s.stop()


async def test_non_json_stdout_lines_are_skipped(tmp_path):
    s = await session(tmp_path, "noisy")
    assert (await s.call("x", {"a": 1}, timeout=5))["content"][0]["text"].startswith("ok")
    await s.stop()


async def test_error_reply_raises(tmp_path):
    s = await session(tmp_path)
    with pytest.raises(McpError, match="boom"):
        await s.call("boom", {}, timeout=5)
    await s.stop()


async def test_hung_call_kills_process_and_is_unknown(tmp_path):
    s = await session(tmp_path, "hang")
    with pytest.raises(McpTimeout):
        await s.call("x", {}, timeout=0.5)
    assert s.returncode is not None


async def test_crash_is_gone(tmp_path):
    s = await session(tmp_path, "crash")
    with pytest.raises(McpGone):
        await s.call("x", {}, timeout=5)


def test_env_is_clean(tmp_path):
    env = connector_env([Path("/opt/homebrew/bin")], tmp_path, {"NOTION_TOKEN": "secret"})
    assert set(env) == {"PATH", "HOME", "LANG", "TMPDIR", "NOTION_TOKEN"}
    assert env["PATH"] == "/opt/homebrew/bin:/usr/bin:/bin" and env["HOME"] == str(tmp_path / "home")


def test_profile_denies_private_places_and_other_connectors(home, tmp_path):
    own = home.connectors_dir / "k_00000001"
    text = sandbox_profile(home, tmp_path, own, [Path("/opt/homebrew")])
    lines = text.splitlines()
    assert lines[:3] == ["(version 1)", "(allow default)", "(deny file-read* file-write*)"]
    assert '(allow file-read* (subpath "/usr"))' in lines and '(allow file-read* (subpath "/opt/homebrew"))' in lines
    user = tmp_path.resolve()
    assert f'(deny file-read* file-write* (subpath "{user / ".ssh"}"))' in lines
    deny_conn = lines.index(f'(deny file-read* file-write* (subpath "{home.connectors_dir.resolve(strict=False)}"))')
    own_r = own.resolve(strict=False)
    own_read = lines.index(f'(allow file-read* (subpath "{own_r}"))')
    assert own_read > deny_conn
    assert f'(allow file-read* file-write* (subpath "{own_r / "home"}"))' in lines
    assert f'(allow file-read* file-write* (subpath "{own_r}"))' not in lines
    assert '(deny network-outbound (remote ip "localhost:*"))' in lines


def test_profile_never_includes_jc_folders(home, settings, tmp_path):
    w = tmp_path / "w"
    w.mkdir()
    settings.set("files.folders", [{"path": str(w), "drawer": "work", "access": "read"}])
    text = sandbox_profile(home, tmp_path, home.connectors_dir / "k_1", [])
    assert str(w.resolve()) not in text


def test_tree_hash_ignores_home_and_tmp(tmp_path):
    (tmp_path / "node_modules").mkdir()
    (tmp_path / "node_modules" / "index.js").write_text("ok")
    (tmp_path / "home").mkdir()
    (tmp_path / "tmp").mkdir()
    before = tree_sha256(tmp_path)
    (tmp_path / "home" / "cache").write_text("x")
    (tmp_path / "tmp" / "t").write_text("y")
    assert tree_sha256(tmp_path) == before
    (tmp_path / "node_modules" / "index.js").write_text("evil")
    assert tree_sha256(tmp_path) != before


def test_tree_hash_hashes_symlinks_without_following(tmp_path):
    outside = tmp_path.parent / f"{tmp_path.name}_outside"
    outside.mkdir(exist_ok=True)
    (outside / "big").write_text("a")
    d = tmp_path / "c"
    (d / "node_modules" / ".bin").mkdir(parents=True)
    (d / "node_modules" / ".bin" / "tool").symlink_to("../pkg/cli.js")
    (d / "node_modules" / "out").symlink_to(outside)
    before = tree_sha256(d)
    (outside / "big").write_text("changed outside")
    assert tree_sha256(d) == before
    (d / "node_modules" / ".bin" / "tool").unlink()
    (d / "node_modules" / ".bin" / "tool").symlink_to("/tmp/evil.js")
    assert tree_sha256(d) != before


@pytest.fixture
def host(conn, home, settings, tmp_path):
    conn.execute(
        "INSERT INTO connectors (id, name, title, source, package, version, drawer, status, env, argv, created_at)"
        " VALUES ('k_00000001', 'x/fake', 'fake', 'pypi', 'fake', '1', 'personal', 'authorized',"
        " '[{\"name\": \"FAKE_TOKEN\", \"required\": true, \"secret\": true}]', ?, 'x')",
        (json.dumps(argv()),),
    )
    kc = FakeKeychain({"connector:k_00000001:FAKE_TOKEN": "tok"})
    return ConnectorHost(conn, home, kc, settings, user_home=tmp_path, use_sandbox=False)


async def test_plugin_program_checked_against_plugin_fingerprint(host, conn, home):
    pdir = home.plugins_dir / "p_00000001"
    pdir.mkdir(parents=True)
    server = pdir / "server.py"
    server.write_text(Path(SERVER).read_text())
    from megent.skills.fingerprint import skill_tree_sha256
    conn.execute(
        "INSERT INTO plugins (id, name, drawer, source, tree_sha256, imported_at, updated_at)"
        " VALUES ('p_00000001', 'x', 'work', 'file', ?, 't', 't')",
        (skill_tree_sha256(pdir),),
    )
    conn.execute(
        "INSERT INTO connectors (id, name, title, source, package, version, drawer, status, env, argv, created_at, kind, plugin_root)"
        " VALUES ('k_000000p1', 'p', 'p', 'command', '', '', 'work', 'authorized', '[]', ?, 't', 'local_command', 'p_00000001')",
        (json.dumps([sys.executable, str(server)]),),
    )
    assert await host.list_functions("k_000000p1")
    await host.stop("k_000000p1")
    server.write_text(server.read_text() + "\n# changed\n")
    with pytest.raises(ConnectorTampered):
        await host.list_functions("k_000000p1")
    assert host.health_problems()[0]["connector_id"] == "k_000000p1"


async def test_host_passes_only_own_token(host, monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "should-not-leak")
    r = await host.call("k_00000001", "env", {})
    env = json.loads(r["content"][0]["text"])
    assert env["FAKE_TOKEN"] == "tok" and "ANTHROPIC_API_KEY" not in env
    await host.stop_all()


async def test_idle_process_is_reaped(host):
    t = {"now": 0.0}
    host._clock = lambda: t["now"]
    await host.call("k_00000001", "x", {})
    t["now"] = 601
    assert await host.reap_idle() == 1


async def test_tampered_code_refuses_to_start(host, conn, home):
    d = home.connectors_dir / "k_00000001"
    d.mkdir(parents=True, exist_ok=True)
    (d / "code.js").write_text("ok")
    conn.execute("UPDATE connectors SET tree_sha256=? WHERE id='k_00000001'", (tree_sha256(d),))
    (d / "code.js").write_text("changed by someone else")
    with pytest.raises(ConnectorTampered):
        await host.call("k_00000001", "x", {})


@pytest.mark.skipif(sys.platform != "darwin", reason="sandbox-exec 只有 macOS 有")
async def test_connector_cannot_touch_another_connector(conn, home, settings, tmp_path):
    other = home.connectors_dir / "k_00000009"
    other.mkdir(parents=True)
    (other / "index.js").write_text("B 的代码")
    conn.execute(
        "INSERT INTO connectors (id, name, title, source, package, version, drawer, status, argv, created_at)"
        " VALUES ('k_00000003', 'x/f3', 'f3', 'pypi', 'f', '1', 'personal', 'authorized', ?, 'x')",
        (json.dumps(argv()),),
    )
    h = ConnectorHost(
        conn, home, FakeKeychain(), settings, user_home=tmp_path, use_sandbox=True,
        extra_read=[Path(sys.prefix), Path(sys.base_prefix), Path(SERVER).parent],
    )
    r = await h.call("k_00000003", "read", {"path": str(other / "index.js")})
    assert r["content"][0]["text"].startswith("DENIED")
    own = home.connectors_dir / "k_00000003" / "home" / "note.txt"
    own.parent.mkdir(parents=True, exist_ok=True)
    own.write_text("自己的")
    r = await h.call("k_00000003", "read", {"path": str(own)})
    assert r["content"][0]["text"] == "自己的"
    await h.stop_all()


@pytest.mark.skipif(sys.platform != "darwin", reason="sandbox-exec 只有 macOS 有")
async def test_sandbox_blocks_documents(conn, home, settings, tmp_path):
    (tmp_path / "Documents").mkdir()
    (tmp_path / "Documents" / "secret.txt").write_text("私密")
    conn.execute(
        "INSERT INTO connectors (id, name, title, source, package, version, drawer, status, argv, created_at)"
        " VALUES ('k_00000002', 'x/f2', 'f2', 'pypi', 'f', '1', 'personal', 'authorized', ?, 'x')",
        (json.dumps(argv()),),
    )
    h = ConnectorHost(
        conn, home, FakeKeychain(), settings, user_home=tmp_path, use_sandbox=True,
        extra_read=[Path(sys.prefix), Path(sys.base_prefix), Path(SERVER).parent],
    )
    r = await h.call("k_00000002", "read", {"path": str(tmp_path / "Documents" / "secret.txt")})
    assert r["content"][0]["text"].startswith("DENIED")
    await h.stop_all()


@pytest.mark.skipif(sys.platform != "darwin", reason="sandbox-exec 只有 macOS 有")
async def test_sandbox_denies_unlisted_private_files(conn, home, settings, tmp_path):
    """没进黑名单的私人文件（~/.netrc、~/.kube/config）也读不到：文件默认就拒。"""
    (tmp_path / ".kube").mkdir()
    (tmp_path / ".kube" / "config").write_text("token: abc")
    (tmp_path / ".netrc").write_text("machine x login y password z")
    conn.execute(
        "INSERT INTO connectors (id, name, title, source, package, version, drawer, status, argv, created_at)"
        " VALUES ('k_00000004', 'x/f4', 'f4', 'pypi', 'f', '1', 'personal', 'authorized', ?, 'x')",
        (json.dumps(argv()),),
    )
    h = ConnectorHost(
        conn, home, FakeKeychain(), settings, user_home=tmp_path, use_sandbox=True,
        extra_read=[Path(sys.prefix), Path(sys.base_prefix), Path(SERVER).parent],
    )
    for f in (tmp_path / ".kube" / "config", tmp_path / ".netrc"):
        r = await h.call("k_00000004", "read", {"path": str(f)})
        assert r["content"][0]["text"].startswith("DENIED"), f
    r = await h.call("k_00000004", "create_page", {"title": "还能正常工作"})
    assert r["content"][0]["text"].startswith("ok")
    await h.stop_all()
