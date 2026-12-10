# tests/control/test_harness2_e2e.py
import json
from agentscope.message import TextBlock, ToolCallBlock, ToolResultState
from megent.outbox import render_text
from megent.tasks.store import TaskState as S
from tests.fakes import FakeTool

def call(i, name, args):
    return ("ok", [ToolCallBlock(id=f"c{i}", name=name, input=json.dumps(args, ensure_ascii=False))])

async def test_plan_tool_deliver_end_to_end(harness2):
    """真的 agent 子进程：列计划 → 读文件 → 勾掉 → 交付，引用读文件那条记录。"""
    h = harness2
    h.registry.tool = FakeTool(text="内容")
    h.model.script = [
        call(1, "Plan", {"steps": [{"text": "读文件", "done": False}]}),
        call(2, "Read", {"file_path": "/workspace/a.txt"}),
        call(3, "Plan", {"steps": [{"text": "读文件", "done": True}]}),
        call(4, "Deliver", {"verified": [{"text": "读了 a.txt", "records": [2]}]}),
    ]
    task = await h.submit("读一下 a.txt")
    assert await h.runner.run_one(task) is S.DONE
    text = [render_text(i["body"]) for i in h.outgoing if i.get("body")][-1]
    assert "做完并核实过的" in text and "读了 a.txt" in text
    assert h.conn.execute("SELECT end_reason FROM task_runs WHERE task_id=?", (task.id,)).fetchone()[0] == "delivered"

async def test_end_without_deliver_nudged_then_failed_end_to_end(harness2):
    """真的 agent 子进程：不交付就想结束 → 提醒一次接着做 → 还不交付 → 没做完，只发一条"没做完"。"""
    h = harness2
    h.model.script = [("ok", [TextBlock(text="我做完了")]), ("ok", [TextBlock(text="真的做完了")])]
    task = await h.submit("随便回一句")
    assert await h.runner.run_one(task) is S.FAILED
    assert h.tasks.get(task.id).nudged == 1
    bodies = [json.loads(r[0]) for r in h.conn.execute("SELECT body FROM outgoing WHERE task_id=?", (task.id,))]
    assert [b.get("text_key") for b in bodies] == ["task.failed"]
    assert "它最后说：真的做完了" in render_text(bodies[0])
    assert h.conn.execute("SELECT end_reason FROM task_runs WHERE task_id=?", (task.id,)).fetchone()[0] == "failed"


async def test_wrong_note_fixed_in_place_and_mentioned(harness2_notes):
    """照一条错的笔记做，失败后它当场改掉，交付里那一行"记了 1 条经验"。"""
    h = harness2_notes
    h.registry.tool = FakeTool(text="没找到这个菜单", state=ToolResultState.ERROR)
    task = await h.submit("开发票")
    basis = h.calls.record(task.id, 0, "c0", "Read", {}, "ok")
    old = h.notes.write(task.id, "personal", "购物网站", "发票在'账户设置'里", [basis])
    h.model.script = [
        call(1, "Read", {"file_path": "x"}),
        call(2, "Note", {"action": "update", "note_id": old.id,
                         "content": "发票不在'账户设置'，在'我的订单'里", "basis": [basis + 1]}),
        call(3, "Deliver", {"unverified": ["发票还没开"], "not_done": [{"text": "开发票", "reason": "要你登录"}]}),
    ]
    await h.runner.run_one(task)
    text = [render_text(i["body"]) for i in h.outgoing if i.get("body")][-1]
    assert "记了 1 条经验" in text and h.notes.list("personal")[0].version == 2
