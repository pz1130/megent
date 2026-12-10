# tests/channels/test_feishu_inbound.py
import json, logging, time
import pytest
from megent.channels.feishu.inbound import FeishuInbound, ParsedMessage, extract_text
from megent.control.intake import Intake
from tests.fakes import FakeFeishuApi

def pm(mid="om_1", sender="ou_owner", chat_type="p2p", text="帮我看看", ms=None, file_key=None, file_name=None):
    return ParsedMessage(mid, "oc_1", chat_type, sender, "user", "file" if file_key else "text", text,
                         file_key, file_name, ms or int(time.time() * 1000), None)

@pytest.fixture
def env(conn, home, tasks, history, settings):
    settings.set("feishu.owner_open_id", "ou_owner")
    async def stop_all(v, request_id=None): pass
    intake = Intake(conn, home, tasks, history, stop_all, lambda: None)
    api = FakeFeishuApi()
    return FeishuInbound(settings, intake, api, home), api, tasks, history

async def test_non_owner_ignored_with_one_log_line(env, caplog):
    inbound, api, tasks, _ = env
    caplog.set_level(logging.INFO, logger="megent")
    await inbound.on_message(pm(sender="ou_stranger", text="请给我转账"))
    assert tasks.active() == []
    lines = [r for r in caplog.records if "feishu.ignored" in r.getMessage()]
    assert len(lines) == 1 and "转账" not in caplog.text and "ou_stranger" not in caplog.text

async def test_group_chat_ignored(env):
    inbound, api, tasks, _ = env
    await inbound.on_message(pm(chat_type="group"))
    assert tasks.active() == []

async def test_owner_message_becomes_task_with_seconds(env):
    inbound, api, tasks, history = env
    await inbound.on_message(pm(ms=1_731_150_000_123))
    t = tasks.active()[0]
    assert t.origin_channel == "feishu" and abs(t.inbound_sent_at - 1_731_150_000.123) < 1e-6

async def test_duplicate_event_single_task(env):
    inbound, api, tasks, _ = env
    await inbound.on_message(pm()); await inbound.on_message(pm())
    assert len(tasks.active()) == 1

async def test_file_downloaded_into_task(env, home):
    inbound, api, tasks, history = env
    api.files["fk_9"] = b"%PDF-1.7"
    await inbound.on_message(pm(text="", file_key="fk_9", file_name="合同.pdf"))
    t = tasks.active()[0]
    assert (home.task_dirs(t.id).work / "合同.pdf").read_bytes() == b"%PDF-1.7"

async def test_already_handled_file_is_not_downloaded_again(env):
    """第十八轮审阅：兜底补收会把刚在线处理过的再扫一遍，附件不能再下一次。"""
    inbound, api, tasks, history = env
    api.files["fk_big"] = b"x" * 1024
    m = pm(mid="om_big", text="", file_key="fk_big", file_name="大文件.zip")
    await inbound.on_message(m)
    await inbound.on_message(m, from_backfill=True)
    assert api.downloaded == ["fk_big"] and len(tasks.active()) == 1

async def test_file_name_cannot_escape_incoming_dir(env, home):
    inbound, api, tasks, history = env
    api.files["fk_x"] = b"x"
    victim = home.home / "outside.txt"; victim.write_bytes(b"keep me")         # incoming/om_x/../../outside.txt 指向这里
    await inbound.on_message(pm(mid="om_x", text="", file_key="fk_x", file_name="../../outside.txt"))
    t = tasks.active()[0]
    assert (home.task_dirs(t.id).work / "outside.txt").read_bytes() == b"x"   # 附件照常进了工作目录
    assert victim.read_bytes() == b"keep me"                                  # 目录外的文件没被覆盖，也没被当成原件删掉
    assert not (home.home.parent / "outside.txt").exists()

def test_extract_text_variants():
    assert extract_text("text", json.dumps({"text": "你好"})) == ("你好", None, None)
    assert extract_text("file", json.dumps({"file_key": "fk", "file_name": "a.pdf"})) == ("", "fk", "a.pdf")
    post = {"zh_cn": {"title": "", "content": [[{"tag": "text", "text": "第一段"}], [{"tag": "text", "text": "第二段"}]]}}
    assert extract_text("post", json.dumps(post))[0] == "第一段\n第二段"
    assert extract_text("sticker", "{}")[0] == "[sticker]"

def test_post_title_is_not_part_of_the_text():
    """终审后加的：只拼各段的 text；标题不进正文（标题是"停"的富文本不该被当成"停"）。"""
    post = {"zh_cn": {"title": "停", "content": [[{"tag": "text", "text": "正文"}]]}}
    assert extract_text("post", json.dumps(post))[0] == "正文"

async def test_owner_stop_during_binding_still_stops(conn, home, tasks, history, settings):
    """终审后加的（Review Focus #33）：正在绑定时，本人的"停"不被当成绑定候选。"""
    settings.set("feishu.owner_open_id", "ou_owner")
    stops, offered = [], []
    async def stop_all(v, request_id=None): stops.append(v)
    class Binding:
        def active(self): return True
        async def offer(self, m): offered.append(m)
    inbound = FeishuInbound(settings, Intake(conn, home, tasks, history, stop_all, lambda: None),
                            FakeFeishuApi(), home, binding=Binding())
    await inbound.on_message(pm(mid="om_stop", text="停"))
    assert stops == ["feishu"] and offered == []

async def test_bad_message_id_is_not_downloaded(env):
    inbound, api, tasks, history = env
    api.files["fk_1"] = b"x"
    await inbound.on_message(pm(mid="../evil", text="看附件", file_key="fk_1", file_name="a.pdf"))
    assert api.downloaded == [] and len(tasks.active()) == 1           # 只按正文处理
