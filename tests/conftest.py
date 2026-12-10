import os
import pytest
from megent.paths import Paths


@pytest.fixture(autouse=True)
def _no_system_proxy(monkeypatch):
    """测试不跟本机的系统代理走；要测它的用 monkeypatch 再换掉。"""
    import megent.hostrun.profile as prof
    monkeypatch.setattr(prof, "system_proxy", lambda: {})

def pytest_configure(config):
    # macOS 的 unix 套接字路径最多 103 字节。pytest 默认的临时目录太深：
    # /private/var/folders/…/T/pytest-of-<用户>/pytest-N/<测试名前 30 个字>0/run/client.sock，
    # 2026-11-11 在这台开发机上实测 126 字节，起服务时报 "AF_UNIX path too long"（第十七轮审阅）。
    # 让 pytest 把临时目录建在 /tmp 下（PYTEST_DEBUG_TEMPROOT，pytest 文档里的环境变量）：
    # /private/tmp/pytest-of-<用户名>/pytest-N/…/run/client.sock 实测 82 字节；pytest 照旧只留最近 3 次，
    # 不会每跑一次就在 /tmp 留一个没人清的目录（第十八轮审阅）。环境里已经设了的照用。
    os.environ.setdefault("PYTEST_DEBUG_TEMPROOT", "/tmp")


def pytest_collection_modifyitems(config, items):
    import sys
    if sys.platform != "darwin":
        skip = pytest.mark.skip(reason="sandbox-exec 只有 macOS 有")
        for item in items:
            if "hostsandbox" in item.keywords:
                item.add_marker(skip)

@pytest.fixture
def home(tmp_path, monkeypatch) -> Paths:
    monkeypatch.setenv("MEGENT_HOME", str(tmp_path))
    return Paths.from_env()

from megent.db import connect, migrate

@pytest.fixture
def conn(home):
    c = connect(home.db)
    migrate(c)
    yield c
    c.close()

from megent.secrets.redact import Redactor

@pytest.fixture
def redactor():
    return Redactor()

import sys, uuid
from megent.keychain import Keychain

@pytest.fixture
async def keychain():
    if sys.platform != "darwin":
        pytest.skip("macOS keychain only")
    k = Keychain(service=f"MEgent-test-{uuid.uuid4().hex}")
    created = []
    real_set = k.set
    async def tracking_set(name, value):
        created.append(name); await real_set(name, value)
    k.set = tracking_set
    yield k
    for n in created:
        await k.delete(n)
    await k.aclose()

from megent.settings import Settings

@pytest.fixture
def settings(conn):
    return Settings(conn)

from megent.history.store import HistoryStore

@pytest.fixture
def history(conn, redactor):
    return HistoryStore(conn, redactor)

from megent.tasks.store import TaskStore

@pytest.fixture
def tasks(conn):
    return TaskStore(conn)

@pytest.fixture
def new_task(history, tasks):
    def _f(title="x", channel="client"):
        return tasks.create(history.new_session("pending"), title, channel)
    return _f


from megent.memory.store import MemoryStore, Draft, SourceRef, SourceRole, RecordType, RecordStatus
from megent.memory.index import IndexWorker

@pytest.fixture
def memory(conn):
    return MemoryStore(conn)

@pytest.fixture
def index(conn):
    return IndexWorker(conn)

from megent.history.store import EntryKind

@pytest.fixture
def user_src(history):
    """一条你的消息，返回 (entry_id, SourceRef 工厂)。"""
    s = history.new_session("t_src")
    eid = history.append(s, EntryKind.USER_MESSAGE, {"text": "给王总的周报分点列出，不超过一页", "files": []},
                         role="user", channel="client")
    def make(start=0, end=8):
        return SourceRef(kind="entry", role=SourceRole.USER, char_start=start, char_end=end, entry_id=eid)
    return eid, make

@pytest.fixture
def draft_of(user_src):
    def _f(content="给王总的周报分点列出，不超过一页", **kw):
        _, make = user_src
        base = dict(type=RecordType.PREFERENCE, content=content, drawer="work", block="speaking",
                    sub_item="speaking.audience", sources=(make(),), quotes=("给王总的周报分点列出",),
                    terms=("周报", "weekly report"))
        base.update(kw)
        return Draft(**base)
    return _f


from megent.materials.store import MaterialStore, Segment

@pytest.fixture
def materials(conn, redactor):
    return MaterialStore(conn, redactor)

@pytest.fixture
def add_material(materials):
    def _f(text="审计回复不写 We agree", rel_path="工作/审计/回复.docx", drawer="work", author="user", fp="fp1",
           held_out=False, segments=None):
        segs = segments or [Segment(loc="p1", role="body", text=text, author=author)]
        return materials.add(rel_path=rel_path, source_no=1, drawer=drawer,
                             author_class="user" if author == "user" else "other", kind="docx", fingerprint=fp,
                             size=100, meta={}, segments=segs, held_out=held_out)
    return _f


from megent.memory.checks import WriteChecks
from megent.memory.extract import Extractor

@pytest.fixture
def checks(conn, redactor, materials):
    return WriteChecks(conn, redactor, material_path=materials.rel_path, material_live=materials.is_live)

@pytest.fixture
def make_extractor(conn, checks, materials):
    def _f(outputs, place=None):
        from tests.fakes import FakeBg
        bg = FakeBg(outputs)
        mem = MemoryStore(conn, checks=checks)
        return Extractor(conn, mem, materials, bg, checks, names=lambda: ["Alex Chen", "Alex"], place=place), bg, mem
    return _f


@pytest.fixture
def no_agent_listener(monkeypatch):
    """API/command-only fixtures never run agents or exercise their Unix transport."""
    from megent.rpc.server import RpcServer
    async def noop(server):
        pass
    monkeypatch.setattr(RpcServer, 'start', noop)
    monkeypatch.setattr(RpcServer, 'close', noop)
