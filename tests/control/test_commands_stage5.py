# tests/control/test_commands_stage5.py
import json

import httpx
import pytest

from megent.harness.plan import PlanStore
from megent.i18n import command_matches
from megent.net.fetch import SafeFetch
from megent.secrets.redact import Redactor
from megent.settings import Settings
from megent.skills.export import SkillExporter
from megent.skills.hint import SkillHints
from megent.skills.importer import SkillImporter
from megent.skills.store import SkillStore
from tests.fakes import FakeBg


@pytest.fixture(autouse=True)
def command_only_no_listener(monkeypatch):
    """These routing checks never run an agent or use its socket."""
    from megent.rpc.server import RpcServer
    async def noop(self):
        pass
    monkeypatch.setattr(RpcServer, "start", noop)
    monkeypatch.setattr(RpcServer, "close", noop)


def test_command_patterns():
    assert command_matches("skill_export", "把这次的做法总结成技能")
    assert command_matches("skill_export", "总结成技能")
    assert command_matches("skill_export", "turn this into a skill")
    m = command_matches("skill_import", "导入这个技能 https://github.com/acme/skills/tree/main/ppt")
    assert m and m.group("url") == "https://github.com/acme/skills/tree/main/ppt"
    assert command_matches("skill_import", "import skill: https://x.example/a.zip").group("url") == "https://x.example/a.zip"
    assert command_matches("skill_hint_decline", "这类不用总结技能了")
    assert not command_matches("skill_export", "帮我总结一下这份报告")


@pytest.fixture
def skill_cmds(harness2_habits, conn, home, tasks, history):
    h = harness2_habits
    fetch_calls = []

    async def resolve(host, port):
        fetch_calls.append(host)
        return ["140.82.112.10"]
    settings = Settings(conn)
    store = SkillStore(conn, home)
    fetch = SafeFetch(resolver=resolve, transport=httpx.MockTransport(lambda r: httpx.Response(404)))
    h.commands.skill_importer = SkillImporter(conn, home, store, fetch, FakeBg([]), settings)

    async def no_text(path):
        return None
    h.commands.skill_exporter = SkillExporter(conn, home, history, tasks, PlanStore(conn), None, None, None, FakeBg([]),
                                              h.notifier, file_text=no_text, settings=settings, redactor=Redactor(),
                                              store=store, autostart=False)
    h.commands.skill_hints = SkillHints(conn, h.notifier)
    return h, fetch_calls


def last_key(conn):
    body = conn.execute("SELECT body FROM outgoing WHERE kind='text' ORDER BY id DESC LIMIT 1").fetchone()[0]
    return json.loads(body).get("text_key")


async def test_chat_import_only_stages(skill_cmds, conn):
    h, fetch_calls = skill_cmds
    await h.say("导入这个技能 https://github.com/acme/skills/tree/main/ppt")
    rows = conn.execute("SELECT source, status, url FROM skill_imports").fetchall()
    assert rows == [("chat", "url_pending", "https://github.com/acme/skills/tree/main/ppt")]
    assert fetch_calls == [] and last_key(conn) == "skill.import_from_chat"


async def test_export_command_on_unfinished_task(skill_cmds, conn):
    h, _ = skill_cmds
    t = await h.submit("做 PPT")
    await h.say("总结成技能", task_id=t.id)
    assert last_key(conn) == "skill.export_not_done"
