import os
import time

from megent import storage
from megent.paths import Paths


def _paths(tmp_path, monkeypatch) -> Paths:
    monkeypatch.setenv("MEGENT_HOME", str(tmp_path / "home"))
    return Paths.from_env()


def _write(p, n):
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_bytes(b"x" * n)


def test_usage_splits_by_kind(tmp_path, monkeypatch):
    paths = _paths(tmp_path, monkeypatch)
    _write(paths.db, 100)
    _write(paths.tasks_root / "t_a" / "work" / "draft.md", 200)
    _write(paths.delivered_root / "t_a" / "1-report.md", 300)
    _write(paths.snapshots_dir / "s1", 50)
    _write(paths.home / "pre-x.db", 70)
    u = storage.usage(paths)
    assert (u["chats"], u["task_files"], u["delivered"], u["snapshots"], u["backups"]) == (100, 200, 300, 50, 70)
    assert u["total"] >= 720


def test_only_finished_delivered_tasks_of_deleted_or_old_conversations_are_cleaned(home, conn, tasks, history):
    from megent.drawers import Drawer
    paths = home
    now = time.time()
    old = "2000-01-01T00:00:00.000Z"
    fresh = time.strftime("%Y-%m-%dT%H:%M:%S.000Z", time.gmtime(now))
    spec = {  # name: (state, updated_at, delivered files)
        "hidden": ("done", fresh, True), "old": ("done", old, True), "recent": ("done", fresh, True),
        "nodeliver": ("done", old, False), "running": ("running", old, True), "sibling": ("done", old, True),
    }
    ids = {}
    for name, (st, at, delivered) in spec.items():
        tid = tasks.create(history.new_session("pending"), name, "client", drawer=Drawer.WORK).id
        ids[name] = tid
        conn.execute("UPDATE tasks SET state=?, updated_at=? WHERE id=?", (st, at, tid))
        if delivered:
            conn.execute("INSERT INTO deliveries (task_id, verified, unverified, not_done, files, created_at) "
                         "VALUES (?, '[]', '[]', '[]', '[{\"path\": \"a.md\"}]', ?)", (tid, at))
        _write(paths.tasks_root / tid / "work" / "f", 10)
    groups = {f"t:{ids[n]}": [ids[n]] for n in ("hidden", "old", "recent", "nodeliver")}
    groups[f"t:{ids['running']}"] = [ids["running"], ids["sibling"]]
    picked = storage.cleanable_tasks(conn, paths, groups, {f"t:{ids['hidden']}"}, now)
    assert sorted(picked) == sorted([ids["hidden"], ids["old"]])
    for i in range(5):
        _write(paths.home / f"pre-{i}.db", 10)
        os.utime(paths.home / f"pre-{i}.db", (now - 100 + i, now - 100 + i))
    _write(paths.delivered_root / ids["old"] / "1-a.md", 10)
    result = storage.clean(paths, picked)
    assert result["tasks"] == 2 and result["backups"] == 2
    assert not (paths.tasks_root / ids["old"]).exists() and (paths.tasks_root / ids["nodeliver"]).exists()
    assert (paths.delivered_root / ids["old"] / "1-a.md").exists()       # delivered documents stay
    assert sorted(p.name for p in paths.home.glob("pre-*.db")) == ["pre-2.db", "pre-3.db", "pre-4.db"]
