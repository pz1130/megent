import pytest
from megent.harness.hints import ResumeHints
from megent.models.catalog import Slot
from megent.outbox import render_text
from megent.tasks.store import TaskState as S
from tests.fakes import FakeKeychain, http_error
from tests.harness.test_caps import harness2_caps  # noqa: F401  (fixture)


async def _true():
    return True


async def test_eight_retries_then_system_pause_not_failure(harness2_caps):
    h = harness2_caps
    h.model.script = [("error", http_error(503))] * 9
    task = await h.submit("hi")
    assert await h.runner.run_one(task) is S.PAUSED
    t = h.tasks.get(task.id)
    assert (t.pause_by, t.pause_reason) == ("system", "model_failing")
    assert len(h.model.calls) == 9                        # 第一次加 8 次重试，没有第 10 次
    texts = [render_text(i["body"]) for i in h.outgoing if i.get("body")]
    # 暂停通知里带上脱敏后的错误详情（format_error_detail）
    assert any("模型一直出错（http_503: http 503），重试 8 次后暂停了" in x for x in texts)


async def test_missing_key_is_config_pause(harness2_caps):
    h = harness2_caps
    h.model_gw._keychain = FakeKeychain({})
    task = await h.submit("hi")
    assert await h.runner.run_one(task) is S.PAUSED
    assert h.tasks.get(task.id).pause_reason == "config_missing"


async def test_hints_once_per_pause(harness2_caps, settings):
    h = harness2_caps
    task = await h.submit("hi")
    await h.pause.pause_task(task.id, by="system", reason="model_failing")
    ok = {"v": False}

    async def probe(slot):
        return ok["v"]
    h.model_gw.probe = probe
    hints = ResumeHints(h.conn, h.tasks, settings, h.notifier, h.budget, h.model_gw, slot_ready=_true)
    hints._last_probe = 0
    assert await hints.check_once() == []
    ok["v"] = True
    hints._last_probe = 0
    assert await hints.check_once() == ["model"]
    hints._last_probe = 0
    assert await hints.check_once() == []                  # 同一次暂停只提示一次
    assert h.tasks.get(task.id).state is S.PAUSED          # 提示不等于继续


async def test_probe_true_on_success_false_on_error(harness2_caps):
    h = harness2_caps
    h.model.script = [("ok", [__import__("agentscope.message", fromlist=["TextBlock"]).TextBlock(text="p")]),
                      ("error", http_error(503))]
    assert await h.model_gw.probe(Slot.WORK) is True
    assert await h.model_gw.probe(Slot.WORK) is False
    scopes = [r[0] for r in h.conn.execute("SELECT job FROM model_calls WHERE job='probe'")]
    assert len(scopes) == 2
