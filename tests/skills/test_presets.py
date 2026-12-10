import json
import os
import shutil
from pathlib import Path

import pytest

from megent.db import transaction
from megent.drawers import Drawer
from megent.hostrun.profile import task_spec
from megent.outbox import Notifier
from megent.prompts import builtin
from megent.skills import doctools as dt
from megent.skills.fingerprint import skill_tree_sha256
from megent.skills.pack import find_packs
from megent.skills.presets import PRESET_NAMES, PRESETS_DIR, sync_presets
from megent.skills.store import SkillStore
from megent.skills.tools import SkillTools
from megent.tasks.store import TaskState as S
from tests.skills.test_pack import make_pack


def _presets(store):
    return sorted((s["drawer"], s["name"]) for s in store.list() if s["origin"] == "builtin")


def test_bundled_presets_are_valid_packs_with_license():
    for name in PRESET_NAMES:
        [info] = find_packs(PRESETS_DIR / name)
        assert info.name == name and info.has_scripts
        assert "Apache License" in (PRESETS_DIR / name / "LICENSE.txt").read_text()


def test_sync_installs_one_shared_copy_once(conn, home):
    store = SkillStore(conn, home)
    done = sync_presets(conn, home, store)
    assert sorted(done["added"]) == sorted(PRESET_NAMES) and done["refreshed"] == []
    assert _presets(store) == [("both", n) for n in sorted(PRESET_NAMES)]
    row = store.by_name("both", "docx")
    assert row["enabled"] and row["from_others"] == 0 and row["tree_sha256"] == skill_tree_sha256(store.dir_of(row["id"]))
    assert not list(store.dir_of(row["id"]).rglob("__pycache__"))
    assert sync_presets(conn, home, store) == {"added": [], "refreshed": [], "folded": [], "kept_user": []}
    for drawer in ("work", "personal"):
        found, _ = store.find(drawer, "Word", 1)
        assert "docx" in [s["name"] for s in found]
        assert store.for_task(drawer, "docx")["id"] == row["id"]


def test_old_per_drawer_copies_fold_into_one(conn, home, tmp_path):
    store = SkillStore(conn, home)
    [info] = find_packs(PRESETS_DIR / "pdf")
    with transaction(conn):
        work = store.add_in_txn(info, drawer="work", origin="builtin", origin_url=None, from_others=False)
        personal = store.add_in_txn(info, drawer="personal", origin="builtin", origin_url=None, from_others=False)
        store.set_enabled_in_txn(work, False)
    done = sync_presets(conn, home, store)
    assert done["folded"] == ["pdf"] and "pdf" not in done["added"]
    shared = store.by_name("both", "pdf")
    assert shared["id"] == work and shared["own_enabled"] == 0          # 保留原来工作那份的开关
    assert store.get(personal) is None and not store.dir_of(personal).exists()
    assert _presets(store) == [("both", n) for n in sorted(PRESET_NAMES)]


def test_new_version_refreshes_in_place_and_keeps_user_off(conn, home):
    store = SkillStore(conn, home)
    sync_presets(conn, home, store)
    row = store.by_name("both", "pdf")
    with transaction(conn):
        store.set_enabled_in_txn(row["id"], False)
    conn.execute("UPDATE skills SET tree_sha256='old', body='old' WHERE id=?", (row["id"],))
    done = sync_presets(conn, home, store)
    assert done["refreshed"] == ["pdf"]
    again = store.by_name("both", "pdf")
    assert again["id"] == row["id"] and again["seq"] == row["seq"]
    assert again["own_enabled"] == 0 and again["disabled_reason"] == "user"
    assert again["tree_sha256"] == skill_tree_sha256(store.dir_of(row["id"])) and again["body"] != "old"
    found, _ = store.find("work", "pdfplumber", 1)
    assert found == []                                   # 关掉的不出现在查找里，但全文索引照常重建
    with transaction(conn):
        store.set_enabled_in_txn(row["id"], True)
    found, _ = store.find("work", "pdfplumber", 1)
    assert [s["name"] for s in found] == ["pdf"]


def test_tampered_preset_is_restored_and_turned_back_on(conn, home):
    store = SkillStore(conn, home)
    sync_presets(conn, home, store)
    row = store.by_name("both", "xlsx")
    skill_md = store.dir_of(row["id"]) / "SKILL.md"
    os.chmod(skill_md.parent, 0o755)
    os.chmod(skill_md, 0o644)
    skill_md.write_text("changed")
    with transaction(conn):
        store.set_enabled_in_txn(row["id"], False, "tampered")
    assert sync_presets(conn, home, store)["refreshed"] == ["xlsx"]
    again = store.by_name("both", "xlsx")
    assert again["enabled"] and again["disabled_reason"] is None
    assert skill_md.read_text().startswith("---\nname: xlsx")


def _add(conn, store, tmp_path, name, drawer, desc="我自己的做法"):
    d = make_pack(tmp_path / f"{drawer}-{name}", name, f"---\nname: {name}\ndescription: {desc}\n---\n# 步骤\n")
    [info] = find_packs(d.parent)
    with transaction(conn):
        return store.add_in_txn(info, drawer=drawer, origin="file", origin_url=None, from_others=True)


def test_a_drawers_own_pack_wins_over_the_shared_one(conn, home, tmp_path):
    store = SkillStore(conn, home)
    sync_presets(conn, home, store)
    mine = _add(conn, store, tmp_path, "pdf", "work")
    assert store.for_task("work", "pdf")["id"] == mine
    assert store.for_task("personal", "pdf")["origin"] == "builtin"
    assert [s["id"] for s in store.enabled("work") if s["name"] == "pdf"] == [mine]
    found, total = store.find("work", "", 1)
    assert [s["name"] for s in found].count("pdf") == 1 and total == 4
    with transaction(conn):
        store.set_enabled_in_txn(mine, False)
    assert "pdf" not in [s["name"] for s in store.enabled("work")]      # 自己那份关了也不退回共用的
    assert store.for_task("work", "pdf")["id"] == mine


def test_shared_user_pack_seen_in_both_drawers_but_not_the_other_drawers_own(conn, home, tmp_path):
    store = SkillStore(conn, home)
    _add(conn, store, tmp_path, "ppt-maker", "both")
    _add(conn, store, tmp_path, "diary", "personal")
    assert [s["name"] for s in store.enabled("work")] == ["ppt-maker"]
    assert sorted(s["name"] for s in store.enabled("personal")) == ["diary", "ppt-maker"]
    assert store.for_task("work", "diary") is None


def test_users_shared_pack_with_preset_name_wins(conn, home, tmp_path):
    store = SkillStore(conn, home)
    mine = _add(conn, store, tmp_path, "pdf", "both")
    done = sync_presets(conn, home, store)
    assert done["kept_user"] == ["pdf"] and store.by_name("both", "pdf")["id"] == mine


@pytest.fixture
def skill_env(conn, home, tasks, history):
    async def push(kind, data):
        pass

    store = SkillStore(conn, home)
    raw = SkillTools(conn, home, store, tasks, Notifier(conn, lambda: [], push))
    t = tasks.create(history.new_session("x"), "做 PPT", "client", drawer=Drawer.WORK, prompt_version="stage5-1")
    tasks.transition(t.id, S.RUNNING, "s")
    return raw, store, t, tasks.issue_lease(t.id), tasks.config(t.id)


def test_catalog_lists_presets_first_and_says_to_use_them(conn, home, tmp_path, skill_env):
    raw, store, *_ = skill_env
    sync_presets(conn, home, store)
    d = make_pack(tmp_path / "x", "ppt-maker", "---\nname: ppt-maker\ndescription: 做 PPT\n---\n# 步骤\n")
    [info] = find_packs(d.parent)
    with transaction(conn):
        store.add_in_txn(info, drawer="work", origin="file", origin_url=None, from_others=True)
    lines = raw.catalog_text("work", None).splitlines()
    assert lines[0] == builtin.HEAD_SKILLS
    assert sorted(line.split("：")[0] for line in lines[1:5]) == ["- docx", "- pdf", "- pptx", "- xlsx"]
    assert lines[5].startswith("- ppt-maker")
    assert "默认先用 SkillRead 读同名的预置技能包" in lines[6]
    assert builtin.NOTE_DOCTOOLS_PENDING not in lines

    raw.doctools_ready = lambda: False
    assert raw.catalog_text("work", None).splitlines()[-1] == builtin.NOTE_DOCTOOLS_PENDING
    raw.doctools_ready = lambda: True
    assert builtin.NOTE_DOCTOOLS_PENDING not in raw.catalog_text("work", None)


def test_catalog_has_no_preset_note_when_presets_are_off(conn, home, skill_env):
    raw, store, *_ = skill_env
    sync_presets(conn, home, store)
    with transaction(conn):
        for s in store.list("both"):
            store.set_enabled_in_txn(s["id"], False)
    assert raw.catalog_text("work", None) == ""


async def test_preset_read_label_is_not_marked_as_others_material(conn, home, skill_env):
    raw, store, t, lease, cfg = skill_env
    sync_presets(conn, home, store)
    out = await raw.read(lease, cfg, {"name": "docx"}, 1)
    assert out.text.startswith("（以下是预置技能包 docx 的做法说明）")
    assert "- scripts/office/soffice.py" in out.text


# ---- document toolbox ----

def _fake_runner(calls, fail_on=None):
    async def run(argv, cwd, env, timeout):
        calls.append(argv)
        if fail_on and fail_on in argv[1:3]:
            return 1, "boom"
        if "venv" in argv[1:3]:
            venv = Path(argv[-1])
            (venv / "bin").mkdir(parents=True)
            pandoc = venv / "lib" / "python3.13" / "site-packages" / "pypandoc" / "files" / "pandoc"
            pandoc.parent.mkdir(parents=True)
            pandoc.write_text("bin")
        return 0, ""
    return run


async def test_toolbox_builds_then_points_sandbox_at_it(home):
    calls = []
    rt = {"node": Path("/x/node"), "npm": Path("/x/npm"), "uv": Path("/x/uv")}
    tools = dt.DocTools(home, lambda: rt, run_cmd=_fake_runner(calls), python="/py")
    assert not tools.ready() and dt.sandbox_env(home) == ([], {})
    assert await tools.ensure() is True
    folder = dt.current_dir(home)
    assert folder == dt.root_of(home) / f"v-{dt.version()}"
    assert [c[:3] for c in calls] == [["/x/uv", "venv", "--quiet"], ["/x/uv", "pip", "install"],
                                      ["/x/npm", "install", "--silent"]]
    assert "pandas==3.1.1" in calls[1] and "docx@9.16.1" in calls[2]
    assert (folder / "venv" / "bin" / "pandoc").resolve().read_text() == "bin"
    assert json.loads((folder / "ok").read_text())["node"] is True
    assert dt.sandbox_env(home) == ([str(folder / "venv" / "bin")], {})     # 假 npm 没建 node_modules
    assert await tools.ensure() is False and len(calls) == 3
    assert tools.status()["state"] == "ready" and tools.status()["up_to_date"]


async def test_toolbox_adds_node_half_when_node_shows_up(home):
    calls = []
    rt = {"node": None, "npm": None, "uv": None}
    tools = dt.DocTools(home, lambda: rt, run_cmd=_fake_runner(calls), python="/py")
    await tools.ensure()
    assert [c[1:3] for c in calls] == [["-m", "venv"], ["-m", "pip"]]
    assert json.loads((dt.current_dir(home) / "ok").read_text())["node"] is False
    rt.update(node=Path("/x/node"), npm=Path("/x/npm"))
    assert await tools.ensure() is True
    assert calls[-1][:2] == ["/x/npm", "install"]
    assert json.loads((dt.current_dir(home) / "ok").read_text())["node"] is True


async def test_failed_build_leaves_nothing_half_done(home):
    rt = {"node": None, "npm": None, "uv": Path("/x/uv")}
    tools = dt.DocTools(home, lambda: rt, run_cmd=_fake_runner([], fail_on="pip"), python="/py")
    with pytest.raises(dt.DocToolsError):
        await tools.ensure()
    assert dt.current_dir(home) is None and not list(dt.root_of(home).glob("v-*"))
    assert tools.status()["state"] == "failed" and "boom" in tools.status()["error"]


async def test_rebuild_for_new_version_removes_old_one(home, monkeypatch):
    rt = {"node": None, "npm": None, "uv": Path("/x/uv")}
    tools = dt.DocTools(home, lambda: rt, run_cmd=_fake_runner([]), python="/py")
    await tools.ensure()
    old = dt.current_dir(home)
    monkeypatch.setattr(dt, "PY_PACKAGES", (*dt.PY_PACKAGES, "extra==1"))
    await tools.ensure()
    assert dt.current_dir(home) != old and not old.exists()


def test_sandbox_reads_toolbox_and_libreoffice(home, settings, tmp_path, monkeypatch):
    user_home = tmp_path / "u"
    office = user_home / "Applications" / "LibreOffice.app"
    (office / "Contents" / "MacOS").mkdir(parents=True)
    (office / "Contents" / "MacOS" / "soffice").write_text("")
    monkeypatch.setattr(dt, "LIBREOFFICE_APPS", ("~/Applications/LibreOffice.app",))
    spec = task_spec(home, settings, "t1", "work", user_home=user_home)
    assert dt.root_of(home).resolve() in spec.own_read
    assert office.resolve() in spec.read
    monkeypatch.setattr(dt, "LIBREOFFICE_APPS", ())
    assert office.resolve() not in task_spec(home, settings, "t1", "work", user_home=user_home).read


async def test_task_commands_get_toolbox_on_path(home, settings, tmp_path):
    from megent.hostrun.backend import HostTaskSandbox
    from megent.hostrun.procs import ProcRegistry
    user_home = tmp_path / "u"
    user_home.mkdir()
    sb = HostTaskSandbox(home, settings, ProcRegistry(home, "b"), "t1", 1, home.task_dirs("t1").work, "work",
                         user_home=user_home)
    await sb.start()
    try:
        assert "NODE_PATH" not in sb.backend._build_env()
        folder = dt.root_of(home) / f"v-{dt.version()}"
        (folder / "node" / "node_modules").mkdir(parents=True)
        (folder / "ok").write_text("{}")
        (dt.root_of(home) / "current").write_text(folder.name)
        env = sb.backend._build_env()
        parts = env["PATH"].split(":")
        assert parts[2] == str(folder / "venv" / "bin") and parts.index("/usr/bin") > 2
        assert env["NODE_PATH"] == str(folder / "node" / "node_modules")
    finally:
        await sb.stop()
        shutil.rmtree(dt.root_of(home), ignore_errors=True)


def _fake_office(tmp_path, monkeypatch):
    user_home = tmp_path / "u"
    office = user_home / "Applications" / "LibreOffice.app"
    (office / "Contents" / "MacOS").mkdir(parents=True)
    (office / "Contents" / "MacOS" / "soffice").write_text("")
    monkeypatch.setattr(dt, "LIBREOFFICE_APPS", ("~/Applications/LibreOffice.app",))
    return user_home, office.resolve()


def test_office_gets_a_short_private_socket_dir_and_chinese_fonts(home, settings, tmp_path, monkeypatch):
    from megent.hostrun.profile import build_profile
    user_home, office = _fake_office(tmp_path, monkeypatch)
    tid = f"t_{os.getpid():x}fonts"
    try:
        spec = task_spec(home, settings, tid, "work", user_home=user_home)
        pipe = dt.office_pipe_root() / tid
        assert spec.sockets == (pipe,) and (user_home / "Library" / "Fonts").resolve() in spec.read
        assert len(f"{pipe}/OSL_PIPE_{os.getuid()}_SingleOfficeIPC_{'0' * 32}") < 104    # macOS 套接字路径上限
        assert oct(pipe.stat().st_mode & 0o777) == "0o700"
        lines = build_profile(home, user_home, spec).splitlines()
        assert lines[-1] == f'(allow network-bind network-inbound network-outbound (subpath "{pipe.resolve()}"))'
        assert f'(allow file-read* file-write* (subpath "{pipe.resolve()}"))' in lines

        _, env = dt.sandbox_env(home, tid, user_home)
        assert env["OSL_SOCKET_PATH"] == str(pipe)
        conf = Path(env["FONTCONFIG_FILE"]).read_text()
        assert "<dir>/System/Library/Fonts</dir>" in conf and f"<dir>{office}/Contents/Resources/fonts</dir>" in conf
        assert '<cachedir prefix="xdg">fontconfig</cachedir>' in conf
    finally:
        shutil.rmtree(dt.office_pipe_root() / tid, ignore_errors=True)


def test_no_office_means_no_socket_dir(home, settings, tmp_path, monkeypatch):
    monkeypatch.setattr(dt, "LIBREOFFICE_APPS", ())
    spec = task_spec(home, settings, "t_nooffice", "work", user_home=tmp_path)
    assert spec.sockets == () and dt.sandbox_env(home, "t_nooffice", tmp_path) == ([], {})


def test_socket_dir_refuses_odd_task_ids():
    assert dt.office_pipe_dir("../x") is None and dt.office_pipe_dir("") is None


async def test_stopping_the_sandbox_removes_the_socket_dir(home, settings, tmp_path, monkeypatch):
    from megent.hostrun.backend import HostTaskSandbox
    from megent.hostrun.procs import ProcRegistry
    user_home, _ = _fake_office(tmp_path, monkeypatch)
    tid = f"t_{os.getpid():x}stop"
    sb = HostTaskSandbox(home, settings, ProcRegistry(home, "b"), tid, 1, home.task_dirs(tid).work, "work",
                         user_home=user_home)
    await sb.start()
    assert (dt.office_pipe_root() / tid).is_dir()
    await sb.stop()
    assert not (dt.office_pipe_root() / tid).exists()
