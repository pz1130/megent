import json

import pytest

from megent.control.client_api import API_VERSION, CLIENT_METHODS
from megent.rpc.protocol import RpcError

RAND = "Zq8vN3kLp0RtY6wXc2Bm9HsJ"


def test_api_version_and_methods():
    assert API_VERSION == 14
    assert {
        "connectors.events",
        "connectors.registry_search",
        "connectors.add_registry",
        "connectors.paste_parse",
        "connectors.paste_add",
        "connectors.remote_add",
        "connectors.reprobe",
        "connectors.confirm_tiers",
        "connectors.set_enabled",
        "connectors.set_function_enabled",
        "connectors.login",
        "connectors.logout",
    } <= CLIENT_METHODS


async def test_list_shows_state_switch_and_origin(api8):
    h = api8
    r = await h.call("connectors.remote_add", {"url": "https://open.example/mcp", "drawer": "work"})
    item = [i for i in (await h.call("connectors.list"))["items"] if i["id"] == r["id"]][0]
    assert (item["state"], item["kind"], item["added_by"], item["origin"], item["enabled"], item["unofficial"]) == (
        "awaiting_tiers",
        "remote",
        "user",
        "url",
        True,
        True,
    )
    assert all("enabled" in f and "payment" in f for f in item["functions"])
    await h.call("connectors.set_enabled", {"id": r["id"], "enabled": False})
    item = [i for i in (await h.call("connectors.list"))["items"] if i["id"] == r["id"]][0]
    assert item["state"] == "off"
    ev = (await h.call("connectors.events", {"id": r["id"]}))["items"]
    assert [e["event"] for e in ev][:2] == ["off", "added"]


async def test_paste_round_trip_never_returns_secret(api8):
    h = api8
    text = json.dumps({"mcpServers": {"t": {"command": "/bin/sh", "args": ["-c", "true", "--api-key", RAND]}}})
    parsed = await h.call("connectors.paste_parse", {"text": text})
    assert RAND not in json.dumps(parsed, ensure_ascii=False)
    assert parsed["items"][0]["secrets"][0]["label"]
    r = await h.call("connectors.paste_add", {"paste_id": parsed["paste_id"], "index": 0, "drawer": "work"})
    assert h.keychain.data[f"connector:{r['id']}:ARG_1"] == RAND
    with pytest.raises(RpcError):
        await h.call("connectors.paste_add", {"paste_id": "p_0000000000000000", "index": 0, "drawer": "work"})


async def test_refused_paste_item_cannot_be_added(api8):
    h = api8
    parsed = await h.call("connectors.paste_parse", {"text": json.dumps({"command": "docker", "args": ["run", "x"]})})
    assert parsed["items"][0]["refused"]["key"] == "connector.container_refused"
    with pytest.raises(RpcError):
        await h.call("connectors.paste_add", {"paste_id": parsed["paste_id"], "index": 0, "drawer": "work"})


async def test_confirm_tiers_errors_are_invalid_params(api8):
    h = api8
    r = await h.call("connectors.remote_add", {"url": "https://open.example/mcp", "drawer": "work"})
    with pytest.raises(RpcError):
        await h.call("connectors.confirm_tiers", {"id": r["id"], "tiers": {"search": 7}})
    assert (await h.call("connectors.confirm_tiers", {"id": r["id"], "tiers": {"search": 1}}))["ok"]


async def test_login_from_another_computer_only_hints(api8):
    h = api8
    conn = h.conn
    conn.execute(
        "INSERT INTO connectors (id, name, title, source, package, version, drawer, status, created_at, kind, url, auth)"
        " VALUES ('k_0000000l', 'n', 'N', 'remote', '', '', 'work', 'awaiting_login', 'x', 'remote', 'https://mcp.example/mcp', 'oauth')"
    )
    assert await h.call("connectors.login", {"id": "k_0000000l", "local": False}) == {"elsewhere": True}


async def test_remove_goes_through_admin(api8):
    h = api8
    r = await h.call("connectors.remote_add", {"url": "https://open.example/mcp", "drawer": "work"})
    assert (await h.call("connectors.remove", {"id": r["id"]}))["ok"]
    assert [e["event"] for e in (await h.call("connectors.events", {"id": r["id"]}))["items"]][0] == "removed"
