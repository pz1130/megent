from megent.hostrun.notes import HostNotes, map_legacy_path


def test_map_legacy_path(tmp_path):
    assert map_legacy_path("/workspace/a/b.txt", tmp_path) == str(tmp_path / "a/b.txt")
    assert map_legacy_path("/workspace", tmp_path) == str(tmp_path)
    assert map_legacy_path("/Users/x/f.txt", tmp_path) == "/Users/x/f.txt"


def test_first_step_tells_workdir_and_folders_once(conn, home, settings, running_task, tmp_path):
    lease, cfg = running_task
    w = tmp_path / "w"
    w.mkdir()
    settings.set("files.folders", [{"path": str(w), "drawer": "work", "access": "read"}])
    n = HostNotes(conn, home, settings)
    first = n.step_hook(lease, cfg)
    text = "\n".join(first.notes)
    assert str(home.task_dirs(lease.task_id).work) in text and str(w.resolve()) in text
    assert n.step_hook(lease, cfg) is None
    settings.set("files.folders", [])
    changed = n.step_hook(lease, cfg)
    assert "本机文件夹的设置已改变" in changed.notes[0] and "（没有）" in changed.notes[0]


def test_old_task_told_workspace_moved(conn, home, settings, running_task, history):
    lease, cfg = running_task
    from megent.history.store import EntryKind

    history.append(cfg.session_id, EntryKind.TOOL_RESULT, {"name": "Bash", "output": "/workspace/a.txt"}, role="tool")
    notes = HostNotes(conn, home, settings).step_hook(lease, cfg).notes
    assert any("以前的 /workspace" in x for x in notes)


def test_prompt_version_and_text():
    from megent.prompts import CURRENT_TASK_PROMPT, load_system_prompt

    assert CURRENT_TASK_PROMPT == "stage5-2"
    text = load_system_prompt("stage2-2")
    assert "/workspace" not in text and "容器" not in text and "用户的 Mac" in text
