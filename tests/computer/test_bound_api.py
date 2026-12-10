from unittest.mock import AsyncMock

import pytest

from megent.computer.api import Element, HelperComputer, HelperError, InputTarget, Panel, PointTarget, Window


async def test_bound_requests_send_window_control_focus_and_panel(monkeypatch, tmp_path):
    helper = HelperComputer(tmp_path / "unused.sock")
    call = AsyncMock(return_value={"png": "", "width": 10, "height": 10, "scale": 1, "origin_x": 0, "origin_y": 0})
    monkeypatch.setattr(helper, "_call", call)
    window = Window(3, 11, "test.app", "Test", "normal", 1, 2, 30, 40, 0, process_start="start")
    element = Element("button", "Press", 2, 3, 4, 5, 3, identity="control")
    panel = Panel("save", 3, 3, "dialog")
    await helper.capture([3], expected_windows=[window])
    assert call.call_args.kwargs["expected_windows"][0]["process_start"] == "start"
    await helper.click("token", 2, 3, target=InputTarget(points=(PointTarget(2, 3, window, element),)))
    assert call.call_args.kwargs["target"]["points"][0]["element"]["identity"] == "control"
    await helper.key("token", "tab", target=InputTarget(focus=element, focus_window=window))
    assert call.call_args.kwargs["target"]["focus_window"]["pid"] == 11
    await helper.save_to("token", "/work", "name", target=InputTarget(panel=panel, panel_window=window))
    assert call.call_args.kwargs["target"]["panel"]["identity"] == "dialog"


async def test_older_helper_observation_cannot_authorize_input(monkeypatch, tmp_path):
    helper = HelperComputer(tmp_path / "unused.sock")
    call = AsyncMock()
    monkeypatch.setattr(helper, "_call", call)
    old_window = Window(3, 11, "test.app", "Test", "normal", 1, 2, 30, 40, 0)
    with pytest.raises(HelperError) as err:
        await helper.click("token", 2, 3, target=InputTarget(points=(PointTarget(2, 3, old_window, None),)))
    assert err.value.nothing_sent
    call.assert_not_awaited()
