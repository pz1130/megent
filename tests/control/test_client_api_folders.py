async def test_set_validates_and_saves(api3, tmp_path_factory):
    h = api3
    base = tmp_path_factory.mktemp("folders")
    a = base / "a"
    a.mkdir()
    r = await h.call("folders.set", {"items": [{"path": "/", "drawer": "work", "access": "read"}]})
    assert r["ok"] is False and r["problems"][0]["key"] == "folders.err.too_broad" and r["problems"][0]["text"]
    r = await h.call("folders.set", {"items": [{"path": str(a), "drawer": "work", "access": "read"}]})
    assert r["ok"] is True
    assert ("settings.changed", {}) in h.pushed
    items = (await h.call("folders.list"))["items"]
    assert items[0]["path"] == str(a) and items[0]["problem"] is None and items[0]["python"]
    assert (await h.call("folders.check", {"path": str(base / "nope")}))["problem"] == "missing"


async def test_denied_folder_appears_in_health_problems(api3, tmp_path_factory, monkeypatch):
    base = tmp_path_factory.mktemp("denied")
    d = base / "Docs"
    d.mkdir()
    r = await api3.call("folders.set", {"items": [{"path": str(d), "drawer": "work", "access": "read"}]})
    assert r["ok"] is True

    monkeypatch.setattr("megent.hostrun.folders.readable", lambda p: "denied")
    home = await api3.call("home.get")
    keys = [p["text_key"] for p in home["health"]["problems"]]
    assert "health.folder_unreadable" in keys


async def test_api_version_is_6(api3):
    from megent.control.client_api import API_VERSION

    assert API_VERSION == 14
