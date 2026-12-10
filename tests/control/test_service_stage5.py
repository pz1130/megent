# tests/control/test_service_stage5.py
from tests.control.test_service_stage2 import deps, in_process_service_factory, preset  # noqa: F401


async def test_stage5_wired(in_process_service_factory, home):
    preset(home)
    async with in_process_service_factory(**deps()) as svc:
        assert {"SkillRead", "SkillCopy", "SkillFind"} <= set(svc.service_tools._handlers)
        assert svc.recall.skills is not None
        assert any(getattr(fn, "__qualname__", "").startswith("used_line_for") for fn in svc.footer.extra)
        assert svc.conn_host.remote_headers is not None and svc.conn_tools._admin is not None
        assert svc.skill_guard.on_any_drop in svc.forgetter.any_drops
        assert "connector_notice" in svc.cards._handlers


async def test_chat_import_is_staged_and_export_requires_completed_work(in_process_service_factory, home):
    import json
    from megent.control.intake import InboundMessage
    import time
    preset(home, system__paused_all={'by':'user','reason':'pause_all','at':'x'})
    async with in_process_service_factory(**deps()) as svc:
        await svc.intake.handle(InboundMessage('client','skill-import','导入这个技能 https://example.com/pack.zip',time.time(),[],None))
        rows=svc.conn.execute('SELECT status,url FROM skill_imports').fetchall()
        assert rows == [('url_pending','https://example.com/pack.zip')]
        assert svc.skill_importer.pending()
        sent = await svc.client_api.call('chat.send', {'client_msg_id':'new-work','text':'做 PPT'})
        await svc.intake.handle(InboundMessage('client','skill-export','总结成技能',time.time(),[],None,page_task=sent['task_id']))
        rows=svc.conn.execute("SELECT body FROM outgoing WHERE kind='text' ORDER BY id DESC LIMIT 1").fetchone()
        assert json.loads(rows[0])['text_key'] == 'skill.export_not_done'
