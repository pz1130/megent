import httpx
import pytest

from megent.net.fetch import SafeFetch
from megent.plugins.reader import detect_kind
from megent.skills.importer import SkillImporter
from megent.skills.store import SkillStore
from tests.fakes import FakeBg
from tests.plugins.helpers import LEGAL, SKILL, make_tree, zip_bytes


def test_detect_kind(tmp_path):
    assert detect_kind(make_tree(tmp_path / "a", LEGAL)) == "plugin"
    assert detect_kind(make_tree(tmp_path / "b", {"skills/x/SKILL.md": SKILL.format(name="x", desc="d")})) == "plugin"
    assert detect_kind(make_tree(tmp_path / "c", {".mcp.json": "{}"})) == "plugin"
    assert detect_kind(make_tree(tmp_path / "d", {"x/SKILL.md": SKILL.format(name="x", desc="d")})) == "skills"
    assert detect_kind(make_tree(tmp_path / "e", {".claude-plugin/marketplace.json": "{}"})) == "marketplace"


@pytest.fixture
def importer(conn, home, settings):
    served = {}

    def handler(req):
        return httpx.Response(200, content=served["zip"])

    async def resolve(host, port):
        return ["140.82.112.10"]

    i = SkillImporter(conn, home, SkillStore(conn, home),
                      SafeFetch(resolver=resolve, transport=httpx.MockTransport(handler)), FakeBg([]), settings)
    return i, served


def test_folder_plugin_is_staged_as_plugin(importer, tmp_path):
    i, _ = importer
    iid = i.stage_path(make_tree(tmp_path / "legal", LEGAL))
    row = i.get_row(iid)
    assert row["status"] == "ready" and row["kind"] == "plugin"


async def test_url_plugin_over_skill_limit_but_under_plugin_limit(importer, monkeypatch):
    i, served = importer
    monkeypatch.setattr("megent.harness.limits.SKILL_MAX_FILES", 3)
    many = {f"r-main/skills/s{n}/SKILL.md": SKILL.format(name=f"s{n}", desc="d") for n in range(5)}
    served["zip"] = zip_bytes({"r-main/.claude-plugin/plugin.json": "{\"name\": \"r\"}", **many})
    iid = await i.stage_url("https://github.com/acme/r")
    assert i.get_row(iid)["kind"] == "plugin" and i.get_row(iid)["status"] == "ready"


async def test_skill_report_refuses_plugin(importer, tmp_path):
    i, _ = importer
    iid = i.stage_path(make_tree(tmp_path / "legal", LEGAL))
    with pytest.raises(ValueError):
        await i.report(iid, "work")


def test_plain_skill_still_checked_with_skill_limits(importer, tmp_path, monkeypatch):
    i, _ = importer
    monkeypatch.setattr("megent.skills.pack.SKILL_MAX_FILES", 1)
    iid = i.stage_path(make_tree(tmp_path / "s", {"x/SKILL.md": SKILL.format(name="x", desc="d"), "x/a.txt": "a"}))
    assert i.get_row(iid)["status"] == "failed"


def test_chat_regex_matches_plugin_words():
    import json
    import re
    from pathlib import Path
    import megent.i18n as pkg
    zh = json.loads((Path(pkg.__file__).parent / "zh-Hans.json").read_text())["cmd.skill_import"]
    for text in ("装插件 https://github.com/a/b", "导入这个插件：https://github.com/a/b", "导入技能 https://x/y.zip"):
        assert re.search(zh, text).group("url").startswith("https://")
