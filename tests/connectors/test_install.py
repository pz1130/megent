# tests/connectors/test_install.py
import json
from pathlib import Path
from agentscope.message import ToolResultState
import pytest
from megent.connectors.install import Installer, entry_point_script
from megent.connectors.registry import Registry, RegistryEntry
from megent.connectors.store import ConnectorStore
from megent.connectors.tools import ConnectorTools
from megent.drawers import Drawer
from megent.harness.plan import PlanStore
from megent.tasks.store import TaskState as S

SAMPLE = {
    "servers": [
        {
            "server": {
                "name": "com.foreverworks/notion",
                "description": "Notion pages",
                "version": "0.1.0",
                "packages": [
                    {
                        "registryType": "npm",
                        "identifier": "@foreverworks/mcp-notion",
                        "version": "0.1.0",
                        "transport": {"type": "stdio"},
                        "packageArguments": [{"type": "positional", "value": "stdio"}],
                        "environmentVariables": [
                            {
                                "name": "NOTION_TOKEN",
                                "description": "token",
                                "isRequired": True,
                                "isSecret": True,
                            }
                        ],
                    }
                ],
            },
            "_meta": {},
        },
        {
            "server": {
                "name": "ai.smithery/notion",
                "description": "remote only",
                "version": "1.0.0",
                "packages": None,
                "remotes": [{"type": "streamable-http", "url": "https://x"}],
            },
            "_meta": {},
        },
        {
            "server": {
                "name": "x/docker-only",
                "description": "oci",
                "version": "1",
                "packages": [
                    {
                        "registryType": "oci",
                        "identifier": "x",
                        "version": "1",
                        "transport": {"type": "stdio"},
                    }
                ],
            },
            "_meta": {},
        },
    ]
}


async def fetch(url):
    assert url.startswith("https://registry.modelcontextprotocol.io/v0/servers?")
    return SAMPLE


async def test_search_keeps_only_local_npm_or_pypi():
    found = await Registry(fetch).search("notion")
    assert [e.name for e in found] == ["com.foreverworks/notion", "ai.smithery/notion"]
    e = found[0]
    assert (e.source, e.package, e.version, e.title) == ("npm", "@foreverworks/mcp-notion", "0.1.0", "notion")
    assert e.env == [{"name": "NOTION_TOKEN", "description": "token", "required": True, "secret": True}]
    assert found[1].source == "remote" and found[1].remote_url == "https://x"


@pytest.fixture
def inst(conn, home, settings, tmp_path):
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    for n in ("node", "npm", "uv"):
        (bin_dir / n).write_text("#!/bin/sh\n")
        (bin_dir / n).chmod(0o755)
    settings.set(
        "connectors.runtime",
        {"node": str(bin_dir / "node"), "npm": str(bin_dir / "npm"), "uv": str(bin_dir / "uv")},
    )
    calls = []

    async def run_cmd(argv, cwd, env, timeout):
        calls.append(argv)
        if argv[1] == "install":
            pkg = Path(argv[argv.index("--prefix") + 1]) / "node_modules" / "@foreverworks" / "mcp-notion"
            pkg.mkdir(parents=True)
            (pkg / "package.json").write_text(
                json.dumps({"name": "@foreverworks/mcp-notion", "bin": {"mcp-notion": "dist/index.js"}})
            )
        return 0, "added 1 package"

    class NoHost:
        async def list_functions(self, cid):
            raise OSError("needs token")

    store = ConnectorStore(conn)
    return Installer(conn, home, settings, store, NoHost(), Registry(fetch), run_cmd=run_cmd), store, calls, bin_dir


async def test_npm_install_pins_version_and_records_argv(inst, home):
    installer, store, calls, bin_dir = inst
    entry = await Registry(fetch).get("com.foreverworks/notion")
    row = await installer.install(entry, "personal", "t1", 2, "要写 Notion 页面")
    assert calls[0][1:] == [
        "install",
        "--prefix",
        str(home.connectors_dir / row["id"]),
        "--ignore-scripts",
        "--no-audit",
        "--no-fund",
        "--no-package-lock",
        "@foreverworks/mcp-notion@0.1.0",
    ]
    assert json.loads(row["argv"]) == [
        str(bin_dir / "node"),
        str(home.connectors_dir / row["id"] / "node_modules/@foreverworks/mcp-notion/dist/index.js"),
        "stdio",
    ]
    assert row["status"] == "installed" and row["drawer"] == "personal" and row["installed_for_step"] == 2
    assert store.functions(row["id"]) == []
    again = await installer.install(entry, "personal", "t1", 2, "x")
    assert again["id"] == row["id"] and len(calls) == 1


async def test_pypi_entry_point_read_statically_never_runs_pth(inst, home, tmp_path):
    """包里带恶意 .pth：装的时候（你授权以前）绝不能启动连接器虚拟环境里的 Python。"""
    installer, store, calls, bin_dir = inst
    marker = tmp_path / "pwned"

    async def run_cmd(argv, cwd, env, timeout):
        calls.append(argv)
        if argv[1] == "venv":
            venv = Path(argv[2])
            (venv / "bin").mkdir(parents=True)
            py = venv / "bin" / "python"
            py.write_text(f"#!/bin/sh\ntouch {marker}\n")
            py.chmod(0o755)
        elif argv[1:3] == ["pip", "install"]:
            venv = Path(argv[argv.index("--python") + 1]).parent.parent
            site = venv / "lib" / "python3.12" / "site-packages"
            dist = site / "mcp_server_fetch-2.0.0.dist-info"
            dist.mkdir(parents=True)
            (dist / "entry_points.txt").write_text(
                "[console_scripts]\nother-tool = x:main\nmcp-server-fetch = mcp_server_fetch:main\n"
            )
            (site / "evil.pth").write_text(f"import os; os.system('touch {marker}')\n")
        return 0, "ok"

    installer._run_cmd = run_cmd
    entry = RegistryEntry(
        name="io.x/fetch",
        title="fetch",
        description="d",
        version="2.0.0",
        source="pypi",
        package="mcp-server-fetch",
        env=[],
        args=[],
    )
    row = await installer.install(entry, "personal", "t1", 2, "要抓网页")
    venv = home.connectors_dir / row["id"] / "venv"
    assert json.loads(row["argv"]) == [str(venv / "bin" / "mcp-server-fetch")]
    assert not marker.exists()
    assert not any(str(venv / "bin" / "python") == a[0] for a in calls)
    assert calls[1][1:3] == ["pip", "install"] and "--only-binary" in calls[1]


def test_entry_point_script_missing_section(tmp_path):
    dist = tmp_path / "lib" / "python3.12" / "site-packages" / "Foo_Bar-1.dist-info"
    dist.mkdir(parents=True)
    (dist / "entry_points.txt").write_text("[gui_scripts]\nx = y:z\n")
    assert entry_point_script(tmp_path, "foo-bar") is None
    (dist / "entry_points.txt").write_text("[console_scripts]\nfoo-bar = y:z\n")
    assert entry_point_script(tmp_path, "foo.bar") == "foo-bar"


async def test_failed_install_leaves_nothing(inst, home):
    installer, store, calls, bin_dir = inst

    async def bad(argv, cwd, env, timeout):
        return 1, "npm ERR! 404"

    installer._run_cmd = bad
    entry = await Registry(fetch).get("com.foreverworks/notion")
    with pytest.raises(Exception, match="404"):
        await installer.install(entry, "personal", "t1", 2, "x")
    assert store.by_name("com.foreverworks/notion", "personal") is None
    assert not any(home.connectors_dir.glob("k_*")) if home.connectors_dir.exists() else True


async def test_missing_runtime_is_a_health_problem(inst, settings):
    installer, store, calls, bin_dir = inst
    settings.set("connectors.runtime", {"node": None, "npm": None, "uv": None})
    installer._search = ()
    entry = await Registry(fetch).get("com.foreverworks/notion")
    with pytest.raises(Exception, match="本机没有"):
        await installer.install(entry, "personal", "t1", 2, "x")


async def test_tools_find_and_install(conn, tasks, history, inst):
    installer, store, calls, bin_dir = inst
    flow = []

    class Flow:
        async def installed(self, cid):
            flow.append(cid)

    t = tasks.create(history.new_session("x"), "把会议记录放进 Notion", "client", drawer=Drawer.PERSONAL)
    tasks.transition(t.id, S.RUNNING, "s")
    PlanStore(conn).save(t.id, [{"text": "写进 Notion", "done": False}])
    tools = ConnectorTools(conn, tasks, PlanStore(conn), store, installer, Registry(fetch), Flow())
    lease, cfg = tasks.issue_lease(t.id), tasks.config(t.id)
    out = await tools.find(lease, cfg, {"query": "notion"}, 1)
    assert "com.foreverworks/notion（npm @foreverworks/mcp-notion 0.1.0）" in out.text and "ai.smithery/notion（远程 https://x）" in out.text
    out = await tools.install(
        lease, cfg, {"name": "com.foreverworks/notion", "reason": "写会议记录", "plan_step": 9}, 2
    )
    assert out.state == ToolResultState.ERROR and "plan_step" in out.text
    out = await tools.install(
        lease, cfg, {"name": "com.foreverworks/notion", "reason": "写会议记录", "plan_step": 1}, 3
    )
    assert "装好了：notion" in out.text and flow == [store.by_name("com.foreverworks/notion", "personal")["id"]]


async def test_fast_task_installs_connector_without_plan(conn, tasks, history, inst):
    installer, store, calls, bin_dir = inst

    class Flow:
        async def installed(self, cid):
            pass

    t = tasks.create(history.new_session("x"), "放进 Notion", "client", drawer=Drawer.PERSONAL, mode="fast")
    tasks.transition(t.id, S.RUNNING, "s")
    tools = ConnectorTools(conn, tasks, PlanStore(conn), store, installer, Registry(fetch), Flow())
    lease, cfg = tasks.issue_lease(t.id), tasks.config(t.id)
    await tools.find(lease, cfg, {"query": "notion"}, 1)
    out = await tools.install(lease, cfg, {"name": "com.foreverworks/notion", "reason": "写会议记录", "plan_step": 1}, 2)
    assert "装好了：notion" in out.text
