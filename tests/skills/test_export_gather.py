# tests/skills/test_export_gather.py
import json

import pytest

from megent.drawers import Drawer
from megent.harness.plan import PlanStore
from megent.history.store import EntryKind as K
from megent.notes.store import NoteStore
from megent.outbox import Notifier
from megent.skills.export import ExportRefused, SkillExporter
from megent.tasks.store import Origin
from tests.fakes import FakeBg

OUT = {"name": "quarterly-deck", "description": "做季度汇报 PPT 的方法。", "when": "要做季度汇报时。",
       "steps": ["先列三段结构", "每页一件事"], "style": ["一页讲一件事", "标题用结论句"],
       "pitfalls": ["图表别超过 5 种颜色"], "checks": ["页数不超过 12"]}
NOPRIV = {"suspicious": []}      # Task 16 加了模型复查以后 make 会多调一次；这里先备好


class Habits:
    def matching(self, task_id, drawer):
        return []


class Recall:
    def memory_hits(self, drawer, queries, limit=20, **kw):
        return []


@pytest.fixture
def env(conn, home, tasks, history, redactor):
    async def push(kind, data):
        pass
    notifier = Notifier(conn, lambda: [], push)
    bg = FakeBg([OUT, NOPRIV])
    from megent.harness.calls import ToolCallLog
    from megent.settings import Settings
    from megent.skills.store import SkillStore
    notes = NoteStore(conn, redactor, ToolCallLog(conn))

    async def file_text(path):
        return path.read_text() if path.suffix == ".txt" else None
    ex = SkillExporter(conn, home, history, tasks, PlanStore(conn), notes, Recall(), Habits(), bg, notifier,
                       file_text=file_text, settings=Settings(conn), redactor=redactor, store=SkillStore(conn, home),
                       autostart=False)

    def task(title, follows=None, state="done", text="帮我做季度汇报 PPT"):
        t = tasks.create(history.new_session("x"), title, "client", drawer=Drawer.WORK, prompt_version="stage5-1",
                         origin=Origin.FOLLOWUP if follows else Origin.USER, follows_task=follows)
        history.append(t.session_id, K.USER_MESSAGE, {"text": text}, role="user", channel="client")
        conn.execute("UPDATE tasks SET state=?, final_text='交付了 PPT' WHERE id=?", (state, t.id))
        return t
    return ex, bg, task, conn, home


def test_check_start_rules(env):
    ex, bg, task, conn, home = env
    a = task("季度汇报")
    b = task("季度汇报·接着", follows=a.id, state="running", text="第三页改成一页一件事")
    with pytest.raises(ExportRefused) as e:
        ex.check_start(a.id)
    assert e.value.key == "skill.export_not_done"
    conn.execute("UPDATE tasks SET state='done' WHERE id=?", (b.id,))
    root, chain, drawer = ex.check_start(a.id)                 # 链上任何一个任务里说都行
    assert root == a.id and chain == [a.id, b.id] and drawer == "work"
    with pytest.raises(ExportRefused) as e:
        ex.check_start("cm_0123456789ab")
    assert e.value.key == "skill.export_copyme"


async def test_gather_reads_chain_files_and_jc_words(env):
    ex, bg, task, conn, home = env
    a = task("季度汇报")
    (home.delivered_root / a.id).mkdir(parents=True)
    (home.delivered_root / a.id / "deck.txt").write_text("我们的版本：第三页两件事")
    sha = "ab" + "0" * 62
    (home.returned_root / "ab" / sha).mkdir(parents=True)
    (home.returned_root / "ab" / sha / "deck.txt").write_text("Alex 的版本：第三页一件事")
    b = task("季度汇报·接着", follows=a.id, text="第三页改成一页一件事")
    conn.execute("INSERT INTO file_returns (batch, followed_task, new_task, orig_name, landed_name, sha256, status, created_at)"
                 " VALUES (1, ?, ?, 'deck.txt', 'deck.txt', ?, 'done', 'x')", (a.id, b.id, sha))
    m = await ex.gather(a.id, [a.id, b.id], "work")
    assert "我们的版本：第三页两件事" in m.chain_text and "Alex 的版本：第三页一件事" in m.chain_text
    assert "第三页改成一页一件事" in m.chain_text
    kinds = {(s.kind, s.ref) for s in m.sources}
    assert ("task", a.id) in kinds and ("file", f"returned:{sha}") in kinds and ("file", f"delivered:{a.id}/deck.txt") in kinds


async def test_make_writes_skill_md_and_sources(env):
    ex, bg, task, conn, home = env
    a = task("季度汇报")
    did = await ex.start(a.id)
    await ex.make(did)
    row = conn.execute("SELECT status, name, from_others FROM skill_drafts WHERE id=?", (did,)).fetchone()
    assert row == ("ready", "quarterly-deck", 0)
    text = (home.skill_drafts_dir / did / "quarterly-deck" / "SKILL.md").read_text()
    assert text.startswith("---\nname: quarterly-deck\n") and "made_with: MEgent" in text
    for head in ("## 什么时候用", "## 步骤", "## 风格", "## 坑", "## 交付前自查"):
        assert head in text
    assert conn.execute("SELECT count(*) FROM skill_draft_sources WHERE draft_id=?", (did,)).fetchone()[0] >= 2
    assert conn.execute("SELECT count(*) FROM outgoing WHERE body LIKE '%skill.export_ready%'").fetchone()[0] == 1


async def test_forget_during_model_call_drops_result(env, monkeypatch):
    ex, bg, task, conn, home = env
    a = task("季度汇报")
    did = await ex.start(a.id)
    orig, first = bg.complete_json, [True]

    async def forget_midway(*args, **kw):
        if first:
            first.clear()
            conn.execute("UPDATE forget_epoch SET n = n + 1")     # 模型调用期间发生了一次"忘掉"
        return await orig(*args, **kw)
    bg.complete_json = forget_midway
    bg.outputs = [OUT, OUT, NOPRIV]
    await ex.make(did)
    assert [c["job"].split(":")[0] for c in bg.calls].count("skill_export") == 2   # 丢掉第一次，重做了一次
    assert conn.execute("SELECT status FROM skill_drafts WHERE id=?", (did,)).fetchone()[0] == "ready"


async def test_long_body_moves_sections_to_references(env):
    ex, bg, task, conn, home = env
    a = task("季度汇报")
    bg.outputs = [{**OUT, "style": ["很长的风格说明" * 40] * 20}, NOPRIV]
    did = await ex.start(a.id)
    await ex.make(did)
    pack = home.skill_drafts_dir / did / "quarterly-deck"
    body = (pack / "SKILL.md").read_text().split("---", 2)[2]
    assert len(body) <= 5000 and "见 references/" in body
    assert any(p.name.endswith(".md") for p in (pack / "references").iterdir())


async def test_draft_from_others_when_chain_used_foreign_skill(env):
    ex, bg, task, conn, home = env
    a = task("季度汇报")
    conn.execute("INSERT INTO skill_uses (task_id, skill_id, tree_sha256, tool, name, origin, from_others, at)"
                 " VALUES (?, 's_1', 'h', 'SkillRead', 'x', 'url', 1, 'x')", (a.id,))
    did = await ex.start(a.id)
    await ex.make(did)
    assert conn.execute("SELECT from_others FROM skill_drafts WHERE id=?", (did,)).fetchone()[0] == 1
