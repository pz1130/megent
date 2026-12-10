from types import SimpleNamespace

import pytest

from megent.control.client_api import API_VERSION, CLIENT_METHODS


def test_version_and_methods():
    assert API_VERSION == 14
    assert {"plugins.list", "plugins.get", "plugins.market", "plugins.market_pick", "plugins.report",
            "plugins.confirm", "plugins.set_enabled", "plugins.delete_preview", "plugins.delete"} <= CLIENT_METHODS


async def test_confirm_validates_params(api8):
    api = api8.api
    with pytest.raises(Exception):
        await api.call("plugins.confirm", {"id": "i_00000001", "drawer": "work", "skills": "x",
                                            "connectors": [], "fills": {}})
    with pytest.raises(Exception):
        await api.call("plugins.confirm", {"id": "bad", "drawer": "work", "skills": [],
                                            "connectors": [], "fills": {}})


async def test_fills_go_to_known_secrets(api8, monkeypatch):
    api = api8.api
    seen = {}

    async def fake_confirm(iid, **kw):
        seen.update(kw)
        return "p_00000001"

    # api8 不组装插件导入器。monkeypatch 不能往 None 上挂方法，所以先放一个空对象。
    api.plugin_importer = SimpleNamespace(confirm=None)
    monkeypatch.setattr(api.plugin_importer, "confirm", fake_confirm)
    await api.call("plugins.confirm", {"id": "i_00000001", "drawer": "work", "skills": [],
                                       "connectors": [], "fills": {"K": "v" * 24}})
    assert seen["fills"] == {"K": "v" * 24} and "v" * 24 in api.known.values()
