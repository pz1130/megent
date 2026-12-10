from megent.memory.asklist import AskList

def test_add_dedupes_open_by_record_and_origin(conn):
    a = AskList(conn)
    x = a.add(block="deciding", drawer="work", origin="guess", seed="审计回复里不写 We agree 是不是只针对审计",
              record_id="m_1")
    y = a.add(block="deciding", drawer="work", origin="guess", seed="另一种说法", record_id="m_1")
    assert x == y and len(a.open_items()) == 1
    a.set_status(x, "answered")
    z = a.add(block="deciding", drawer="work", origin="guess", seed="再问", record_id="m_1")
    assert z != x

def test_void_for_record(conn):
    a = AskList(conn)
    a.add(block="people", drawer="work", origin="disputed", seed="s", record_id="m_2", related_ids=["m_3"])
    assert a.void_for_record("m_2") == 1 and a.open_items() == []
