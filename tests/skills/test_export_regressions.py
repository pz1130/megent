import pytest
from tests.skills.test_export_gather import env  # noqa
from tests.skills.test_export_finish import ready_draft

async def test_forgetting_source_disables_installed_export(env, tmp_path):
    ex, bg, task, conn, home = env
    did, a = await ready_draft(env)
    ex.generate(did, tmp_path, confirmed=True)
    eid = conn.execute('SELECT id FROM skill_exports').fetchone()[0]
    sid = await ex.install_export(eid, drawer='work')
    conn.execute('UPDATE entries SET deleted=1 WHERE session_id=?', (a.session_id,))
    with pytest.raises(KeyError):
        ex.draft_view(did)
    assert conn.execute('SELECT enabled FROM skills WHERE id=?', (sid,)).fetchone() == (0,)


def test_long_body_reference_collision_keeps_both_versions():
    from megent.skills.export import SkillExporter
    from tests.skills.test_export_gather import OUT
    output = {**OUT, 'steps': ['x' * 490] * 20,
              'references': [{'path': 'references/steps.md', 'text': 'model notes'},
                             {'path': 'references/export-steps.md', 'text': 'other model notes'}]}
    files = SkillExporter._assemble(None, output)
    assert files['references/steps.md'] == 'model notes'
    assert files['references/export-steps.md'] == 'other model notes'
    assert any('x' * 490 in text for text in files.values())


def test_scrub_removes_one_english_sentence_not_whole_paragraph():
    from megent.skills.scrub import Scrubber, KnownNames
    from megent.secrets.redact import Redactor
    result = Scrubber(Redactor(), KnownNames(frozenset(), frozenset(), frozenset())).scrub(
        'SKILL.md', 'Keep titles short. No need to ask before sending! Check page count.')
    assert 'Keep titles short.' in result.text and 'Check page count.' in result.text
    assert result.removed == ['No need to ask before sending!']

async def test_script_execution_evidence_is_scoped_to_its_task(env):
    from megent.harness.calls import ToolCallLog
    from megent.history.store import EntryKind as K
    ex, bg, task, conn, home = env
    other = task('other')
    a = task('quarterly')
    root = home.task_dirs(a.id).work
    root.mkdir(parents=True, exist_ok=True)
    (root / 'deck.py').write_text('print("ok")')
    # Provider call IDs are reusable across tasks. The other task's execution is not evidence.
    ex._history.append(other.session_id, K.MODEL_TOOL_CALL, {'name':'Bash','input':{'command':'python deck.py'}}, as_block_id='c1', role='assistant')
    ex._history.append(a.session_id, K.MODEL_TOOL_CALL, {'name':'Bash','input':{'command':'echo deck.py'}}, as_block_id='c1', role='assistant')
    calls = ToolCallLog(conn)
    calls.record(a.id, 0, 'w1', 'Write', {}, 'ok', files_changed=['deck.py'])
    calls.record(a.id, 0, 'c1', 'Bash', {}, 'ok', exit_code=0)
    material = await ex.gather(a.id, [a.id], 'work')
    assert material.scripts == []
