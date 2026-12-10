"""Client-only API 8 operations for skill packs and export drafts."""
from __future__ import annotations

import os
import re
import stat
from functools import wraps
from pathlib import Path

from megent.db import transaction
from megent.harness.limits import SKILL_VIEW_MAX_BYTES
from megent.i18n import t
from megent.net.fetch import FetchRefused
from megent.rpc.protocol import INVALID_PARAMS, RpcError
from megent.skills.export import ExportRefused
from megent.skills.fetch import UrlRefused
from megent.skills.pack import PackError
from megent.skills.presets import ORIGIN as PRESET_ORIGIN
from megent.skills.store import SHARED


def endpoint(*, mutation=False):
    def decorate(fn):
        @wraps(fn)
        async def wrapped(self, principal, params):
            self._not_quarantined()
            try:
                result = await fn(self, params)
            except ExportRefused as exc:
                raise RpcError(INVALID_PARAMS, t(exc.key, **exc.params)) from exc
            except (PackError, UrlRefused, FetchRefused, ValueError, KeyError, OSError) as exc:
                raise RpcError(INVALID_PARAMS, str(exc)) from exc
            finally:
                await self._announce_skill_guard()
            if mutation:
                await self.push("home.changed", {})
            return result
        return wrapped
    return decorate


def field(p, key, kind):
    value = p.get(key)
    if type(value) is not kind:
        raise ValueError(f"Invalid {key}")
    return value


def identifier(p, prefix):
    value = field(p, "id", str)
    if not re.fullmatch(prefix + r"_[0-9a-f]{8}", value):
        raise ValueError("Invalid id")
    return value


def drawer(p, *, shared=False):
    if p.get("drawer") not in (("work", "personal", SHARED) if shared else ("work", "personal")):
        raise ValueError("Invalid drawer")
    return p["drawer"]


def absolute(p, key):
    path = Path(field(p, key, str))
    if not path.is_absolute():
        raise ValueError(f"{key} must be absolute")
    return path


def clash(p):
    mode = p.get("on_clash")
    if mode not in (None, "replace", "keep_both"):
        raise ValueError("Invalid on_clash")
    return mode


def skill_row(row):
    keys = ("id", "name", "description", "origin", "drawer", "disabled_reason",
            "script_langs", "last_used_at", "use_count")
    return {**{k: row[k] for k in keys}, "enabled": bool(row["enabled"]), "has_scripts": bool(row["has_scripts"]),
            "own_enabled": bool(row.get("own_enabled", row["enabled"])), "plugin_id": row.get("plugin_id")}


def preview_files(root):
    files, remaining, truncated = {}, SKILL_VIEW_MAX_BYTES, False
    for directory, dirs, names, fd in os.fwalk(root, follow_symlinks=False):
        dirs.sort()
        for name in sorted(names):
            rel = str((Path(directory) / name).relative_to(root))
            files[rel] = None
            st = os.stat(name, dir_fd=fd, follow_symlinks=False)
            if not stat.S_ISREG(st.st_mode):
                continue
            if truncated or st.st_size > remaining:
                truncated = True
                continue
            with os.fdopen(os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=fd), "rb") as stream:
                if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
                    continue
                data = stream.read(remaining + 1)
            if len(data) > remaining:
                truncated = True
                continue
            remaining -= len(data)
            try:
                if b"\x00" not in data:
                    files[rel] = data.decode("utf-8")
            except UnicodeDecodeError:
                pass
    return files, truncated


class SkillAPI:
    async def _announce_skill_guard(self):
        guard = getattr(self.skill_exporter, "guard", None)
        if guard is not None:
            notices = guard.announcements()
            for oid in notices:
                await self.notifier.announce(oid)
            if notices:
                await self.push("home.changed", {})

    @endpoint()
    async def skills_list(self, p):
        scope = drawer(p) if p.get("drawer") is not None else None
        def rows(table, columns):
            sql = f"SELECT {','.join(columns)} FROM {table} WHERE (? IS NULL OR drawer=?) ORDER BY rowid DESC"
            return [dict(zip(columns, row)) for row in self.conn.execute(sql, (scope, scope))]
        exports = rows("skill_exports", ("id", "draft_id", "name", "drawer", "exported_at"))
        for row in exports:
            row["can_open"] = row["draft_id"] is not None
        return {"items": [skill_row(r) for r in self._need(self.skills).list(scope)],
                "imports": self._need(self.skill_importer).pending(), "exports": exports,
                "drafts": rows("skill_drafts", ("id", "name", "status", "root_task", "updated_at"))}

    @endpoint()
    async def skills_get(self, p):
        sid = identifier(p, "s")
        store = self._need(self.skills)
        row = store.get(sid)
        if row is None:
            raise KeyError(sid)
        files, truncated = preview_files(store.dir_of(sid))
        cols = ("task_id", "title", "tool", "at")
        uses = self.conn.execute("SELECT u.task_id,t.title,u.tool,u.at FROM skill_uses u LEFT JOIN tasks t "
                                 "ON t.id=u.task_id WHERE u.skill_id=? ORDER BY u.id DESC", (sid,))
        return {"skill": skill_row(row), "files": files, "truncated": truncated, "uses": [dict(zip(cols, u)) for u in uses]}

    @endpoint(mutation=True)
    async def skills_set_enabled(self, p):
        sid = identifier(p, "s")
        store = self._need(self.skills)
        if not store.get(sid):
            raise KeyError(sid)
        with transaction(self.conn):
            store.set_enabled_in_txn(sid, field(p, "enabled", bool))
        return {"ok": True}

    @endpoint(mutation=True)
    async def skills_set_drawer(self, p):
        """Move a pack to work, personal or both. Presets stay shared; a plugin's packs follow the plugin."""
        sid, target = identifier(p, "s"), drawer(p, shared=True)
        store = self._need(self.skills)
        row = store.get(sid)
        if row is None:
            raise KeyError(sid)
        if row["origin"] == PRESET_ORIGIN or row.get("plugin_id"):
            raise ValueError(t("skill.drawer_fixed"))
        if row["drawer"] != target:
            with transaction(self.conn):
                if store.by_name(target, row["name"]) is not None:
                    raise ValueError(t("skill.drawer_clash", name=row["name"]))
                store.set_drawer_in_txn(sid, target)
        return {"ok": True}

    @endpoint(mutation=True)
    async def skills_delete(self, p):
        sid = identifier(p, "s")
        row = self._need(self.skills).get(sid)
        if row is not None and row["origin"] == PRESET_ORIGIN:
            raise ValueError(t("skill.preset_no_delete"))
        if getattr(self, "plugin_admin", None) is not None:
            with transaction(self.conn):
                self.plugin_admin.note_skill_deleted_in_txn(sid)
        self._need(self.skills).delete(sid)
        return {"ok": True}

    @endpoint(mutation=True)
    async def skills_import_path(self, p):
        importer = self._need(self.skill_importer)
        iid = importer.stage_path(absolute(p, "path"))
        return {"id": iid, "kind": importer.get_row(iid)["kind"]}

    @endpoint(mutation=True)
    async def skills_import_url(self, p):
        iid = await self._need(self.skill_importer).stage_url(field(p, "url", str))
        state, error = self.conn.execute("SELECT status,error FROM skill_imports WHERE id=?", (iid,)).fetchone()
        if state == "failed":
            await self.push("home.changed", {})
            raise ValueError(error)
        return {"id": iid, "kind": self._need(self.skill_importer).get_row(iid)["kind"]}

    @endpoint(mutation=True)
    async def skills_import_fetch(self, p):
        iid = identifier(p, "i")
        await self._need(self.skill_importer).fetch(iid)
        status, kind = self.conn.execute("SELECT status, kind FROM skill_imports WHERE id=?", (iid,)).fetchone()
        return {"status": status, "kind": kind}

    @endpoint()
    async def skills_import_report(self, p):
        return await self._need(self.skill_importer).report(identifier(p, "i"), drawer(p, shared=True))

    @endpoint(mutation=True)
    async def skills_import_confirm(self, p):
        picks = field(p, "picks", list)
        if not picks or not all(type(v) is int and v >= 0 for v in picks) or len(set(picks)) != len(picks):
            raise ValueError("Invalid picks")
        return {"ids": await self._need(self.skill_importer).confirm(identifier(p, "i"), drawer=drawer(p, shared=True),
                                                                     picks=picks, on_clash=clash(p))}

    @endpoint(mutation=True)
    async def skills_import_cancel(self, p):
        self._need(self.skill_importer).cancel(identifier(p, "i"))
        return {"ok": True}

    @endpoint(mutation=True)
    async def skills_export_start(self, p):
        return {"draft_id": await self._need(self.skill_exporter).start(field(p, "task_id", str))}

    @endpoint()
    async def skills_draft_get(self, p):
        return self._need(self.skill_exporter).draft_view(identifier(p, "d"))

    @endpoint(mutation=True)
    async def skills_draft_save(self, p):
        drop = p.get("drop_scripts", [])
        if not isinstance(drop, list) or not all(isinstance(v, str) for v in drop):
            raise ValueError("Invalid drop_scripts")
        self._need(self.skill_exporter).save(identifier(p, "d"), field(p, "files", dict), drop)
        return {"ok": True}

    @endpoint(mutation=True)
    async def skills_draft_generate(self, p):
        return self._need(self.skill_exporter).generate(identifier(p, "d"), absolute(p, "dest_dir"),
                                                        confirmed=field(p, "confirmed", bool))

    @endpoint(mutation=True)
    async def skills_draft_discard(self, p):
        self._need(self.skill_exporter).discard(identifier(p, "d"))
        return {"ok": True}

    @endpoint(mutation=True)
    async def skills_export_install(self, p):
        sid = await self._need(self.skill_exporter).install_export(identifier(p, "e"), drawer=drawer(p, shared=True), on_clash=clash(p))
        return {"skill_id": sid}

    @endpoint(mutation=True)
    async def skills_export_delete(self, p):
        eid = identifier(p, "e")
        row = self.conn.execute("SELECT draft_id FROM skill_exports WHERE id=?", (eid,)).fetchone()
        if row and row[0]:
            self._need(self.skill_exporter).discard(row[0])
        with transaction(self.conn):
            self.conn.execute("DELETE FROM skill_exports WHERE id=?", (eid,))
        return {"ok": True}


SKILL_METHODS = {key.replace("skills_", "skills.", 1): key for key in vars(SkillAPI) if key.startswith("skills_")}
