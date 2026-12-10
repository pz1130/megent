import pytest
from megent.search.fts import FtsTable
from megent.search.tokenize import build_match

@pytest.fixture
def table(conn):
    conn.execute("CREATE VIRTUAL TABLE t_fts USING fts5(body, terms, content='', contentless_delete=1, "
                 "detail=full, tokenize='porter unicode61')")
    conn.execute("INSERT INTO t_fts(t_fts, rank) VALUES ('secure-delete', 1)")
    return FtsTable(conn, "t_fts", ("body", "terms"))

def test_two_char_words_found(table):
    table.upsert(1, "周报须在周五前交给王总", "")
    assert [r for r, _ in table.search(build_match(["周报"]), 10)] == [1]
    assert [r for r, _ in table.search(build_match(["王总"]), 10)] == [1]
    assert table.search(build_match(["周三"]), 10) == []

def test_english_stems_and_mixed(table):
    table.upsert(1, "Send weekly reports to 王总", "")
    table.upsert(2, "审计回复不写 We agree", "")
    assert [r for r, _ in table.search(build_match(["report"]), 10)] == [1]
    assert [r for r, _ in table.search(build_match(["agreed"]), 10)] == [2]     # porter：agreed → agre
    assert [r for r, _ in table.search(build_match(["审计 agree"]), 10)] == [2]

def test_terms_weighted_higher(table):
    table.upsert(1, "周报分点列出 周报", "")
    table.upsert(2, "分点列出", "周报")
    hits = table.search(build_match(["周报"]), 10, weights=(1.0, 5.0))
    assert hits[0][0] == 2

def test_upsert_replaces_and_delete_leaves_no_residue(table, conn):
    table.upsert(1, "周报", "")
    table.upsert(1, "月报", "")
    assert table.search(build_match(["周报"]), 10) == []
    table.delete(1)
    assert conn.execute("SELECT count(*) FROM t_fts WHERE t_fts MATCH '\"月报\"'").fetchone()[0] == 0

def test_clear(table):
    table.upsert(1, "周报", ""); table.upsert(2, "月报", "")
    table.clear()
    assert table.search(build_match(["周报 月报"]), 10) == []
