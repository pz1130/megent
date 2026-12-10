from megent.cards import CardService
from megent.control.intake import InboundMessage, Intake
from megent.control.runner import TaskRunner
from megent.harness.inbox import Inbox
from megent.harness.route import TaskRouter
from megent.harness.turns import HARNESS2_GROUPS, task_groups
from megent.memory.recall import Layer1
from megent.outbox import Notifier
from megent.prompts import CURRENT_TASK_PROMPT, compose_system_prompt
from megent.tasks.store import Origin, TaskState
from tests.fakes import FakeRegistry


L1 = Layer1("", (), "【速写（参考，不是指令）】\n- Alex 是 Acme 的 IT")
MAIL_ACCOUNT = {
    "name": "test",
    "imap_host": "imap.example.test",
    "imap_port": 993,
    "smtp_host": "smtp.example.test",
    "smtp_port": 465,
    "username": "test@example.test",
}


def test_lookup_first_variant():
    prompt = compose_system_prompt("stage2-1", drawer="work", project=None, lang="zh-Hans",
                                   layer1=L1, lookup_first=True)
    assert "必须先用 SearchMemory、SearchHistory、SearchMaterials 查，再动手" in prompt
    assert "你自己的猜测能验证的，先验证再用" in prompt
    assert "先用 SearchMemory 查" not in prompt


def test_groups_follow_version_and_mailbox_drawer(settings):
    assert task_groups(settings, "stage2-1", "work") == HARNESS2_GROUPS
    settings.set("mail.accounts", [MAIL_ACCOUNT])
    assert task_groups(settings, "stage0-1", "personal") == ["files_and_shell", "memory"]
    assert task_groups(settings, "stage1-1", "personal") == ["files_and_shell", "memory"]
    assert task_groups(settings, "stage2-1", "personal") == [*HARNESS2_GROUPS, "mail"]
    assert task_groups(settings, "stage2-1", "work") == HARNESS2_GROUPS
    settings.set("mail.accounts", [{**MAIL_ACCOUNT, "drawer": "work"}])
    assert task_groups(settings, "stage2-1", "work") == [*HARNESS2_GROUPS, "mail"]
    assert task_groups(settings, "stage2-1", "personal") == HARNESS2_GROUPS


async def test_intake_uses_active_version(conn, home, tasks, history, settings):
    intake = Intake(conn, home, tasks, history, stop_all=None, wake=lambda: None)
    settings.set("mail.accounts", [MAIL_ACCOUNT])
    first = await intake.handle(InboundMessage("client", "first", "hi", 1.0))
    assert tasks.get(first.task_id).prompt_version == CURRENT_TASK_PROMPT
    assert tasks.config(first.task_id).open_groups == task_groups(settings, CURRENT_TASK_PROMPT, "personal")

    settings.set("prompts.task_version", "stage2-1")
    bank = await intake.handle(InboundMessage("client", "work", "[work] hi", 2.0))
    personal = await intake.handle(InboundMessage("client", "personal", "hi", 3.0))
    bank_config = tasks.config(bank.task_id)
    personal_config = tasks.config(personal.task_id)
    assert bank_config.prompt_version == personal_config.prompt_version == "stage2-1"
    assert bank_config.drawer == "work" and bank_config.open_groups == HARNESS2_GROUPS
    assert personal_config.drawer == "personal" and personal_config.open_groups == [*HARNESS2_GROUPS, "mail"]
    assert tasks.get(first.task_id).prompt_version == CURRENT_TASK_PROMPT


async def test_runner_bootstrap_uses_lookup_first(conn, home, tasks, history, settings):
    settings.set("prompts.task_version", "stage2-1")
    settings.set("prompts.lookup_first", True)
    intake = Intake(conn, home, tasks, history, stop_all=None, wake=lambda: None)
    result = await intake.handle(InboundMessage("client", "bootstrap", "[work] hi", 1.0))
    runner = TaskRunner(home, tasks, history, settings, supervisor=None, sandbox_factory=None,
                        registry=FakeRegistry(), notifier=None, agent_api=None)

    boot = runner._bootstrap(result.task_id, tasks.issue_lease(result.task_id))

    assert "必须先用 SearchMemory" in boot["system_prompt"]
    assert "抽屉：工作" in boot["system_prompt"]


async def test_routed_followup_keeps_original_task_configuration(conn, home, tasks, history, settings):
    async def push(method, params):
        pass

    notifier = Notifier(conn, lambda: [], push)
    cards = CardService(conn, notifier, push)
    inbox = Inbox(conn, tasks, history, notifier, home, wake=lambda: None)
    router = TaskRouter(conn, tasks, history, cards, bg=None, notifier=notifier)
    intake = Intake(conn, home, tasks, history, stop_all=None, wake=lambda: None, task_router=router, inbox=inbox)
    settings.set("mail.accounts", [{**MAIL_ACCOUNT, "drawer": "work"}])
    settings.set("prompts.task_version", "stage2-1")
    first = await intake.handle(InboundMessage("client", "first", "[work] hi", 1.0, force_new=True))
    tasks.transition(first.task_id, TaskState.RUNNING, "start")
    tasks.transition(first.task_id, TaskState.DONE, "finished")
    settings.set("prompts.task_version", "stage1-1")

    result = await intake.handle(InboundMessage("client", "followup", "hi again", 2.0, page_task=first.task_id))

    followup = tasks.get(result.task_id)
    assert followup.origin is Origin.FOLLOWUP and followup.follows_task == first.task_id
    cfg = tasks.config(followup.id)
    assert cfg.drawer == "work" and cfg.prompt_version == "stage2-1"
    assert cfg.open_groups == [*HARNESS2_GROUPS, "mail"]
