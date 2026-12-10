# tests/test_profile.py
import json
import pytest
from megent.cards import CardService
from megent.distill.draft import DraftWriter
from megent.memory.sketch import Sketch
from megent.memory.store import RecordStatus
from megent.outbox import Notifier
from megent.profile import ProfileService
from tests.fakes import FakeBg

@pytest.fixture
def ps(conn, home, memory, materials, redactor):
    bg = FakeBg()
    async def push(m, p): pass
    n = Notifier(conn, lambda: [], push, redactor=redactor)
    dw = DraftWriter(conn, home, memory, materials, Sketch(conn, memory, bg), bg, n, CardService(conn, n, push))
    return ProfileService(conn, memory, dw, bg, n), bg

async def test_export_sends_file(ps, memory, draft_of, conn):
    p, bg = ps
    memory.create("r1", draft_of())
    bg.outputs.append({"conclusion": "", "record_ids": []})
    oid = await p.export()
    kind, body = conn.execute("SELECT kind, body FROM outgoing WHERE id=?", (oid,)).fetchone()
    assert kind == "file" and json.loads(body)["name"] == "我的档案.docx"

async def test_overview_work_uses_bank_records_only(ps, memory, draft_of, conn):
    p, bg = ps
    memory.create("r1", draft_of(content="负责 ServiceNow 权限申请系统", drawer="work", block="projects"))
    memory.create("r2", draft_of(content="周末带孩子去科技馆", drawer="personal", block="life"))
    memory.create("r3", draft_of(content="在读 EMBA", drawer="work", block="identity", status=RecordStatus.GUESS))
    bg.outputs.append("你在咨询公司负责……")
    await p.overview("你对我的工作了解多少")
    user = bg.calls[0]["user"]
    assert "ServiceNow" in user and "科技馆" not in user and "在读 EMBA（猜的）" in user
    assert json.loads(conn.execute("SELECT body FROM outgoing ORDER BY id DESC").fetchone()[0])["text"] == "你在咨询公司负责……"
