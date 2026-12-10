# tests/control/test_router.py
import json
from pathlib import Path
import pytest
from megent.control.router import MessageRouter, Routed
from megent.i18n import command_matches, drawer_from_word

class Stub:
    def __init__(self, **kw):
        self.calls = []; self.__dict__.update(kw)
    def __getattr__(self, name):
        async def f(*a, **k):
            self.calls.append((name, a)); return getattr(self, "_ret_" + name, None)
        return f

@pytest.fixture
def router(conn, settings, history, tasks, redactor):
    from megent.cards import CardService
    from megent.memory.worker import Summaries
    from megent.outbox import Notifier
    async def push(m, p): pass
    n = Notifier(conn, lambda: [], push, redactor=redactor)
    copyme = Stub(); copyme.active = lambda: False
    review = Stub(); review.has_open_draft = lambda: False; review.resolve = lambda n: "m_1" if n in ("2", "3.2") else None
    exam = Stub(); exam.pending_tell = lambda: False
    r = MessageRouter(conn, settings=settings, notifier=n, cards=CardService(conn, n, push), history=history,
                      tasks=tasks, copyme=copyme, review=review, noted=Stub(), forgetter=Stub(),
                      summaries=Summaries(conn), profile=Stub(), exam=exam, push=push)
    return r, copyme, review

@pytest.mark.parametrize("text,kind,groups", [
    ("界面换成英文", "language", {"lang": "英文"}),
    ("switch the interface to Chinese", "language", {"lang": "Chinese"}),
    ("复制我", "copy_me", {}), ("copy me", "copy_me", {}),
    ("我的档案", "profile", {}),
    ("你对我的工作了解多少？", "overview", {}),
    ("第3章第2条不对，应该是分点列", "wrong", {"n": "3.2", "rest": "应该是分点列"}),
    ("#2 is wrong: too formal", "wrong", {"n": "2", "rest": "too formal"}),
    ("第2条归个人", "item_drawer", {"n": "2", "drawer": "个人"}),
    ("忘掉第 4 条", "forget", {"n": "4"}),
    ("记下了哪些", "noted_which", {}),
    ("撤销第1条", "undo", {"n": "1"}),
    ("归银行", "task_drawer", {"drawer": "银行"}),
])
def test_classify(router, text, kind, groups):
    r, _, _ = router
    got = r.classify(text, [], None)
    assert got.kind == kind and {k: v for k, v in got.groups.items() if k in groups} == groups

def test_unmatched_becomes_task(router):
    r, _, _ = router
    assert r.classify("帮我把审计回复改短", [], None) is None
    assert r.classify("界面换成火星文", [], None) is None             # 不认识的语言名：当普通的话

def test_copyme_active_takes_everything(router):
    r, copyme, _ = router
    copyme.active = lambda: True
    assert r.classify("帮我把审计回复改短", [], None).kind == "copyme"
    assert r.classify("界面换成英文", [], None).kind == "language"     # 换语言仍然当场生效

async def test_language_switch_by_message(router, settings, conn):
    r, _, _ = router
    await r.handle(r.classify("界面换成英文", [], None), "界面换成英文", [], "client", 1, None)
    assert settings.get("ui.language") == "en"
    body = json.loads(conn.execute("SELECT body FROM outgoing ORDER BY id DESC").fetchone()[0])
    assert body["text_key"] == "lang.switched"
    from megent.outbox import render_text
    assert render_text(body) == "Interface switched to English."
    from megent.i18n import set_default_lang; set_default_lang("zh-Hans")

async def test_wrong_without_item_says_not_found(router, conn):
    r, _, _ = router
    await r.handle(r.classify("第9条不对", [], None), "第9条不对", [], "client", 1, None)
    assert json.loads(conn.execute("SELECT body FROM outgoing").fetchone()[0])["text_key"] == "memory.no_such_item"

async def test_forget_command_sends_two_option_card(router, conn):
    r, _, _ = router
    from megent.memory.worker import Summaries
    Summaries(conn).save("noted", "t_1", ["m_a"])
    await r.handle(r.classify("忘掉第1条", [], None), "忘掉第1条", [], "client", 1, None)
    card_id = json.loads(conn.execute("SELECT body FROM outgoing ORDER BY id DESC").fetchone()[0])["card_id"]
    c = r._cards.get(card_id)
    assert c.kind == "forget" and [o.id for o in c.options] == ["record_only", "with_source"]
    assert c.data == {"record_id": "m_a", "n": "1"}

async def test_forget_answer_saves_pending_request_in_the_same_transaction(router, conn):
    r, _, _ = router
    from megent.memory.worker import Summaries
    Summaries(conn).save("noted", "t_1", ["m_a"])
    def request(rid, with_source, via, n):
        return conn.execute("INSERT INTO pending_forgets (record_id, with_source, via, n, created_at) "
                            "VALUES (?, ?, ?, ?, 'now')", (rid, int(with_source), via, n)).lastrowid
    r._forgetter.request = request
    async def never(*a, **k): pass
    r._forgetter.run_pending = never                                # 像是提交后马上崩了，后台没跑
    await r.handle(r.classify("忘掉第1条", [], None), "忘掉第1条", [], "client", 1, None)
    card_id = json.loads(conn.execute("SELECT body FROM outgoing ORDER BY id DESC").fetchone()[0])["card_id"]
    await r._cards.answer(card_id, "with_source", via="client")
    assert conn.execute("SELECT record_id, with_source, n, done_at FROM pending_forgets").fetchall() == \
        [("m_a", 1, "1", None)]
    assert r._cards.get(card_id).status.value == "answered"

def test_command_helpers():
    assert command_matches("skip", " 跳过 ") and command_matches("skip", "Skip")
    assert command_matches("skip", "跳过这个") is None
    assert drawer_from_word("个人") == "personal" and drawer_from_word("work") == "work" and drawer_from_word("x") is None


# ---- 计划之外补的：真的路由接在 Intake 上 ----
@pytest.fixture
def routed_intake(router, conn, home, tasks, history):
    from megent.control.intake import Intake
    r, copyme, review = router
    async def stop_all(via, request_id=None): pass
    return Intake(conn, home, tasks, history, stop_all, lambda: None, router=r), r, review

async def test_plain_docx_falls_back_to_one_task_and_cleans_routed_dir(routed_intake, conn, home, tasks, tmp_path):
    from megent.control.intake import InboundMessage
    intake, r, review = routed_intake
    conn.execute("INSERT INTO drafts (id, kind, file_path, status, created_at) VALUES ('d_1', 'draft', 'x', 'open', 'now')")
    review._ret_apply_file = None                                    # 不是初稿或档案
    f = tmp_path / "合同.docx"; f.write_bytes(b"x")
    res = await intake.handle(InboundMessage("client", "m-f1", "看看这份", 0.0, [f]))
    assert res.task_id is None and not f.exists()
    assert [c[0] for c in review.calls] == ["apply_file"]
    (tid,) = conn.execute("SELECT id FROM tasks").fetchone()
    assert (home.task_dirs(tid).work / "合同.docx").read_bytes() == b"x"
    assert conn.execute("SELECT status FROM routed_ops").fetchall() == [("done",)]
    assert not (home.home / "routed").exists() or list((home.home / "routed").iterdir()) == []
    # 同一个操作重做：不建第二个任务
    op = conn.execute("SELECT id FROM routed_ops").fetchone()[0]
    await intake._fallback_task("看看这份", [], "client", f"op:{op}")
    assert conn.execute("SELECT count(*) FROM tasks").fetchone()[0] == 1

async def test_routed_op_failure_marks_failed_and_says_so(routed_intake, conn):
    from megent.control.intake import InboundMessage
    intake, r, review = routed_intake
    async def broken(): raise RuntimeError("x")
    r._review.close = broken
    r._review.has_open_draft = lambda: True
    await intake.handle(InboundMessage("client", "m-f2", "看完了", 0.0))
    assert conn.execute("SELECT kind, status FROM routed_ops").fetchall() == [("done_reading", "failed")]
    body = json.loads(conn.execute("SELECT body FROM outgoing ORDER BY id DESC").fetchone()[0])
    assert body["text_key"] == "task.failed"

async def test_task_drawer_moves_latest_task(router, conn, new_task, tasks):
    r, _, _ = router
    t1 = new_task("给王总的周报")
    await r.handle(r.classify("归银行", [], None), "归银行", [], "client", 1, None)
    assert tasks.get(t1.id).drawer.value == "work"
    body = json.loads(conn.execute("SELECT body FROM outgoing ORDER BY id DESC").fetchone()[0])
    assert body["text_key"] == "drawer.moved" and body["params"]["title"] == "给王总的周报"


async def test_wrong_command_records_correction(router, conn, memory, draft_of):
    from megent.memory.worker import Summaries
    from megent.weekly.evidence import Evidence

    r, _, review = router
    rec = memory.create("req-w", draft_of("周报写三页", drawer="personal")).record_id
    Summaries(conn).save("noted", "t_1", [rec])
    r.evidence = Evidence(conn)
    entry_id = 42
    await r.handle(r.classify("第1条不对，应该写一页", [], None), "第1条不对，应该写一页", [], "client", entry_id, None)
    rows = conn.execute("SELECT drawer, kind, ref FROM reflect_evidence").fetchall()
    assert ("personal", "correction", f"entry:{entry_id}") in rows

