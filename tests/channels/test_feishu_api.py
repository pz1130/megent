# tests/channels/test_feishu_api.py
import asyncio, json, time
import httpx, pytest, requests
import lark_oapi.core.token.manager as tm
from lark_oapi.core.http import Transport
from lark_oapi.core.model import RawResponse
from megent.channels.feishu.api import LarkFeishuApi, TenantToken, FeishuUnavailable, FeishuError, TOKEN_INVALID_CODES

def raw(body, status=200):
    r = RawResponse(); r.status_code = status; r.headers = {"content-type": "application/json"}
    r.content = json.dumps(body).encode()
    return r

class FakeTokenPost:
    def __init__(self, delay=0.0): self.calls, self.delay, self.fail = 0, delay, None
    async def __call__(self, url, payload):
        self.calls += 1; await asyncio.sleep(self.delay)
        if self.fail: raise self.fail
        return {"code": 0, "msg": "ok", "tenant_access_token": f"t-{self.calls}", "expire": 7200}

def make_api(post):
    return LarkFeishuApi("cli_x", lambda: "s", token=TenantToken("cli_x", lambda: "s", post=post))

@pytest.fixture(autouse=True)
def no_sync_token(monkeypatch):
    def boom(*a, **kw): raise AssertionError("SDK fetched a token synchronously")
    monkeypatch.setattr(tm.TokenManager, "get_self_tenant_token", staticmethod(boom))

async def test_send_uses_our_async_token_and_loop_keeps_running(monkeypatch):
    seen = []
    async def aexecute(conf, req, option=None):
        seen.append(option.tenant_access_token); return raw({"code": 0, "msg": "ok", "data": {"message_id": "om_1"}})
    monkeypatch.setattr(Transport, "aexecute", staticmethod(aexecute))
    api = make_api(FakeTokenPost(delay=0.25))
    gaps, stop = [], asyncio.Event()
    async def beat():
        last = time.monotonic()
        while not stop.is_set():
            await asyncio.sleep(0.02); now = time.monotonic(); gaps.append(now - last); last = now
    b = asyncio.create_task(beat())
    assert await api.send("ou_x", "text", {"text": "hi"}, "u1") == "om_1"
    stop.set(); await b
    assert seen == ["t-1"] and max(gaps) < 0.1

async def test_token_cached_single_flight_and_refreshed():
    post = FakeTokenPost(delay=0.05); now = {"t": 1000.0}
    tok = TenantToken("cli_x", lambda: "s", post=post, clock=lambda: now["t"])
    assert await asyncio.gather(tok.get(), tok.get(), tok.get()) == ["t-1"] * 3 and post.calls == 1
    now["t"] += 7200 - 600 - 1
    assert await tok.get() == "t-1"
    now["t"] += 2
    assert await tok.get() == "t-2" and post.calls == 2
    tok.invalidate()
    assert await tok.get() == "t-3"

@pytest.mark.parametrize("exc", [requests.exceptions.ConnectionError("down"), httpx.ConnectError("down"),
                                 json.JSONDecodeError("Expecting value", "", 0), RuntimeError("anything else")])
async def test_sdk_failures_become_unavailable(monkeypatch, exc):
    async def aexecute(conf, req, option=None): raise exc
    monkeypatch.setattr(Transport, "aexecute", staticmethod(aexecute))
    with pytest.raises(FeishuUnavailable):
        await make_api(FakeTokenPost()).send("ou_x", "text", {"text": "hi"}, "u1")

async def test_502_html_page_becomes_unavailable(monkeypatch):
    async def aexecute(conf, req, option=None):
        r = raw({}); r.status_code = 502; r.content = b"<html>bad gateway</html>"; return r
    monkeypatch.setattr(Transport, "aexecute", staticmethod(aexecute))
    with pytest.raises(FeishuUnavailable):
        await make_api(FakeTokenPost()).send("ou_x", "text", {"text": "hi"}, "u1")

async def test_token_failure_becomes_unavailable():
    post = FakeTokenPost(); post.fail = httpx.ConnectError("down")
    with pytest.raises(FeishuUnavailable):
        await make_api(post).send("ou_x", "text", {"text": "hi"}, "u1")

async def test_rejected_token_is_refreshed_once(monkeypatch):
    seen = []
    async def aexecute(conf, req, option=None):
        seen.append(option.tenant_access_token)
        if len(seen) == 1:
            return raw({"code": next(iter(TOKEN_INVALID_CODES)), "msg": "invalid access token"})
        return raw({"code": 0, "msg": "ok", "data": {"message_id": "om_2"}})
    monkeypatch.setattr(Transport, "aexecute", staticmethod(aexecute))
    assert await make_api(FakeTokenPost()).send("ou_x", "text", {"text": "hi"}, "u1") == "om_2"
    assert seen == ["t-1", "t-2"]

async def test_list_messages_asks_for_raw_card_json(monkeypatch):
    """第十三轮审阅：不传 card_msg_content_type 时飞书返回转换后的卡片，按钮回调里的 card_id 就没了。
    响应按飞书接口文档"获取会话历史消息"的格式写。"""
    card = {"schema": "2.0", "header": {"title": {"tag": "plain_text", "content": "选"}},
            "body": {"elements": [{"tag": "button", "text": {"tag": "plain_text", "content": "一"}, "type": "default",
                                   "behaviors": [{"type": "callback", "value": {"card_id": "c_abc123def456", "option": "a"}}]}]}}
    seen = []
    async def aexecute(conf, req, option=None):
        seen.append(req)
        return raw({"code": 0, "msg": "success", "data": {"has_more": False, "page_token": "", "items": [
            {"message_id": "om_card", "root_id": "", "parent_id": "", "msg_type": "interactive",
             "create_time": "2000000000123", "update_time": "2000000000123", "deleted": False, "updated": False,
             "chat_id": "oc_1", "sender": {"id": "cli_bot", "id_type": "app_id", "sender_type": "app", "tenant_key": "tk"},
             "body": {"content": json.dumps(card, ensure_ascii=False)}}]}})
    monkeypatch.setattr(Transport, "aexecute", staticmethod(aexecute))
    page = await make_api(FakeTokenPost()).list_messages("oc_1", 1_999_999_999, None)
    assert ("card_msg_content_type", "user_card_content") in seen[0].queries
    m = page.items[0]
    assert (m.message_id, m.sender_type, m.msg_type, m.create_time_ms) == ("om_card", "app", "interactive", 2_000_000_000_123)
    assert json.loads(m.content)["body"]["elements"][0]["behaviors"][0]["value"]["card_id"] == "c_abc123def456"

async def test_business_error_stays_feishu_error(monkeypatch):
    async def aexecute(conf, req, option=None): return raw({"code": 230002, "msg": "bot not in chat"})
    monkeypatch.setattr(Transport, "aexecute", staticmethod(aexecute))
    with pytest.raises(FeishuError) as ei:
        await make_api(FakeTokenPost()).send("ou_x", "text", {"text": "hi"}, "u1")
    assert ei.value.code == 230002

async def test_success_without_data_becomes_unavailable(monkeypatch):
    """终审后加的：返回成功却缺了 data，读结果时出的错也算"飞书这会儿连不上"，不是裸的 AttributeError。"""
    async def aexecute(conf, req, option=None): return raw({"code": 0, "msg": "ok"})
    monkeypatch.setattr(Transport, "aexecute", staticmethod(aexecute))
    api = make_api(FakeTokenPost())
    with pytest.raises(FeishuUnavailable):
        await api.send("ou_x", "text", {"text": "hi"}, "u1")
    with pytest.raises(FeishuUnavailable):
        await api.list_messages("oc_1", 0, None)

async def test_patching_another_apps_message_is_permanent(monkeypatch):
    """2026-11-12 本机实测：换了飞书应用后，改旧应用发的卡片回 230001；重试不会好，不能无限重试。"""
    async def aexecute(conf, req, option=None): return raw({"code": 230001, "msg": "invalid request param"})
    monkeypatch.setattr(Transport, "aexecute", staticmethod(aexecute))
    with pytest.raises(FeishuError) as ei:
        await make_api(FakeTokenPost()).patch("om_old_app", {"elements": []})
    assert ei.value.code == 230001 and ei.value.permanent
