"""整组开关、删除，以及单项删掉之后的记账。"""
from __future__ import annotations

from megent.connectors.store import ConnectorStore, display_state, missing_secrets, record_event_in_txn
from megent.db import transaction
from megent.plugins.store import PluginStore
from megent.skills.store import SkillStore

_STEP_STATES = {"awaiting_login", "login_expired", "awaiting_secret", "awaiting_tiers", "error"}


class PluginAdmin:
    def __init__(self, conn, plugins: PluginStore, skills: SkillStore, connectors: ConnectorStore,
                 admin, cards, host=None) -> None:
        self.conn = conn
        self.plugins = plugins
        self.skills = skills
        self.connectors = connectors
        self.admin = admin
        self.cards = cards
        self.host = host

    def _on_now(self, cid: str) -> bool:
        try:
            return bool(self.connectors.get(cid)["enabled"])
        except KeyError:
            return False

    async def set_enabled(self, pid: str, on: bool) -> None:
        linked = [row["connector_id"] for row in self.plugins.links(pid)]
        before = {cid for cid in linked if self._on_now(cid)}
        turned_off: list[str] = []
        open_cards: list[str] = []
        with transaction(self.conn):
            self.plugins.update_in_txn(pid, enabled=1 if on else 0)
            after = {cid for cid in linked if self._on_now(cid)}
            turned_off = [cid for cid in linked if cid in before and cid not in after]
            for cid in turned_off:
                open_cards.extend(self.admin.void_for_off_in_txn(cid))
                record_event_in_txn(self.conn, cid, "user", "off", {"plugin": pid})
        for cid in turned_off:
            if self.host is not None:
                await self.host.stop(cid)
        if open_cards:
            await self.cards.announce_void(open_cards)
        await self.cards.push("home.changed", {})

    def _plan(self, pid: str) -> dict:
        skills = [row["name"] for row in self.plugins.skills_of(pid)]
        remove, keep = [], []
        for link in self.plugins.links(pid):
            cid = link["connector_id"]
            try:
                row = self.connectors.get(cid)
            except KeyError:
                continue
            others = [other for other in self.plugins.plugins_of(cid) if other != pid]
            title = row.get("title") or row.get("name") or cid
            if link["created_by_plugin"] and not others:
                remove.append({"id": cid, "title": title})
            elif link["created_by_plugin"]:
                keep.append({"id": cid, "title": title, "why": "shared"})
            else:
                keep.append({"id": cid, "title": title, "why": "yours"})
        return {"skills": skills, "remove": remove, "keep": keep}

    def delete_preview(self, pid: str) -> dict:
        return self._plan(pid)

    async def delete(self, pid: str) -> dict:
        plan = self._plan(pid)
        for row in self.plugins.skills_of(pid):
            self.skills.delete(row["id"])
        for link in list(self.plugins.links(pid)):
            cid = link["connector_id"]
            others = [other for other in self.plugins.plugins_of(cid) if other != pid]
            if link["created_by_plugin"] and not others:
                await self.admin.remove(cid)
            else:
                if link["created_by_plugin"] and others:
                    self.conn.execute(
                        "UPDATE plugin_connectors SET created_by_plugin=1 WHERE plugin_id=? AND connector_id=?",
                        (others[0], cid),
                    )
                with transaction(self.conn):
                    self.plugins.unlink_in_txn(pid, cid)
        with transaction(self.conn):
            self.plugins.delete_row_in_txn(pid)
        self.plugins.remove_dir(pid)
        return plan

    def note_skill_deleted_in_txn(self, sid: str) -> None:
        row = self.skills.get(sid)
        if row is None or not row.get("plugin_id"):
            return
        self.plugins.add_deleted_in_txn(row["plugin_id"], "skill", row["name"])

    def note_connector_removed_in_txn(self, cid: str) -> None:
        for pid in list(self.plugins.plugins_of(cid)):
            orig = next((link["orig_name"] for link in self.plugins.links(pid) if link["connector_id"] == cid), cid)
            self.plugins.add_deleted_in_txn(pid, "connector", orig)
            self.plugins.unlink_in_txn(pid, cid)

    def next_steps(self, pid: str) -> list[dict]:
        steps = []
        for link in self.plugins.links(pid):
            try:
                row = self.connectors.get(link["connector_id"])
            except KeyError:
                continue
            state = display_state(row, missing_secrets(row))
            if state in _STEP_STATES:
                steps.append({"connector_id": link["connector_id"], "title": row.get("title") or row.get("name"), "state": state})
        plugin = self.plugins.get(pid)
        for item in (plugin or {}).get("failed") or []:
            steps.append({"connector_id": None, "title": item.get("name"), "state": "failed", "why": item.get("why")})
        return steps

    def detail(self, pid: str) -> dict:
        plugin = self.plugins.get(pid)
        skills = []
        for row in self.plugins.skills_of(pid):
            full = self.skills.get(row["id"]) or {}
            skills.append({
                "id": row["id"], "name": row["name"],
                "enabled": bool(full.get("enabled", row["enabled"])),
                "own_enabled": bool(full.get("own_enabled", row["enabled"])),
            })
        connectors = []
        names = {item["id"]: item["name"] for item in self.plugins.list()}
        for link in self.plugins.links(pid):
            try:
                row = self.connectors.get(link["connector_id"])
            except KeyError:
                continue
            shared = [names[other] for other in self.plugins.plugins_of(link["connector_id"]) if other != pid and other in names]
            connectors.append({
                "id": link["connector_id"],
                "title": row.get("title") or row.get("name"),
                "state": display_state(row, missing_secrets(row)),
                "own_enabled": bool(row.get("own_enabled", row.get("enabled"))),
                "shared_with": shared,
                "yours": not link["created_by_plugin"],
            })
        return {"plugin": plugin, "skills": skills, "connectors": connectors, "next_steps": self.next_steps(pid)}
