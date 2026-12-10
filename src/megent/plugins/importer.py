"""插件确认页和第一次导入。"""
from __future__ import annotations

import json
import shutil
import time
from pathlib import Path
from typing import Any

from megent.connectors.paste import resolve_versions
from megent.connectors.probe import probe as default_probe
from megent.connectors.store import ConnectorStore
from megent.db import transaction
from megent.habits.profile import BACKGROUND_ERRORS
from megent.i18n import t as tr
from megent.plugins.convert import convert_all, scan_mentions
from megent.plugins.mcpconf import config_key, identity_of_item, identity_of_row, translate_mcp
from megent.plugins.reader import normalize_name, read_plugin
from megent.skills.fingerprint import skill_tree_sha256
from megent.plugins.store import PluginStore
from megent.prompts.templates import load as load_template
from megent.skills.importer import SkillImporter, scan_program_suspicious
from megent.skills.store import SkillStore, rmtree_ro

INTRO_SCHEMA = {
    "type": "object",
    "required": ["intro", "suspicious"],
    "additionalProperties": False,
    "properties": {
        "intro": {"type": "string", "maxLength": 600},
        "suspicious": {
            "type": "array",
            "maxItems": 10,
            "items": {
                "type": "object",
                "required": ["text", "why"],
                "additionalProperties": False,
                "properties": {
                    "text": {"type": "string", "maxLength": 300},
                    "why": {"type": "string", "maxLength": 200},
                },
            },
        },
    },
}


class PluginImporter:
    def __init__(self, conn, paths, staging: SkillImporter, plugins: PluginStore, skills: SkillStore,
                 connectors: ConnectorStore, admin, fetch, bg, settings, *,
                 which=None, probe_fn=default_probe, clock=time.time, plugin_admin=None, keychain=None) -> None:
        from megent.connectors.paste import default_which
        self.conn = conn
        self.paths = paths
        self.staging = staging
        self.plugins = plugins
        self.skills = skills
        self.connectors = connectors
        self.admin = admin
        self.fetch = fetch
        self.bg = bg
        self.settings = settings
        self.which = which or default_which
        self.probe_fn = probe_fn
        self.clock = clock
        self.plugin_admin = plugin_admin
        self.keychain = keychain

    def _src(self, import_id: str) -> Path:
        return self.staging.stage_dir(import_id) / "src"

    def _save(self, import_id: str, report: dict) -> None:
        with transaction(self.conn):
            self.conn.execute(
                "UPDATE skill_imports SET report=?, updated_at=? WHERE id=?",
                (json.dumps(report, ensure_ascii=False), time.strftime("%Y-%m-%dT%H:%M:%S"), import_id),
            )

    async def _cache(self, import_id: str, row: dict, src: Path, drawer: str) -> dict:
        saved = row["report"] if isinstance(row["report"], dict) else {}
        cache = saved.get("plugin") if isinstance(saved.get("plugin"), dict) else {}
        layout = read_plugin(src)
        existing = self.plugins.by_name(drawer, layout.name)
        if existing:
            cache["pid"] = existing["id"]
        elif not cache.get("pid"):
            cache["pid"] = self.plugins.new_id()
        pid = cache["pid"]
        plugin_dir = self.paths.plugins_dir / pid
        converted = convert_all(layout, self.staging.stage_dir(import_id) / "converted")
        plans = [
            translate_mcp(name, cfg, plugin_dir=plugin_dir, fills={}, which=self.which)
            for name, cfg in layout.mcp.items()
        ]
        probes = cache.setdefault("probes", {})
        for plan in plans:
            if plan.orig_name in probes or plan.item is None or plan.item.kind != "remote":
                continue
            url = plan.item.url or ""
            if "${secret:" in url:
                probes[plan.orig_name] = {"auth": None, "why": None}
                continue
            result = await self.probe_fn(url, self.fetch)
            probes[plan.orig_name] = {"auth": getattr(result, "auth", None), "why": getattr(result, "why", None)}
        fresh = [plan.item for plan in plans if plan.item is not None and plan.item.kind in ("npm", "pypi") and not plan.item.version]
        if fresh and not cache.get("versions"):
            await resolve_versions(fresh, self.fetch)
            cache["versions"] = True
        if "intro" not in cache:
            intro, suspicious = layout.description, []
            if self.bg is not None:
                tpl = load_template("plugin_intro")
                skill_text = "\n\n".join(
                    f"## {item.pack.name}\n{(item.pack.root / 'SKILL.md').read_text(encoding='utf-8', errors='replace')[:3000]}"
                    for item in converted
                )
                connector_text = "\n".join(
                    json.dumps(plan.item.view(), ensure_ascii=False) if plan.item else plan.orig_name
                    for plan in plans
                )
                system, user = tpl.render(
                    name=layout.name,
                    description=layout.description,
                    readme=(layout.readme or "")[:4000],
                    skills=skill_text or "（无）",
                    connectors=connector_text or "（无）",
                )
                try:
                    parsed, _ = await self.bg.complete_json(
                        f"plugin_intro:{import_id}", tpl.version, system, user, INTRO_SCHEMA,
                    )
                    intro = parsed.get("intro") or intro
                    suspicious = parsed.get("suspicious") or []
                except BACKGROUND_ERRORS:
                    intro, suspicious = layout.description, []
            cache["intro"] = intro
            cache["model_suspicious"] = suspicious
        cache["name"] = layout.name
        saved["plugin"] = cache
        self._save(import_id, saved)
        return cache, layout, converted, plans

    def _names(self, plans, drawer: str, plugin: str) -> dict[str, dict]:
        used: set[str] = set()
        out: dict[str, dict] = {}
        existing = self.plugins.by_name(drawer, plugin)
        own = {}
        if existing:
            own = {link["orig_name"]: link["connector_id"] for link in self.plugins.links(existing["id"])}
        for plan in plans:
            identity = identity_of_item(plan)
            shared = None
            if identity:
                for row in self.connectors.all_non_removed(drawer):
                    if identity_of_row(row) == identity:
                        shared = {"id": row["id"], "title": row.get("title") or row["name"]}
                        break
            name = plan.orig_name
            foreign = self.connectors.by_name(plan.orig_name, drawer)
            # 自己这条正在替换的连接器不算撞名，新的还用原名。别人已经接的同名才加前缀。
            taken = foreign is not None and foreign["id"] != own.get(plan.orig_name)
            if shared is None and (taken or name.casefold() in used):
                name = normalize_name(f"{plugin}-{plan.orig_name}")
                n = 2
                while name.casefold() in used or self.connectors.by_name(name, drawer) is not None:
                    name = normalize_name(f"{plugin}-{plan.orig_name}-{n}")
                    n += 1
            used.add(name.casefold())
            out[plan.orig_name] = {"name": name, "shared": shared}
        return out

    async def report(self, import_id: str, drawer: str) -> dict:
        row = self.staging.get_row(import_id)
        if row["kind"] != "plugin":
            raise ValueError("这不是插件")
        if row["status"] != "ready":
            return {"id": import_id, "status": row["status"], "url": row.get("url"), "error": row.get("error")}
        src = self._src(import_id)
        if not src.is_dir():
            return {"id": import_id, "status": "failed", "error": "这次导入已经取消或过期，请重新导入"}
        cache, layout, converted, plans = await self._cache(import_id, row, src, drawer)
        named = self._names(plans, drawer, layout.name)
        existing = self.plugins.by_name(drawer, layout.name)
        skills_out = []
        suspicious = list(cache.get("model_suspicious") or [])
        mentions = []
        any_scripts = False
        langs: set[str] = set()
        for item in converted:
            suspicious.extend(scan_program_suspicious(item.pack))
            if item.pack.has_scripts:
                any_scripts = True
                langs.update(item.pack.script_langs)
            text = (item.pack.root / "SKILL.md").read_text(encoding="utf-8", errors="replace")
            own = {plan.orig_name: named[plan.orig_name]["name"] for plan in plans}
            for hit in scan_mentions(text, own_mcp=own):
                mentions.append({"file": item.pack.name, **hit})
            prior = self.skills.by_name(drawer, item.pack.name)
            skills_out.append({
                "key": item.key,
                "name": item.pack.name,
                "description": item.pack.description,
                "from": item.source,
                "has_scripts": item.pack.has_scripts,
                "script_langs": item.pack.script_langs,
                "dropped": list(item.dropped),
                "clash": prior is not None and prior.get("plugin_id") != cache["pid"],
                "deleted_before": False,
                "off_before": False,
            })
        probes = cache.get("probes") or {}
        connectors_out = []
        for plan in plans:
            info = named[plan.orig_name]
            probed = probes.get(plan.orig_name) or {}
            connectors_out.append({
                "key": f"mcp:{plan.orig_name}",
                "orig_name": plan.orig_name,
                "name": info["name"],
                "title": plan.title,
                "description": plan.description,
                "kind": plan.item.kind if plan.item else None,
                "remote_auth": probed.get("auth"),
                "remote_why": probed.get("why"),
                "slots": [
                    {"name": s.name, "where": s.where, "header": s.header, "default": s.default, "required_now": s.required_now}
                    for s in plan.slots
                ],
                "shared_with": info["shared"],
                "plugin_program": plan.uses_plugin_root,
                "replace": None,
                "deleted_before": False,
                "refused": plan.refused,
            })
        scripts_note = None
        if any_scripts:
            raw_folders = self.settings.get("files.folders") or []
            drawer_folders = [str(f["path"]) for f in raw_folders if isinstance(f, dict) and f.get("drawer") == drawer and f.get("path")]
            folders_text = "、".join(drawer_folders) if drawer_folders else tr("skill.scripts_no_folders")
            scripts_note = tr("skill.scripts_permissions", langs="、".join(sorted(langs)), folders=folders_text)
        source = row["source"] if row["source"] in ("file", "url", "marketplace") else "file"
        removed: list[dict] = []
        if existing:
            old_links = {link["orig_name"]: link for link in self.plugins.links(existing["id"])}
            old_skills = {item["name"]: item for item in self.plugins.skills_of(existing["id"])}
            deleted = existing.get("deleted_parts") or []
            tree = skill_tree_sha256(src)
            new_orig = {plan.orig_name for plan in plans}
            replace_of = {}
            for plan in plans:
                link = old_links.get(plan.orig_name)
                if link is None:
                    replace_of[plan.orig_name] = "new"
                else:
                    fresh = config_key(plan, tree if plan.uses_plugin_root else None)
                    replace_of[plan.orig_name] = "keep" if fresh == link["config_key"] else "rejoin"
            for item in connectors_out:
                item["replace"] = replace_of.get(item["orig_name"])
                item["deleted_before"] = any(
                    part.get("kind") == "connector" and part.get("name") == item["orig_name"] for part in deleted
                )
            for item in skills_out:
                old = old_skills.get(item["name"])
                item["off_before"] = bool(old) and not old["enabled"]
                item["deleted_before"] = any(
                    part.get("kind") == "skill" and part.get("name") == item["name"] for part in deleted
                )
            for link in old_links.values():
                action_needed = link["orig_name"] not in new_orig or replace_of.get(link["orig_name"]) == "rejoin"
                if not action_needed:
                    continue
                others = [other for other in self.plugins.plugins_of(link["connector_id"]) if other != existing["id"]]
                action = "delete" if link["created_by_plugin"] and not others else "unlink"
                removed.append({"kind": "connector", "name": link["orig_name"], "action": action})
            for item in old_skills.values():
                removed.append({"kind": "skill", "name": item["name"], "action": "delete"})
        return {
            "id": import_id,
            "status": "ready",
            "kind": "plugin",
            "plugin": {
                "name": layout.name, "version": layout.version, "author": layout.author,
                "description": layout.description, "intro": cache.get("intro") or layout.description,
                "readme": layout.readme, "source": source, "url": row.get("url"), "pid": cache["pid"],
            },
            "skills": skills_out,
            "connectors": connectors_out,
            "removed_on_replace": removed,
            "skipped": [{"part": s.part, "why": s.why} for s in layout.skipped],
            "suspicious": suspicious,
            "mentions": mentions,
            "scripts_note": scripts_note,
            "clash": {"id": existing["id"], "name": existing["name"]} if existing else None,
        }

    async def _add_connector(self, plan, item, drawer: str, pid: str, sha: str, existing_ids: set[str]) -> dict | None:
        if plan.item is None:
            return {"name": item["name"], "why": plan.refused or "装不上"}
        # 报告里已经改过的名字必须在入库前用上。否则远程连接器会按原名交回用户已有的那一个，再被改掉。
        plan.item.name = item["name"]
        try:
            stored = await self.admin.add_pasted(plan.item, drawer=drawer)
        except Exception as exc:
            return {"name": item["name"], "why": str(exc)[:200]}
        if stored["id"] in existing_ids:
            return {"name": item["name"], "why": "同名连接器已存在"}
        env = json.loads(stored.get("env") or "[]")
        headers = json.loads(stored.get("headers") or "[]")
        auth = stored.get("auth")
        for slot in plan.slots:
            if slot.where == "env":
                env.append({"name": slot.name, "description": f"插件变量 {slot.name}", "required": True,
                            "secret": True, "filled": False, "kind": "env"})
            elif slot.where == "header" and slot.header:
                headers.append({"name": slot.header, "required": True, "secret": True, "filled": False})
                auth = "token"
        with transaction(self.conn):
            self.conn.execute(
                "UPDATE connectors SET origin='plugin', name=?, title=?, plugin_root=?, env=?, headers=?, auth=? WHERE id=?",
                (item["name"], plan.title or item["name"], pid if plan.uses_plugin_root else None,
                 json.dumps(env, ensure_ascii=False), json.dumps(headers, ensure_ascii=False),
                 auth or "none", stored["id"]),
            )
            self.plugins.link_in_txn(
                pid, stored["id"], orig_name=item["orig_name"], created=True,
                config_key=config_key(plan, sha if plan.uses_plugin_root else None),
            )
        return None

    async def confirm(self, import_id: str, *, drawer: str, skills: list[str], connectors: list[str],
                      fills: dict[str, str], on_clash: str | None = None) -> str:
        src = self._src(import_id)
        if not src.is_dir():
            raise ValueError("这次导入已经取消或过期，请重新导入")
        rep = await self.report(import_id, drawer)
        if rep.get("status") != "ready":
            raise ValueError("这次导入已经取消或过期，请重新导入")
        by_skill = {item["key"]: item for item in rep["skills"]}
        by_conn = {item["key"]: item for item in rep["connectors"]}
        for key in skills:
            item = by_skill.get(key)
            if item is None:
                raise ValueError(f"没有这个技能：{key}")
            if item["clash"]:
                raise ValueError(f"同名技能「{item['name']}」已存在")
        chosen = []
        for key in connectors:
            item = by_conn.get(key)
            if item is None:
                raise ValueError(f"没有这个连接器：{key}")
            missing = [slot["name"] for slot in item["slots"] if slot["required_now"] and slot["name"] not in fills]
            if missing:
                raise ValueError(f"{item['name']} 需要先填 {missing[0]}")
            chosen.append(item)
        if rep.get("clash") and on_clash == "replace":
            return await self._replace(import_id, drawer, skills, chosen, by_skill, by_conn, fills, rep)
        row = self.staging.get_row(import_id)
        layout = read_plugin(src)
        pid = rep["plugin"]["pid"]
        plugin_name = layout.name
        if rep.get("clash") and on_clash == "keep_both":
            pid = self.plugins.new_id()
            n = 2
            while self.plugins.by_name(drawer, plugin_name):
                plugin_name = normalize_name(f"{layout.name}-{n}")
                n += 1
        plugin_dir = self.paths.plugins_dir / pid
        converted = {item.key: item for item in convert_all(layout, self.staging.stage_dir(import_id) / "converted")}
        plans = {
            key: translate_mcp(by_conn[key]["orig_name"], layout.mcp[by_conn[key]["orig_name"]],
                               plugin_dir=plugin_dir, fills=fills, which=self.which)
            for key in connectors
        }
        sha = self.plugins.place_dir(pid, src)
        made: list[str] = []
        try:
            with transaction(self.conn):
                self.plugins.add_in_txn(
                    pid=pid, name=plugin_name, version=layout.version, description=layout.description,
                    author=layout.author, source=row["source"] if row["source"] in ("file", "url", "marketplace") else "file",
                    url=row.get("url"), drawer=drawer, tree_sha256=sha,
                    skipped=[{"part": s.part, "why": s.why} for s in layout.skipped], failed=[],
                )
                for key in skills:
                    pack = converted[key].pack
                    sid = self.skills.add_in_txn(
                        pack, drawer=drawer, origin="plugin", origin_url=row.get("url"), from_others=True,
                    )
                    self.conn.execute("UPDATE skills SET plugin_id=? WHERE id=?", (pid, sid))
                    made.append(sid)
                for item in chosen:
                    if item["shared_with"]:
                        plan = plans[item["key"]]
                        self.plugins.link_in_txn(
                            pid, item["shared_with"]["id"], orig_name=item["orig_name"], created=False,
                            config_key=config_key(plan, sha if plan.uses_plugin_root else None),
                        )
        except Exception:
            self.plugins.remove_dir(pid)
            for sid in made:
                rmtree_ro(self.skills.dir_of(sid))
            raise
        failed = []
        existing_ids = {row[0] for row in self.conn.execute("SELECT id FROM connectors WHERE status!='removed'")}
        for item in chosen:
            if item["shared_with"]:
                continue
            problem = await self._add_connector(plans[item["key"]], item, drawer, pid, sha, existing_ids)
            if problem:
                failed.append(problem)
        if failed:
            with transaction(self.conn):
                self.plugins.update_in_txn(pid, failed=failed)
        now = time.strftime("%Y-%m-%dT%H:%M:%S")
        with transaction(self.conn):
            self.conn.execute(
                "UPDATE skill_imports SET status='done', updated_at=? WHERE id=?",
                (now, import_id),
            )
        shutil.rmtree(self.staging.stage_dir(import_id), ignore_errors=True)
        return pid

    async def _replace(self, import_id, drawer, skill_keys, chosen, by_skill, by_conn, fills, rep) -> str:
        pid = rep["clash"]["id"]
        src = self._src(import_id)
        row = self.staging.get_row(import_id)
        layout = read_plugin(src)
        plugin_dir = self.paths.plugins_dir / pid
        fills = dict(fills)
        old_links = {link["orig_name"]: link for link in self.plugins.links(pid)}
        for item in chosen:
            if item.get("replace") != "rejoin":
                continue
            preview = translate_mcp(item["orig_name"], layout.mcp[item["orig_name"]], plugin_dir=plugin_dir, fills={}, which=self.which)
            link = old_links.get(item["orig_name"])
            if preview.uses_plugin_root and link and self.keychain is not None:
                for slot in preview.slots:
                    if slot.name not in fills:
                        value = await self.keychain.get(f"connector:{link['connector_id']}:{slot.name}")
                        if value:
                            fills[slot.name] = value
        if self.plugin_admin is not None and self.plugin_admin.host is not None:
            for (cid,) in self.conn.execute("SELECT id FROM connectors WHERE plugin_root=?", (pid,)).fetchall():
                await self.plugin_admin.host.stop(cid)
        for item in rep["removed_on_replace"]:
            if item["kind"] == "skill":
                continue
            link = old_links.get(item["name"])
            if link is None:
                continue
            if item["action"] == "delete":
                await self.admin.remove(link["connector_id"])
            else:
                others = [other for other in self.plugins.plugins_of(link["connector_id"]) if other != pid]
                if link["created_by_plugin"] and others:
                    self.conn.execute(
                        "UPDATE plugin_connectors SET created_by_plugin=1 WHERE plugin_id=? AND connector_id=?",
                        (others[0], link["connector_id"]),
                    )
            with transaction(self.conn):
                self.plugins.unlink_in_txn(pid, link["connector_id"])
        sha = self.plugins.swap_dir(pid, src)
        source = row["source"] if row["source"] in ("file", "url", "marketplace") else "file"
        kept_deleted = [
            part for part in (self.plugins.get(pid).get("deleted_parts") or [])
            if not (part.get("kind") == "skill" and part.get("name") in {by_skill[key]["name"] for key in skill_keys if by_skill[key]["deleted_before"]})
        ]
        with transaction(self.conn):
            self.plugins.update_in_txn(
                pid, version=layout.version, description=layout.description, author=layout.author,
                tree_sha256=sha, skipped=[{"part": s.part, "why": s.why} for s in layout.skipped],
                failed=[], url=row.get("url"), source=source, deleted_parts=kept_deleted,
            )
        converted = {item.key: item for item in convert_all(layout, self.staging.stage_dir(import_id) / "converted")}
        old_dirs = []
        new_dirs = []
        try:
            with transaction(self.conn):
                for item in rep["removed_on_replace"]:
                    if item["kind"] != "skill":
                        continue
                    old = next((skill for skill in self.plugins.skills_of(pid) if skill["name"] == item["name"]), None)
                    if old:
                        path = self.skills.delete_row_in_txn(old["id"])
                        if path is not None:
                            old_dirs.append(path)
                for key in skill_keys:
                    pack = converted[key].pack
                    sid = self.skills.add_in_txn(pack, drawer=drawer, origin="plugin", origin_url=row.get("url"), from_others=True)
                    new_dirs.append(self.skills.dir_of(sid))
                    self.conn.execute("UPDATE skills SET plugin_id=? WHERE id=?", (pid, sid))
                    if by_skill[key]["off_before"]:
                        self.skills.set_enabled_in_txn(sid, False)
        except Exception:
            for path in new_dirs:
                rmtree_ro(path)
            raise
        for path in old_dirs:
            rmtree_ro(path)
        plans = {
            item["key"]: translate_mcp(item["orig_name"], layout.mcp[item["orig_name"]], plugin_dir=plugin_dir, fills=fills, which=self.which)
            for item in chosen
        }
        failed = []
        existing_ids = {row[0] for row in self.conn.execute("SELECT id FROM connectors WHERE status!='removed'")}
        for item in chosen:
            plan = plans[item["key"]]
            if item.get("replace") == "keep":
                link = old_links[item["orig_name"]]
                self.conn.execute(
                    "UPDATE plugin_connectors SET config_key=? WHERE plugin_id=? AND connector_id=?",
                    (config_key(plan, sha if plan.uses_plugin_root else None), pid, link["connector_id"]),
                )
                continue
            problem = await self._add_connector(plan, item, drawer, pid, sha, existing_ids)
            if problem:
                failed.append(problem)
        if failed:
            with transaction(self.conn):
                self.plugins.update_in_txn(pid, failed=failed)
        with transaction(self.conn):
            self.conn.execute("UPDATE skill_imports SET status='done', updated_at=? WHERE id=?", (time.strftime("%Y-%m-%dT%H:%M:%S"), import_id))
        shutil.rmtree(self.staging.stage_dir(import_id), ignore_errors=True)
        return pid
