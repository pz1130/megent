from megent.materials.store import CHUNK_CHARS, Segment
from megent.memory.index import IndexWorker

def _worker(conn, materials):
    return IndexWorker(conn, chunk_text=lambda cid: (c.text if (c := materials.chunk(cid)) else None))

def test_add_chunks_and_search_by_drawer(conn, materials, add_material):
    r = add_material()
    add_material(text="周末去爬山", rel_path="个人/日记.md", drawer="personal", fp="fp2")
    _worker(conn, materials).run_once()
    hits = materials.search(["We agree"], "work")
    assert [h.material_id for h in hits] == [r.material_id] and hits[0].loc == "p1" and hits[0].author == "user"
    assert materials.search(["爬山"], "work") == []

def test_long_segment_split_with_loc(materials, add_material):
    r = add_material(segments=[Segment(loc="p3", role="body", text="字" * (CHUNK_CHARS * 2 + 10), author="user")])
    chunks = materials.chunks(r.material_id)
    assert [c.loc for c in chunks] == ["p3#1", "p3#2", "p3#3"]
    assert all(len(c.text) <= CHUNK_CHARS for c in chunks)

def test_same_path_same_fingerprint_not_duplicated(materials, add_material):
    a = add_material(); b = add_material()
    assert b.material_id == a.material_id and not b.created

def test_new_version_replaces_and_flags_review(conn, redactor, add_material):
    from megent.materials.store import MaterialStore
    seen = []
    ms = MaterialStore(conn, redactor, on_replaced=lambda old, new: seen.append((old, new)))
    a = ms.add(rel_path="x.md", source_no=1, drawer="work", author_class="user", kind="md", fingerprint="f1",
               size=1, meta={}, segments=[Segment("p1", "body", "旧的说法", "user")])
    b = ms.add(rel_path="x.md", source_no=1, drawer="work", author_class="user", kind="md", fingerprint="f2",
               size=1, meta={}, segments=[Segment("p1", "body", "新的说法", "user")])
    assert b.replaced == a.material_id and ms.get(a.material_id).status == "replaced"
    assert seen == [(a.material_id, b.material_id)]

def test_layout_only_change_does_not_flag(conn, redactor):
    from megent.materials.store import MaterialStore
    seen = []
    ms = MaterialStore(conn, redactor, on_replaced=lambda old, new: seen.append(old))
    ms.add(rel_path="y.md", source_no=1, drawer="work", author_class="user", kind="md", fingerprint="f1", size=1,
           meta={}, segments=[Segment("p1", "body", "同样的话", "user")])
    ms.add(rel_path="y.md", source_no=1, drawer="work", author_class="user", kind="md", fingerprint="f2", size=1,
           meta={}, segments=[Segment("p1", "body", "同样的话\n\n", "user")])
    assert seen == []                                   # 只改了排版：不算实质变化

def test_secrets_stripped_before_storing(materials, add_material, conn):
    r = add_material(text="密码 password: hunter2hunter2 卡号 6222021234567894")
    text = materials.chunks(r.material_id)[0].text
    assert "hunter2" not in text and "6222021234567894" not in text
    assert {f.kind for _, f in r.findings} == {"secret", "bank_card"}

def test_held_out_not_indexed_or_searchable(conn, materials, add_material):
    r = add_material(held_out=True)
    _worker(conn, materials).run_once()
    assert materials.get(r.material_id).status == "held_out"
    assert materials.search(["We agree"], "work") == []


def test_existing_material_can_be_held_out_and_stays_held_out_on_retry(conn, materials, add_material):
    original = add_material(text="examkeyword")
    worker = _worker(conn, materials)
    worker.run_once()
    assert materials.search(["examkeyword"], "work")
    assert add_material(text="examkeyword", held_out=True).material_id == original.material_id
    assert add_material(text="examkeyword").material_id == original.material_id
    worker.rebuild_all()
    assert materials.get(original.material_id).status == "held_out"
    assert not conn.execute("SELECT rowid FROM material_fts WHERE material_fts MATCH 'examkeyword'").fetchall()


def test_replaced_and_paused_materials_are_removed_from_index(conn, materials):
    original = _add(materials, "f1", [Segment("p1", "body", "originalkeyword", "user")])
    worker = _worker(conn, materials)
    worker.run_once()
    _mark(conn, "originalkeyword")
    changed = [Segment("p1", "body", "newkeyword", "user")]
    newer = _add(materials, "f2", changed)
    retry = _add(materials, "f2", changed)
    worker.run_once()
    assert newer.paused and retry.paused and retry.material_id == newer.material_id
    assert materials.get(original.material_id).status == "replaced"
    assert not conn.execute("SELECT rowid FROM material_fts").fetchall()

def test_delete_removes_text_and_index(conn, materials, add_material):
    r = add_material(); w = _worker(conn, materials); w.run_once()
    materials.delete(r.material_id); w.run_once()
    assert materials.chunks(r.material_id) == [] and materials.search(["agree"], "work") == []
    assert conn.execute("SELECT count(*) FROM material_fts WHERE material_fts MATCH '\"agree\"'").fetchone()[0] == 0

def _mark(conn, text, rel_path="工作/回复.docx", fp="f1", loc="p1"):
    from megent.db import now_iso
    from megent.materials.store import span_hash
    h, n = span_hash(text)
    conn.execute("INSERT INTO no_relearn (kind, fingerprint, chunk_loc, char_start, char_end, rel_path, text_hash, "
                 "text_len, at) VALUES ('material', ?, ?, 0, ?, ?, ?, ?, ?)", (fp, loc, len(text), rel_path, h, n, now_iso()))

def _marks(conn, fp):
    return conn.execute("SELECT chunk_loc, char_start, char_end FROM no_relearn WHERE fingerprint=? ORDER BY id",
                        (fp,)).fetchall()

def _add(ms, fp, segs, rel_path="工作/回复.docx"):
    return ms.add(rel_path=rel_path, source_no=1, drawer="work", author_class="user", kind="docx", fingerprint=fp,
                  size=1, meta={}, segments=segs)

def test_marks_follow_layout_only_and_moved_paragraphs(conn, materials):
    _add(materials, "f1", [Segment("p1", "body", "审计回复不写 We agree。", "user"), Segment("p2", "body", "附件一", "user")])
    _mark(conn, "审计回复不写 We agree。")
    b = _add(materials, "f2", [Segment("p1", "body", "附件一", "user"),                    # 段落挪了位置、换了空白
                               Segment("p2", "body", "审计回复不写\nWe  agree。", "user")])
    assert not b.paused and materials.get(b.material_id).status == "active"
    text = materials.chunks(b.material_id)[1].text
    ((loc, cs, ce),) = _marks(conn, "f2")
    assert loc == "p2" and text[cs:ce] == "审计回复不写\nWe  agree。"

def test_marks_carried_even_after_old_version_deleted(conn, materials):
    a = _add(materials, "f1", [Segment("p1", "body", "审计回复不写 We agree。", "user")])
    _mark(conn, "审计回复不写 We agree。")
    materials.delete(a.material_id)                                      # 忘掉时连同来源删了
    b = _add(materials, "f2", [Segment("p1", "body", "审计回复不写 We agree。 ", "user")])
    assert _marks(conn, "f2") and not b.paused

def test_unplaceable_mark_pauses_new_version(conn, materials):
    _add(materials, "f1", [Segment("p1", "body", "审计回复不写 We agree。", "user")])
    _mark(conn, "审计回复不写 We agree。")
    b = _add(materials, "f2", [Segment("p1", "body", "回复审计时别说同意。", "user")])     # 改了说法：找不回位置
    assert b.paused and materials.get(b.material_id).status == "paused"
    assert not materials.is_live(b.material_id, materials.chunks(b.material_id)[0].id)

def test_derived_material_inherits_marks_switches_and_pause(conn, materials):
    from megent.db import now_iso
    v1 = _add(materials, "f1", [Segment("p1", "body", "旧说法", "user")], rel_path="工作/回复v1.docx")
    v2 = _add(materials, "f2", [Segment("p1", "body", "审计回复不写 We agree。", "user")], rel_path="工作/回复v2.docx")
    _mark(conn, "审计回复不写 We agree。", rel_path="工作/回复v2.docx", fp="f2")
    conn.execute("INSERT INTO learn_switches (kind, key, at) VALUES ('material', 'f1', ?)", (now_iso(),))
    rev = materials.add(rel_path="工作/回复v2.docx#revisions", source_no=1, drawer="work", author_class="user",
                        kind="revision", fingerprint="r1", size=1, meta={},
                        segments=[Segment("v1->v2:p1", "revision", "改前：旧说法\n改后：审计回复不写 We agree。", "user")],
                        derived_from=[v1.material_id, v2.material_id])
    assert not rev.paused and _marks(conn, "r1")                       # 原始材料的标记迁到了合成材料上
    assert conn.execute("SELECT count(*) FROM learn_switches WHERE key='r1'").fetchone()[0] == 1   # 开关也跟过来
    materials.set_status(v2.material_id, "paused")
    rev2 = materials.add(rel_path="工作/回复v2.docx#revisions", source_no=1, drawer="work", author_class="user",
                         kind="revision", fingerprint="r2", size=1, meta={},
                         segments=[Segment("v1->v2:p1", "revision", "改前：旧说法\n改后：审计回复不写 We agree。另加一句", "user")],
                         derived_from=[v1.material_id, v2.material_id])
    assert rev2.paused                                    # 标记找得到、开关也有，只因为原始材料暂停了，合成的也暂停

def test_material_switch_follows_new_version(conn, materials):
    from megent.db import now_iso
    _add(materials, "f1", [Segment("p1", "body", "旧的", "user")])
    conn.execute("INSERT INTO learn_switches (kind, key, at) VALUES ('material', 'f1', ?)", (now_iso(),))
    _add(materials, "f2", [Segment("p1", "body", "旧的", "user")])
    assert conn.execute("SELECT count(*) FROM learn_switches WHERE kind='material' AND key='f2'").fetchone()[0] == 1
