import json

import httpx
import pytest

from megent.net.fetch import SafeFetch
from megent.plugins.market import read_market
from megent.skills.importer import SkillImporter
from megent.skills.store import SkillStore
from tests.fakes import FakeBg
from tests.plugins.helpers import LEGAL, make_tree

MARKET = {
    ".claude-plugin/marketplace.json": json.dumps({"name": "m", "plugins": [
        {"name": "commercial-legal", "description": "审合同", "source": "./commercial-legal"},
        {"name": "remote-one", "description": "r", "source": {"source": "github", "repo": "acme/one"}},
        {"name": "npm-one", "description": "n", "source": {"source": "npm", "package": "x"}},
        {"name": "escape", "description": "e", "source": "../outside"},
    ]}),
    **{f"commercial-legal/{k}": v for k, v in LEGAL.items()},
}


def test_read_market(tmp_path):
    entries = {e.name: e for e in read_market(make_tree(tmp_path / "m", MARKET))}
    assert entries["commercial-legal"].source_kind == "local"
    assert (entries["remote-one"].source_kind, entries["remote-one"].source) == ("github", "https://github.com/acme/one")
    assert entries["npm-one"].source_kind == "unsupported"


def test_market_source_escaping_repo_refused(tmp_path):
    (tmp_path / "outside").mkdir()
    entries = {e.name: e for e in read_market(make_tree(tmp_path / "m", MARKET))}
    assert entries["escape"].source_kind == "unsupported"


async def test_pick_local_plugin_from_market(conn, home, settings, tmp_path):
    i = SkillImporter(conn, home, SkillStore(conn, home), SafeFetch(), FakeBg([]), settings)
    mid = i.stage_path(make_tree(tmp_path / "m", MARKET))
    assert i.get_row(mid)["kind"] == "marketplace"
    pid = await i.stage_market_pick(mid, "commercial-legal")
    row = i.get_row(pid)
    assert row["kind"] == "plugin" and row["parent_id"] == mid and row["status"] == "ready"
    with pytest.raises(ValueError):
        await i.stage_market_pick(mid, "npm-one")
