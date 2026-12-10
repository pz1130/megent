from megent.models.vision import can_see, work_can_see


def test_can_see(settings):
    settings.set("models.providers", [
        {"id": "an", "kind": "anthropic", "context_size": 200000},
        {"id": "gem", "kind": "gemini", "context_size": 200000},
        {"id": "ds", "kind": "deepseek", "context_size": 64000},
    ])
    assert can_see(settings, "an", "anything")
    assert can_see(settings, "gem", "anything")
    assert not can_see(settings, "ds", "deepseek-chat")
    settings.set("models.vision", [{"provider": "ds", "model": "deepseek-vl"}])
    assert can_see(settings, "ds", "deepseek-vl")
    assert not work_can_see(settings)
    settings.set("models.slots", {"work": {"provider": "ds", "model": "deepseek-vl"},
                                  "background": None, "screen": None})
    assert work_can_see(settings)
