from megent.harness.turns import is_harness3, task_groups
from megent.prompts import CURRENT_TASK_PROMPT, load_system_prompt
from megent.tools.registry import TOOL_GROUPS

ACC = {
    "name": "n163",
    "imap_host": "imap.163.com",
    "imap_port": 993,
    "smtp_host": "smtp.163.com",
    "smtp_port": 465,
    "username": "alex",
    "drawer": "personal",
}


def test_custom_sets_follow_their_base(settings):
    from megent.harness import turns

    class Book:
        def set_base(self, v):
            return {"stage2-1.u1": "stage2-1", "stage1-1.u2": "stage1-1", "stage3-1.u1": "stage3-1"}[v]

    turns.use_prompt_book(Book())
    try:
        assert not is_harness3("stage2-1.u1") and turns.is_harness2("stage2-1.u1")
        assert not turns.is_harness2("stage1-1.u2")
        assert is_harness3("stage3-1.u1")
        assert "mail_out" not in task_groups(settings, "stage2-1.u1", "personal")
        assert turns.prompt_base("stage9-9.u1") == "stage9-9"
    finally:
        turns.use_prompt_book(None)
    assert not is_harness3("stage2-1.u7") and is_harness3("stage3-1.u2")


def test_current_prompt_is_stage3():
    assert CURRENT_TASK_PROMPT == "stage5-2" and is_harness3("stage3-1") and not is_harness3("stage2-1")
    text = load_system_prompt("stage3-1")
    assert "MailPrepareSend" in text and "你没有发送工具" not in text and "装连接器" in text


def test_groups_by_version_and_drawer(settings):
    settings.set("mail.accounts", [ACC])
    assert "mail_out" not in task_groups(settings, "stage2-1", "personal")
    g = task_groups(settings, "stage3-1", "personal")
    assert {"mail", "mail_out", "connectors"} <= set(g)
    b = task_groups(settings, "stage3-1", "work")
    assert "mail" not in b and "mail_out" not in b and "connectors" in b


def test_tool_groups():
    assert TOOL_GROUPS["mail_out"] == ["MailPrepareSend", "MailPrepareTrash"]
    assert TOOL_GROUPS["connectors"] == ["ConnectorFind", "ConnectorInstall", "ConnectorList", "ConnectorCall"]
    assert TOOL_GROUPS["files_out"] == ["FilePrepareWrite"]
    assert "MailSend" not in sum(TOOL_GROUPS.values(), [])


def test_catalog_has_new_items():
    from megent.prompts import catalog

    items = catalog.items()
    for i in (
        "bg.reflect",
        "bg.tidy_conflict",
        "bg.tidy_same_meaning",
    ):
        assert i in items, i
