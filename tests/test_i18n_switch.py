# tests/test_i18n_switch.py
import json
from datetime import date
from pathlib import Path
import pytest
import megent.i18n as i18n

@pytest.fixture
def pseudo(tmp_path, monkeypatch):
    """加一份伪语言 qps-ploc：每句都包上 ⟦⟧，占位符原样保留；命令词和格式照抄中文。"""
    root = Path(i18n._root())
    for f in root.iterdir():
        if f.name.endswith(".json"):
            (tmp_path / f.name).write_bytes(f.read_bytes())
    zh = json.loads((tmp_path / "zh-Hans.json").read_text(encoding="utf-8"))
    ps = {k: (v if k.startswith(("cmd.", "format.")) else f"⟦{v}⟧") for k, v in zh.items()}
    ps["cmd.lang_names"] = "伪语言|pseudo"
    (tmp_path / "qps-ploc.json").write_text(json.dumps(ps, ensure_ascii=False), encoding="utf-8")
    monkeypatch.setattr(i18n, "_root", lambda: tmp_path)
    i18n._load.cache_clear()
    yield
    i18n._load.cache_clear()
    i18n.set_default_lang("zh-Hans")

def test_languages_discovered_from_files(pseudo):
    assert i18n.available_langs()[0] == "zh-Hans" and "qps-ploc" in i18n.available_langs()
    assert i18n.lang_by_name("pseudo") == "qps-ploc"

def test_pseudo_language_reaches_every_fixed_text(pseudo):
    from megent.outbox import render_text
    i18n.set_default_lang("qps-ploc")
    keys = ["copyme.started", "copyme.summary_header", "memory.forgot", "import.inventory_ready", "import.state.full",
            "profile.title", "profile.chapter", "exam.blind_prompt", "drawer.assumed", "task.status.done",
            "health.ok", "card.resolved_in.client", "map.deciding", "sub.speaking.never"]
    params = {"n": 1, "count": 1, "sources": 1, "files": 1, "cost": "x", "done": 1, "total": 2, "block": "b",
              "context": "c", "a": "a", "b": "b", "drawer": "d"}
    for k in keys:
        assert "⟦" in render_text({"text_key": k, "params": params}), k

def test_dates_and_numbers_by_language(pseudo):
    d = date(2026, 11, 3)
    assert i18n.fmt_date(d, "zh-Hans") == "2026年11月3日" and i18n.fmt_date(d, "en") == "Nov 3, 2026"
    assert i18n.fmt_number(1234567.891, "en", decimals=2) == "1,234,567.89"

def test_memory_contents_stay_in_original_language(pseudo, memory, draft_of, conn):
    from megent.history.search import HistorySearch
    from megent.memory.index import IndexWorker
    from megent.memory.recall import Recall, Scope
    memory.create("r1", draft_of(content="审计回复不写 We agree"))
    IndexWorker(conn).run_once()
    i18n.set_default_lang("en")
    out = Recall(conn, memory, HistorySearch(conn), None, None).search_memory(Scope(None, "work"), ["审计"])
    assert "审计回复不写 We agree" in out

def test_switch_command_names_any_language(pseudo):
    assert i18n.lang_by_name("英文") == "en" and i18n.lang_by_name("Chinese") == "zh-Hans"
    assert i18n.lang_by_name("火星文") is None
