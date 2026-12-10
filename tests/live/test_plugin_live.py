"""本机已装的 commercial-legal 插件走一遍导入确认页。目录不在就跳过。"""
import shutil
from pathlib import Path

import pytest

from megent.connectors.store import ConnectorStore
from megent.net.fetch import SafeFetch
from megent.plugins.importer import PluginImporter
from megent.plugins.store import PluginStore
from megent.skills.importer import SkillImporter
from megent.skills.store import SkillStore
from tests.fakes import FakeBg

CACHE = Path.home() / ".claude/plugins/cache/claude-for-legal/commercial-legal/1.0.2"


class _Probe:
    async def __call__(self, url, fetch, **kw):
        return type("R", (), {"auth": "oauth", "why": None, "functions": [], "meta": None})()


async def test_commercial_legal_report(conn, home, settings, tmp_path):
    if not CACHE.is_dir():
        pytest.skip("跳过：本机没有 commercial-legal 1.0.2")
    src = tmp_path / "commercial-legal"
    shutil.copytree(CACHE, src, symlinks=True)
    skills = SkillStore(conn, home)
    staging = SkillImporter(conn, home, skills, SafeFetch(), FakeBg([]), settings)
    importer = PluginImporter(
        conn, home, staging, PluginStore(conn, home), skills, ConnectorStore(conn),
        None, SafeFetch(), FakeBg([{"intro": "审合同的一套。", "suspicious": []}]), settings,
        probe_fn=_Probe(),
    )
    iid = staging.stage_path(src)
    row = staging.get_row(iid)
    assert row["status"] == "ready" and row["kind"] == "plugin"
    report = await importer.report(iid, "work")
    assert report["status"] == "ready"
    assert len(report["skills"]) == 16
    assert len(report["connectors"]) == 7
    assert {item["from"] for item in report["skills"]} >= {"skill", "agent", "guide"}
    assert {item["orig_name"] for item in report["connectors"]} >= {"Slack", "Google Drive"}
    assert all(item["part"] != "hooks/hooks.json" for item in report["skipped"])
