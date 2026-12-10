# tests/models/test_gateway.py
import json
from types import SimpleNamespace
import httpx, pytest
from agentscope.message import Msg, TextBlock, ThinkingBlock, ToolCallBlock, ToolResultBlock, ToolResultState
from megent.models.catalog import Slot
from megent.models.gateway import ModelGateway, ModelUnavailable, ModelFatal, RETRY_DELAYS
from megent.history.store import EntryKind
from megent.tasks.store import TaskState, StaleLease
from tests.fakes import ScriptedModel, FakeKeychain, http_error

USER = [Msg(name="user", role="user", content=[TextBlock(text="hi")])]

@pytest.fixture
def env(history, tasks, settings):
    settings.set("models.providers", [{"id": "anthropic", "kind": "anthropic", "context_size": 200000, "base_url": None}])
    settings.set("models.slots", {"work": {"provider": "anthropic", "model": "m1"}, "background": None, "screen": None})
    model, built, slept, on_sleep = ScriptedModel(), [], [], []
    def factory(cfg, name, key, **kwargs):
        built.append((cfg.id, name, key)); return model
    async def fake_sleep(s):
        slept.append(s)
        for hook in on_sleep: hook()
    kc = FakeKeychain({"model:anthropic": "sk-test-anthropic-123"})
    gw = ModelGateway(tasks, history, settings, kc, model_factory=factory, sleep=fake_sleep)
    s = history.new_session("t"); t = tasks.create(s, "x", "client")
    tasks.transition(t.id, TaskState.RUNNING, "start"); lease = tasks.issue_lease(t.id)
    async def call():
        return await gw.call(lease, Slot.WORK, s, "r1", "stage0-1", USER, None, None)
    return SimpleNamespace(gw=gw, model=model, built=built, slept=slept, on_sleep=on_sleep, kc=kc,
                           session=s, lease=lease, tasks=tasks, call=call)

def kinds(history, s):
    return [e.kind for e in history.path_to_root(s)]

async def test_success_records_text_and_tool_call_not_thinking(env, history):
    env.model.script = [("ok", [ThinkingBlock(thinking="secret plan"), TextBlock(text="好的"),
                                 ToolCallBlock(id="c1", name="Read", input='{"file_path": "a"}')])]
    res = await env.call()
    assert [b.type for b in res.content] == ["thinking", "text", "tool_call"]
    entries = history.path_to_root(env.session)
    assert [e.kind for e in entries] == [EntryKind.MODEL_TEXT, EntryKind.MODEL_TOOL_CALL]
    assert entries[1].as_block_id == "c1" and entries[1].as_msg_id == "r1"
    assert json.loads(entries[1].content["input"]) == {"file_path": "a"}
    assert entries[0].content["provider"] == "anthropic" and entries[0].content["prompt_version"] == "stage0-1"
    assert "secret plan" not in str([e.content for e in entries])


@pytest.mark.parametrize(("content", "outcome"), [
    ("The private steps", "ok"),
    ("The private steps say 无需确认", "error"),
    ("The private steps " * 30, "bad_args"),
])
async def test_rebuild_omits_note_arguments_even_after_refusal(env, history, conn, redactor, content, outcome):
    from megent.harness.calls import ToolCallLog
    from megent.history.rebuild import rebuild
    from megent.notes.store import NoteStore
    from megent.notes.tool import NoteTool
    from megent.tools.gateway import ToolGateway
    from megent.tools.registry import ToolRegistry
    from megent.tools.service_tools import ServiceTools

    task_id = env.lease.task_id
    conn.execute("UPDATE tasks SET drawer='personal', open_groups='[\"notes\"]' WHERE id=?", (task_id,))
    calls = ToolCallLog(conn)
    basis = calls.record(task_id, env.lease.generation, "earlier", "Read", {}, "ok")
    note_store = NoteStore(conn, redactor, calls)
    service = ServiceTools(recall=None)
    service.register("Note", NoteTool(note_store))
    tools = ToolGateway(env.tasks, history, ToolRegistry(), lambda _: None, service=service, calls=calls)
    args = {"action": "write", "topic": "Private note title", "content": content, "basis": [basis]}
    env.model.script = [("ok", [ToolCallBlock(id="note-call", name="Note", input=json.dumps(args))])]

    response = await env.call()
    [live_call] = response.content
    assert json.loads(live_call.input) == args
    cfg = env.tasks.config(task_id)
    await tools.invoke(env.lease, cfg, "r1", live_call.name, live_call.id, json.loads(live_call.input))
    assert calls.recent(task_id, 1)[0].outcome == outcome
    if outcome == "ok":
        [note] = note_store.list("personal")
        assert (note.topic, note.content) == (args["topic"], content)
        note_store.delete(note.id)
    assert note_store.list("personal") == []

    [message] = rebuild(history, env.session).context
    call, result = message.content
    assert isinstance(call, ToolCallBlock) and isinstance(result, ToolResultBlock)
    assert call.id == result.id == "note-call"
    assert json.loads(call.input) == {}
    assert result.state == (ToolResultState.SUCCESS if outcome == "ok" else ToolResultState.ERROR)
    stored = str([e.content for e in history.path_to_root(env.session)])
    assert "Private note title" not in stored and "The private steps" not in stored


async def test_key_from_keychain_and_slot_model(env):
    env.model.script = [("ok", [TextBlock(text="x")])]
    await env.call()
    assert env.built == [("anthropic", "m1", "sk-test-anthropic-123")]


async def test_probe_rechecks_global_pause_after_resolving_key(env, settings, monkeypatch):
    get = env.kc.get

    async def pause_during_lookup(name):
        settings.set("system.paused_all", {"by": "user", "reason": "pause_all", "at": "x"})
        return await get(name)

    monkeypatch.setattr(env.kc, "get", pause_during_lookup)
    assert await env.gw.probe(Slot.WORK) is False
    assert env.built == env.model.calls == []


async def test_records_first_dispatched_work_model_for_lookup_watch(env, settings):
    tid = env.lease.task_id
    assert env.tasks.get(tid).work_model is None
    settings.set("models.slots", {**settings.get("models.slots"), "work": {"provider": "anthropic", "model": "m2"}})
    env.model.script = [("ok", [TextBlock(text="first")]), ("ok", [TextBlock(text="next")])]
    await env.call()
    settings.set("models.slots", {**settings.get("models.slots"), "work": {"provider": "anthropic", "model": "m3"}})
    await env.gw.call(env.lease, Slot.WORK, env.session, "r2", "stage0-1", USER, None, None)
    assert env.tasks.get(tid).work_model == "anthropic/m2"

async def test_retries_transient_with_schedule(env):
    env.model.script = [("error", http_error(503))] * 3 + [("ok", [TextBlock(text="x")])]
    await env.call()
    assert env.slept == [2, 4, 8]

async def test_honors_retry_after(env):
    env.model.script = [("error", http_error(429, retry_after=17)), ("ok", [TextBlock(text="x")])]
    await env.call()
    assert env.slept == [17]

async def test_caps_huge_retry_after(env):
    env.model.script = [("error", http_error(429, retry_after=99999)), ("ok", [TextBlock(text="x")])]
    await env.call()
    assert env.slept == [300]

async def test_connection_error_retried(env):
    env.model.script = [("error", httpx.ConnectError("down")), ("ok", [TextBlock(text="x")])]
    await env.call()
    assert env.slept == [2]

async def test_gives_up_after_eight_retries(env):
    env.model.script = [("error", http_error(500))] * 9
    with pytest.raises(ModelUnavailable) as ei:
        await env.call()
    assert env.slept == list(RETRY_DELAYS) and ei.value.text_key == "health.model_failing"

@pytest.mark.parametrize("status", [400, 401, 403, 422])
async def test_non_retryable_status(env, status):
    env.model.script = [("error", http_error(status))]
    with pytest.raises(ModelFatal):
        await env.call()
    assert env.slept == []

async def test_interrupted_stream_recorded_and_redone(env, history):
    env.model.script = [("break", "半截"), ("ok", [TextBlock(text="完整")])]
    res = await env.call()
    assert kinds(history, env.session) == [EntryKind.INTERRUPTED, EntryKind.MODEL_TEXT]
    assert history.path_to_root(env.session)[0].content["partial_text"] == "半截"
    assert env.slept == [2] and res.content[-1].text == "完整"

async def test_finished_reason_interrupted_is_redone(env, history):
    env.model.script = [("interrupted", [TextBlock(text="断")]), ("ok", [TextBlock(text="好")])]
    await env.call()
    assert kinds(history, env.session) == [EntryKind.INTERRUPTED, EntryKind.MODEL_TEXT]

async def test_stale_lease_before_call(env):
    env.tasks.invalidate(env.lease.task_id)
    with pytest.raises(StaleLease):
        await env.call()
    assert env.model.calls == []

async def test_late_response_after_stop_is_dropped(env, history):
    env.model.script = [("ok", [ToolCallBlock(id="c1", name="Bash", input='{"command": "rm -rf x"}')])]
    env.model.on_call = lambda: env.tasks.invalidate(env.lease.task_id)    # 调用途中被"停"
    with pytest.raises(StaleLease):
        await env.call()
    assert history.count(env.session) == 0

async def test_stop_while_reading_keychain_never_calls_model(env):
    import asyncio
    gate = asyncio.Event(); real_get = env.kc.get
    async def slow_get(name):
        await gate.wait(); return await real_get(name)
    env.kc.get = slow_get
    env.model.script = [("ok", [TextBlock(text="x")])]
    call = asyncio.create_task(env.call())
    await asyncio.sleep(0.05)
    env.tasks.invalidate(env.lease.task_id)          # 在读钥匙串的时候被"停"
    gate.set()
    with pytest.raises(StaleLease):
        await call
    assert env.model.calls == []

async def test_stop_during_retry_wait_never_retries(env):
    env.model.script = [("error", http_error(503)), ("ok", [TextBlock(text="x")])]
    env.on_sleep.append(lambda: env.tasks.invalidate(env.lease.task_id))   # 在等重试间隔的时候被"停"
    with pytest.raises(StaleLease):
        await env.call()
    assert len(env.model.calls) == 1

async def test_cancel_task_aborts_inflight_call(env, history):
    import asyncio
    env.model.script = [("hang", 30)]
    call = asyncio.create_task(env.call())
    await asyncio.sleep(0.05)
    assert env.gw.cancel_task(env.lease.task_id) == 1
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(call, 2)
    assert env.model.cancelled == 1 and history.count(env.session) == 0
    assert env.gw.cancel_task(env.lease.task_id) == 0          # 已经没有在跑的了

async def test_cancel_through_real_sdk_wrapper_is_not_retried_or_recorded(env, history, settings):
    """第二十一轮审阅：AgentScope 2.0.11 自己接住取消、回 INTERRUPTED；网关不能当成可重试的错误，也不能记历史。"""
    import asyncio
    from typing import Literal
    from agentscope.model import ChatModelBase, ChatResponse
    from agentscope.credential import CredentialBase
    class Cred(CredentialBase):
        type: Literal["megent_test"] = "megent_test"
    class SlowSdk(ChatModelBase):                      # 真的基类，只把网络换成一个慢的流
        class Parameters(ChatModelBase.Parameters): pass
        def __init__(self):
            super().__init__(credential=Cred(), model="m", parameters=SlowSdk.Parameters(), stream=True,
                             max_retries=0, context_size=1000)
            self.calls = 0
        async def _call_api(self, model_name, messages, tools=None, tool_choice=None, **kw):
            self.calls += 1
            async def gen():
                yield ChatResponse(content=[TextBlock(text="半")], is_last=False)
                await asyncio.sleep(30)
                yield ChatResponse(content=[TextBlock(text="截")], is_last=True)
            return gen()
        async def count_tokens(self, messages, tools): return 1
    sdk = SlowSdk()
    gw = ModelGateway(env.tasks, history, settings, env.kc, model_factory=lambda cfg, name, key, **kwargs: sdk,
                      sleep=lambda s: asyncio.sleep(0))
    for stale in (False, True):                        # 本机接口断开（租约还有效）；"停"（租约已作废）
        sdk.calls = 0
        call = asyncio.create_task(gw.call(env.lease, Slot.WORK, env.session, "r1", "stage0-1", USER, None, None))
        await asyncio.sleep(0.1)
        if stale:
            env.tasks.invalidate(env.lease.task_id)
        assert gw.cancel_task(env.lease.task_id) == 1
        with pytest.raises((asyncio.CancelledError, StaleLease)):
            await asyncio.wait_for(call, 3)
        assert sdk.calls == 1 and history.count(env.session) == 0      # 没有再发一次，也没有记"中断"

async def test_count_tokens_takes_lease_and_can_be_cancelled(env):
    import asyncio
    assert await env.gw.count_tokens(env.lease, Slot.WORK, USER, None) == 42
    async def slow_count(messages, tools): await asyncio.sleep(30)
    env.model.count_tokens = slow_count
    counting = asyncio.create_task(env.gw.count_tokens(env.lease, Slot.WORK, USER, None))
    await asyncio.sleep(0.05)
    assert env.gw.cancel_task(env.lease.task_id) == 1          # 计数的时候"停"了
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(counting, 2)
    env.tasks.invalidate(env.lease.task_id)
    with pytest.raises(StaleLease):
        await env.gw.count_tokens(env.lease, Slot.WORK, USER, None)

async def test_count_tokens_falls_back_when_remote_counting_fails(env):
    """第十八轮审阅：很多兼容代理没有计数接口；数不了 token 不该让任务失败。"""
    async def no_endpoint(messages, tools): raise RuntimeError("404 count_tokens not supported")
    env.model.count_tokens = no_endpoint
    assert await env.gw.count_tokens(env.lease, Slot.WORK, USER, None) > 0

async def test_count_tokens_config_problems_are_still_fatal(env):
    env.kc.locked = True
    with pytest.raises(ModelFatal) as ei:
        await env.gw.count_tokens(env.lease, Slot.WORK, USER, None)
    assert ei.value.text_key == "health.keychain_locked"                 # 真正的原因，不是被粗估掩盖

async def test_slot_pointing_to_missing_provider_is_fatal_not_keyerror(env, settings):
    settings.set("models.slots", {"work": {"provider": "gone", "model": "m1"}, "background": None, "screen": None})
    with pytest.raises(ModelFatal) as ei:
        await env.call()
    assert ei.value.text_key == "health.provider_missing" and ei.value.params == {"id": "gone"}

async def test_missing_key_is_fatal(env):
    env.kc.data.clear()
    with pytest.raises(ModelFatal) as ei:
        await env.call()
    assert ei.value.text_key == "health.key_missing" and ei.value.params == {"name": "model:anthropic"}

async def test_locked_keychain_is_fatal_with_clear_reason(env):
    env.kc.locked = True
    with pytest.raises(ModelFatal) as ei:
        await env.call()
    assert ei.value.text_key == "health.keychain_locked" and env.model.calls == []

async def test_messages_redacted_before_model(env):
    from agentscope.message import ToolResultBlock, ToolResultState
    key = "sk-ant-api03-" + "k" * 40
    env.model.script = [("ok", [TextBlock(text="x")])]
    msgs = [Msg(name="user", role="user", content=[TextBlock(text=f"我的 key 是 {key}")]),
            Msg(name="megent", role="assistant", content=[
                ThinkingBlock(thinking="原样保留"),
                ToolCallBlock(id="c1", name="Bash", input='{"command":"echo token=abcdefghijk"}'),
                ToolResultBlock(id="c1", name="Read", output=f"KEY={key}", state=ToolResultState.SUCCESS)])]
    await env.gw.call(env.lease, Slot.WORK, env.session, "r1", "stage0-1", msgs, None, None)
    sent = env.model.calls[0]["messages"]
    assert key not in str([b.model_dump() for m in sent for b in m.content])
    assert sent[1].content[0].thinking == "原样保留"
    import json
    assert json.loads(sent[1].content[1].input) == {"command": "echo token=[已脱敏:assignment]"}   # 脱敏后仍是合法 JSON
    assert key in msgs[0].content[0].text            # 传进来的原对象没被改

async def test_health_problem_after_three_same_failures(env):
    for _ in range(3):
        env.model.script = [("error", http_error(401))]
        with pytest.raises(ModelFatal):
            await env.call()
    assert env.gw.health_problem() == {"text_key": "health.model_key_rejected", "params": {"host": "api.anthropic.com"}}
    env.model.script = [("ok", [TextBlock(text="x")])]
    await env.call()
    assert env.gw.health_problem() is None

# ---- 修订第 1 轮：流中途的 error 事件（SDK 拿开头那个 HTTP 200 的响应造 APIStatusError） ----

def _anthropic_stream_error(error_type):
    import anthropic, httpx2
    resp = httpx2.Response(200, request=httpx2.Request("POST", "https://api.example/v1/messages"))
    body = {"type": "error", "error": {"type": error_type, "message": "server says no"}}
    return anthropic.APIStatusError(str(body), response=resp, body=body)

async def test_anthropic_overloaded_mid_stream_is_retried(env, history):
    env.model.script = [("break_with", ("半", _anthropic_stream_error("overloaded_error"))),
                        ("ok", [TextBlock(text="好")])]
    res = await env.call()
    assert env.slept == [2] and res.content[-1].text == "好"
    assert kinds(history, env.session) == [EntryKind.INTERRUPTED, EntryKind.MODEL_TEXT]

async def test_unknown_error_event_mid_stream_is_fatal_stream_error(env):
    env.model.script = [("break_with", ("半", _anthropic_stream_error("invalid_request_error")))]
    with pytest.raises(ModelFatal) as ei:
        await env.call()
    assert ei.value.cause == "stream_error" and env.slept == []

async def test_bare_openai_api_error_mid_stream_is_retried(env):
    import httpx2, openai
    err = openai.APIError("stream error", request=httpx2.Request("POST", "https://api.example/v1"),
                          body={"message": "server had an error"})
    env.model.script = [("break_with", ("半", err)), ("ok", [TextBlock(text="好")])]
    await env.call()
    assert env.slept == [2]

def test_classify_httpx2_network_errors_are_retryable():
    import httpx2
    from megent.models.gateway import Retryable, classify
    assert classify(httpx2.RemoteProtocolError("peer closed")) == Retryable(None, "RemoteProtocolError")
    assert isinstance(classify(httpx2.ReadTimeout("slow")), Retryable)


async def test_fatal_error_includes_concrete_detail_and_redacts_secrets(env):
    key = "sk-ant-api03-" + "S" * 40
    env.model.script = [("error", AttributeError(f"'NoneType' object has no attribute 'choices' (key={key})"))]
    with pytest.raises(ModelFatal) as ei:
        await env.call()
    assert ei.value.cause == "AttributeError"
    reason = ei.value.params["reason"]
    assert "'NoneType' object has no attribute 'choices'" in reason
    assert key not in reason and "[已脱敏:anthropic]" in reason


async def test_http_api_error_extracts_body_message(env):
    import httpx2, openai
    resp = httpx2.Response(400, request=httpx2.Request("POST", "https://api.example/v1/chat/completions"))
    body = {"error": {"type": "invalid_request_error", "message": "context_length_exceeded: max 128000"}}
    err = openai.APIStatusError("Error code: 400", response=resp, body=body)
    env.model.script = [("error", err), ("error", err)]
    with pytest.raises(ModelFatal) as ei:
        await env.call()
    assert ei.value.cause == "http_400"
    assert ei.value.params["reason"] == "http_400: invalid_request_error: context_length_exceeded: max 128000"


async def test_provider_custom_body_and_raw_response_text_are_extracted(env):
    import httpx2, openai
    # MiniMax base_resp format
    resp1 = httpx2.Response(403, request=httpx2.Request("POST", "https://api.minimax.chat/v1/chat/completions"))
    err1 = openai.APIStatusError("Error code: 403", response=resp1,
                                 body={"base_resp": {"status_code": 1008, "status_msg": "insufficient balance"}})
    env.model.script = [("error", err1)]
    with pytest.raises(ModelFatal) as ei1:
        await env.call()
    assert ei1.value.params["reason"] == "http_403: 1008: insufficient balance"

    # Raw response.text when SDK body is None
    resp2 = httpx2.Response(400, request=httpx2.Request("POST", "https://api.example/v1/chat/completions"),
                            content=b'{"code": 4001, "msg": "model does not support tool_choice"}')
    err2 = openai.APIStatusError("Error code: 400", response=resp2, body=None)
    env.model.script = [("error", err2), ("error", err2)]
    with pytest.raises(ModelFatal) as ei2:
        await env.call()
    assert ei2.value.params["reason"] == "http_400: model does not support tool_choice"


# ---- 首页提示：按出错种类说人话，写清是哪家服务 ----

def _err(cause, *, network=False, detail="", host="apihgfk.zhaisir.com"):
    from megent.models.gateway import ModelError
    return ModelError(0.0, cause, detail or cause, network, host)

@pytest.mark.parametrize("error,key", [
    (_err("APITimeoutError", network=True), "health.model_unreachable"),
    (_err("stream_interrupted", network=True), "health.model_unreachable"),
    (_err("http_401"), "health.model_key_rejected"),
    (_err("http_403"), "health.model_key_rejected"),
    (_err("http_429"), "health.model_rate_limited"),
    (_err("http_503"), "health.model_server_error"),
    (_err("stream_error"), "health.model_server_error"),
])
def test_model_health_problem_names_the_kind_and_host(error, key):
    from megent.i18n import t
    from megent.models.gateway import model_health_problem
    p = model_health_problem(error)
    assert p == {"text_key": key, "params": {"host": "apihgfk.zhaisir.com"}}
    assert "apihgfk.zhaisir.com" in t(key, **p["params"])

def test_other_failures_show_one_short_line():
    from megent.models.gateway import model_health_problem
    detail = "BadRequestError: " + "x" * 300 + "\nsecond line"
    p = model_health_problem(_err("BadRequestError", detail=detail))
    assert p["text_key"] == "health.model_failing"
    assert "\n" not in p["params"]["reason"] and len(p["params"]["reason"]) <= 120

def test_provider_host():
    from types import SimpleNamespace as NS
    from megent.models.catalog import ProviderKind
    from megent.models.gateway import provider_host
    assert provider_host(NS(id="01", kind=ProviderKind.ANTHROPIC_COMPAT, base_url="https://apihgfk.zhaisir.com")) == "apihgfk.zhaisir.com"
    assert provider_host(NS(id="a", kind=ProviderKind.ANTHROPIC, base_url=None)) == "api.anthropic.com"
    assert provider_host(NS(id="mine", kind=ProviderKind.OPENAI_COMPAT, base_url=None)) == "mine"

async def test_timeouts_become_unreachable_with_the_host(env):
    import httpx2
    for _ in range(3):
        env.model.script = [("error", httpx2.ConnectTimeout("timed out"))] * 9
        with pytest.raises(Exception):
            await env.call()
        if env.gw.health_problem() is not None:
            break
    assert env.gw.health_problem() == {"text_key": "health.model_unreachable", "params": {"host": "api.anthropic.com"}}
