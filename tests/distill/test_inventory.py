# tests/distill/test_inventory.py
import os
import pytest
from megent.distill.inventory import (Inventory, Selection, estimate_files, resolve_path, scan, selected_files)

def mk(root, rel, size=10):
    p = root / rel; p.parent.mkdir(parents=True, exist_ok=True); p.write_bytes(b"x" * size); return p

@pytest.fixture
def tree(tmp_path):
    imp, home = tmp_path / "import", tmp_path / "home"
    mk(imp, "Acme工作/审计回复.docx"); mk(imp, "Acme工作/Keys/secret.txt"); mk(imp, "Acme工作/图标.png")
    mk(imp, "个人/日记.md"); mk(imp, "个人/工资条.pdf"); mk(imp, "体检报告/2025.pdf")
    mk(imp, "proj/package.json"); mk(imp, "proj/src/a.ts"); mk(imp, "proj/README.md"); mk(imp, "proj/docs/x.md")
    mk(imp, "proj/notes.md"); mk(imp, "proj/node_modules/lib/README.md"); mk(imp, ".DS_Store"); mk(imp, "散件.txt")
    mk(home, ".claude/projects/p1/memory/pref.md")
    mk(home, "Downloads/chatgpt-export.md"); mk(home, "Downloads/random.md")
    return imp, home

def names(inv):
    return {s.name: s for s in inv.sources}

def all_paths(inv):
    return [f[0] for s in inv.sources for f in s.files]

def test_keys_folder_never_listed(tree):
    inv = scan(*tree, work_words=["审计", "采购", "合规", "Acme"])
    assert not any("Keys" in p or "secret" in p for p in all_paths(inv))
    assert inv.excluded["keys"] == 1

def test_code_project_only_readme_and_docs(tree):
    inv = scan(*tree, work_words=["审计", "采购", "合规", "Acme"])
    assert sorted(f[0] for f in names(inv)["proj"].files) == ["proj/README.md", "proj/docs/x.md"]
    assert inv.excluded["deps"] == 1 and inv.excluded["code"] >= 2

def test_health_finance_default_unselected(tree):
    s = names(scan(*tree, work_words=["审计", "采购", "合规", "Acme"]))
    assert s["体检报告"].default_selected is False and s["体检报告"].unselected_reason == "health"
    flagged = [x for x in s.values() if x.kind == "flagged"][0]
    assert [f[0] for f in flagged.files] == ["个人/工资条.pdf"] and flagged.unselected_reason == "finance"
    assert [f[0] for f in s["个人"].files] == ["个人/日记.md"]

def test_bank_folder_default_drawer_and_root_files(tree):
    s = names(scan(*tree, work_words=["审计", "采购", "合规", "Acme"]))
    assert s["Acme工作"].default_drawer == "work" and s["个人"].default_drawer == "personal"
    root = [x for x in s.values() if x.kind == "root_files"][0]
    assert [f[0] for f in root.files] == ["散件.txt"]

def test_optional_sources_listed_unselected(tree):
    s = scan(*tree, work_words=["审计", "采购", "合规", "Acme"]).sources
    ai = [x for x in s if x.kind == "ai_memory"][0]
    dl = [x for x in s if x.kind == "downloads"][0]
    assert ai.files[0][0] == "@ai_memory/p1/pref.md" and not ai.default_selected and ai.unselected_reason == "optional"
    assert [f[0] for f in dl.files] == ["@downloads/chatgpt-export.md"]
    assert resolve_path(*tree, "@ai_memory/p1/pref.md") == tree[1] / ".claude/projects/p1/memory/pref.md"

def test_only_names_not_opened(tree):
    imp, home = tree
    for p in imp.rglob("*"):
        if p.is_file():
            os.chmod(p, 0)
    try:
        scan(imp, home)                                   # 打不开也没关系：只看名字和大小
    finally:
        for p in imp.rglob("*"):
            if p.is_file():
                os.chmod(p, 0o600)

def test_estimate_tokens_and_cost(settings):
    settings.set("models.providers", [{"id": "anthropic", "kind": "anthropic", "context_size": 200000}])
    settings.set("models.slots", {"work": {"provider": "anthropic", "model": "w"}, "background": None, "screen": None})
    e = estimate_files([("md", 30_000)], settings)
    assert e.input_tokens == 10_500 + 2 * 1500 and e.output_tokens == int(10_500 * 0.15) + 2 * 300
    assert e.cost is None
    settings.set("models.prices", {"anthropic": {"input_per_mtok": 3, "output_per_mtok": 15, "currency": "USD"}})
    e = estimate_files([("md", 30_000)], settings)
    assert e.currency == "USD" and round(e.cost, 4) == round(13_500 / 1e6 * 3 + 2_175 / 1e6 * 15, 4)

def test_selection_roundtrip_and_selected_files(tree):
    inv = scan(*tree, work_words=["审计", "采购", "合规", "Acme"])
    no = names(inv)["Acme工作"].no
    sel = Selection(selected=[no], mine=[no], drawers={no: "work"}, names=["Alex Chen", "Alex", "江"],
                    extra_excludes=[])
    assert Selection.from_json(sel.to_json()) == sel
    assert Inventory.from_json(inv.to_json()).sources[0].no == inv.sources[0].no
    rows = selected_files(inv, sel)
    assert rows == [(no, "Acme工作/审计回复.docx", "docx", 10, "work", True)]
    sel2 = Selection(selected=[no], mine=[], drawers={}, names=[], extra_excludes=["Acme工作/审计回复.docx"])
    assert selected_files(inv, sel2) == []


def test_folder_drawer_uses_given_work_words(tmp_path):
    for name in ("Acme 项目", "旅行", "Bank"):
        (tmp_path / name).mkdir()
        (tmp_path / name / "a.docx").write_bytes(b"x")
    inv = scan(tmp_path, tmp_path, work_words=["acme"])
    assert {f.name: f.default_drawer for f in inv.sources} == {"Acme 项目": "work", "旅行": "personal", "Bank": "personal"}


# ---------- 导入页自己加的文件夹 ----------

from megent.distill.inventory import PICKED_PREFIX, display_path, normalize_excludes, picked_id


@pytest.fixture
def picked(tmp_path):
    """一个导入目录外的文件夹：几份文档、一个健康类文件、一个代码项目。"""
    root = tmp_path / "elsewhere" / "Acme资料"
    mk(root, "周报/第1周.docx"); mk(root, "总结.md"); mk(root, "工资条.pdf"); mk(root, "图.png")
    mk(root, "Keys/k.txt"); mk(root, ".hidden.md")
    return root


def test_picked_folder_is_one_selected_source(tree, picked):
    imp, home = tree
    inv = scan(imp, home, work_words=["Acme"], picked=[str(picked)])
    pid = picked_id(str(picked))
    src = [s for s in inv.sources if s.kind == "picked"]
    assert len(src) == 1 and src[0].name == str(picked) and src[0].default_selected
    assert src[0].default_drawer == "work"
    assert sorted(f[0] for f in src[0].files) == [f"{PICKED_PREFIX}{pid}/周报/第1周.docx", f"{PICKED_PREFIX}{pid}/总结.md"]
    flagged = [s for s in inv.sources if s.kind == "flagged"][0]
    assert f"{PICKED_PREFIX}{pid}/工资条.pdf" in [f[0] for f in flagged.files]
    assert inv.roots == {pid: str(picked)}
    assert [(f.path, f.problem, f.file_count) for f in inv.folders] == [(str(picked), None, 2)]
    assert resolve_path(imp, home, f"{PICKED_PREFIX}{pid}/周报/第1周.docx", inv.roots) == picked / "周报/第1周.docx"


def test_picked_roots_survive_json_roundtrip(tree, picked):
    imp, home = tree
    inv = scan(imp, home, picked=[str(picked)])
    j = inv.to_json()
    assert j["folders"] == [{"path": str(picked), "problem": None, "file_count": 2}]
    assert Inventory.from_json(j).roots == inv.roots
    old = dict(j); old["_full"] = {k: v for k, v in j["_full"].items() if k != "roots"}
    assert Inventory.from_json(old).roots == {}          # 以前存的清单没有 roots


def test_picked_folder_problems_listed_without_source(tree, tmp_path):
    imp, home = tree
    f = tmp_path / "a-file.md"; f.write_text("x")
    inv = scan(imp, home, picked=[str(tmp_path / "gone"), str(f), "relative/dir"])
    assert [(x.problem, x.file_count) for x in inv.folders] == [("missing", 0), ("not_dir", 0), ("missing", 0)]
    assert not [s for s in inv.sources if s.kind == "picked"] and inv.roots == {}


def test_picked_project_folder_reads_only_docs(tree, tmp_path):
    imp, home = tree
    proj = tmp_path / "code" / "app"
    mk(proj, "pyproject.toml"); mk(proj, "README.md"); mk(proj, "src/x.py"); mk(proj, "docs/guide.md")
    inv = scan(imp, home, picked=[str(proj)])
    src = [s for s in inv.sources if s.kind == "picked"][0]
    pid = picked_id(str(proj))
    assert src.part_key == "import.part.code"
    assert sorted(f[0] for f in src.files) == [f"{PICKED_PREFIX}{pid}/README.md", f"{PICKED_PREFIX}{pid}/docs/guide.md"]


def test_resolve_picked_rejects_unknown_and_escape(tree, picked):
    imp, home = tree
    pid = picked_id(str(picked))
    for rel in (f"{PICKED_PREFIX}nope/a.md", f"{PICKED_PREFIX}{pid}/../x.md", f"{PICKED_PREFIX}{pid}"):
        with pytest.raises(ValueError):
            resolve_path(imp, home, rel, {pid: str(picked)})
    with pytest.raises(ValueError):
        resolve_path(imp, home, f"{PICKED_PREFIX}{pid}/总结.md")      # 没给 roots


def test_display_and_normalize_excludes(tmp_path):
    home = tmp_path / "home"
    imp = tmp_path / "mg" / "import"
    root = str(home / "Documents" / "资料")
    roots = {"abc": root}
    assert display_path("@picked/abc/周报/a.docx", roots, home) == "~/Documents/资料/周报/a.docx"
    assert display_path("个人/日记.md", roots, home) == "个人/日记.md"
    got = normalize_excludes(["~/Documents/资料/私人", root, str(imp / "个人"), "个人/旧", "~/别处", "~other/x"],
                             roots, imp, home)
    assert got == ["@picked/abc/私人", "@picked/abc", "个人", "个人/旧", "~/别处", "~other/x"]


def test_excluding_picked_subfolder_drops_its_files(tree, picked):
    imp, home = tree
    inv = scan(imp, home, picked=[str(picked)])
    src = [s for s in inv.sources if s.kind == "picked"][0]
    ex = normalize_excludes([str(picked / "周报")], inv.roots, imp, home)
    rows = selected_files(inv, Selection(selected=[src.no], mine=[], drawers={}, names=[], extra_excludes=ex))
    assert [r[1].rsplit("/", 1)[-1] for r in rows] == ["总结.md"]
