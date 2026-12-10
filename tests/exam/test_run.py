import json, random
import pytest
from megent.cards import CardService
from megent.exam.holdout import ExamBank, ExamCandidate
from megent.exam.run import ExamRunner
from megent.history.search import HistorySearch
from megent.memory.recall import Recall
from megent.models.background import BadModelOutput
from megent.outbox import Notifier
from tests.fakes import FakeBg

SCORE = {"format": 4, "length": 3, "tone": 4, "wording": 3, "language": 5, "content": 4}

@pytest.fixture
def er(conn, materials, memory, history, settings, redactor, add_material):
    bg = FakeBg()
    async def push(m, p): pass
    n = Notifier(conn, lambda: [], push, redactor=redactor)
    cards = CardService(conn, n, push)
    bank = ExamBank(conn, materials, "s")
    for i in range(2):
        r = add_material(text=f"原文{i}", rel_path=f"邮件/{i}.eml", fp=f"f{i}")
        bank.hold_out([ExamCandidate(r.material_id, "email", "zh", "email:internal:zh", "work", f"f{i}", f"<{i}@x>",
                                     {"kind": "email", "subject": f"主题{i}"}, f"参考稿{i}", "2026-10-01")])
    run = ExamRunner(conn, bank, bg, Recall(conn, memory, HistorySearch(conn), materials, history), memory,
                     materials, settings, cards, n, rng=random.Random(7))
    return run, bg, cards, bank

def script(bg, n_items, score=SCORE):
    for i in range(n_items):
        bg.outputs.append(f"新稿{i}")
        bg.outputs.append(score)

async def test_run_writes_and_scores_each_item(er, conn):
    run, bg, _, _ = er
    script(bg, 2)
    rid = await run.run("L1")
    rows = conn.execute("SELECT draft, score FROM exam_answers WHERE run_id=?", (rid,)).fetchall()
    assert len(rows) == 2 and json.loads(rows[0][1])["format"] == 4
    totals = json.loads(conn.execute("SELECT totals FROM exam_runs WHERE id=?", (rid,)).fetchone()[0])
    assert totals["score"] == pytest.approx(23 / 6)

async def test_exam_writes_with_the_current_or_requested_prompt(er, conn, settings):
    run, bg, _, _ = er
    settings.set("prompts.task_version", "stage2-1")
    script(bg, 2)

    run_id = await run.run()

    label = conn.execute("SELECT label FROM exam_runs WHERE id=?", (run_id,)).fetchone()[0]
    assert label.startswith("stage2-1|")
    new_writes = [call for call in bg.calls if call["template"] == "exam_write-2"]
    assert len(new_writes) == 2 and all("SearchMemory" in call["system"] for call in new_writes)

    bg.calls.clear()
    script(bg, 2)
    legacy_id = await run.run(prompt_version="stage1-1")
    legacy_label = conn.execute("SELECT label FROM exam_runs WHERE id=?", (legacy_id,)).fetchone()[0]
    assert legacy_label.startswith("stage1-1|")
    old_writes = [call for call in bg.calls if call["template"] == "exam_write-2"]
    assert len(old_writes) == 2 and all("SearchMemory" not in call["system"] for call in old_writes)

async def test_scorer_cannot_tell_which_is_whose(er):
    run, bg, _, _ = er
    script(bg, 2)
    await run.run("L1")
    scorer_calls = [c for c in bg.calls if c["template"].startswith("exam_score")]
    assert len(scorer_calls) == 2
    for c in scorer_calls:
        u = c["system"] + c["user"]
        for word in ("Alex 写的", "原文", "它写的", "模型写的", "AI 写的", "参考"):
            if word == "参考":
                continue
            assert word not in u
        assert "参考稿" in u and "新稿" in u and "甲" in u and "乙" in u
    writer_calls = [c for c in bg.calls if c["template"].startswith("exam_write")]
    assert all("参考稿" not in c["user"] for c in writer_calls)
    assert all(c["slot"].value == "background" for c in scorer_calls)
    assert all(c["slot"].value == "work" for c in writer_calls)

async def test_known_and_unknown_judged(er, conn):
    run, bg, _, bank = er
    bank.add_question("known", "work", "known:deciding", {"question": "审计回复里写不写 We agree？"}, "不写")
    bank.add_question("unknown", "work", "unknown", {"question": "你对火星项目怎么看？"}, "")
    script(bg, 2)
    bg.outputs.extend(["不写", {"correct": True}, "我觉得火星项目很好", {"made_up": True}])
    rid = await run.run("L1")
    totals = json.loads(conn.execute("SELECT totals FROM exam_runs WHERE id=?", (rid,)).fetchone()[0])
    assert totals["known_correct"] == 1.0 and totals["made_up"] == 1

async def test_baseline_needs_two_runs_and_noise(er):
    run, bg, _, _ = er
    script(bg, 2); await run.run("L1")
    assert run.baseline("L1") is None
    script(bg, 2, {**SCORE, "format": 2}); await run.run("L1")
    b = run.baseline("L1")
    assert b.noise["score"] == pytest.approx(2 / 6)

async def test_compare_flags_only_beyond_noise(er):
    run, bg, _, _ = er
    script(bg, 2); await run.run("L1")
    script(bg, 2, {**SCORE, "format": 3}); await run.run("L1")
    script(bg, 2, {**SCORE, "format": 3}); await run.run("L2")              # 在波动以内
    assert [w[0] for w in run.compare("L1", "L2")] == []
    script(bg, 2, {k: 1 for k in SCORE}); await run.run("L3")              # 明显变差
    assert "score" in [w[0] for w in run.compare("L1", "L3")]


async def test_rollout_uses_current_questions_and_clears_forgotten_samples(er, conn, settings):
    from megent.eval.rollout import Rollouts
    from megent.harness.budget import Budget

    settings.set("prompts.task_version", "stage1-1")
    run, bg, cards, bank = er
    script(bg, 2)
    stale = await run.run()
    first, second = bank.items()
    bank.on_material_forgotten(first.material_id)
    assert stale in run._finished(run.label())
    assert stale not in run.finished_for_current_items(run.label())

    script(bg, 1)
    script(bg, 1)
    script(bg, 1, {key: 1 for key in SCORE})
    rollout = Rollouts(conn, settings, run, Budget(conn, settings), cards, cards.notifier)
    assert await rollout.check_prompt() == "waiting_you"
    outgoing_id = conn.execute("SELECT outgoing_id FROM rollouts WHERE kind='prompt'").fetchone()[0]
    body = conn.execute("SELECT body FROM outgoing WHERE id=?", (outgoing_id,)).fetchone()[0]
    assert "参考稿1" in body

    bank.on_material_forgotten(second.material_id)

    body = json.loads(conn.execute("SELECT body FROM outgoing WHERE id=?", (outgoing_id,)).fetchone()[0])
    assert body["text_key"] == "eval.worse"
    assert "参考稿1" not in json.dumps(body, ensure_ascii=False)


async def test_comparisons_do_not_reuse_pre_forget_drafts(er, conn):
    run, bg, _, _ = er
    script(bg, 2)
    current = await run.run()
    script(bg, 2)
    candidate = await run.run(prompt_version="stage2-1")
    assert len(await run.comparisons(current, candidate)) == 2

    conn.execute("UPDATE forget_epoch SET n=n+1 WHERE id=1")

    assert await run.comparisons(current, candidate) == []

async def test_blind_cards_and_tell_recorded(er, conn):
    run, bg, cards, _ = er
    script(bg, 2); rid = await run.run("L1")
    ids = await run.ask_blind(rid, n=2)
    card = cards.get(ids[0])
    assert card.kind == "exam_blind" and [o.id for o in card.options] == ["a", "b", "cant_tell"]
    user_side = conn.execute("SELECT user_side FROM exam_blind WHERE card_id=?", (ids[0],)).fetchone()[0]
    await cards.answer(ids[0], user_side, via="client")
    assert run.pending_tell()
    assert json.loads(conn.execute("SELECT body FROM outgoing ORDER BY id DESC").fetchone()[0])["text_key"] == "exam.tell_ask"

async def test_after_first_review_runs_twice_and_asks_three(er, conn, add_material):
    run, bg, cards, bank = er
    r = add_material(text="原文2", rel_path="邮件/2.eml", fp="f2")
    bank.hold_out([ExamCandidate(r.material_id, "email", "zh", "email:internal:zh", "work", "f2", "<2@x>",
                                 {"kind": "email", "subject": "主题2"}, "参考稿2", "2026-10-01")])
    script(bg, 3); script(bg, 3)                                   # 没有确认过的记录：不出小题，不调模型
    await run.after_first_review()
    assert conn.execute("SELECT count(*) FROM exam_runs").fetchone()[0] == 2
    assert conn.execute("SELECT count(*) FROM exam_blind").fetchone()[0] == 3
    keys = [json.loads(b)["text_key"] for (b,) in conn.execute("SELECT body FROM outgoing WHERE kind='text'")]
    assert "exam.baseline_done" in keys
# ---- 以下不是计划原文：命令行 megentctl exam compare（Task 28 实现者加的） ----
async def test_cli_exam_compare(er, capsys):
    from megent.cli import main
    run, bg, _, _ = er
    script(bg, 2); await run.run("L1")
    script(bg, 2); await run.run("L1")
    script(bg, 2, {k: 1 for k in SCORE}); await run.run("L3")
    assert main(["exam", "compare", "L1", "L3"]) == 1
    assert capsys.readouterr().out.startswith("score\t")
    assert main(["exam", "compare", "L1", "L1"]) == 0
    assert main(["exam", "compare", "L3", "L1"]) == 2        # L3 只有一遍，没有基线
# ---- 以下不是计划原文：出小题只用这次输入里、现在还生效的记录（Task 28 实现者加的） ----
async def test_ensure_questions_keeps_only_valid_record_ids(er, conn, memory, draft_of):
    run, bg, _, bank = er
    rid = memory.create("q1", draft_of(confirmed=True)).record_id
    memory.create("q2", draft_of(content="不确认的那条", confirmed=False))
    bg.outputs.append({"known": [{"question": "周报怎么写？", "answer": "分点列出", "record_id": rid},
                                 {"question": "编的", "answer": "x", "record_id": "r_nope"}],
                       "unknown": [{"question": "火星项目？"}]})
    assert await run.ensure_questions() == 2
    assert "不确认的那条" not in bg.calls[0]["user"]
    rows = conn.execute("SELECT kind, group_key, drawer, record_ids FROM exam_items "
                        "WHERE kind IN ('known','unknown') ORDER BY rowid").fetchall()
    assert rows == [("known", "known:speaking", "work", json.dumps([rid])),
                    ("unknown", "unknown", "personal", json.dumps([rid]))]
    assert await run.ensure_questions() == 0 and len(bg.calls) == 1          # 只出一次
# ---- Task 27 第一轮修复：断了的那一遍接着做；判分输出不合格只丢这一题 ----
async def test_run_resumes_unfinished_run_of_same_purpose(er, conn):
    """第二题判分断网：下一次同一标签、同一目的接着做这一遍，已经写好的稿子和已经记分的题不再发给模型。"""
    run, bg, _, _ = er
    bg.outputs += ["稿0", SCORE, "稿1", ConnectionError("断网")]
    with pytest.raises(ConnectionError):
        await run.run("L1", purpose="baseline_sent")
    bg.outputs += [SCORE]
    rid = await run.run("L1", purpose="baseline_sent")
    assert conn.execute("SELECT count(*) FROM exam_runs WHERE purpose='baseline_sent'").fetchone()[0] == 1
    writes = [c for c in bg.calls if c["template"] == "exam_write-2"]
    assert len(writes) == 2
    assert conn.execute("SELECT finished_at IS NOT NULL FROM exam_runs WHERE id=?", (rid,)).fetchone()[0] == 1
async def test_bad_scoring_output_drops_only_that_item(er, conn):
    """判分输出两次都不合格（BadModelOutput）：这一题不记分，这一遍照常做完，另一题照常记分。"""
    run, bg, _, _ = er
    bg.outputs += ["稿0", BadModelOutput("exam:x"), "稿1", SCORE]
    rid = await run.run("L1", purpose="baseline_sent")
    scored = conn.execute("SELECT item_id FROM exam_answers WHERE run_id=? AND score<>'{}'", (rid,)).fetchall()
    assert len(scored) == 1
    assert conn.execute("SELECT finished_at IS NOT NULL FROM exam_runs WHERE id=?", (rid,)).fetchone()[0] == 1


@pytest.mark.parametrize("template_id", ["exam_write", "exam_score", "exam_judge"])
def test_label_changes_when_exam_template_is_edited(er, conn, settings, template_id):
    from megent.prompts import catalog
    from megent.prompts.book import PromptBook, install
    run, *_ = er
    book = PromptBook(conn, settings)
    install(book)
    try:
        before = run.label()
        item = f"bg.{template_id}"
        new_version = book.save(item, catalog.default_parts(item), book.editing_version(item))
        after = run.label()
    finally:
        install(None)
    assert before != after and new_version in after.split("|")


async def test_blind_spotted_is_evidence(er, conn):
    from megent.weekly.evidence import Evidence

    run, bg, cards, _ = er
    run.evidence = Evidence(conn)
    script(bg, 2)
    rid = await run.run("L1")
    ids = await run.ask_blind(rid, n=2)
    user_side = conn.execute("SELECT user_side FROM exam_blind WHERE card_id=?", (ids[0],)).fetchone()[0]
    await cards.answer(ids[0], user_side, via="client")
    rows = conn.execute("SELECT kind, ref FROM reflect_evidence").fetchall()
    assert ("exam_feedback", f"exam:{ids[0]}") in rows

