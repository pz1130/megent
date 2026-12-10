"""发送框选模型：设置、任务记下所选模型、模型调用用它、能力检测跟着它。"""
from __future__ import annotations

import asyncio

import pytest
from agentscope.message import Msg, TextBlock

from megent.control.intake import InboundMessage, Intake
from megent.db import migrate
from megent.harness.turns import current_controls
from megent.models.catalog import Slot
from megent.models.gateway import ModelGateway
from megent.models.thinking import ThinkingProber, next_task_choice, work_thinking_caps
from megent.settings import CLIENT_WRITABLE_KEYS, InvalidSetting
from megent.tasks.store import TaskState
from tests.fakes import FakeKeychain, ScriptedModel

USER_MSG = [Msg(name="user", role="user", content=[TextBlock(text="hi")])]

PROVIDERS = [
    {"id": "mmx", "kind": "anthropic_compat", "base_url": "https://api.minimax.cn/anthropic",
     "context_size": 200000, "models": ["MiniMax-M3.1-Flash", "MiniMax-M3.1"]},
    {"id": "ds", "kind": "deepseek", "base_url": None, "context_size": 100000, "models": ["deepseek-chat"]},
]


@pytest.fixture
def two_providers(settings):
    settings.set("models.providers", PROVIDERS)
    settings.set("models.slots", {"work": {"provider": "mmx", "model": "MiniMax-M3.1-Flash"},
                                  "background": None, "screen": None})
    return settings


def test_settings_model_pick_and_provider_models(two_providers):
    s = two_providers
    assert s.get("tasks.model") is None and "tasks.model" in CLIENT_WRITABLE_KEYS
    s.set("tasks.model", {"provider": "ds", "model": "deepseek-chat"})
    s.set("tasks.model", None)
    for bad in ({"provider": "ds"}, {"provider": "ds", "model": ""}, "ds/deepseek-chat"):
        with pytest.raises(InvalidSetting):
            s.set("tasks.model", bad)
    with pytest.raises(InvalidSetting):
        s.set("models.providers", [{**PROVIDERS[1], "models": [""]}])


def test_current_controls_carry_the_pick_only_while_its_provider_exists(two_providers):
    s = two_providers
    assert current_controls(s)["chosen_provider"] is None and current_controls(s)["chosen_model"] is None
    s.set("tasks.model", {"provider": "ds", "model": "deepseek-chat"})
    c = current_controls(s)
    assert (c["chosen_provider"], c["chosen_model"]) == ("ds", "deepseek-chat")
    s.set("models.providers", PROVIDERS[:1])                     # 服务商删掉了：记空，跟随干活模型
    c = current_controls(s)
    assert (c["chosen_provider"], c["chosen_model"]) == (None, None)


def test_migration_0066_adds_chosen_columns(conn):
    cols = {r[1] for r in conn.execute("PRAGMA table_info(tasks)")}
    assert {"chosen_provider", "chosen_model"} <= cols


async def test_new_task_records_the_pick(conn, home, tasks, history, two_providers):
    two_providers.set("tasks.model", {"provider": "ds", "model": "deepseek-chat"})
    intake = Intake(conn, home, tasks, history, stop_all=None, wake=lambda: None)
    r = await intake.handle(InboundMessage("client", "c1", "难题", 1.0, force_new=True))
    t = tasks.get(r.task_id)
    assert (t.chosen_provider, t.chosen_model) == ("ds", "deepseek-chat")
    cfg = tasks.config(r.task_id)
    assert (cfg.chosen_provider, cfg.chosen_model) == ("ds", "deepseek-chat")


async def test_gateway_uses_the_tasks_pick_for_work_calls(tasks, history, two_providers):
    seen: list[tuple[str, str, str]] = []

    def factory(cfg, name, key, **kw):
        seen.append((cfg.id, name, key))
        return ScriptedModel([("ok", [TextBlock(text="好")])])

    gw = ModelGateway(tasks, history, two_providers,
                      FakeKeychain({"model:mmx": "sk-mm", "model:ds": "sk-ds"}),
                      model_factory=factory, sleep=lambda s: asyncio.sleep(0))
    s1 = history.new_session("a")
    picked = tasks.create(s1, "x", "client", chosen_provider="ds", chosen_model="deepseek-chat")
    tasks.transition(picked.id, TaskState.RUNNING, "start")
    await gw.call(tasks.issue_lease(picked.id), Slot.WORK, s1, "r1", "stage5-2", USER_MSG, None, None)
    assert seen[-1] == ("ds", "deepseek-chat", "sk-ds")
    assert tasks.get(picked.id).work_model == "ds/deepseek-chat"

    s2 = history.new_session("b")
    plain = tasks.create(s2, "y", "client")
    tasks.transition(plain.id, TaskState.RUNNING, "start")
    await gw.call(tasks.issue_lease(plain.id), Slot.WORK, s2, "r2", "stage5-2", USER_MSG, None, None)
    assert seen[-1] == ("mmx", "MiniMax-M3.1-Flash", "sk-mm")

    # 所选服务商后来被删了：退回干活模型，不报错
    s3 = history.new_session("c")
    gone = tasks.create(s3, "z", "client", chosen_provider="old", chosen_model="m")
    tasks.transition(gone.id, TaskState.RUNNING, "start")
    await gw.call(tasks.issue_lease(gone.id), Slot.WORK, s3, "r3", "stage5-2", USER_MSG, None, None)
    assert seen[-1] == ("mmx", "MiniMax-M3.1-Flash", "sk-mm")


async def test_caps_and_probe_follow_the_pick(two_providers):
    s = two_providers
    assert next_task_choice(s).provider_id == "mmx"
    s.set("tasks.model", {"provider": "ds", "model": "deepseek-chat"})
    assert (next_task_choice(s).provider_id, next_task_choice(s).model) == ("ds", "deepseek-chat")
    assert work_thinking_caps(s) == {"checking": True}
    probed: list[str] = []

    def factory(cfg, name, key, **kw):
        probed.append(f"{cfg.id}/{name}")
        return ScriptedModel([("ok", [TextBlock(text="2")])])

    prober = ThinkingProber(s, FakeKeychain({"model:ds": "sk-ds"}), model_factory=factory)
    entry = await prober.probe_work()
    assert entry is not None and set(probed) == {"ds/deepseek-chat"}
    assert work_thinking_caps(s)["off"] is True


async def test_client_api_pick_pushes_schedules_probe_and_task_shows_it(conn, home, tasks, history, two_providers):
    from types import SimpleNamespace
    from megent.cards import CardService
    from megent.control.client_api import ClientApi
    from megent.outbox import Notifier
    pushes: list[str] = []
    scheduled: list[int] = []

    async def push(method, params):
        pushes.append(method)

    notifier = Notifier(conn, lambda: [], push)
    cards = CardService(conn, notifier, push)
    intake = Intake(conn, home, tasks, history, stop_all=None, wake=lambda: None, push=push)
    api = ClientApi(conn, two_providers, FakeKeychain(), cards, notifier, intake, None, None,
                    lambda: None, lambda *a: None, None, push=push, tasks=tasks,
                    thinking_prober=SimpleNamespace(schedule=lambda: scheduled.append(1) or True))
    await api.call("settings.set", {"key": "tasks.model", "value": {"provider": "ds", "model": "deepseek-chat"}})
    assert pushes.count("settings.changed") == 1 and scheduled
    t = tasks.create(history.new_session("p"), "x", "client", chosen_provider="ds", chosen_model="deepseek-chat")
    assert (await api.call("task.get", {"task_id": t.id}))["chosen_model"] == "ds/deepseek-chat"
    plain = tasks.create(history.new_session("q"), "y", "client")
    assert (await api.call("task.get", {"task_id": plain.id}))["chosen_model"] is None
