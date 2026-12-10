# tests/harness/test_stage4_groups.py
from megent.harness.turns import is_harness4, task_groups
from megent.prompts import CURRENT_TASK_PROMPT, load_system_prompt
from megent.tools.registry import TOOL_GROUPS


def _vision(settings):
    settings.set("models.providers", [{"id": "an", "kind": "anthropic", "context_size": 200000}])
    settings.set("models.slots", {"work": {"provider": "an", "model": "claude-x"}, "background": None, "screen": None})


def test_prompt():
    assert CURRENT_TASK_PROMPT == "stage5-2" and is_harness4("stage4-1") and not is_harness4("stage3-1")
    text = load_system_prompt("stage4-1")
    assert "ComputerPrepareAct" in text and "付款不开放" in text and "ComputerChooseFile" in text
    assert "MailPrepareSend" in text  # stage3 的内容都在


def test_computer_group_needs_switch_and_vision(settings):
    assert "computer" not in task_groups(settings, "stage4-1", "work")
    settings.set("computer.enabled", True)
    assert "computer" not in task_groups(settings, "stage4-1", "work")  # 没设能看图的模型
    _vision(settings)
    assert "computer" in task_groups(settings, "stage4-1", "work")
    assert "computer" not in task_groups(settings, "stage3-1", "work")


def test_tool_group():
    assert TOOL_GROUPS["computer"] == [
        "ComputerScreenshot", "ComputerAct", "ComputerOpenApp", "ComputerChooseFile",
        "ComputerSaveFile", "ComputerFetchDownload", "ComputerPrepareAct",
    ]
