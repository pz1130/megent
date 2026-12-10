import json
import logging

import httpx
import pytest

from megent.connectors.paste import (
    PasteBook,
    extract_arg_secrets,
    extract_url_secrets,
    looks_random,
    parse_paste,
    resolve_versions,
    substitute,
)
from megent.net.fetch import SafeFetch
from tests.fakes import FakeClock

RAND = "Zq8vN3kLp0RtY6wXc2Bm9HsJ"


def which(name):
    return {"node": "/opt/homebrew/bin/node", "mytool": "/usr/local/bin/mytool"}.get(name)


def test_three_shapes():
    a = parse_paste(
        json.dumps(
            {
                "mcpServers": {
                    "notion": {
                        "command": "npx",
                        "args": ["-y", "@notionhq/notion-mcp-server"],
                        "env": {"NOTION_TOKEN": "ntn_abc"},
                    },
                    "remote": {
                        "type": "http",
                        "url": "https://mcp.example/mcp",
                        "headers": {"Authorization": "Bearer xyz"},
                    },
                }
            }
        ),
        which=which,
    )
    assert [(i.name, i.kind) for i in a] == [("notion", "npm"), ("remote", "remote")]
    assert a[0].package == "@notionhq/notion-mcp-server" and a[0].env_names == ["NOTION_TOKEN"]
    assert [(s.where, s.ref) for s in a[0].secrets] == [("env", "NOTION_TOKEN")]
    assert [(s.where, s.ref, s.value) for s in a[1].secrets] == [("header", "Authorization", "Bearer xyz")]
    b = parse_paste(json.dumps({"command": "uvx", "args": ["mcp-server-time"]}), which=which)
    assert b[0].kind == "pypi" and b[0].package == "mcp-server-time"
    c = parse_paste(json.dumps({"url": "https://x.example/sse", "type": "sse"}), which=which)
    assert c[0].kind == "remote" and c[0].remote_type == "sse"
    with pytest.raises(ValueError):
        parse_paste("not json", which=which)


def test_arg_secrets_extracted():
    argv, secrets, refused = extract_arg_secrets(
        ["--api-key", RAND, f"--token={RAND}", "-k", "abc", "--verbose", "sk-live-123"]
    )
    assert refused is None
    assert argv == [
        "--api-key",
        "${secret:ARG_1}",
        "--token=${secret:ARG_2}",
        "-k",
        "${secret:ARG_3}",
        "--verbose",
        "${secret:ARG_4}",
    ]
    assert [s.value for s in secrets] == [RAND, RAND, "abc", "sk-live-123"]


def test_url_secrets_extracted():
    url, secrets = extract_url_secrets(f"https://user:pw@api.example.com/v1/{RAND}/x?key=abc&lang=zh")
    assert url == "https://${secret:ARG_1}@api.example.com/v1/${secret:ARG_2}/x?key=${secret:ARG_3}&lang=zh"
    assert [s.value for s in secrets] == ["user:pw", RAND, "abc"]


def test_embedded_secret_refused():
    _, _, refused = extract_arg_secrets(["--port", "3000", '--config={"key":"abc"}'])
    assert refused == ("connector.embedded_secret_refused", {"n": 3})
    _, _, refused = extract_arg_secrets(["--opts=foo,ghp_abcdefghijklmnop"])
    assert refused[0] == "connector.embedded_secret_refused"


def test_looks_random():
    assert looks_random(RAND, 20) and not looks_random("my-very-long-config-name", 20)
    assert not looks_random("/Users/someone/Documents/a", 20) and not looks_random("aaaaaaaaaaaaaaaaaaaaaaaa", 20)


async def test_npx_variants_pinned():
    items = parse_paste(
        json.dumps(
            {
                "mcpServers": {
                    "a": {"command": "npx", "args": ["-y", "pkg-a@latest", "--x"]},
                    "b": {"command": "npx", "args": ["--yes", "-p", "@scope/pkg-b@1.2.3", "run-b", "arg"]},
                    "c": {"command": "/usr/local/bin/npx", "args": ["@scope/pkg-c"]},
                    "d": {"command": "uvx", "args": ["--from", "pkg-d==0.4.0", "serve-d"]},
                    "e": {"command": "pipx", "args": ["run", "pkg-e"]},
                }
            }
        ),
        which=which,
    )
    got = {i.name: (i.kind, i.package, i.version, i.bin, i.argv) for i in items}
    assert got["a"] == ("npm", "pkg-a", "latest", None, ["--x"])
    assert got["b"] == ("npm", "@scope/pkg-b", "1.2.3", "run-b", ["arg"])
    assert got["c"] == ("npm", "@scope/pkg-c", None, None, [])
    assert got["d"] == ("pypi", "pkg-d", "0.4.0", "serve-d", [])
    assert got["e"] == ("pypi", "pkg-e", None, None, [])

    def handler(req):
        if req.headers["host"] == "registry.npmjs.org":
            return httpx.Response(200, json={"version": "9.9.9"})
        return httpx.Response(200, json={"info": {"version": "2.0.1"}})

    async def resolve(host, port):
        return ["93.184.216.34"]

    await resolve_versions(items, SafeFetch(resolver=resolve, transport=httpx.MockTransport(handler)))
    assert {i.name: i.version for i in items} == {"a": "9.9.9", "b": "1.2.3", "c": "9.9.9", "d": "0.4.0", "e": "2.0.1"}


def test_windows_cmd_refused():
    it = parse_paste(json.dumps({"command": "cmd", "args": ["/c", "npx", "-y", "x"]}), which=which)[0]
    assert it.refused == ("connector.windows_refused", {})


def test_container_refused():
    it = parse_paste(json.dumps({"command": "docker", "args": ["run", "-i", "mcp/x"]}), which=which)[0]
    assert it.refused == ("connector.container_refused", {})


def test_command_kept_as_is_with_warnings():
    it = parse_paste(json.dumps({"command": "node", "args": ["/Users/someone/mcp/index.js", "--api-key", RAND]}), which=which)[0]
    assert it.kind == "command" and it.argv == ["/opt/homebrew/bin/node", "/Users/someone/mcp/index.js", "--api-key", "${secret:ARG_1}"]
    assert {"connector.command_unmanaged", "connector.args_secret_hint", "connector.unofficial_warning"} <= set(it.warnings)
    assert RAND not in json.dumps(it.view(), ensure_ascii=False)


def test_substitute_and_pastebook():
    assert substitute("--k=${secret:ARG_1}", {"ARG_1": "v"}) == "--k=v"
    with pytest.raises(KeyError):
        substitute("${secret:ARG_2}", {})
    clock = FakeClock()
    book = PasteBook(clock=clock)
    pid = book.put([])
    assert book.get(pid) == []
    clock.t += 601
    with pytest.raises(KeyError):
        book.get(pid)


@pytest.fixture
def admin_env(conn, home, settings, tmp_path):
    from megent.cards import CardService
    from megent.connectors.admin import ConnectorAdmin
    from megent.connectors.host import ConnectorHost
    from megent.connectors.store import ConnectorStore
    from megent.keychain import KnownSecrets
    from megent.outbox import Notifier
    from tests.fakes import FakeKeychain

    async def push(kind, data):
        pass

    kc, known = FakeKeychain(), KnownSecrets()
    host = ConnectorHost(conn, home, kc, settings, user_home=tmp_path, use_sandbox=False)

    async def no_list(cid):
        raise OSError("not started in test")

    host.list_functions = no_list
    cards = CardService(conn, Notifier(conn, lambda: [], push), push)
    a = ConnectorAdmin(conn, ConnectorStore(conn), None, cards, host=host, settings=settings, keychain=kc, known=known)
    return a, kc, known, host


async def test_add_pasted_command_keeps_secrets_out_of_db_and_logs(admin_env, conn, caplog, tmp_path):
    a, kc, known, host = admin_env
    script = tmp_path / "srv" / "index.js"
    script.parent.mkdir()
    script.write_text("//")
    it = parse_paste(
        json.dumps({"command": "node", "args": [str(script), "--api-key", RAND], "env": {"MY_TOKEN": "tok-123456"}}),
        which=which,
    )[0]
    caplog.set_level(logging.DEBUG)
    row = await a.add_pasted(it, drawer="work")
    assert (row["kind"], row["source"], row["added_by"], row["origin"], row["tree_sha256"]) == (
        "local_command",
        "command",
        "user",
        "pasted",
        None,
    )
    dump = "\n".join(str(r) for r in conn.execute("SELECT * FROM connectors"))
    assert RAND not in dump and "tok-123456" not in dump and RAND not in caplog.text
    assert kc.data[f"connector:{row['id']}:ARG_1"] == RAND and kc.data[f"connector:{row['id']}:MY_TOKEN"] == "tok-123456"
    assert RAND in known.values()
    argv, extra = await host.launch_argv(row["id"])
    assert argv[-1] == RAND and script.parent in extra and argv[0] == "/opt/homebrew/bin/node"


async def test_unmark_puts_value_back_and_mark_adds(admin_env, conn):
    a, kc, *_ = admin_env
    it = parse_paste(json.dumps({"command": "node", "args": ["/x.js", f"--token={RAND}", "plainvalue"]}), which=which)[0]
    row = await a.add_pasted(it, drawer="work", unmark=["ARG_1"], mark_args=[2])
    argv = json.loads(row["argv"])
    assert argv[2] == f"--token={RAND}" and argv[3] == "${secret:ARG_2}"
    assert kc.data[f"connector:{row['id']}:ARG_2"] == "plainvalue"
    it2 = parse_paste(json.dumps({"command": "node", "args": ["/x.js"], "env": {"T": "v"}}), which=which)[0]
    with pytest.raises(ValueError):
        await a.add_pasted(it2, drawer="work", unmark=["T"])
