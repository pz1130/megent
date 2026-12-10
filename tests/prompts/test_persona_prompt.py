import pathlib

from megent.drawers import Drawer
from megent.habits.apply import HabitApplier
from megent.history.search import HistorySearch
from megent.history.store import EntryKind
from megent.memory.recall import Layer1, Recall, Scope
from megent.memory.store import Draft, RecordType, SourceRef, SourceRole
from megent.personas import Persona
from megent.prompts import CURRENT_TASK_PROMPT, compose_system_prompt

L1 = Layer1("", (), "")
ARGS = dict(drawer="work", project=None, lang="zh-Hans", layer1=L1)


def test_default_persona_prompt_is_unchanged():
    text = compose_system_prompt(CURRENT_TASK_PROMPT, **ARGS)
    assert "你是用户的分身，不是通用助手。目标是按用户会做的方式把事做完" in text
    me = Persona("pe_me", "你", "", 0, False, False)
    assert compose_system_prompt(CURRENT_TASK_PROMPT, **ARGS, persona=me) == text


def test_other_persona_prompt_names_them():
    wang = Persona("pe_0000000a", "小王", "我的助理", 1, False, False)
    text = compose_system_prompt(CURRENT_TASK_PROMPT, **ARGS, persona=wang)
    assert "你是 小王（我的助理）的分身，替用户做事，不是通用助手。按 小王 会做的方式做事。" in text
    assert "$" not in text
    ajie = Persona("pe_0000000b", "阿杰", "", 2, False, False)
    text2 = compose_system_prompt(CURRENT_TASK_PROMPT, **ARGS, persona=ajie)
    assert "你是 阿杰的分身，替用户做事，不是通用助手。按 阿杰 会做的方式做事。" in text2


def test_templates_take_who():
    from megent.prompts.templates import load_default

    for tid in ("copyme_ask", "extract", "sketch"):
        t = load_default(tid)
        assert "$who" in t.system + t.user, tid


def test_default_persona_prompt_matches_pre_change_snapshot(conn, memory, materials, history, tasks):
    s0 = history.new_session("t_src")
    eid = history.append(s0, EntryKind.USER_MESSAGE, {"text": "周报分点列出", "files": []}, role="user", channel="client")
    src = (SourceRef(kind="entry", role=SourceRole.USER, char_start=0, char_end=6, entry_id=eid),)
    memory.create(
        "p1",
        Draft(type=RecordType.PREFERENCE, content="周报分点列出", drawer="both", block="speaking", sources=src, quotes=("周报分点列出",)),
    )
    r_hab = memory.create(
        "p3",
        Draft(type=RecordType.HABIT, content="回复客户先致谢", drawer="work", block="speaking", sources=src, quotes=("周报分点列出",)),
    ).record_id
    conn.execute(
        "INSERT INTO habits (record_id, drawer, task_type, audience, purpose, language, aspect, evidence, created_at) "
        "VALUES (?, 'work', 'email', 'all', 'other', 'zh', 'tone', 3, '2026-11-01T00:00:00Z')",
        (r_hab,),
    )
    sid = history.new_session("t_snap")
    tasks.create(sid, "回邮件", "client", task_id="t_snap", drawer=Drawer.WORK)
    conn.execute(
        "INSERT INTO task_profiles (task_id, task_type, purpose, language, template_version, created_at) "
        "VALUES ('t_snap', 'email', 'other', 'zh', 'v1', '2026-11-01T00:00:00Z')"
    )
    recall = Recall(conn, memory, HistorySearch(conn), materials, history, sketch_text=lambda d: "速写：沟通直接简短")
    recall.habits = HabitApplier(conn, memory, history)
    l1 = recall.layer1(Scope("t_snap", "work"))
    out = compose_system_prompt(CURRENT_TASK_PROMPT, drawer="work", project=None, lang="zh-Hans", layer1=l1)
    snap = pathlib.Path("tests/prompts/snapshots/default_persona_prompt.txt").read_text(encoding="utf-8")
    assert out == snap
