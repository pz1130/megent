"""Guard tests proving default-only features never see other personas' data."""
from __future__ import annotations

import random
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from megent.cards import CardService
from megent.control.intake import InboundMessage, Intake
from megent.db import connect, migrate, now_iso, transaction
from megent.distill.draft import DraftWriter
from megent.drawers import Drawer
from megent.exam.holdout import ExamBank, candidate_from
from megent.exam.run import ExamRunner
from megent.habits.apply import HabitApplier
from megent.harness.calls import ToolCallLog
from megent.harness.summary import TaskSummaries
from megent.history.search import HistorySearch
from megent.history.store import EntryKind, HistoryStore
from megent.materials.store import MaterialStore, Segment
from megent.memory.recall import Recall
from megent.memory.sketch import Sketch
from megent.memory.store import Draft, MemoryStore, RecordStatus, RecordType, SourceRef, SourceRole
from megent.notes.store import NoteStore
from megent.outbox import Notifier
from megent.paths import Paths
from megent.personas import DEFAULT_PERSONA, PersonaStore
from megent.profile import ProfileService
from megent.schedules.runner import ScheduleRunner
from megent.schedules.store import ScheduleStore
from megent.secrets.redact import Redactor
from megent.settings import Settings
from megent.tasks.store import Origin, TaskStore
from megent.weekly.evidence import Evidence
from megent.weekly.reflect import Reflect
from megent.weekly.tidy import Tidy


class _FakeBg:
    def __init__(self, *, text="ok", json_data=None):
        self.calls: list[tuple[str, str, str]] = []
        self._text = text
        self._json = json_data

    async def complete(self, task, tmpl_version, system, user, **_kw):
        self.calls.append((task, system, user))
        return SimpleNamespace(text=self._text)

    async def complete_json(self, task, tmpl_version, system, user, _schema, **_kw):
        self.calls.append((task, system, user))
        if task.startswith("sketch:"):
            return {"lines": []}, SimpleNamespace(model="fake")
        return (self._json if self._json is not None else {}), SimpleNamespace(model="fake")


@pytest.fixture
def env(tmp_path, monkeypatch):
    monkeypatch.setenv("MEGENT_HOME", str(tmp_path / "home"))
    paths = Paths.from_env()
    conn = connect(paths.db)
    migrate(conn)
    redactor = Redactor()
    settings = Settings(conn)

    async def _noop(*_a, **_kw):
        return None

    notifier = Notifier(conn, lambda: ["client"], redactor)
    cards = CardService(conn, notifier, _noop)
    memory = MemoryStore(conn)
    materials = MaterialStore(conn, redactor)
    notes = NoteStore(conn, redactor, ToolCallLog(conn))
    history = HistoryStore(conn, redactor)
    main_sid = history.new_session("main")
    tasks = TaskStore(conn)
    ps = PersonaStore(conn)
    other = ps.create("小王", "我的助理")
    yield SimpleNamespace(
        paths=paths, conn=conn, redactor=redactor, settings=settings,
        notifier=notifier, cards=cards, memory=memory, materials=materials,
        notes=notes, history=history, main_sid=main_sid, tasks=tasks, personas=ps, other=other.id,
        noop=_noop,
    )
    conn.close()


def _add_record(env, *, persona: str, content: str, block: str = "preferences",
                rec_type: RecordType = RecordType.PREFERENCE, drawer: str = "work",
                confirmed: bool = True, project: str | None = None) -> str:
    eid = env.history.append(env.main_sid, EntryKind.USER_MESSAGE, {"text": content}, role="user", channel="client")
    return env.memory.create(
        f"op:{persona}:{content}",
        Draft(
            drawer=drawer, block=block, type=rec_type, content=content,
            sources=(SourceRef("entry", SourceRole.USER, 0, len(content), entry_id=eid),),
            status=RecordStatus.ACTIVE, confirmed=confirmed, project=project,
            persona_id=persona,
        ),
    ).record_id


def _add_email_material(materials: MaterialStore, *, persona: str, rel_path: str,
                        fp: str, subject: str, body: str, modified: str = "2026-10-01T00:00:00Z",
                        exam_group: str = "email:external:zh") -> str:
    res = materials.add(
        rel_path=rel_path, source_no=1, drawer="work", author_class="user", kind="eml",
        fingerprint=fp, size=len(body.encode()),
        meta={
            "modified": modified,
            "exam_group": exam_group,
            "exam_kind": "email",
            "email": {
                "from": "me@example.com",
                "to": ["client@other.com"],
                "subject": subject,
                "message_id": f"<{fp}@example.com>",
                "date": modified,
            },
        },
        segments=[Segment(loc="body", role="body", text=body, author="user")],
        persona=persona,
    )
    return res.material_id


def _make_task(env, tid: str, title: str, *, persona: str) -> object:
    sid = env.history.new_session(tid)
    return env.tasks.create(
        sid, title, "client", task_id=tid, drawer=Drawer.WORK,
        origin=Origin.USER, persona_id=persona,
    )


@pytest.mark.asyncio
async def test_exam_questions_and_corpus_ignore_other_persona(env):
    _add_record(env, persona=DEFAULT_PERSONA, content="默认口头禅ALPHA")
    _add_record(env, persona=env.other, content="小王口头禅BETA")

    _add_email_material(env.materials, persona=DEFAULT_PERSONA, rel_path="a.eml",
                        fp="fp_me_1", subject="默认邮件", body="这是默认人格写的一段正文。" * 10)
    _add_email_material(env.materials, persona=env.other, rel_path="b.eml",
                        fp="fp_other_1", subject="小王邮件", body="小王喜欢说赋能和抓手和闭环。" * 10)

    bg = _FakeBg(json_data={"known": [], "unknown": []})
    exam = ExamBank(env.conn, env.materials, seed="s")
    recall = Recall(env.conn, env.memory, HistorySearch(env.conn), env.materials, env.history)
    runner = ExamRunner(env.conn, exam, bg, recall, env.memory,
                        env.materials, env.settings, env.cards, env.notifier, rng=random.Random(1))

    await runner.ensure_questions()
    assert len(bg.calls) == 1
    prompt_text = bg.calls[0][1] + bg.calls[0][2]
    assert "默认口头禅ALPHA" in prompt_text
    assert "小王口头禅BETA" not in prompt_text

    # Corpus stats must only count pe_me materials, so '赋能' (used only by other persona) stays in never_words
    stats = runner._corpus()
    assert "赋能" in stats.never_words


def test_exam_holdout_ignores_other_persona_materials(env):
    me_id = _add_email_material(env.materials, persona=DEFAULT_PERSONA, rel_path="me1.eml",
                                fp="fp_me_hold", subject="原始", body="默认原始邮件内容",
                                modified="2026-10-01T00:00:00Z")
    other_id = _add_email_material(env.materials, persona=env.other, rel_path="other1.eml",
                                   fp="fp_other_hold", subject="小王原始", body="小王写的邮件内容",
                                   modified="2026-10-02T00:00:00Z")
    other_mat = env.materials.get(other_id)
    other_chunks = env.materials.chunks(other_id)

    # candidate_from must reject non-default persona materials
    assert candidate_from(other_mat, other_chunks) is None

    # hold_out + guard_file must NOT pick other persona's newer material as replacement
    exam = ExamBank(env.conn, env.materials, seed="s")
    me_mat = env.materials.get(me_id)
    me_cand = candidate_from(me_mat, env.materials.chunks(me_id))
    assert me_cand is not None
    item_ids = exam.hold_out([me_cand])
    assert len(item_ids) == 1

    exam.guard_file("fp_me_hold")
    active_mids = {it.material_id for it in exam.items("active")}
    assert other_id not in active_mids


@pytest.mark.asyncio
async def test_weekly_tidy_ignores_other_persona_history_and_tasks(env):
    now = datetime.now(timezone.utc)   # history rows get the real clock; a fixed date expires
    since = (now - timedelta(days=7)).isoformat().replace("+00:00", "Z")
    until = (now + timedelta(days=1)).isoformat().replace("+00:00", "Z")

    me_task = _make_task(env, "t_me_tidy", "默认任务", persona=DEFAULT_PERSONA)
    other_task = _make_task(env, "t_ot_tidy", "小王任务", persona=env.other)
    env.history.append(me_task.session_id, EntryKind.USER_MESSAGE, {"text": "默认原话ME_HISTORY"}, role="user", channel="client")
    env.history.append(other_task.session_id, EntryKind.USER_MESSAGE, {"text": "小王原话OTHER_HISTORY"}, role="user", channel="client")

    cm_sid = env.history.new_session("cm_other", kind="copy_me")
    with transaction(env.conn):
        env.conn.execute("INSERT INTO copyme_sessions (owner, persona_id, started_at) VALUES ('cm_other', ?, ?)",
                         (env.other, now_iso()))
    env.history.append(cm_sid, EntryKind.USER_MESSAGE, {"text": "小王复制对话OTHER_COPYME"}, role="user", channel="client")

    tidy = Tidy(env.conn, env.memory, env.notes, _FakeBg(), Sketch(env.conn, env.memory, _FakeBg()),
                env.cards, env.notifier, clock=now.timestamp)
    text, _valid = tidy._weekly_history("work", since, until)
    assert "默认原话ME_HISTORY" in text
    assert "小王原话OTHER_HISTORY" not in text
    assert "小王复制对话OTHER_COPYME" not in text

    # Stale project check: pe_me has an old project record; other persona has a fresh task mentioning it
    old_iso = (now - timedelta(days=120)).isoformat().replace("+00:00", "Z")
    rid = _add_record(env, persona=DEFAULT_PERSONA, block="projects",
                      rec_type=RecordType.FACT, content="旧项目X", project="项目Alpha")
    with transaction(env.conn):
        env.conn.execute("UPDATE memory_records SET created_at=? WHERE id=?", (old_iso, rid))
        env.conn.execute("UPDATE tasks SET project='项目Alpha', updated_at=?, created_at=? WHERE id=?",
                         (now.isoformat().replace("+00:00", "Z"), now.isoformat().replace("+00:00", "Z"), other_task.id))
    queued = tidy.still_doing("work", now.timestamp())
    assert queued == 1


@pytest.mark.asyncio
async def test_weekly_reflect_and_evidence_ignore_other_persona(env):
    now = datetime(2026, 11, 24, 12, 0, tzinfo=timezone.utc)
    old_iso = (now - timedelta(days=120)).isoformat().replace("+00:00", "Z")
    fresh_iso = (now - timedelta(days=2)).isoformat().replace("+00:00", "Z")

    # Evidence.stale_prefs: other persona has old+new pref, pe_me has none -> 0 added
    other_old = _add_record(env, persona=env.other, content="小王旧偏好")
    other_new = _add_record(env, persona=env.other, content="小王新偏好")
    with transaction(env.conn):
        env.conn.execute("UPDATE memory_records SET created_at=? WHERE id=?", (old_iso, other_old))
        env.conn.execute("UPDATE memory_records SET created_at=? WHERE id=?", (fresh_iso, other_new))
    ev = Evidence(env.conn)
    assert ev.stale_prefs("work", now.timestamp()) == 0

    # Reflect.suggest_schedules: 3 consecutive weeks of tasks for other persona must NOT suggest a schedule
    for idx, weeks_ago in enumerate((0, 1, 2)):
        ts = (now - timedelta(days=7 * weeks_ago)).isoformat().replace("+00:00", "Z")
        tk = _make_task(env, f"t_ot_rep_{idx}", "每周整理客户表", persona=env.other)
        with transaction(env.conn):
            env.conn.execute("UPDATE tasks SET created_at=?, updated_at=? WHERE id=?", (ts, ts, tk.id))
    profiles = lambda tid: {"task_type": "document", "recipient_category": "client", "purpose": "report"}
    bg = _FakeBg(json_data={"items": []})
    reflect = Reflect(
        env.conn, env.memory, HabitApplier(env.conn, env.memory), ev, bg,
        Sketch(env.conn, env.memory, bg), env.cards, env.notifier,
        clock=now.timestamp, profiles=profiles, tz=timezone.utc,
    )
    assert reflect.suggest_schedules("work", now.timestamp()) == 0

    # Reflect._habits_text only sees pe_me habits
    me_hrec = _add_record(env, persona=DEFAULT_PERSONA, block="communication",
                          rec_type=RecordType.HABIT, content="默认习惯HAB_ME")
    other_hrec = _add_record(env, persona=env.other, block="communication",
                             rec_type=RecordType.HABIT, content="小王习惯HAB_OTHER")
    with transaction(env.conn):
        env.conn.execute(
            "INSERT INTO habits (record_id, drawer, task_type, audience, recipient, recipient_category, purpose, "
            "language, aspect, evidence, counter_examples, created_at, persona_id) "
            "VALUES (?, 'work', 'email', 'all', NULL, NULL, '', 'zh', 'tone', 3, 0, ?, 'pe_me')",
            (me_hrec, now_iso()),
        )
        env.conn.execute(
            "INSERT INTO habits (record_id, drawer, task_type, audience, recipient, recipient_category, purpose, "
            "language, aspect, evidence, counter_examples, created_at, persona_id) "
            "VALUES (?, 'work', 'email', 'all', NULL, NULL, '', 'zh', 'tone', 3, 0, ?, ?)",
            (other_hrec, now_iso(), env.other),
        )
    with transaction(env.conn):
        run_id = env.conn.execute(
            "INSERT INTO weekly_runs (drawer, week, status, since_at, until_at, started_at) "
            "VALUES ('work', '2026-W48', 'running', ?, ?, ?)",
            (fresh_iso, now_iso(), now_iso()),
        ).lastrowid
    assert ev.add("work", "draft_diff", "ref:1", {"note": "test"})
    await reflect.run(int(run_id), "work")
    assert len(bg.calls) == 1
    reflect_prompt = bg.calls[0][1] + bg.calls[0][2]
    assert "默认习惯HAB_ME" in reflect_prompt
    assert "小王习惯HAB_OTHER" not in reflect_prompt


@pytest.mark.asyncio
async def test_profile_and_draft_ignore_other_persona(env):
    _add_record(env, persona=DEFAULT_PERSONA, block="identity",
                rec_type=RecordType.FACT, content="默认身份ID_ME")
    _add_record(env, persona=env.other, block="identity",
                rec_type=RecordType.FACT, content="小王身份ID_OTHER")

    bg = _FakeBg(text="档案总结", json_data={"conclusion": "结论", "record_ids": []})
    sketch = Sketch(env.conn, env.memory, bg)
    drafts = DraftWriter(env.conn, env.paths, env.memory, env.materials, sketch, bg, env.notifier, env.cards)
    prof = ProfileService(env.conn, env.memory, drafts, bg, env.notifier)

    await prof.overview("你对我了解多少")
    overview_prompt = bg.calls[-1][1] + bg.calls[-1][2]
    assert "默认身份ID_ME" in overview_prompt
    assert "小王身份ID_OTHER" not in overview_prompt

    bg.calls.clear()
    await drafts.write("draft")
    draft_prompts = "\n".join(s + u for _, s, u in bg.calls)
    assert "默认身份ID_ME" in draft_prompts
    assert "小王身份ID_OTHER" not in draft_prompts

    bg.calls.clear()
    await prof.export()
    export_prompts = "\n".join(s + u for _, s, u in bg.calls)
    assert "默认身份ID_ME" in export_prompts
    assert "小王身份ID_OTHER" not in export_prompts


@pytest.mark.asyncio
async def test_feishu_and_scheduled_tasks_always_use_default_persona(env):
    # Even when another persona is moved to position 0 (first), Feishu & schedules must use pe_me
    env.personas.move(env.other, -1)
    assert env.personas.first_id() == env.other

    intake = Intake(
        env.conn, env.paths, env.tasks, env.history, env.noop, lambda: None, env.noop,
    )
    res = await intake.handle(InboundMessage(
        channel="feishu", external_id="fs_1", text="帮我整理这份报告", sent_at=1000.0,
    ))
    assert res.task_id is not None
    assert env.tasks.get(res.task_id).persona_id == DEFAULT_PERSONA

    # Scheduled task
    runner = ScheduleRunner(
        env.conn, env.settings, None, env.tasks, env.history, env.notifier,
        TaskSummaries(env.conn, env.tasks, env.history, _FakeBg()), env.notes, None, lambda: None,
    )
    with transaction(env.conn):
        tid = runner._new_task({
            "id": "sc_1", "drawer": "work", "text": "每周五发周报", "task_text": "整理并发送本周周报", "rev": 1,
        })
    assert env.tasks.get(tid).persona_id == DEFAULT_PERSONA
