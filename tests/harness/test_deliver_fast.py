import json

import pytest

from megent.cards import CardService
from megent.harness.ask import AskService
from megent.harness.calls import ToolCallLog
from megent.harness.deliver import DeliverService, Footer, named_files, split_attachments
from megent.harness.plan import PlanStore
from megent.harness.turns import Parked
from megent.outbox import Notifier, render_text
from megent.tasks.store import TaskState as S

BLOCK = "还有电脑操作的卡在等用户批，批完或作废之后再交付。"


@pytest.fixture
def fenv(home, conn, tasks, history):
    async def push(m, p):
        pass
    n = Notifier(conn, lambda: [], push)
    cards = CardService(conn, n, push)
    calls = ToolCallLog(conn)
    ask = AskService(conn, tasks, history, cards, PlanStore(conn), wake=lambda: None)
    d = DeliverService(conn, tasks, history, calls, n, home, ask, Footer(conn), wake=lambda: None)
    t = tasks.create(history.new_session("pending"), "明天天气", "client", prompt_version="stage5-2", mode="fast")
    tasks.transition(t.id, S.RUNNING, "s")
    return d, calls, t, tasks.issue_lease(t.id), home, conn


def _text(conn, task_id):
    r = conn.execute("SELECT body FROM outgoing WHERE task_id=? AND purpose='delivery'", (task_id,)).fetchone()
    return render_text(json.loads(r[0]))


def _file_names(conn, task_id):
    return [json.loads(r[0])["name"] for r in
            conn.execute("SELECT body FROM outgoing WHERE task_id=? AND kind='file' ORDER BY id", (task_id,))]


def test_changed_files_dedup_in_order_skips_running(fenv):
    d, calls, t, lease, home, conn = fenv
    calls.record(t.id, lease.generation, "c1", "Bash", {}, "ok", exit_code=0, files_changed=["b.json", "a.md"])
    calls.record(t.id, lease.generation, "c2", "Bash", {}, "error", exit_code=1, files_changed=["a.md", "c.txt"])
    calls.reserve(t.id, lease.generation, "c3", "Bash", {"command": "x"})
    assert calls.changed_files(t.id) == ["b.json", "a.md", "c.txt"]


def test_fast_name_match_needs_boundary():
    cands = ["a.md", "data.md", "out/报告.docx", "天气.md"]
    assert named_files("见 data.md", cands) == ["data.md"]
    assert named_files("报告在 out/报告.docx，另见天气.md。", cands) == ["out/报告.docx", "天气.md"]
    assert named_files("报告.docx 已更新", cands) == ["out/报告.docx"]
    assert named_files("a.mdx 不算", cands) == []


def test_fast_name_match_prefers_longer_names():
    assert named_files("见 年度报告.md", ["报告.md", "年度报告.md"]) == ["年度报告.md"]
    assert named_files("见年度报告.md，报告.md 也改了", ["报告.md", "年度报告.md"]) == ["报告.md", "年度报告.md"]
    assert named_files("see a.md.bak", ["a.md", "a.md.bak"]) == ["a.md.bak"]
    assert named_files("see a.md.bak", ["a.md"]) == []
    assert named_files("see a.md.", ["a.md"]) == ["a.md"]


async def test_fast_text_answer_is_delivered(fenv, tasks):
    d, calls, t, lease, home, conn = fenv
    r = await d.fast_end_hook(lease, tasks.config(t.id), "  明天晴，10–19℃。 ")
    assert r == {"action": "exit"}
    task = tasks.get(t.id)
    assert task.state is S.DONE and task.delivered_at
    assert _text(conn, t.id).startswith("【明天天气】\n明天晴，10–19℃。")
    row = conn.execute("SELECT verified, unverified, not_done, files, nothing_to_do FROM deliveries WHERE task_id=?",
                       (t.id,)).fetchone()
    assert json.loads(row[0]) == [] and json.loads(row[1]) == [{"text": "明天晴，10–19℃。", "why": None}]
    assert json.loads(row[2]) == [] and json.loads(row[3]) == [] and row[4] is None
    assert tasks.final_text(t.id).strip() == "明天晴，10–19℃。"


async def test_fast_attaches_only_named_changed_files(fenv, tasks):
    d, calls, t, lease, home, conn = fenv
    work = home.task_dirs(t.id).work
    (work / "out").mkdir()
    for name in ("天气.md", "raw.json", "旧.txt", "out/报告.docx"):
        (work / name).write_text(name)
    calls.record(t.id, lease.generation, "c1", "Bash", {}, "ok", exit_code=0,
                 files_changed=["天气.md", "raw.json", "out/报告.docx"])
    await d.fast_end_hook(lease, tasks.config(t.id),
                          "整理好了，raw.json 是原始数据，旧.txt 没动。\n\n附件：天气.md、报告.docx")
    assert _file_names(conn, t.id) == ["天气.md", "报告.docx"]
    assert "附件" not in _text(conn, t.id) and "raw.json 是原始数据" in _text(conn, t.id)


async def test_fast_mentioned_files_without_attachment_line_are_not_sent(fenv, tasks):
    d, calls, t, lease, home, conn = fenv
    for name in ("tc_ai.xml", "verge_ai.xml"):
        (home.task_dirs(t.id).work / name).write_text(name)
    calls.record(t.id, lease.generation, "c1", "Bash", {}, "ok", exit_code=0,
                 files_changed=["tc_ai.xml", "verge_ai.xml"])
    await d.fast_end_hook(lease, tasks.config(t.id), "今天三条新闻……原始 RSS 存在工作目录里（`tc_ai.xml`、`verge_ai.xml`）。")
    assert _file_names(conn, t.id) == []


def test_split_attachments():
    assert split_attachments("答案\n附件：a.md、b.md") == ("答案", "a.md、b.md")
    assert split_attachments("答案\n\n**附件**：`a.md`") == ("答案", "`a.md`")
    assert split_attachments("Done.\nAttachments: a.md, b.md\n") == ("Done.", "a.md, b.md")
    assert split_attachments("附件里写了 a.md 的内容") == ("附件里写了 a.md 的内容", "")
    assert split_attachments("附件：a.md") == ("附件：a.md", "a.md")         # 只有这一行：回答不能变成空的


async def test_fast_empty_answer_fails(fenv, tasks):
    d, calls, t, lease, home, conn = fenv
    assert await d.fast_end_hook(lease, tasks.config(t.id), "   ") == {"action": "exit"}
    assert tasks.get(t.id).state is S.FAILED and tasks.get(t.id).state_reason == "no_delivery"
    assert conn.execute("SELECT count(*) FROM deliveries").fetchone()[0] == 0


async def test_fast_blocker_parks_on_question_card(fenv, tasks):
    d, calls, t, lease, home, conn = fenv
    d.blockers.append(lambda tid: BLOCK)
    assert await d.fast_end_hook(lease, tasks.config(t.id), "好了，请批准") == {"action": "exit"}
    task = tasks.get(t.id)
    assert task.state is S.WAITING_ANSWER and task.state_reason == "fast_card_wait"
    card = d._ask.open_card(t.id)
    assert card is not None and card.kind == "task_question"
    assert conn.execute("SELECT count(*) FROM deliveries").fetchone()[0] == 0


async def test_fast_paused_task_not_delivered(fenv, tasks):
    d, calls, t, lease, home, conn = fenv
    tasks.transition(t.id, S.PAUSED, "user")
    with pytest.raises(Parked):
        await d.fast_end_hook(lease, tasks.config(t.id), "明天晴")
    assert conn.execute("SELECT count(*) FROM deliveries").fetchone()[0] == 0
    assert tasks.get(t.id).state is S.PAUSED


async def test_hooks_ignore_the_other_mode(fenv, tasks, history):
    d, calls, t, lease, home, conn = fenv
    assert d.end_hook(lease, tasks.config(t.id), "好了") is None            # fast task: old nudge stays out
    n = tasks.create(history.new_session("n"), "普通", "client", prompt_version="stage5-2")
    tasks.transition(n.id, S.RUNNING, "s")
    assert await d.fast_end_hook(tasks.issue_lease(n.id), tasks.config(n.id), "好了") is None


def test_fast_name_match_accepts_dot_slash():
    assert named_files("见 ./天气.md", ["天气.md"]) == ["天气.md"]
    assert named_files("见./out/报告.docx", ["out/报告.docx"]) == ["out/报告.docx"]
    assert named_files("(./a.md)", ["a.md"]) == ["a.md"]
    assert named_files("x./a.md", ["a.md"]) == []
    assert named_files("../a.md", ["a.md"]) == []


async def test_fast_paused_keeps_no_final_text(fenv, tasks):
    d, calls, t, lease, home, conn = fenv
    tasks.transition(t.id, S.PAUSED, "user")
    with pytest.raises(Parked):
        await d.fast_end_hook(lease, tasks.config(t.id), "明天晴")
    assert tasks.final_text(t.id) is None


async def test_fast_empty_answer_reason_does_not_mention_deliver(fenv, tasks):
    d, calls, t, lease, home, conn = fenv
    await d.fast_end_hook(lease, tasks.config(t.id), "   ")
    body = json.loads(conn.execute("SELECT body FROM outgoing WHERE task_id=?", (t.id,)).fetchone()[0])
    text = render_text(body)
    assert "交付" not in text and "没有给出回答" in text


async def test_fast_copy_cancelled_leaves_no_copies(fenv, tasks, monkeypatch):
    import asyncio
    import threading
    from megent.harness import deliver as dmod
    d, calls, t, lease, home, conn = fenv
    work = home.task_dirs(t.id).work
    (work / "天气.md").write_text("晴")
    calls.record(t.id, lease.generation, "c1", "Bash", {}, "ok", exit_code=0, files_changed=["天气.md"])
    started, release = threading.Event(), threading.Event()
    real = dmod._copy_all

    def slow(dest, items, checkpoint=None):
        started.set()
        release.wait(5)
        return real(dest, items, checkpoint)
    monkeypatch.setattr(dmod, "_copy_all", slow)
    job = asyncio.ensure_future(d.fast_end_hook(lease, tasks.config(t.id), "好了\n附件：天气.md"))
    await asyncio.to_thread(started.wait, 5)
    job.cancel()
    with pytest.raises(asyncio.CancelledError):
        await job
    release.set()
    dest = home.delivered_root / t.id
    for _ in range(100):
        await asyncio.sleep(0.02)
        if dest.exists() and not any(dest.iterdir()):
            break
    assert not dest.exists() or not any(dest.iterdir())
    assert conn.execute("SELECT count(*) FROM deliveries").fetchone()[0] == 0


def test_followup_sees_fast_answer_plain():
    from megent.harness.inbox import _delivery_text
    row = (json.dumps([]), json.dumps([{"text": "明天晴", "why": None}]), json.dumps([]), None)
    assert _delivery_text(row, "明天晴", fast=True) == "明天晴"
    assert "没核实" in _delivery_text(row, "明天晴")
