import pytest
from megent.db import now_iso
from megent.memory.checks import WriteChecks
from megent.history.store import EntryKind
from megent.memory.store import MemoryStore, SourceRef, SourceRole, WriteRejected

@pytest.fixture
def checked(conn, redactor):
    paths = {"mt_a": "工作/审计/回复.docx"}
    return MemoryStore(conn, checks=WriteChecks(conn, redactor, material_path=paths.get))

def mat_src(fp="fp1", mid="mt_a", role=SourceRole.USER_MATERIAL):
    return SourceRef(kind="material", role=role, char_start=0, char_end=4, material_id=mid, chunk_id=1,
                     chunk_loc="p1", fingerprint=fp)

def test_user_stated_id_allowed_but_key_never(checked, draft_of):
    checked.create("r1", draft_of(content="Alex 的身份证号是 11010519491231002X", block="identity",
                                  sub_item="identity.name"))
    with pytest.raises(WriteRejected) as e:
        checked.create("r2", draft_of(content="API key sk-ant-api03-" + "a" * 40))
    assert e.value.reason == "secret"

def test_id_from_material_rejected(checked, draft_of):
    with pytest.raises(WriteRejected) as e:
        checked.create("r1", draft_of(content="身份证 11010519491231002X", sources=(mat_src(),), quotes=("x",)))
    assert e.value.reason == "secret"

def test_secret_in_quote_or_terms_rejected(checked, draft_of):
    with pytest.raises(WriteRejected):
        checked.create("r1", draft_of(quotes=("sk-ant-api03-" + "b" * 40,)))
    with pytest.raises(WriteRejected):
        checked.create("r2", draft_of(terms=("sk-ant-api03-" + "c" * 40,)))

def test_both_only_for_manner_blocks(checked, draft_of):
    checked.create("r1", draft_of(drawer="both", block="speaking"))
    with pytest.raises(WriteRejected) as e:
        checked.create("r2", draft_of(drawer="both", block="projects", sub_item="projects.status"))
    assert e.value.reason == "bad_role"

def test_no_relearn_mark_on_entry(checked, draft_of, user_src, conn):
    eid, make = user_src
    conn.execute("INSERT INTO no_relearn (kind, entry_id, char_start, char_end, at) VALUES ('entry', ?, 5, 20, ?)",
                 (eid, now_iso()))
    with pytest.raises(WriteRejected) as e:
        checked.create("r1", draft_of(sources=(make(0, 8),)))       # 0–8 和 5–20 重叠
    assert e.value.reason == "no_relearn"
    checked.create("r2", draft_of(sources=(make(0, 4),)))           # 不重叠的照常

def test_no_relearn_mark_on_material_survives_new_material_id(checked, draft_of, conn):
    conn.execute("INSERT INTO no_relearn (kind, fingerprint, chunk_loc, char_start, char_end, at) "
                 "VALUES ('material', 'fp1', 'p1', 0, 10, ?)", (now_iso(),))
    with pytest.raises(WriteRejected):
        checked.create("r1", draft_of(sources=(mat_src(mid="mt_new"),), quotes=("x",)))   # 重新导入：编号变了，指纹一样

def test_learn_switches(checked, draft_of, conn):
    conn.execute("INSERT INTO learn_switches (kind, key, at) VALUES ('material', 'fp9', ?)", (now_iso(),))
    conn.execute("INSERT INTO learn_switches (kind, key, at) VALUES ('folder', '工作/审计/', ?)", (now_iso(),))
    with pytest.raises(WriteRejected):
        checked.create("r1", draft_of(sources=(mat_src(fp="fp9", mid="mt_b"),), quotes=("x",)))
    with pytest.raises(WriteRejected):
        checked.create("r2", draft_of(sources=(mat_src(fp="fp2", mid="mt_a"),), quotes=("x",)))  # mt_a 在那个文件夹里

def test_source_gone_rejected_on_create_and_add_source(conn, redactor, draft_of, user_src):
    eid, make = user_src
    live = {"mt_a": True, "mt_gone": False}
    m = MemoryStore(conn, checks=WriteChecks(conn, redactor, material_live=lambda mid, cid: live[mid]))
    rid = m.create("r1", draft_of()).record_id
    conn.execute("UPDATE entries SET deleted=1 WHERE id=?", (eid,))
    with pytest.raises(WriteRejected) as e:
        m.create("r2", draft_of(content="另一条"))                     # 来源那条消息已经删了
    assert e.value.reason == "source_gone"
    with pytest.raises(WriteRejected) as e:
        m.add_source("r3", rid, 1, mat_src(mid="mt_gone"), "x")
    assert e.value.reason == "source_gone"
    m.update("r4", rid, 1, {"context": "改个场合"})                      # 已有记录的来源没了，照样改得动

def test_agent_confirmed_needs_the_confirming_message(conn, redactor, draft_of, history):
    s = history.new_session("t_c")
    agent = history.append(s, EntryKind.MODEL_TEXT, {"text": "建议周报分点列", "slot": "work", "provider": "p",
                                                    "model": "m", "prompt_version": "x"}, role="assistant",
                           as_msg_id="r", as_block_id="0")
    ok = history.append(s, EntryKind.USER_MESSAGE, {"text": "好，就分点列", "files": []}, role="user")
    src = SourceRef(kind="entry", role=SourceRole.AGENT_CONFIRMED, char_start=0, char_end=7, entry_id=agent,
                    confirm_entry_id=ok)
    m = MemoryStore(conn, checks=WriteChecks(conn, redactor))
    history.delete(ok)                                                  # 只删了你那句"好"
    with pytest.raises(WriteRejected) as e:
        m.create("r1", draft_of(content="周报分点列", sources=(src,), quotes=("建议周报分点列",)))
    assert e.value.reason == "source_gone"


def test_add_source_checks_quotes_and_relearn_marks(checked, draft_of, user_src, conn):
    entry, make = user_src
    record = checked.create("r1", draft_of())
    with pytest.raises(WriteRejected, match="secret"):
        checked.add_source("r2", record.record_id, 1, make(), "sk-" + "a" * 25)
    conn.execute("INSERT INTO no_relearn (kind, entry_id, char_start, char_end, at) VALUES ('entry', ?, 0, 10, ?)",
                 (entry, now_iso()))
    with pytest.raises(WriteRejected, match="no_relearn"):
        checked.add_source("r3", record.record_id, 1, make(), "周报")
    assert checked.get(record.record_id).version == 1


def test_drawer_scoped_material_cannot_be_written_into_shared_memory(checks, conn, add_material, materials, draft_of):
    result = add_material()
    chunk = materials.chunks(result.material_id)[0]
    source = SourceRef(kind="material", role=SourceRole.USER_MATERIAL, material_id=result.material_id,
                       chunk_id=chunk.id, chunk_loc=chunk.loc, fingerprint="fp1", char_start=0, char_end=2)
    mem = MemoryStore(conn, checks=checks)
    with pytest.raises(WriteRejected, match="bad_role"):
        mem.create("r1", draft_of(drawer="both", sources=(source,)))
