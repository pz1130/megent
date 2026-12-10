"""Preset skill packs that ship with MEgent (Anthropic's docx/pdf/pptx/xlsx, Apache 2.0).

Every start installs one copy shared by both drawers, and refreshes its files when a new version ships.
The user can turn one off but not delete it; a drawer's own pack with the same name wins in that drawer.
"""
from __future__ import annotations

import json
import shutil
import tempfile
from pathlib import Path

from megent.db import transaction
from megent.drawers import TASK_DRAWERS
from megent.paths import Paths
from megent.search.tokenize import index_text
from megent.skills.fingerprint import skill_tree_sha256
from megent.skills.pack import PackInfo, find_packs
from megent.skills.store import SHARED, SkillStore, chmod_ro, rmtree_ro

PRESETS_DIR = Path(__file__).resolve().parent / "preset_packs"
PRESET_NAMES = ("docx", "pdf", "pptx", "xlsx")
ORIGIN = "builtin"
_SKIP = shutil.ignore_patterns("__pycache__", ".DS_Store", "._*")


def _stage(name: str, into: Path) -> PackInfo:
    """Copy one preset into a scratch folder without caches, so its fingerprint matches the installed copy."""
    dest = into / name
    shutil.copytree(PRESETS_DIR / name, dest, symlinks=False, ignore=_SKIP)
    packs = find_packs(dest)
    if len(packs) != 1 or packs[0].name != name:
        raise RuntimeError(f"preset {name} is not a single pack named {name}")
    return packs[0]


def _refresh_in_txn(conn, store: SkillStore, row: dict, info: PackInfo) -> None:
    dest = store.dir_of(row["id"])
    rmtree_ro(dest)
    shutil.copytree(info.root, dest, symlinks=False)
    chmod_ro(dest)
    conn.execute(
        "UPDATE skills SET description=?, has_scripts=?, script_langs=?, tree_sha256=?, body=?,"
        " enabled=CASE WHEN disabled_reason='tampered' THEN 1 ELSE enabled END,"
        " disabled_reason=CASE WHEN disabled_reason='tampered' THEN NULL ELSE disabled_reason END"
        " WHERE id=?",
        (info.description, 1 if info.has_scripts else 0, json.dumps(info.script_langs, ensure_ascii=False),
         skill_tree_sha256(dest), info.body, row["id"]),
    )
    conn.execute("DELETE FROM skill_fts WHERE rowid=?", (int(row["seq"]),))
    conn.execute(
        "INSERT INTO skill_fts(rowid, name, description, body) VALUES (?, ?, ?, ?)",
        (int(row["seq"]), index_text(row["name"]), index_text(info.description), index_text(info.body)),
    )


def _fold_legacy_in_txn(conn, store: SkillStore, name: str) -> list:
    """Presets used to be one copy per drawer. Keep one (the work copy, with its on/off and use counts)
    as the shared copy and drop the rest. Returns the folders to remove after the transaction."""
    legacy = [r for r in (store.by_name(d.value, name) for d in TASK_DRAWERS)
              if r is not None and r["origin"] == ORIGIN]
    if not legacy:
        return []
    drop = legacy
    if store.by_name(SHARED, name) is None:
        store.set_drawer_in_txn(legacy[0]["id"], SHARED)
        drop = legacy[1:]
    return [store.delete_row_in_txn(r["id"]) for r in drop]


def sync_presets(conn, paths: Paths, store: SkillStore) -> dict[str, list[str]]:
    """Install missing presets (one copy shared by both drawers) and refresh changed or tampered ones.
    Returns what was done, for the log."""
    done: dict[str, list[str]] = {"added": [], "refreshed": [], "folded": [], "kept_user": []}
    paths.skill_staging_dir.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="presets-", dir=paths.skill_staging_dir) as tmp:
        for name in PRESET_NAMES:
            with transaction(conn):
                gone = _fold_legacy_in_txn(conn, store, name)
            for folder in gone:
                if folder is not None:
                    rmtree_ro(folder)
            if gone:
                done["folded"].append(name)
            info = _stage(name, Path(tmp))
            want = skill_tree_sha256(info.root)
            row = store.by_name(SHARED, name)
            if row is not None and row["origin"] != ORIGIN:
                done["kept_user"].append(name)
                continue
            if row is None:
                with transaction(conn):
                    store.add_in_txn(info, drawer=SHARED, origin=ORIGIN, origin_url=None, from_others=False)
                done["added"].append(name)
                continue
            if row["tree_sha256"] == want and skill_tree_sha256(store.dir_of(row["id"])) == want:
                continue
            with transaction(conn):
                _refresh_in_txn(conn, store, row, info)
            done["refreshed"].append(name)
    return done
