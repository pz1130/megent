# tests/harness/test_route.py
import pytest
from megent.cards import CardService
from megent.db import transaction
from megent.drawers import Drawer
from megent.harness.ask import AskService, QUESTION_CARD
from megent.harness.plan import PlanStore
from megent.harness.route import TaskRouter
from megent.outbox import Notifier
from megent.tasks.store import TaskState as S
from tests.fakes import FakeBg

@pytest.fixture
def env(conn, tasks, history):
    async def push(m, p): pass
    n = Notifier(conn, lambda: [], push)
    cards = CardService(conn, n, push)
    bg = FakeBg([])
    r = TaskRouter(conn, tasks, history, cards, bg, n)
    ask = AskService(conn, tasks, history, cards, PlanStore(conn), wake=lambda: None)
    return r, bg, cards, n, ask

def live(tasks, history, title, drawer=Drawer.PERSONAL):
    t = tasks.create(history.new_session("pending"), title, "client", drawer=drawer, prompt_version="stage2-1")
    tasks.transition(t.id, S.RUNNING, "s")
    return t

async def test_no_live_task_is_new(env):
    r, *_ = env
    assert (await r.decide("帮我订周五的餐厅", "feishu", None, None)).kind == "new"

async def test_reply_to_progress_report_goes_to_that_task(env, tasks, history, conn):
    r, bg, cards, n, ask = env
    a = live(tasks, history, "审计邮件"); live(tasks, history, "周报")
    with transaction(conn):
        oid = n.enqueue(a.id, "text", {"text": "进度 50%"}, channels=["feishu"], purpose="progress")
    conn.execute("UPDATE outbox SET status='sent', external_id='om_123' WHERE outgoing_id=?", (oid,))
    d = await r.decide("改短一点", "feishu", "om_123", None)
    assert (d.kind, d.task_id, d.route) == ("task", a.id, "reply_to")
    d2 = await r.decide("改短一点", "client", str(oid), None)
    assert (d2.kind, d2.task_id) == ("task", a.id)

async def test_page_wins_without_model(env, tasks, history):
    r, bg, *_ = env
    a = live(tasks, history, "审计邮件"); live(tasks, history, "周报")
    d = await r.decide("改短一点", "client", None, a.id)
    assert (d.kind, d.task_id, d.route) == ("task", a.id, "page") and bg.calls == []

async def test_typed_answer_to_single_question_card(env, tasks, history, conn):
    r, bg, cards, n, ask = env
    a = live(tasks, history, "审计邮件")
    out = await ask.tool(tasks.issue_lease(a.id), tasks.config(a.id), {"question": "PDF 还是 Word？"}, 1)
    with transaction(conn):
        out.commit()
    d = await r.decide("PDF", "feishu", None, None)
    assert (d.kind, d.route) == ("answer", "answer") and d.card_id == ask.open_card(a.id).id

async def test_page_or_reply_with_open_question_answers_that_tasks_card(env, tasks, history, conn):
    r, bg, cards, n, ask = env
    a = live(tasks, history, "审计邮件"); b = live(tasks, history, "周报")
    for t in (a, b):
        out = await ask.tool(tasks.issue_lease(t.id), tasks.config(t.id), {"question": "PDF 还是 Word？"}, 1)
        with transaction(conn):
            out.commit()
    d = await r.decide("PDF", "client", None, a.id)
    assert (d.kind, d.route, d.task_id, d.card_id) == ("answer", "page", a.id, ask.open_card(a.id).id)
    assert bg.calls == []
    with transaction(conn):
        oid = n.enqueue(b.id, "text", {"text": "进度 50%"}, channels=["feishu"], purpose="progress")
    conn.execute("UPDATE outbox SET status='sent', external_id='om_b' WHERE outgoing_id=?", (oid,))
    d2 = await r.decide("Word", "feishu", "om_b", None)                # 引用的是进度消息，不是卡
    assert (d2.kind, d2.route, d2.task_id, d2.card_id) == ("answer", "reply_to", b.id, ask.open_card(b.id).id)

async def test_two_question_cards_ask_which(env, tasks, history, conn):
    r, bg, cards, n, ask = env
    for title in ("审计邮件", "周报"):
        t = live(tasks, history, title)
        out = await ask.tool(tasks.issue_lease(t.id), tasks.config(t.id), {"question": "哪个？"}, 1)
        with transaction(conn):
            out.commit()
    assert (await r.decide("第一个", "feishu", None, None)).kind == "ask_card"

async def test_cross_drawer_candidates_always_ask(env, tasks, history):
    r, bg, *_ = env
    live(tasks, history, "审计邮件", Drawer.WORK); live(tasks, history, "周末买菜", Drawer.PERSONAL)
    d = await r.decide("改短一点", "feishu", None, None)
    assert d.kind == "ask_task" and bg.calls == []

async def test_model_clear_single_candidate(env, tasks, history):
    r, bg, *_ = env
    a = live(tasks, history, "审计邮件")
    bg.outputs = [{"target": a.id, "clear": True}]
    d = await r.decide("改短一点", "feishu", None, None)
    assert (d.kind, d.task_id, d.route) == ("task", a.id, "single")
    assert bg.calls[0]["job"].startswith("route:") and bg.calls[0]["template"] == "route-2"

async def test_unrelated_new_thing_opens_new_task(env, tasks, history):
    r, bg, *_ = env
    live(tasks, history, "审计邮件")
    bg.outputs = [{"target": "new", "clear": True}]
    assert (await r.decide("帮我查一下明天的天气", "feishu", None, None)).kind == "new"

async def test_force_new_skips_the_guess(env, tasks, history):
    r, bg, *_ = env
    live(tasks, history, "审计邮件")
    d = await r.decide("改短一点", "client", None, None, force_new=True)
    assert (d.kind, d.route) == ("new", "button") and bg.calls == []

async def test_unsure_or_unknown_target_asks(env, tasks, history):
    r, bg, *_ = env
    a = live(tasks, history, "审计邮件"); b = live(tasks, history, "审计底稿")
    bg.outputs = [{"target": a.id, "clear": False}]
    assert (await r.decide("改短一点", "feishu", None, None)).kind == "ask_task"
    bg.outputs = [{"target": "t_notacandidate", "clear": True}]
    assert (await r.decide("改短一点", "feishu", None, None)).kind == "ask_task"

async def test_intake_routes_to_running_task_inbox(harness2_inbox):
    h = harness2_inbox
    a = await h.submit("写审计邮件")
    h.tasks.transition(a.id, S.RUNNING, "s")
    h.bg.outputs = [{"target": a.id, "clear": True}]
    r = await h.say("改短一点")
    assert r.task_id is None and h.inbox.unread(a.id)[0]["text"] == "改短一点"
    assert h.conn.execute("SELECT route FROM route_log ORDER BY id DESC").fetchone()[0] == "single"

async def test_typed_answer_in_task_page_resumes_waiting_task(harness2_inbox):
    h = harness2_inbox
    a = await h.submit("写审计邮件")
    b = await h.submit("写周报")
    for t in (a, b):
        h.tasks.transition(t.id, S.RUNNING, "s")
        lease, cfg = h.tasks.issue_lease(t.id), h.tasks.config(t.id)
        out = await h.ask.tool(lease, cfg, {"question": "PDF 还是 Word？"}, 1)
        with transaction(h.conn):
            out.commit()
        assert h.ask.end_hook(lease, cfg, "") == {"action": "exit"}
    b_card = h.ask.open_card(b.id).id
    await h.say("PDF", task_id=a.id)                                    # 没有 bg.outputs：不该去猜
    assert h.ask.open_card(a.id) is None and h.inbox.unread(a.id) == []
    assert h.tasks.get(a.id).state is S.QUEUED                          # 重新排队，接着做
    assert h.ask.open_card(b.id).id == b_card and h.tasks.get(b.id).state is S.WAITING_ANSWER
    assert tuple(h.conn.execute("SELECT route, task_id FROM route_log ORDER BY id DESC").fetchone()) == ("page", a.id)

async def test_new_conversation_first_line_is_always_new(harness2_inbox):
    h = harness2_inbox
    a = await h.submit("写审计邮件")
    h.tasks.transition(a.id, S.RUNNING, "s")
    r = await h.say("改短一点", new=True)                       # 没有 bg.outputs：真去猜就会出错
    assert r.task_id is not None and r.task_id != a.id and h.inbox.unread(a.id) == []
    assert h.conn.execute("SELECT route FROM route_log ORDER BY id DESC").fetchone()[0] == "button"
    assert (await h.say("停", new=True)).stopped                  # 控制命令照旧

async def test_new_task_command_moves_unread_message(harness2_inbox):
    h = harness2_inbox
    a = await h.submit("写审计邮件")
    h.tasks.transition(a.id, S.RUNNING, "s")
    h.bg.outputs = [{"target": a.id, "clear": True}]
    await h.say("帮我订餐厅")
    await h.say("这是新活")
    assert h.inbox.unread(a.id) == []
    newest = h.conn.execute("SELECT title FROM tasks ORDER BY created_at DESC, rowid DESC").fetchone()[0]
    assert newest == "帮我订餐厅"

async def test_correction_only_looks_at_the_last_message(harness2_inbox):
    """一句插话进了 a → 下一句正确开了新事 → "这是新活"：不能把更早那句插话搬走。"""
    from megent.outbox import render_text
    h = harness2_inbox
    a = await h.submit("写审计邮件")
    h.tasks.transition(a.id, S.RUNNING, "s")
    h.bg.outputs = [{"target": a.id, "clear": True}]
    await h.say("改短一点")
    h.bg.outputs = [{"target": "new", "clear": True}]
    await h.say("帮我订周五的餐厅")
    n = h.conn.execute("SELECT count(*) FROM tasks").fetchone()[0]
    await h.say("这是新活")
    assert h.conn.execute("SELECT count(*) FROM tasks").fetchone()[0] == n
    assert [m["text"] for m in h.inbox.unread(a.id)] == ["改短一点"]
    assert "已经开成新的一件事" in [render_text(i["body"]) for i in h.outgoing if i.get("body")][-1]
    await h.say("说的是另一个")
    assert not [c for c in h.cards.open_cards() if c.kind == "route_which"]

async def test_repeated_correction_does_not_move_twice(harness2_inbox):
    from megent.outbox import render_text
    h = harness2_inbox
    a = await h.submit("写审计邮件")
    h.tasks.transition(a.id, S.RUNNING, "s")
    h.bg.outputs = [{"target": a.id, "clear": True}]
    await h.say("帮我订餐厅")
    await h.say("这是新活")
    n = h.conn.execute("SELECT count(*) FROM tasks").fetchone()[0]
    await h.say("这是新活")
    assert h.conn.execute("SELECT count(*) FROM tasks").fetchone()[0] == n
    assert "已经挪过了" in [render_text(i["body"]) for i in h.outgoing if i.get("body")][-1]


async def test_held_attachment_survives_sweep_and_delivers_once(harness2_inbox, tmp_path):
    from pathlib import Path
    from megent.control.intake import InboundMessage

    h = harness2_inbox
    a = live(h.tasks, h.history, "audit", Drawer.WORK)
    live(h.tasks, h.history, "groceries")
    attachment = tmp_path / "incoming/held-1" / "report.txt"
    attachment.parent.mkdir(parents=True)
    attachment.write_text("original")
    msg = InboundMessage("feishu", "held-1", "update this", 123, [attachment])
    await h.intake.handle(msg)
    card = next(c for c in h.cards.open_cards() if c.kind == "route_which")
    kept = Path(card.data["held"]["files"][0])
    h.intake.sweep_orphans()
    assert kept.read_text() == "original" and not attachment.exists()
    assert (await h.cards.answer(card.id, a.id, "client")).accepted
    assert not (await h.cards.answer(card.id, a.id, "feishu")).accepted
    assert not kept.exists()
    [message] = h.inbox.unread(a.id)
    assert message["files"] == message["orig_files"] == ["report.txt"]
    assert h.intake.paths.task_dirs(a.id).work.joinpath("report.txt").read_text() == "original"
    assert message["route"] == "asked"


async def test_correct_read_interjection_to_another_task(harness2_inbox):
    h = harness2_inbox
    a = live(h.tasks, h.history, "one")
    b = live(h.tasks, h.history, "two")
    await h.say("only for two", task_id=a.id)
    delivered = h.inbox.step_hook(h.tasks.issue_lease(a.id), h.tasks.config(a.id))
    await h.say("i meant the other one")
    card = next(c for c in h.cards.open_cards() if c.kind == "route_which")
    assert a.id not in {o.id for o in card.options}
    await h.cards.answer(card.id, b.id, "client")
    assert h.history.get(delivered.inputs[0]["entry_id"]).deleted
    assert h.inbox.unread(b.id)[0]["text"] == "only for two"
    assert h.history.path_to_root(a.session_id)[-1].kind == "system_note"


async def test_correct_typed_answer_without_consuming_another_message(harness2_inbox):
    h = harness2_inbox
    t = await h.submit("review")
    h.tasks.transition(t.id, S.RUNNING, "begin")
    lease, cfg = h.tasks.issue_lease(t.id), h.tasks.config(t.id)
    out = await h.ask.tool(lease, cfg, {"question": "Which?"}, 1)
    out.commit()
    h.ask.end_hook(lease, cfg, "")
    await h.say("a new request", task_id=t.id)
    eid = h.history.path_to_root(t.session_id)[-1].id
    await h.say("this is a new task")
    assert h.history.get(eid).deleted
    assert tuple(h.conn.execute("SELECT title FROM tasks ORDER BY rowid DESC LIMIT 1").fetchone()) == ("a new request",)


@pytest.mark.parametrize("state", [S.DONE, S.CANCELLED])
async def test_terminal_task_receives_late_attachment(harness2_inbox, tmp_path, state):
    from megent.control.intake import InboundMessage

    h = harness2_inbox
    old = live(h.tasks, h.history, "old")
    h.tasks.transition(old.id, state, "finished")
    attachment = tmp_path / "incoming-client/late" / "extra.txt"
    attachment.parent.mkdir(parents=True)
    attachment.write_text("extra")
    msg = InboundMessage("client", "late", "late words", 123, [attachment], page_task=old.id)
    result = await h.intake.handle(msg)
    new = h.tasks.get(result.task_id)
    assert new.follows_task == (old.id if state == S.DONE else None)
    assert h.intake.paths.task_dirs(new.id).work.joinpath("extra.txt").read_text() == "extra"


async def test_simultaneous_redelivery_charges_once(harness2_inbox):
    import asyncio
    from megent.control.intake import InboundMessage

    h = harness2_inbox
    a = live(h.tasks, h.history, "open")
    started, release = asyncio.Event(), asyncio.Event()
    original = h.bg.complete_json
    async def delayed(*args, **kwargs):
        started.set()
        await release.wait()
        return await original(*args, **kwargs)
    h.bg.complete_json = delayed
    h.bg.outputs = [{"target": a.id, "clear": True}]
    msg = InboundMessage("client", "same-id", "hello", 123)
    first = asyncio.create_task(h.intake.handle(msg))
    await started.wait()
    second = asyncio.create_task(h.intake.handle(msg))
    release.set()
    assert [r.duplicate for r in await asyncio.gather(first, second)] == [False, True]
    assert [call["job"] for call in h.bg.calls] == ["route:client:same-id"]
    assert len(h.inbox.unread(a.id)) == 1


async def test_pending_route_keeps_receipt_order_and_correction_voids_stale_picker(harness2_inbox):
    h = harness2_inbox
    a = live(h.tasks, h.history, "audit", Drawer.WORK)
    b = live(h.tasks, h.history, "home")
    await h.say("first held")
    [picker] = [c for c in h.cards.open_cards() if c.kind == "route_which"]
    pending_id, = h.conn.execute("SELECT id FROM route_log WHERE task_id IS NULL").fetchone()
    await h.say("second", task_id=b.id)
    await h.cards.answer(picker.id, a.id, "feishu")
    assert h.conn.execute("SELECT task_id FROM route_log WHERE id=?", (pending_id,)).fetchone()[0] == a.id
    await h.say("this is a new task")
    assert h.inbox.unread(a.id)[0]["text"] == "first held"
    assert not h.inbox.unread(b.id)
    await h.say("third held")
    [third] = [c for c in h.cards.open_cards() if c.kind == "route_which"]
    await h.say("this is a new task")
    assert not (await h.cards.answer(third.id, a.id, "feishu")).accepted
    titles = [r[0] for r in h.conn.execute("SELECT title FROM tasks")]
    assert titles.count("third held") == 1
    assert len(h.inbox.unread(a.id)) == 1


@pytest.mark.parametrize("rewrite", [False, True])
async def test_move_cleans_only_unmodified_original_and_pushes_user_message(harness2_inbox, tmp_path, rewrite):
    from megent.control.intake import InboundMessage
    h = harness2_inbox
    a = live(h.tasks, h.history, "old")
    source = tmp_path / "incoming/m" / "draft.txt"
    source.parent.mkdir(parents=True)
    source.write_text("original")
    await h.intake.handle(InboundMessage("feishu", "m", "new words", 123, [source], page_task=a.id))
    misplaced = h.intake.paths.task_dirs(a.id).work / "draft.txt"
    if rewrite:
        misplaced.write_text("agent rewrite")
    h.outgoing.clear()
    await h.say("this is a new task")
    tid = h.conn.execute("SELECT task_id FROM route_log WHERE route='moved'").fetchone()[0]
    assert (h.intake.paths.task_dirs(tid).work / "draft.txt").read_text() == "original"
    assert misplaced.exists() == rewrite
    assert any(item.get("task_id") == tid for item in h.outgoing)


async def test_terminal_routed_first_entry_can_move(harness2_inbox):
    h = harness2_inbox
    a = live(h.tasks, h.history, "finished")
    h.tasks.transition(a.id, S.DONE, "done")
    late = await h.say("late", task_id=a.id)
    await h.say("this is a new task")
    assert h.history.path_to_root(h.tasks.get(late.task_id).session_id)[0].deleted
    assert h.conn.execute("SELECT count(*) FROM route_log WHERE route='moved'").fetchone()[0] == 1


async def test_replaced_pending_picker_survives_sweep(harness2_inbox, tmp_path):
    from megent.control.intake import InboundMessage
    h = harness2_inbox
    a = live(h.tasks, h.history, "audit", Drawer.WORK)
    live(h.tasks, h.history, "home")
    upload = tmp_path / "incoming" / "held" / "report-2.txt"
    upload.parent.mkdir(parents=True)
    upload.write_text("attachment")
    await h.intake.handle(InboundMessage("feishu", "held", "unplaced", 10, [upload], orig_files=["report.txt"]))
    old, = [c for c in h.cards.open_cards() if c.kind == "route_which"]
    await h.say("i meant the other one")
    new, = [c for c in h.cards.open_cards() if c.kind == "route_which"]
    h.intake.sweep_orphans()
    assert not (await h.cards.answer(old.id, a.id, "client")).accepted
    assert (await h.cards.answer(new.id, a.id, "client")).accepted
    assert h.inbox.unread(a.id)[0]["orig_files"] == ["report.txt"]
    assert (h.intake.paths.task_dirs(a.id).work / "report.txt").read_text() == "attachment"


async def test_moved_rerouted_inbox_notes_actual_followup(harness2_inbox, tmp_path):
    from megent.control.intake import InboundMessage

    h = harness2_inbox
    t = live(h.tasks, h.history, "old")
    upload = tmp_path / "incoming" / "files-for-followup" / "report.txt"
    upload.parent.mkdir(parents=True)
    upload.write_text("attachment")
    await h.intake.handle(InboundMessage("feishu", "files-for-followup", "more work", 10, [upload], page_task=t.id))
    h.tasks.transition(t.id, S.DONE, "done")
    follow = await h.inbox.on_task_finished(t.id)
    copied = h.intake.paths.task_dirs(follow).work / "report.txt"
    assert copied.read_text() == "attachment"
    await h.say("this is a new task")
    assert not copied.exists()
    moved_id = h.conn.execute("SELECT task_id FROM route_log WHERE route='moved'").fetchone()[0]
    assert (h.intake.paths.task_dirs(moved_id).work / "report.txt").read_text() == "attachment"
    old_notes = [e for e in h.history.path_to_root(t.session_id) if e.kind == "system_note"]
    entries = h.history.path_to_root(h.tasks.get(follow).session_id)
    assert not old_notes
    assert entries[0].deleted
    assert "已删除" in entries[-1].content["text"]


async def test_canceled_target_does_not_touch_old_work(harness2_inbox, tmp_path):
    from megent.control.intake import InboundMessage
    h = harness2_inbox
    t = live(h.tasks, h.history, "old")
    h.tasks.transition(t.id, S.CANCELLED, "stop")
    upload = tmp_path / "incoming" / "canceled" / "doc-2.txt"
    upload.parent.mkdir(parents=True)
    upload.write_text("new")
    r = await h.intake.handle(InboundMessage("feishu", "canceled", "new", 10, [upload], page_task=t.id,
                                             orig_files=["doc.txt"]))
    assert (h.intake.paths.task_dirs(r.task_id).work / "doc.txt").read_text() == "new"
    assert list(h.intake.paths.task_dirs(t.id).work.iterdir()) == []


@pytest.mark.parametrize("link", ["upload", "upload_dir", "work"])
async def test_route_rejects_symlink_before_copy_or_receipt(harness2_inbox, tmp_path, link):
    from megent.control.intake import InboundMessage
    h = harness2_inbox
    t = live(h.tasks, h.history, "old")
    private = tmp_path / "unrelated"
    private.mkdir()
    protected = private / "doc.txt"
    protected.write_text("original")
    staging = tmp_path / "incoming" / "link"
    staging.parent.mkdir()
    if link == "upload_dir":
        staging.symlink_to(private, target_is_directory=True)
    else:
        staging.mkdir()
    upload = staging / "doc.txt"
    if link == "upload":
        upload.symlink_to(protected)
    if link == "work":
        upload.write_text("new upload")
        work = h.intake.paths.task_dirs(t.id).work
        work.rmdir()
        work.symlink_to(private, target_is_directory=True)
    with pytest.raises((OSError, ValueError)):
        await h.intake.handle(InboundMessage("feishu", "link", "words", 10, [upload], page_task=t.id))
    assert protected.read_text() == "original" and list(private.iterdir()) == [protected]
    assert not h.intake.is_seen("feishu", "link")


async def test_inbox_followup_uses_current_mode(harness2_inbox):
    from megent.control.intake import InboundMessage
    from megent.settings import Settings
    h = harness2_inbox
    t = live(h.tasks, h.history, "old")
    await h.intake.handle(InboundMessage("feishu", "more-fast", "再加一句", 10, page_task=t.id))
    Settings(h.conn).set("tasks.fast_mode", True)
    h.tasks.transition(t.id, S.DONE, "done")
    follow = await h.inbox.on_task_finished(t.id)
    cfg = h.tasks.config(follow)
    assert cfg.mode == "fast" and "deliver" not in cfg.open_groups
