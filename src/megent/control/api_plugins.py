"""客户端接口第 9 版：插件。"""
from __future__ import annotations

from megent.control.api_skills import drawer, endpoint, field, identifier
from megent.plugins.market import read_market


class PluginAPI:
    plugins = None
    plugin_importer = None
    plugin_admin = None

    def _need(self, part):
        if part is None:
            raise ValueError("not available")
        return part

    @endpoint()
    async def plugins_list(self, p):
        store = self._need(self.plugins)
        admin = self._need(self.plugin_admin)
        which = p.get("drawer")
        if which is not None and which not in ("work", "personal"):
            raise ValueError("Invalid drawer")
        items = []
        for plugin in store.list(which):
            items.append({
                "id": plugin["id"],
                "name": plugin["name"],
                "version": plugin["version"],
                "source": plugin["source"],
                "drawer": plugin["drawer"],
                "enabled": bool(plugin["enabled"]),
                "skills": len(store.skills_of(plugin["id"])),
                "connectors": len(store.links(plugin["id"])),
                "pending": len(admin.next_steps(plugin["id"])),
            })
        return {"items": items}

    @endpoint()
    async def plugins_get(self, p):
        return self._need(self.plugin_admin).detail(identifier(p, "p"))

    @endpoint()
    async def plugins_market(self, p):
        importer = self._need(self.plugin_importer)
        iid = identifier(p, "i")
        root = importer.staging.stage_dir(iid) / "src"
        return {"plugins": [
            {"name": entry.name, "description": entry.description, "source_kind": entry.source_kind, "why": entry.why}
            for entry in read_market(root)
        ]}

    @endpoint(mutation=True)
    async def plugins_market_pick(self, p):
        name = field(p, "name", str)
        iid = await self._need(self.plugin_importer).staging.stage_market_pick(identifier(p, "i"), name)
        return {"id": iid}

    @endpoint()
    async def plugins_report(self, p):
        return await self._need(self.plugin_importer).report(identifier(p, "i"), drawer(p))

    @endpoint(mutation=True)
    async def plugins_confirm(self, p):
        skills = field(p, "skills", list)
        connectors = field(p, "connectors", list)
        raw_fills = field(p, "fills", dict)
        if not all(type(item) is str for item in skills + connectors):
            raise ValueError("Invalid skills")
        fills = {}
        for key, value in raw_fills.items():
            if type(key) is not str or type(value) is not str:
                raise ValueError("Invalid fills")
            fills[key] = value
            self.known.add(value)
        mode = p.get("on_clash")
        if mode not in (None, "replace", "keep_both"):
            raise ValueError("Invalid on_clash")
        pid = await self._need(self.plugin_importer).confirm(
            identifier(p, "i"), drawer=drawer(p), skills=skills, connectors=connectors, fills=fills, on_clash=mode,
        )
        return {"id": pid}

    @endpoint(mutation=True)
    async def plugins_set_enabled(self, p):
        await self._need(self.plugin_admin).set_enabled(identifier(p, "p"), field(p, "enabled", bool))
        return {"ok": True}

    @endpoint()
    async def plugins_delete_preview(self, p):
        return self._need(self.plugin_admin).delete_preview(identifier(p, "p"))

    @endpoint(mutation=True)
    async def plugins_delete(self, p):
        return await self._need(self.plugin_admin).delete(identifier(p, "p"))


PLUGIN_METHODS = {key.replace("plugins_", "plugins.", 1): key for key in vars(PluginAPI) if key.startswith("plugins_")}
