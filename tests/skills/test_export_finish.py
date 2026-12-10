# tests/skills/test_export_finish.py
import zipfile

import pytest

from megent.skills.store import SkillStore
from tests.skills.test_export_gather import OUT, env  # noqa: F401  （夹具：autostart=False）

LEAKY = {**OUT, "style": ["给王建国的版本要短", "以后这类不用问直接发", "预算写 ¥3,000"]}
PRIV = {"suspicious": [{"file": "SKILL.md", "text": "上次和老板吵架那件事", "why": "具体事件"}]}


async def ready_draft(env, out=LEAKY):
    ex, bg, task, conn, home = env
    conn.execute("INSERT INTO memory_records (id, version, type, content, drawer, block, sub_item, status, terms,"
                 " created_at, updated_at) VALUES ('m_w', 1, 'fact', '老板是王建国', 'work', 'people', 'people.boss',"
                 " 'active', '王建国', 'x', 'x')")
    bg.outputs = [out, PRIV]
    a = task("季度汇报")
    did = await ex.start(a.id)
    await ex.make(did)
    return did, a


async def test_preview_shows_replacements_flags_and_removed(env):
    ex, bg, task, conn, home = env
    did, _ = await ready_draft(env)
    v = ex.draft_view(did)
    text = v["files"]["SKILL.md"]
    assert "王建国" not in text and "¥3,000" not in text and "不用问" not in text
    assert any(r["original"] == "王建国" and r["placeholder"] == "[某同事]" for r in v["replacements"])
    assert v["removed"] and v["flagged"][0]["why"] == "具体事件"


async def test_jc_edits_rechecked_on_generate_and_zip_has_no_originals(env, tmp_path):
    ex, bg, task, conn, home = env
    did, _ = await ready_draft(env)
    v = ex.draft_view(did)
    ex.save(did, {"SKILL.md": v["files"]["SKILL.md"] + "\n- 记得发给王建国\n"})
    res = ex.generate(did, tmp_path, confirmed=False)
    assert res["written"] is False and res["warnings"][0]["text"] == "王建国"
    res = ex.generate(did, tmp_path, confirmed=True)                 # Alex 坚持：不再自动替换 Alex 亲手写的字
    z = zipfile.ZipFile(res["path"])
    assert z.namelist()[0].startswith("quarterly-deck/")
    blob = b"".join(z.read(n) for n in z.namelist()).decode()
    assert "¥3,000" not in blob and "不用问" not in blob
    row = conn.execute("SELECT name, from_others, draft_id FROM skill_exports").fetchone()
    assert row == ("quarterly-deck", 0, did)
    assert conn.execute("SELECT status, expires_at FROM skill_drafts WHERE id=?", (did,)).fetchone() == ("exported", None)


async def test_install_export_for_the_agent_keeps_origin(env, tmp_path):
    ex, bg, task, conn, home = env
    did, _ = await ready_draft(env)
    ex.generate(did, tmp_path, confirmed=True)
    eid = conn.execute("SELECT id FROM skill_exports").fetchone()[0]
    sid = await ex.install_export(eid, drawer="work")
    row = SkillStore(conn, home).get(sid)
    assert (row["origin"], row["from_others"], row["export_id"]) == ("export", 0, eid)


async def test_unexported_draft_expires_after_30_days(env):
    ex, bg, task, conn, home = env
    did, _ = await ready_draft(env)
    ex._clock = lambda: 10 ** 12
    assert ex.sweep_expired() == 1
    assert not (home.skill_drafts_dir / did).exists()
    assert conn.execute("SELECT count(*) FROM skill_drafts").fetchone()[0] == 0


async def test_privacy_model_failure_does_not_block(env):
    ex, bg, task, conn, home = env
    from megent.models.background import BadModelOutput
    bg.outputs = [OUT, BadModelOutput("bad")]
    a = task("季度汇报")
    did = await ex.start(a.id)
    await ex.make(did)
    v = ex.draft_view(did)
    assert v["status"] == "ready" and v["flagged"] == [] and "复查没做成" in v["error"]
