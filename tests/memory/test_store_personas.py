import pytest

from megent.memory.store import RecordStatus


def test_find_defaults_to_me_and_filters(memory, draft_of):
    me = memory.create("r1", draft_of(content="周报分点列")).record_id
    wang = memory.create("r2", draft_of(content="周报写成段落", persona_id="pe_0000000a")).record_id
    assert [r.id for r in memory.find(drawers=["work"])] == [me]
    assert [r.id for r in memory.find(drawers=["work"], personas=["pe_0000000a"])] == [wang]
    assert {r.id for r in memory.find(drawers=["work"], personas=["pe_me", "pe_0000000a"])} == {me, wang}
    assert memory.find(drawers=["work"], personas=[]) == []
    assert {r.id for r in memory.scan_contains("周报", ["work"], [RecordStatus.ACTIVE])} == {me}
    assert {
        r.id
        for r in memory.scan_contains(
            "周报", ["work"], [RecordStatus.ACTIVE], personas=["pe_0000000a"]
        )
    } == {wang}
    assert memory.scan_contains("周报", ["work"], [RecordStatus.ACTIVE], personas=[]) == []


def test_new_version_keeps_persona_and_cannot_be_changed(memory, draft_of):
    rid = memory.create("r1", draft_of(persona_id="pe_0000000a")).record_id
    res = memory.update("r2", rid, 1, {"content": "改过的"})
    assert memory.get(res.record_id).persona_id == "pe_0000000a"
    with pytest.raises(ValueError):
        memory.update("r3", rid, 2, {"persona_id": "pe_me"})
