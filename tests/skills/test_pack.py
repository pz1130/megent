import os
import stat
import zipfile

import pytest

from megent.connectors.host import tree_sha256
from megent.skills.fingerprint import skill_tree_sha256
from megent.skills.pack import PackError, check_meta, find_packs, safe_unzip, split_frontmatter

SKILL = "---\nname: ppt-maker\ndescription: Make slides in Alex's style. Use for decks.\n---\n# 步骤\n1. 列大纲\n"


def make_pack(base, name="ppt-maker", body=SKILL, extra=None):
    d = base / name
    (d / "scripts").mkdir(parents=True)
    (d / "SKILL.md").write_text(body)
    (d / "scripts" / "build.py").write_text("print(1)")
    for rel, text in (extra or {}).items():
        (d / rel).parent.mkdir(parents=True, exist_ok=True)
        (d / rel).write_text(text)
    return d


def test_frontmatter_and_meta():
    meta, body = split_frontmatter(SKILL)
    assert check_meta(meta) == ("ppt-maker", "Make slides in Alex's style. Use for decks.") and body.startswith("# 步骤")
    with pytest.raises(PackError):
        split_frontmatter("# no header")


@pytest.mark.parametrize("name", ["PPT Maker", "ppt_maker", "a" * 65, "-x", ""])
def test_bad_name_refused_with_reason(name):
    with pytest.raises(PackError) as e:
        check_meta({"name": name, "description": "d"})
    assert "不合规" in str(e.value) or "名字" in str(e.value)


def test_find_packs_reports_scripts(tmp_path):
    make_pack(tmp_path)
    [p] = find_packs(tmp_path)
    assert p.name == "ppt-maker" and p.files == ["SKILL.md", "scripts/build.py"]
    assert p.has_scripts and p.script_langs == ["Python"]


def test_multiple_skills_listed_separately(tmp_path):
    make_pack(tmp_path, "a-skill", SKILL.replace("ppt-maker", "a-skill"))
    make_pack(tmp_path, "b-skill", SKILL.replace("ppt-maker", "b-skill"))
    assert sorted(p.name for p in find_packs(tmp_path)) == ["a-skill", "b-skill"]


def test_symlink_refused(tmp_path):
    d = make_pack(tmp_path)
    os.symlink("/etc/passwd", d / "link")
    with pytest.raises(PackError):
        find_packs(tmp_path)


def test_unzip_skips_macos_junk_and_finds_nested_skill(tmp_path):
    z = tmp_path / "repo.zip"
    with zipfile.ZipFile(z, "w") as zf:
        zf.writestr("repo-main/README.md", "readme")
        zf.writestr("repo-main/skills/ppt-maker/SKILL.md", SKILL)
        zf.writestr("repo-main/skills/ppt-maker/.DS_Store", "junk")
        zf.writestr("__MACOSX/repo-main/._README.md", "junk")
    out = tmp_path / "out"
    safe_unzip(z, out)
    assert (out / "skills" / "ppt-maker" / "SKILL.md").is_file() and not (out / "__MACOSX").exists()
    [p] = find_packs(out)
    assert p.files == ["SKILL.md"]


@pytest.mark.parametrize("bad", ["../evil.txt", "/abs.txt", "a/../../b.txt"])
def test_unzip_refuses_escapes(tmp_path, bad):
    z = tmp_path / "bad.zip"
    with zipfile.ZipFile(z, "w") as zf:
        zf.writestr(bad, "x")
    with pytest.raises(PackError):
        safe_unzip(z, tmp_path / "out")


def test_unzip_refuses_symlink_entry(tmp_path):
    z = tmp_path / "ln.zip"
    info = zipfile.ZipInfo("s/link")
    info.external_attr = (stat.S_IFLNK | 0o777) << 16
    with zipfile.ZipFile(z, "w") as zf:
        zf.writestr(info, "/etc/passwd")
    with pytest.raises(PackError):
        safe_unzip(z, tmp_path / "out")


def test_unzip_limits(tmp_path):
    z = tmp_path / "many.zip"
    with zipfile.ZipFile(z, "w") as zf:
        for i in range(201):
            zf.writestr(f"s/f{i}.txt", "x")
    with pytest.raises(PackError):
        safe_unzip(z, tmp_path / "out")
    big = tmp_path / "big.zip"
    with zipfile.ZipFile(big, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("s/big.bin", b"\0" * 10_000_001)
    with pytest.raises(PackError):
        safe_unzip(big, tmp_path / "out2")


def test_fingerprint_covers_home_tmp_sandbox(tmp_path):
    d = make_pack(tmp_path, extra={"home/template.txt": "v1", "tmp/x": "1", "sandbox.sb": "s"})
    before, conn_before = skill_tree_sha256(d), tree_sha256(d)
    (d / "home" / "template.txt").write_text("v2")
    assert skill_tree_sha256(d) != before
    assert tree_sha256(d) == conn_before
