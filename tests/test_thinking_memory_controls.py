"""Tests for thinking / effort / memory_search controls, capability probing, fallback, and layer2."""
from __future__ import annotations

import asyncio
import json
import logging
from types import SimpleNamespace

import pytest
from agentscope.message import Msg, TextBlock, ToolResultState

from megent.cards import CardService
from megent.control.client_api import ClientApi
from megent.control.intake import InboundMessage, Intake
from megent.control.runner import TaskRunner
from megent.db import transaction
from megent.harness.budget import Budget
from megent.harness.calls import ToolCallLog
from megent.harness.inbox import Inbox
from megent.harness.plan import PlanStore
from megent.harness.route import TaskRouter
from megent.harness.stuck import StuckWatch
from megent.harness.summary import TaskSummaries
from megent.harness.turns import current_controls
from megent.history.search import HistorySearch
from megent.history.store import EntryKind
from megent.materials.store import MaterialStore, Segment
from megent.memory.asklist import AskList
from megent.memory.checks import WriteChecks
from megent.memory.forget import ForgetList, Forgetter
from megent.memory.forget_stage2 import stage2_drops
from megent.memory.index import IndexWorker
from megent.memory.recall import Recall, Scope
from megent.memory.store import Draft, MemoryStore, RecordType, SourceRef, SourceRole
from megent.models.catalog import ProviderConfig, ProviderKind, Slot, build_model
from megent.models.gateway import ModelFatal, ModelGateway
from megent.models.thinking import (
    ThinkingProber,
    ThinkingSpec,
    apply_thinking_to_params,
    caps_key,
    resolve_thinking,
    work_thinking_caps,
)
from megent.notes.store import NoteStore
from megent.outbox import Notifier
from megent.prompts import builtin
from megent.rpc.protocol import UNAUTHORIZED, RpcError
from megent.schedules.runner import ScheduleRunner
from megent.settings import CLIENT_WRITABLE_KEYS, InvalidSetting
from megent.tasks.store import Origin, TaskState
from megent.tools.gateway import ToolGateway
from megent.tools.registry import MEMORY_SEARCH_TOOLS, ToolRegistry
from megent.tools.service_tools import ServiceTools
from tests.fakes import FakeKeychain, FakeSandbox, ScriptedModel, http_error

USER_MSG = [Msg(name="user", role="user", content=[TextBlock(text="hi")])]


# ---- 1. Settings, migration 0065, and all 4 task creation points ----


def test_migration_0065_adds_columns(conn):
    cols = {r[1]: (r[2], r[4]) for r in conn.execute("PRAGMA table_info(tasks)")}
    assert cols["thinking"] == ("TEXT", "'on'")
    assert cols["effort"] == ("TEXT", "'medium'")
    assert cols["memory_search"] == ("TEXT", "'auto'")


def test_settings_defaults_validation_and_writability(settings):
    assert settings.get("tasks.thinking") == "on"
    assert settings.get("tasks.effort") == "medium"
    assert settings.get("tasks.memory_search") == "auto"
    assert settings.get("models.thinking_caps") == {}
    assert {"tasks.thinking", "tasks.effort", "tasks.memory_search"} <= CLIENT_WRITABLE_KEYS
    assert "models.thinking_caps" not in CLIENT_WRITABLE_KEYS

    for key, bad in [
        ("tasks.thinking", "yes"),
        ("tasks.effort", "max"),
        ("tasks.memory_search", "always"),
        ("models.thinking_caps", {"k": {"off": True}}),
    ]:
        with pytest.raises(InvalidSetting):
            settings.set(key, bad)

    settings.set("tasks.thinking", "off")
    settings.set("tasks.effort", "low")
    settings.set("tasks.memory_search", "on")
    assert current_controls(settings) == {"thinking": "off", "effort": "low", "memory_search": "on",
                                          "chosen_provider": None, "chosen_model": None}


def test_task_store_validates_and_snapshots_controls(tasks, history, settings):
    for kw in ({"thinking": "maybe"}, {"effort": "xhigh"}, {"memory_search": "never"}):
        with pytest.raises(ValueError):
            tasks.create(history.new_session("bad"), "x", "client", **kw)

    settings.set("tasks.thinking", "off")
    settings.set("tasks.effort", "high")
    settings.set("tasks.memory_search", "off")
    t = tasks.create(history.new_session("t1"), "x", "client", **current_controls(settings))
    # Flip settings after creation — existing task keeps its snapshot
    settings.set("tasks.thinking", "on")
    settings.set("tasks.effort", "low")
    settings.set("tasks.memory_search", "on")
    got = tasks.get(t.id)
    cfg = tasks.config(t.id)
    assert (got.thinking, got.effort, got.memory_search) == ("off", "high", "off")
    assert (cfg.thinking, cfg.effort, cfg.memory_search) == ("off", "high", "off")


async def test_all_four_task_creation_points_record_controls(conn, home, tasks, history, settings, redactor):
    async def push(method, params):
        pass

    notifier = Notifier(conn, lambda: [], push)
    cards = CardService(conn, notifier, push)
    inbox = Inbox(conn, tasks, history, notifier, home, wake=lambda: None)
    router = TaskRouter(conn, tasks, history, cards, bg=None, notifier=notifier)
    intake = Intake(conn, home, tasks, history, stop_all=None, wake=lambda: None, task_router=router, inbox=inbox)

    # 1. Intake (new task)
    settings.set("tasks.thinking", "off")
    settings.set("tasks.effort", "low")
    settings.set("tasks.memory_search", "off")
    r1 = await intake.handle(InboundMessage("client", "c1", "黎曼猜想", 1.0, force_new=True))
    cfg1 = tasks.config(r1.task_id)
    assert (cfg1.thinking, cfg1.effort, cfg1.memory_search) == ("off", "low", "off")

    # 2. RoutingDelivery._followup (message to finished task)
    tasks.transition(r1.task_id, TaskState.RUNNING, "start")
    tasks.transition(r1.task_id, TaskState.DONE, "done")
    settings.set("tasks.thinking", "on")
    settings.set("tasks.effort", "high")
    settings.set("tasks.memory_search", "on")
    r2 = await intake.handle(InboundMessage("client", "c2", "再展开讲", 2.0, page_task=r1.task_id))
    t2 = tasks.get(r2.task_id)
    assert t2.origin is Origin.FOLLOWUP
    assert (t2.thinking, t2.effort, t2.memory_search) == ("on", "high", "on")

    # 3. Inbox.on_task_finished (unread late message turns into follow-up)
    tasks.transition(t2.id, TaskState.RUNNING, "start")
    inbox.add_in_txn(t2.id, "client", "c3", "还有个补充", [], 3.0, "single")
    tasks.transition(t2.id, TaskState.DONE, "done")
    settings.set("tasks.thinking", "off")
    settings.set("tasks.effort", "medium")
    settings.set("tasks.memory_search", "auto")
    t3_id = await inbox.on_task_finished(t2.id)
    cfg3 = tasks.config(t3_id)
    assert (cfg3.thinking, cfg3.effort, cfg3.memory_search) == ("off", "medium", "auto")

    # 4. ScheduleRunner._new_task
    settings.set("tasks.thinking", "on")
    settings.set("tasks.effort", "low")
    settings.set("tasks.memory_search", "on")
    sched = ScheduleRunner(
        conn, settings, None, tasks, history, notifier,
        TaskSummaries(conn, tasks, history, None),
        NoteStore(conn, redactor, ToolCallLog(conn)), None, lambda: None,
    )
    with transaction(conn):
        t4_id = sched._new_task({"id": "sc_1", "drawer": "personal", "text": "每日新闻",
                                 "task_text": "汇总每日新闻", "rev": 1})
    cfg4 = tasks.config(t4_id)
    assert (cfg4.thinking, cfg4.effort, cfg4.memory_search) == ("on", "low", "on")


# ---- 2. Thinking parameter mapping across providers ----


def test_build_model_thinking_params_per_provider():
    # Anthropic: adaptive + effort, enabled + budget, disabled
    acfg = ProviderConfig("ant", ProviderKind.ANTHROPIC, None, 200000)
    m_adapt = build_model(acfg, "claude", "k" * 20, max_output_tokens=8192,
                          thinking="on", effort="low",
                          caps={"off": True, "effort": True, "on_shape": "adaptive", "checked_at": "t"})
    assert m_adapt.parameters.thinking_mode == "adaptive"
    assert m_adapt.parameters.reasoning_effort == "low"

    m_en = build_model(acfg, "claude", "k" * 20, max_output_tokens=1024,
                       thinking="on", effort="high",
                       caps={"off": True, "effort": True, "on_shape": "enabled", "checked_at": "t"})
    assert m_en.parameters.thinking_mode == "enabled"
    assert m_en.parameters.thinking_budget == 1024
    _, _, expanded = apply_thinking_to_params(
        ProviderKind.ANTHROPIC, ThinkingSpec("on", "enabled", "high"), 1024,
    )
    assert expanded == 2048  # budget(1024) >= max_tokens(1024) -> budget + 1024

    m_off = build_model(acfg, "claude", "k" * 20, max_output_tokens=8192,
                        thinking="off", effort="low",
                        caps={"off": True, "effort": True, "on_shape": "adaptive", "checked_at": "t"})
    assert m_off.parameters.thinking_mode == "disabled"
    assert m_off.parameters.reasoning_effort is None

    # MiniMax (anthropic_compat) with off=False falls back to adaptive when task asks for off
    mm_cfg = ProviderConfig("mm", ProviderKind.ANTHROPIC_COMPAT, "https://api.minimaxi.com/anthropic", 200000)
    m_mm = build_model(mm_cfg, "MiniMax-M3.1-Flash", "k" * 20, max_output_tokens=8192,
                       thinking="off", effort="low",
                       caps={"off": False, "effort": True, "on_shape": "adaptive", "checked_at": "t"})
    assert m_mm.parameters.thinking_mode == "adaptive"
    assert m_mm.parameters.reasoning_effort == "low"

    # OpenAI: off uses thinking_enable=True + reasoning_effort="none"/"minimal" so agentscope sends it
    ocfg = ProviderConfig("oa", ProviderKind.OPENAI, None, 128000)
    m_oa_off = build_model(ocfg, "gpt-5", "k" * 20, max_output_tokens=4096,
                           thinking="off", effort="high",
                           caps={"off": True, "off_shape": "minimal", "effort": True, "on_shape": "enabled", "checked_at": "t"})
    assert m_oa_off.parameters.thinking_enable is True
    assert m_oa_off.parameters.reasoning_effort == "minimal"

    # Zhipu: extra_body thinking type, no effort
    zcfg = ProviderConfig("zp", ProviderKind.ZHIPU, None, 128000)
    m_zp_on = build_model(zcfg, "glm-4.5", "k" * 20, max_output_tokens=4096,
                          thinking="on", effort="high",
                          caps={"off": True, "effort": False, "on_shape": "extra_body_enabled", "checked_at": "t"})
    assert m_zp_on.extra_body == {"thinking": {"type": "enabled"}}
    assert m_zp_on.parameters.reasoning_effort is None
    m_zp_off = build_model(zcfg, "glm-4.5", "k" * 20, max_output_tokens=4096,
                           thinking="off", effort="high",
                           caps={"off": True, "effort": False, "on_shape": "extra_body_enabled", "checked_at": "t"})
    assert m_zp_off.extra_body == {"thinking": {"type": "disabled"}}

    # DeepSeek: effort maps low/medium -> high, high -> max
    dcfg = ProviderConfig("ds", ProviderKind.DEEPSEEK, None, 128000)
    for eff, expected in [("low", "high"), ("medium", "high"), ("high", "max")]:
        m = build_model(dcfg, "deepseek-reasoner", "k" * 20, thinking="on", effort=eff,
                        caps={"off": True, "effort": True, "on_shape": "enabled", "checked_at": "t"})
        assert m.parameters.thinking_enable is True and m.parameters.reasoning_effort == expected

    # DashScope & Gemini: budget 1024 / 4096 / 16384
    for kind in (ProviderKind.DASHSCOPE, ProviderKind.GEMINI):
        pcfg = ProviderConfig("p", kind, None, 128000)
        for eff, budget in [("low", 1024), ("medium", 4096), ("high", 16384)]:
            m = build_model(pcfg, "m", "k" * 20, thinking="on", effort=eff,
                            caps={"off": True, "effort": True, "on_shape": "enabled", "checked_at": "t"})
            assert m.parameters.thinking_enable is True and m.parameters.thinking_budget == budget
        m_off = build_model(pcfg, "m", "k" * 20, thinking="off", effort="high",
                            caps={"off": True, "effort": True, "on_shape": "enabled", "checked_at": "t"})
        assert m_off.parameters.thinking_enable is False and m_off.parameters.thinking_budget is None

    # Moonshot: low / high / max
    mcfg = ProviderConfig("ms", ProviderKind.MOONSHOT, None, 128000)
    for eff, expected in [("low", "low"), ("medium", "high"), ("high", "max")]:
        m = build_model(mcfg, "kimi-k3", "k" * 20, thinking="on", effort=eff,
                        caps={"off": True, "effort": True, "on_shape": "enabled", "checked_at": "t"})
        assert m.parameters.thinking_enable is True and m.parameters.reasoning_effort == expected


# ---- 3. ThinkingProber ----


async def test_prober_detects_minimax_caps_and_pushes(conn, settings):
    settings.set("models.providers", [{
        "id": "minimax", "kind": "anthropic_compat",
        "base_url": "https://api.minimaxi.com/anthropic", "context_size": 200000,
    }])
    settings.set("models.slots", {
        "work": {"provider": "minimax", "model": "MiniMax-M3.1-Flash"},
        "background": None, "screen": None,
    })
    assert work_thinking_caps(settings) == {"checking": True}

    seen_specs: list[ThinkingSpec] = []
    pushes: list[str] = []

    def factory(cfg, name, key, **kw):
        spec: ThinkingSpec = kw["thinking_spec"]
        seen_specs.append(spec)
        if spec.mode == "off":
            return ScriptedModel([("error", http_error(400))])
        return ScriptedModel([("ok", [TextBlock(text="2")])])

    async def push(method, params):
        pushes.append(method)

    budget = Budget(conn, settings)
    prober = ThinkingProber(settings, FakeKeychain({"model:minimax": "sk-mm"}),
                            model_factory=factory, budget=budget, push=push)
    entry = await prober.probe_work()
    assert entry is not None
    assert entry["off"] is False
    assert entry["effort"] is True
    assert entry["on_shape"] == "adaptive"
    assert pushes == ["settings.changed"]
    assert work_thinking_caps(settings)["off"] is False
    # Recorded in model_calls under probe
    rows = conn.execute("SELECT job, template_version, slot FROM model_calls").fetchall()
    assert len(rows) == 3 and all(r == ("probe", "thinking_probe", "work") for r in rows)


async def test_prober_openai_falls_back_from_none_to_minimal_and_base_url_key(settings):
    settings.set("models.providers", [{
        "id": "oa", "kind": "openai_compat", "base_url": "https://a.example/v1", "context_size": 128000,
    }])
    settings.set("models.slots", {"work": {"provider": "oa", "model": "o-model"}, "background": None, "screen": None})

    def factory(cfg, name, key, **kw):
        spec: ThinkingSpec = kw["thinking_spec"]
        if spec.mode == "off" and spec.shape == "none":
            return ScriptedModel([("error", http_error(400))])
        return ScriptedModel([("ok", [TextBlock(text="2")])])

    prober = ThinkingProber(settings, FakeKeychain({"model:oa": "sk-oa"}), model_factory=factory)
    entry = await prober.probe_work()
    assert entry["off"] is True and entry["off_shape"] == "minimal" and entry["effort"] is True

    # Changing base_url invalidates the lookup key -> checking again
    settings.set("models.providers", [{
        "id": "oa", "kind": "openai_compat", "base_url": "https://b.example/v1", "context_size": 128000,
    }])
    assert work_thinking_caps(settings) == {"checking": True}


async def test_prober_transient_error_does_not_record(settings):
    settings.set("models.providers", [{"id": "a", "kind": "anthropic", "base_url": None, "context_size": 200000}])
    settings.set("models.slots", {"work": {"provider": "a", "model": "m1"}, "background": None, "screen": None})
    prober = ThinkingProber(
        settings, FakeKeychain({"model:a": "sk-a"}),
        model_factory=lambda cfg, name, key, **kw: ScriptedModel([("error", http_error(503))]),
    )
    assert await prober.probe_work() is None
    assert settings.get("models.thinking_caps") == {}
    assert work_thinking_caps(settings) == {"checking": True}


async def test_prober_zhipu_skips_effort_probe(settings):
    settings.set("models.providers", [{"id": "z", "kind": "zhipu", "base_url": None, "context_size": 128000}])
    settings.set("models.slots", {"work": {"provider": "z", "model": "glm"}, "background": None, "screen": None})
    calls = 0

    def factory(cfg, name, key, **kw):
        nonlocal calls
        calls += 1
        return ScriptedModel([("ok", [TextBlock(text="2")])])

    prober = ThinkingProber(settings, FakeKeychain({"model:z": "sk-z"}), model_factory=factory)
    entry = await prober.probe_work()
    assert calls == 2  # on + off only, no effort probe
    assert entry["off"] is True and entry["effort"] is False and entry["on_shape"] == "extra_body_enabled"


# ---- 4. ModelGateway 400 fallback ----


async def test_gateway_400_fallback_retries_once_updates_caps_and_logs(history, tasks, settings, caplog):
    settings.set("models.providers", [{
        "id": "mm", "kind": "anthropic_compat", "base_url": "https://api.minimaxi.com/anthropic", "context_size": 200000,
    }])
    settings.set("models.slots", {"work": {"provider": "mm", "model": "m1"}, "background": None, "screen": None})
    pushes: list[str] = []
    specs_seen: list[ThinkingSpec] = []
    scripted = ScriptedModel([("error", http_error(400)), ("ok", [TextBlock(text="答好了")])])

    def factory(cfg, name, key, **kw):
        specs_seen.append(kw["thinking_spec"])
        return scripted

    async def push(method, params):
        pushes.append(method)

    gw = ModelGateway(tasks, history, settings, FakeKeychain({"model:mm": "sk-mm"}),
                      model_factory=factory, sleep=lambda s: asyncio.sleep(0), push=push)
    s = history.new_session("t")
    t = tasks.create(s, "x", "client", thinking="off", effort="low")
    tasks.transition(t.id, TaskState.RUNNING, "start")
    lease = tasks.issue_lease(t.id)

    with caplog.at_level(logging.INFO, logger="megent.models"):
        res = await gw.call(lease, Slot.WORK, s, "r1", "stage5-2", USER_MSG, None, None)

    assert res.content[0].text == "答好了"
    assert len(specs_seen) == 2
    assert specs_seen[0].sent_off is True
    assert specs_seen[1].mode == "on" and specs_seen[1].effort is None
    key = caps_key(ProviderConfig("mm", ProviderKind.ANTHROPIC_COMPAT, "https://api.minimaxi.com/anthropic", 200000), "m1")
    saved = settings.get("models.thinking_caps")[key]
    assert saved["off"] is False
    assert pushes == ["settings.changed"]
    assert any("model.thinking_param_rejected" in rec.message for rec in caplog.records)


async def test_gateway_400_fallback_only_retries_once_then_fatal(history, tasks, settings):
    settings.set("models.providers", [{"id": "a", "kind": "anthropic", "base_url": None, "context_size": 200000}])
    settings.set("models.slots", {"work": {"provider": "a", "model": "m1"}, "background": None, "screen": None})
    scripted = ScriptedModel([("error", http_error(400)), ("error", http_error(400))])
    gw = ModelGateway(tasks, history, settings, FakeKeychain({"model:a": "sk-a"}),
                      model_factory=lambda *a, **kw: scripted, sleep=lambda s: asyncio.sleep(0))
    s = history.new_session("t")
    t = tasks.create(s, "x", "client", thinking="on", effort="high")
    tasks.transition(t.id, TaskState.RUNNING, "start")
    lease = tasks.issue_lease(t.id)
    with pytest.raises(ModelFatal):
        await gw.call(lease, Slot.WORK, s, "r1", "stage5-2", USER_MSG, None, None)
    assert len(scripted.calls) == 2


# ---- 5. Memory search: off / on / auto + stuck immunity + forgetter ----


def _make_memory_stack(conn, history, redactor, home):
    materials = MaterialStore(conn, redactor)
    checks = WriteChecks(conn, redactor, material_path=materials.rel_path, material_live=materials.is_live)
    memory = MemoryStore(conn, checks)
    hs = HistorySearch(conn)
    recall = Recall(conn, memory, hs, materials, history)
    index = IndexWorker(
        conn,
        history_text=lambda eid: history.get(eid).content.get("text"),
        chunk_text=lambda cid: (ch.text if (ch := materials.chunk(cid)) else None),
    )
    forgetter = Forgetter(conn, memory, history, materials, home, ForgetList(home.forget_list_file), AskList(conn))
    forgetter.entry_drops, forgetter.any_drops, forgetter.record_drops = stage2_drops(conn, home)
    return memory, materials, recall, index, forgetter


async def test_memory_search_off_hides_search_tools_adds_note_and_never_triggers_stuck(
    conn, home, tasks, history, settings, redactor,
):
    memory, materials, recall, index, _ = _make_memory_stack(conn, history, redactor, home)
    registry = ToolRegistry()
    calls = ToolCallLog(conn)
    plans = PlanStore(conn)
    notifier = Notifier(conn, lambda: [], None)
    cards = CardService(conn, notifier, None)
    stuck = StuckWatch(conn, tasks, calls, plans, cards, AskList(conn))
    tool_gw = ToolGateway(tasks, history, registry, lambda _: FakeSandbox(),
                          service=ServiceTools(recall), calls=calls, stuck=stuck)
    runner = TaskRunner(home, tasks, history, settings, None, lambda *a: None, registry,
                        notifier, None, recall=recall)

    sid = history.new_session("t_off")
    task = tasks.create(sid, "什么是黎曼猜想", "client", task_id="t_off",
                        prompt_version="stage5-2", open_groups=["files_and_shell", "memory"],
                        memory_search="off")
    history.append(sid, EntryKind.USER_MESSAGE, {"text": "什么是黎曼猜想", "files": []}, role="user", channel="client")
    tasks.transition(task.id, TaskState.RUNNING, "start")
    lease = tasks.issue_lease(task.id)

    # Layer 2 note is still added with the off instruction even when no memories matched
    runner._push_layer2(task.id)
    notes = [e for e in history.path_to_root(sid) if e.kind is EntryKind.SYSTEM_NOTE]
    assert len(notes) == 1 and builtin.NOTE_MEMORY_SEARCH_OFF in notes[0].content["text"]

    # Bootstrap removes the 3 search tools while keeping Remember
    boot = runner._bootstrap(task.id, lease)
    tool_names = {t["name"] for t in boot["tools"]}
    assert MEMORY_SEARCH_TOOLS.isdisjoint(tool_names)
    assert "Remember" in tool_names

    # Repeated calls to a hidden search tool return error(not_open) and never trigger StuckWatch
    cfg = tasks.config(task.id)
    for i in range(8):
        chunk = await tool_gw.invoke(lease, cfg, "r1", "SearchMemory", f"c{i}", {"queries": ["黎曼"]})
        assert chunk.state == ToolResultState.ERROR
    assert tasks.get(task.id).state is TaskState.RUNNING
    assert cards.open_cards() == []


def test_memory_search_on_pushes_materials_and_history_and_forget_removes_them(
    conn, home, tasks, history, settings, redactor,
):
    memory, materials, recall, index, forgetter = _make_memory_stack(conn, history, redactor, home)
    # Seed a prior task with history + a material + a memory record pointing to both
    old_sid = history.new_session("t_old")
    tasks.create(old_sid, "旧对话", "client", task_id="t_old", prompt_version="stage5-2")
    old_eid = history.append(old_sid, EntryKind.USER_MESSAGE,
                             {"text": "量子纠错码的门限值是百分之一", "files": []},
                             role="user", channel="client")
    mat = materials.add(
        rel_path="notes/qec.md", source_no=None, drawer="personal", author_class="user",
        kind="md", fingerprint="fp-qec", size=100, meta={},
        segments=[Segment("p1", "body", "量子纠错码表面码需要物理错误率低于阈值", author="user")],
    )
    chunk_id = materials.chunks(mat.material_id)[0].id
    rec_id = memory.create(
        "k1",
        Draft(
            type=RecordType.FACT, drawer="personal", block="working",
            content="量子纠错码研究项目在推进", terms=("量子纠错码",),
            sources=(
                SourceRef(kind="entry", role=SourceRole.USER, entry_id=old_eid, char_start=0, char_end=5),
                SourceRef(kind="material", role=SourceRole.USER_MATERIAL, material_id=mat.material_id,
                          chunk_id=chunk_id, chunk_loc="p1", char_start=0, char_end=5),
            ),
        ),
    ).record_id
    index.run_once()

    # Forced task pushes memory + material + history
    runner = TaskRunner(home, tasks, history, settings, None, lambda *a: None, ToolRegistry(),
                        Notifier(conn, lambda: [], None), None, recall=recall)
    sid = history.new_session("t_force")
    t_force = tasks.create(sid, "量子纠错码", "client", task_id="t_force",
                           prompt_version="stage5-2", open_groups=["files_and_shell", "memory"],
                           memory_search="on")
    history.append(sid, EntryKind.USER_MESSAGE, {"text": "量子纠错码有什么资料", "files": []},
                   role="user", channel="client")
    index.run_once()  # Even if current task's message is already indexed, it must not echo itself
    runner._push_layer2(t_force.id)

    [note] = [e for e in history.path_to_root(sid) if e.kind is EntryKind.SYSTEM_NOTE]
    l2 = note.content["layer2"]
    assert rec_id in l2["record_ids"]
    assert f"c{chunk_id}" in l2["material_ids"]
    assert str(old_eid) in l2["history_ids"]
    assert builtin.HEAD_MATERIALS in note.content["text"]
    assert builtin.HEAD_HISTORY in note.content["text"]
    assert "表面码" in note.content["text"] and "百分之一" in note.content["text"]

    # Forgetting with_source removes memory, material, AND history from layer2 note
    forgetter.forget(rec_id, with_source=True, via="client")
    refreshed = history.get(note.id)
    assert refreshed.content["text"] == ""
    assert refreshed.content["layer2"]["record_ids"] == []
    assert refreshed.content["layer2"]["material_ids"] == []
    assert refreshed.content["layer2"]["history_ids"] == []


# ---- 6. ClientApi: settings.get work_thinking_caps, settings.set push, task.get ----


async def test_client_api_work_thinking_caps_and_task_fields(conn, home, tasks, history, settings):
    pushes: list[str] = []
    scheduled: list[int] = []

    async def push(method, params):
        pushes.append(method)

    notifier = Notifier(conn, lambda: [], push)
    cards = CardService(conn, notifier, push)
    intake = Intake(conn, home, tasks, history, stop_all=None, wake=lambda: None, push=push)
    prober = SimpleNamespace(schedule=lambda: scheduled.append(1) or True)
    api = ClientApi(
        conn, settings, FakeKeychain(), cards, notifier, intake, None, None,
        lambda: None, lambda *a: None, None, push=push, tasks=tasks, thinking_prober=prober,
    )

    # No work slot -> None
    snap0 = await api.call("settings.get")
    assert snap0["models.work_thinking_caps"] is None
    assert scheduled == []

    # Client cannot write models.thinking_caps
    with pytest.raises(RpcError) as ei:
        await api.call("settings.set", {"key": "models.thinking_caps", "value": {}})
    assert ei.value.code == UNAUTHORIZED

    # Writing the 3 new settings pushes settings.changed
    for k, v in [("tasks.thinking", "off"), ("tasks.effort", "low"), ("tasks.memory_search", "on")]:
        await api.call("settings.set", {"key": k, "value": v})
    assert pushes.count("settings.changed") == 3

    # Configure work model -> settings.get returns {"checking": True} and triggers prober
    await api.call("settings.set", {"key": "models.providers", "value": [
        {"id": "mm", "kind": "anthropic_compat", "base_url": "https://api.minimaxi.com/anthropic", "context_size": 200000}
    ]})
    await api.call("settings.set", {"key": "models.slots", "value": {
        "work": {"provider": "mm", "model": "MiniMax-M3.1-Flash"}, "background": None, "screen": None,
    }})
    snap1 = await api.call("settings.get")
    assert snap1["models.work_thinking_caps"] == {"checking": True}
    assert len(scheduled) >= 1

    # Once caps are recorded, settings.get returns them directly
    key = "mm|https://api.minimaxi.com/anthropic|MiniMax-M3.1-Flash"
    settings.set("models.thinking_caps", {key: {
        "off": False, "effort": True, "on_shape": "adaptive", "off_shape": None, "checked_at": "2026-11-26T00:00:00Z",
    }})
    snap2 = await api.call("settings.get")
    assert snap2["models.work_thinking_caps"]["off"] is False
    assert snap2["models.work_thinking_caps"]["effort"] is True

    # task.get exposes thinking, effort, memory_search
    t = tasks.create(history.new_session("t_api"), "测试", "client",
                     thinking="off", effort="low", memory_search="on")
    detail = await api.call("task.get", {"task_id": t.id})
    assert detail["thinking"] == "off"
    assert detail["effort"] == "low"
    assert detail["memory_search"] == "on"


async def test_rejection_before_probe_is_provisional_and_probe_still_runs(conn, history, tasks, settings):
    """检测还没跑完就先被拒：记下的是临时记录，重试用该类模型默认的"开"形状；后台检测照样跑并覆盖。"""
    settings.set("models.providers", [{"id": "a", "kind": "anthropic", "base_url": None, "context_size": 200000}])
    settings.set("models.slots", {"work": {"provider": "a", "model": "claude-x"}, "background": None, "screen": None})
    specs_seen: list[ThinkingSpec] = []
    scripted = ScriptedModel([("error", http_error(400)), ("ok", [TextBlock(text="好")])])

    def factory(cfg, name, key, **kw):
        specs_seen.append(kw["thinking_spec"])
        return scripted

    gw = ModelGateway(tasks, history, settings, FakeKeychain({"model:a": "sk-a"}),
                      model_factory=factory, sleep=lambda s: asyncio.sleep(0))
    s = history.new_session("t")
    t = tasks.create(s, "x", "client", thinking="off", effort="medium")
    tasks.transition(t.id, TaskState.RUNNING, "start")
    await gw.call(tasks.issue_lease(t.id), Slot.WORK, s, "r1", "stage5-2", USER_MSG, None, None)
    assert specs_seen[1].mode == "on" and specs_seen[1].shape == "adaptive"     # 不是 "none"（真 Claude 不传就不想）
    key = caps_key(ProviderConfig("a", ProviderKind.ANTHROPIC, None, 200000), "claude-x")
    assert settings.get("models.thinking_caps")[key]["provisional"] is True
    assert work_thinking_caps(settings) == {"checking": True}

    def probe_factory(cfg, name, key, **kw):
        return ScriptedModel([("ok", [TextBlock(text="2")])])

    prober = ThinkingProber(settings, FakeKeychain({"model:a": "sk-a"}), model_factory=probe_factory)
    entry = await prober.probe_work()
    assert entry is not None and entry["off"] is True and "provisional" not in entry
    assert settings.get("models.thinking_caps")[key]["off"] is True
