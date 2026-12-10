"""lark_lite：只加载飞书 SDK 用得到的部分，事件分发和 SDK 自带的分发器一模一样。

都在子进程里跑：要看的是"进程里第一次导入飞书 SDK"时发生什么，本进程里别的测试可能已经导入过了。
"""
import json
import subprocess
import sys

import pytest


def run(code: str) -> dict:
    out = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, timeout=120)
    assert out.returncode == 0, out.stderr
    return json.loads(out.stdout.strip().splitlines()[-1])


def test_loads_only_what_megent_uses():
    r = run("""
import json, sys
import megent.channels.feishu.api, megent.channels.feishu.channel
import lark_oapi.ws.client
from megent.channels.feishu import lark_lite
from megent.channels.feishu.api import LarkFeishuApi
api = LarkFeishuApi("cli_x", lambda: "s")
mods = [m for m in sys.modules if m.startswith("lark_oapi")]
print(json.dumps({"installed": lark_lite.INSTALLED, "count": len(mods),
                  "hire": any(m.startswith("lark_oapi.api.hire.v1.") for m in mods),
                  "full_dispatcher": hasattr(sys.modules["lark_oapi.event.dispatcher_handler"], "EventDispatcherHandlerBuilder"),
                  "send": callable(api.client.im.v1.message.acreate),
                  "upload": callable(api.client.im.v1.image.acreate) and callable(api.client.im.v1.file.acreate),
                  "resource": callable(api.client.im.v1.message_resource.aget)}))
""")
    assert r["installed"] is True
    assert r["count"] < 1500            # 整个导入是一万多个
    assert not r["hire"] and not r["full_dispatcher"]
    assert r["send"] and r["upload"] and r["resource"]


MESSAGE = {"schema": "2.0",
           "header": {"event_id": "ev_1", "event_type": "im.message.receive_v1", "create_time": "1000",
                      "token": "", "app_id": "cli_x", "tenant_key": "t"},
           "event": {"sender": {"sender_id": {"open_id": "ou_owner"}, "sender_type": "user"},
                     "message": {"message_id": "om_1", "chat_id": "oc_1", "chat_type": "p2p",
                                 "message_type": "text", "content": json.dumps({"text": "你好"}),
                                 "create_time": "1000", "parent_id": "om_0"}}}
MENU = {"schema": "2.0",
        "header": {"event_id": "ev_2", "event_type": "application.bot.menu_v6", "create_time": "1000",
                   "token": "", "app_id": "cli_x", "tenant_key": "t"},
        "event": {"operator": {"operator_id": {"open_id": "ou_owner"}}, "event_key": "stop", "timestamp": 1}}
CARD = {"schema": "2.0",
        "header": {"event_id": "ev_3", "event_type": "card.action.trigger", "create_time": "1000",
                   "token": "", "app_id": "cli_x", "tenant_key": "t"},
        "event": {"operator": {"open_id": "ou_owner"}, "token": "tok",
                  "action": {"value": {"card_id": "c1", "option": "a"}, "tag": "button"},
                  "context": {"open_message_id": "om_card", "open_chat_id": "oc_1"}}}
UNKNOWN = {"schema": "2.0",
           "header": {"event_id": "ev_4", "event_type": "hire.application.stage_changed_v1", "create_time": "1",
                      "token": "", "app_id": "cli_x", "tenant_key": "t"}, "event": {}}

DISPATCH = """
import json, sys
from megent.channels.feishu.lark_lite import LiteDispatcher
from lark_oapi.core.json import JSON
from lark_oapi.event.callback.model.p2_card_action_trigger import P2CardActionTriggerResponse
events = json.loads(sys.argv[1])
def build(builder, seen):
    return (builder.register_p2_im_message_receive_v1(lambda d: seen.append(JSON.marshal(d)))
            .register_p2_application_bot_menu_v6(lambda d: seen.append(JSON.marshal(d)))
            .register_p2_card_action_trigger(
                lambda d: (seen.append(JSON.marshal(d)), P2CardActionTriggerResponse({"toast": {"type": "info", "content": "ok"}}))[1])
            .build())
def feed(handler, seen):
    out = []
    for ev in events:
        try:
            r = handler._do_without_validation(json.dumps(ev).encode())
            out.append(None if r is None else JSON.marshal(r))
        except Exception as e:
            out.append(type(e).__name__ + ":" + str(e))
    return out
"""


def test_lite_dispatcher_matches_the_sdk_dispatcher():
    events = json.dumps([MESSAGE, MENU, CARD, UNKNOWN])
    code = DISPATCH + """
import lark_oapi
lite_seen, sdk_seen = [], []
lite = feed(build(LiteDispatcher.builder("", ""), lite_seen), lite_seen)
sdk = feed(build(lark_oapi.EventDispatcherHandler.builder("", ""), sdk_seen), sdk_seen)
print(json.dumps({"lite": lite, "sdk": sdk, "lite_seen": lite_seen, "sdk_seen": sdk_seen}))
"""
    # 先整个导入 lark_oapi：这时 lark_lite 不装空壳，两个分发器在同一个进程里比
    out = subprocess.run([sys.executable, "-c", "import lark_oapi\n" + code, events],
                         capture_output=True, text=True, timeout=120)
    assert out.returncode == 0, out.stderr
    r = json.loads(out.stdout.strip().splitlines()[-1])
    assert r["lite"] == r["sdk"]
    assert r["lite_seen"] == r["sdk_seen"] and len(r["lite_seen"]) == 3
    assert r["lite"][3].startswith("EventException")       # 没登记的事件：和 SDK 一样报错
    message = json.loads(r["lite_seen"][0])
    assert message["event"]["message"]["message_id"] == "om_1"
    assert message["event"]["sender"]["sender_id"]["open_id"] == "ou_owner"


def test_lite_dispatcher_works_with_only_the_lite_sdk_loaded():
    events = json.dumps([MESSAGE, MENU, CARD])
    out = subprocess.run([sys.executable, "-c", DISPATCH + """
from megent.channels.feishu import lark_lite
seen = []
res = feed(build(LiteDispatcher.builder("", ""), seen), seen)
print(json.dumps({"installed": lark_lite.INSTALLED, "res": res, "n": len(seen)}))
""", events], capture_output=True, text=True, timeout=120)
    assert out.returncode == 0, out.stderr
    r = json.loads(out.stdout.strip().splitlines()[-1])
    assert r["installed"] is True and r["n"] == 3
    assert r["res"][0] is None and r["res"][1] is None
    assert json.loads(r["res"][2])["toast"]["content"] == "ok"
