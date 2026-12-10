"""连接器管理：总开关、单项功能开关、档位设置与事件日志（设计 §4.1、§4.5）。"""
from __future__ import annotations

import json
import secrets
import time
import urllib.parse
from datetime import UTC, datetime
from typing import Any

import httpx

from megent.cards import CardService
from megent.connectors.paste import PastedItem, Secret, substitute
from megent.connectors.probe import probe
from megent.connectors.registry import RegistryEntry
from megent.connectors.remote import RemoteSession
from megent.connectors.store import ConnectorStore, missing_secrets, record_event_in_txn
from megent.connectors.tiers import floor_tier, is_payment, suggest_tier
from megent.db import transaction
from megent.harness.approvals import ApprovalStore
from megent.keychain import KnownSecrets
from megent.net.fetch import SafeFetch


def _normalize_tools(raw_tools: list[dict[str, Any]]) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for t in raw_tools:
        if not isinstance(t, dict) or not t.get("name"):
            continue
        name = str(t["name"])
        desc = str(t.get("description") or "")
        schema = t.get("inputSchema") if isinstance(t.get("inputSchema"), dict) else (t.get("input_schema") or {})
        hints = t.get("annotations") if isinstance(t.get("annotations"), dict) else (t.get("hints") or {})
        out.append(
            {
                "name": name,
                "description": desc,
                "input_schema": schema,
                "hints": hints,
                "suggested_tier": suggest_tier(name, desc, hints),
            }
        )
    return out


def _validate_remote_url(url: str, by: str) -> tuple[int, tuple[str, int] | None]:
    parts = urllib.parse.urlsplit(url)
    scheme = parts.scheme.lower()
    host = (parts.hostname or "").lower()
    if not host:
        raise ValueError("只接 https 网址")
    if scheme == "https":
        return 0, None
    if scheme == "http" and by == "user" and host in ("localhost", "127.0.0.1"):
        port = parts.port or 80
        return 1, (host, port)
    raise ValueError("只接 https 网址")


class ConnectorAdmin:
    def __init__(
        self,
        conn,
        store: ConnectorStore,
        approvals: ApprovalStore | None,
        cards: CardService,
        *,
        host=None,
        connector_cards=None,
        settings=None,
        fetch: SafeFetch | None = None,
        keychain=None,
        known: KnownSecrets | None = None,
        oauth=None,
        registry=None,
        installer=None,
        executor=None,
        clock=time.time,
    ) -> None:
        self._conn = conn
        self._store = store
        self._approvals = approvals
        self._cards = cards
        self._host = host
        self._connector_cards = connector_cards
        self._settings = settings
        self._fetch = fetch
        self._keychain = keychain
        self._known = known
        self._oauth = oauth
        self._registry = registry
        self._installer = installer
        self._executor = executor
        self._clock = clock

    def _void_connector_approvals_in_txn(
        self, connector_id: str, reason: str, *, function: str | None = None
    ) -> list[str]:
        if function is None:
            rows = self._conn.execute(
                "SELECT ap.id, ap.action_id, ap.card_id FROM approvals ap "
                "JOIN actions ac ON ac.id = ap.action_id "
                "WHERE ac.kind='connector_call' AND ac.account=? "
                "AND ap.status IN ('pending', 'approved')",
                (connector_id,),
            ).fetchall()
        else:
            rows = self._conn.execute(
                "SELECT ap.id, ap.action_id, ap.card_id FROM approvals ap "
                "JOIN actions ac ON ac.id = ap.action_id "
                "WHERE ac.kind='connector_call' AND ac.account=? "
                "AND json_extract(ac.target, '$.function')=? "
                "AND ap.status IN ('pending', 'approved')",
                (connector_id, function),
            ).fetchall()
        voided_cids: list[str] = []
        for apid, _aid, _cid in rows:
            voided_cids.extend(self._approvals.void_in_txn(int(apid), reason))
        return self._cards.void_ids_in_txn(voided_cids)

    def void_for_off_in_txn(self, connector_id: str) -> list[str]:
        card_ids = self._void_connector_approvals_in_txn(connector_id, "connector_off")
        self._approvals.bump_epoch_in_txn()
        return card_ids

    async def set_enabled(self, connector_id: str, on: bool, *, by: str = "user") -> None:
        self._store.get(connector_id)
        open_cids: list[str] = []
        with transaction(self._conn):
            self._conn.execute(
                "UPDATE connectors SET enabled=? WHERE id=?",
                (1 if on else 0, connector_id),
            )
            record_event_in_txn(self._conn, connector_id, by, "on" if on else "off", clock=self._clock)
            if not on:
                open_cids = self._void_connector_approvals_in_txn(connector_id, "connector_off")
                self._approvals.bump_epoch_in_txn()
        if not on and self._host is not None:
            await self._host.stop(connector_id)
        if open_cids:
            await self._cards.announce_void(open_cids)
        await self._cards.push("home.changed", {})

    async def set_function_enabled(self, connector_id: str, function: str, on: bool) -> None:
        self._store.get(connector_id)
        open_cids: list[str] = []
        with transaction(self._conn):
            cur = self._conn.execute(
                "UPDATE connector_functions SET enabled=? WHERE connector_id=? AND name=?",
                (1 if on else 0, connector_id, function),
            )
            if cur.rowcount != 1:
                raise KeyError(function)
            record_event_in_txn(
                self._conn,
                connector_id,
                "user",
                "function_on" if on else "function_off",
                {"function": function},
                clock=self._clock,
            )
            if not on:
                open_cids = self._void_connector_approvals_in_txn(connector_id, "function_off", function=function)
                self._approvals.bump_epoch_in_txn()
        if open_cids:
            await self._cards.announce_void(open_cids)
        await self._cards.push("home.changed", {})

    async def set_tier(self, connector_id: str, function: str, tier: int) -> None:
        if self._connector_cards is None:
            raise RuntimeError("connector_cards not configured")
        await self._connector_cards.set_tier(connector_id, function, tier)
        record_event_in_txn(
            self._conn, connector_id, "user", "tier", {"function": function, "tier": int(tier)}, clock=self._clock
        )

    def events(self, connector_id: str, limit: int = 50) -> list[dict[str, Any]]:
        rows = self._conn.execute(
            "SELECT at, by, event, detail FROM connector_events "
            "WHERE connector_id=? ORDER BY id DESC LIMIT ?",
            (connector_id, int(limit)),
        ).fetchall()
        return [
            {
                "at": r[0],
                "by": r[1],
                "event": r[2],
                "detail": json.loads(r[3]) if r[3] else {},
            }
            for r in rows
        ]

    def _allow_local_for_row(self, row: dict[str, Any]) -> tuple[str, int] | None:
        if not row.get("local_ok") or not row.get("url"):
            return None
        u = httpx.URL(row["url"])
        if not u.host:
            return None
        port = u.port if u.port is not None else (443 if u.scheme.lower() == "https" else 80)
        return (u.host.lower(), port)

    async def add_remote(
        self,
        url: str,
        *,
        drawer: str,
        by: str,
        name: str | None = None,
        task_id: str | None = None,
        step: int | None = None,
        reason: str | None = None,
        entry: RegistryEntry | None = None,
        header_values: dict[str, str] | None = None,
        url_secrets: dict[str, str] | None = None,
    ) -> dict[str, Any]:
        probe_url = substitute(url, url_secrets) if url_secrets else url
        local_ok, allow_local = _validate_remote_url(probe_url, by)
        parsed = urllib.parse.urlsplit(probe_url)
        cname = name or (entry.name if entry is not None else None) or (parsed.hostname or url)
        ctitle = (entry.title if entry is not None else None) or cname.rsplit("/", 1)[-1]

        existing = self._store.by_name(cname, drawer)
        if existing is not None:
            return existing

        cid = f"k_{secrets.token_hex(4)}"
        fetch = self._fetch or SafeFetch()
        reg_headers = list(entry.headers) if entry is not None else []
        headers_meta: list[dict[str, Any]] = []
        oauth_meta_json: str | None = None
        last_error: str | None = None
        funcs: list[dict[str, Any]] = []

        if url_secrets:
            for ref, val in url_secrets.items():
                if self._known is not None:
                    self._known.add(val)
                skey = f"connector:{cid}:{ref}"
                if self._keychain is not None:
                    await self._keychain.set(skey, val)
                if self._settings is not None:
                    self._settings.mark_secret(skey)

        if header_values:
            hdrs_to_send: dict[str, str] = {}
            for k, v in header_values.items():
                if self._known is not None:
                    self._known.add(v)
                skey = f"connector:{cid}:{k}"
                if self._keychain is not None:
                    await self._keychain.set(skey, v)
                if self._settings is not None:
                    self._settings.mark_secret(skey)
                headers_meta.append({"name": k, "required": True, "secret": True, "filled": True})
                hdrs_to_send[k] = f"Bearer {v}" if (k.lower() == "authorization" and not v.startswith("Bearer ")) else v

            async def _hdrs() -> dict[str, str]:
                return dict(hdrs_to_send)

            res = await probe(probe_url, fetch, allow_local=allow_local, headers_fn=_hdrs)
            auth = "token"
            if res.auth == "error":
                status = "error"
                last_error = res.why
            else:
                status = "installed"
                funcs = res.functions
        else:
            res = await probe(probe_url, fetch, allow_local=allow_local, registry_headers=reg_headers)
            if res.auth == "none":
                auth = "none"
                status = "installed"
                funcs = res.functions
            elif res.auth == "oauth":
                auth = "oauth"
                status = "awaiting_login"
                oauth_meta_json = json.dumps(res.meta.to_json(), ensure_ascii=False) if res.meta else None
            elif res.auth == "token":
                auth = "token"
                status = "installed"
                if reg_headers:
                    headers_meta = [{**h, "filled": False} for h in reg_headers]
                else:
                    headers_meta = [{"name": "Authorization", "required": True, "secret": True, "filled": False}]
            else:
                auth = "none"
                status = "error"
                last_error = res.why

        origin = "registry" if entry is not None else ("pasted" if header_values else "url")
        version = entry.version if entry is not None else ""
        now = datetime.now(UTC).isoformat(timespec="seconds")

        with transaction(self._conn):
            self._conn.execute(
                "INSERT INTO connectors (id, name, title, source, package, version, drawer, status,"
                " env, argv, installed_by_task, installed_for_step, reason, created_at,"
                " kind, added_by, enabled, url, auth, origin, local_ok, headers, oauth_meta, last_error)"
                " VALUES (?, ?, ?, 'remote', '', ?, ?, ?, '[]', '[]', ?, ?, ?, ?, 'remote', ?, 1, ?, ?, ?, ?, ?, ?, ?)",
                (
                    cid,
                    cname,
                    ctitle,
                    version,
                    drawer,
                    status,
                    task_id,
                    step,
                    reason,
                    now,
                    by,
                    url,
                    auth,
                    origin,
                    local_ok,
                    json.dumps(headers_meta, ensure_ascii=False),
                    oauth_meta_json,
                    last_error,
                ),
            )
            if funcs:
                self._store.merge_functions_in_txn(cid, _normalize_tools(funcs))
            record_event_in_txn(self._conn, cid, by, "added", {"auth": auth}, clock=self._clock)
        return self._store.get(cid)

    async def reprobe(self, connector_id: str) -> dict[str, Any]:
        c = self._store.get(connector_id)
        allow_local = self._allow_local_for_row(c)
        fetch = self._fetch or SafeFetch()
        res = await probe(c["url"], fetch, allow_local=allow_local)

        open_cids: list[str] = []
        with transaction(self._conn):
            if res.auth == "none":
                self._conn.execute(
                    "UPDATE connectors SET auth='none', status='installed', last_error=NULL WHERE id=?",
                    (connector_id,),
                )
                raised = self._store.merge_functions_in_txn(connector_id, _normalize_tools(res.functions))
                if raised and self._approvals is not None:
                    for fn_name in raised:
                        open_cids.extend(self._void_connector_approvals_in_txn(connector_id, "tier_changed", function=fn_name))
                    self._approvals.bump_epoch_in_txn()
            elif res.auth == "oauth":
                meta_json = json.dumps(res.meta.to_json(), ensure_ascii=False) if res.meta else None
                self._conn.execute(
                    "UPDATE connectors SET auth='oauth', status='awaiting_login', oauth_meta=?, last_error=NULL WHERE id=?",
                    (meta_json, connector_id),
                )
            elif res.auth == "token":
                cur_headers = json.loads(c.get("headers") or "[]") if isinstance(c.get("headers"), str) else (c.get("headers") or [])
                if not cur_headers:
                    cur_headers = [{"name": "Authorization", "required": True, "secret": True, "filled": False}]
                self._conn.execute(
                    "UPDATE connectors SET auth='token', status='installed', headers=?, last_error=NULL WHERE id=?",
                    (json.dumps(cur_headers, ensure_ascii=False), connector_id),
                )
            else:
                self._conn.execute(
                    "UPDATE connectors SET status='error', last_error=? WHERE id=?",
                    (res.why, connector_id),
                )
        if open_cids:
            await self._cards.announce_void(open_cids)
        return self._store.get(connector_id)

    async def set_header(self, connector_id: str, name: str, value: str) -> None:
        c = self._store.get(connector_id)
        if self._known is not None:
            self._known.add(value)
        skey = f"connector:{connector_id}:{name}"
        if self._keychain is not None:
            await self._keychain.set(skey, value)
        if self._settings is not None:
            self._settings.mark_secret(skey)

        raw_h = c.get("headers")
        headers_meta = json.loads(raw_h) if isinstance(raw_h, str) and raw_h else (list(raw_h) if isinstance(raw_h, list) else [])
        found = False
        for item in headers_meta:
            if isinstance(item, dict) and item.get("name") == name:
                item["filled"] = True
                found = True
                break
        if not found:
            headers_meta.append({"name": name, "required": True, "secret": True, "filled": True})

        with transaction(self._conn):
            self._conn.execute(
                "UPDATE connectors SET headers=? WHERE id=?",
                (json.dumps(headers_meta, ensure_ascii=False), connector_id),
            )

        all_filled = all(bool(it.get("filled")) for it in headers_meta if isinstance(it, dict) and it.get("required"))
        if all_filled and c.get("url"):
            hdrs_to_send: dict[str, str] = {}
            for it in headers_meta:
                if not isinstance(it, dict) or not it.get("name"):
                    continue
                hname = str(it["name"])
                val = await self._keychain.get(f"connector:{connector_id}:{hname}") if self._keychain is not None else None
                if val is not None:
                    hdrs_to_send[hname] = f"Bearer {val}" if (hname.lower() == "authorization" and not val.startswith("Bearer ")) else val

            async def _hdrs() -> dict[str, str]:
                return dict(hdrs_to_send)

            fetch = self._fetch or SafeFetch()
            sess = RemoteSession(c["url"], fetch, _hdrs, allow_local=self._allow_local_for_row(c))
            try:
                await sess.start()
                tools = await sess.list_tools()
            finally:
                await sess.stop()
            with transaction(self._conn):
                self._store.merge_functions_in_txn(connector_id, _normalize_tools(tools))

    async def add_pasted(
        self,
        item: PastedItem,
        *,
        drawer: str,
        mark_args: list[int] | tuple[int, ...] = (),
        unmark: list[str] | tuple[str, ...] = (),
    ) -> dict[str, Any]:
        if item.refused is not None:
            raise ValueError(f"pasted item refused: {item.refused[0]}")

        argv = list(item.argv)
        url = item.url
        secs = [Secret(s.ref, s.where, s.value, s.label) for s in item.secrets]
        by_ref = {s.ref: s for s in secs}

        for ref in unmark:
            s = by_ref.get(ref)
            if s is None:
                continue
            if s.where not in ("arg", "url"):
                raise ValueError(f"cannot unmark {s.where} secret {ref}")
            placeholder = f"${{secret:{ref}}}"
            argv = [a.replace(placeholder, s.value) for a in argv]
            if url is not None:
                url = url.replace(placeholder, s.value)
            secs = [x for x in secs if x.ref != ref]
            by_ref.pop(ref, None)

        max_arg_n = 0
        for s in item.secrets:
            if s.ref.startswith("ARG_"):
                try:
                    max_arg_n = max(max_arg_n, int(s.ref.split("_", 1)[1]))
                except ValueError:
                    pass
        next_n = max_arg_n + 1
        offset = 1 if item.kind == "command" else 0
        for arg_idx in mark_args:
            pos = arg_idx + offset
            if 0 <= pos < len(argv):
                val = argv[pos]
                if not val.startswith("${secret:"):
                    ref = f"ARG_{next_n}"
                    next_n += 1
                    argv[pos] = f"${{secret:{ref}}}"
                    secs.append(Secret(ref=ref, where="arg", value=val, label=f"第 {arg_idx + 1} 个参数"))

        updated_item = PastedItem(
            name=item.name,
            kind=item.kind,
            package=item.package,
            version=item.version,
            bin=item.bin,
            argv=argv,
            env_names=list(item.env_names),
            url=url,
            remote_type=item.remote_type,
            header_names=list(item.header_names),
            secrets=secs,
            refused=None,
            warnings=list(item.warnings),
        )

        if item.kind == "remote":
            assert url is not None
            header_vals = {s.ref: s.value for s in secs if s.where == "header"}
            url_secs = {s.ref: s.value for s in secs if s.where == "url"}
            row = await self.add_remote(
                url,
                drawer=drawer,
                by="user",
                name=item.name,
                header_values=header_vals or None,
                url_secrets=url_secs or None,
            )
            with transaction(self._conn):
                self._conn.execute(
                    "UPDATE connectors SET added_by='user', origin='pasted', paste_view=? WHERE id=?",
                    (json.dumps(updated_item.view(), ensure_ascii=False), row["id"]),
                )
            return self._store.get(row["id"])

        env_meta = [
            {
                "name": s.ref,
                "description": s.label,
                "required": True,
                "secret": True,
                "filled": True,
                "kind": s.where,
            }
            for s in secs
        ]

        if item.kind in ("npm", "pypi"):
            if self._installer is None:
                raise RuntimeError("installer not configured")
            assert item.package and item.version
            entry = RegistryEntry(
                name=f"pasted/{item.package}",
                title=item.package.rsplit("/", 1)[-1],
                description="",
                version=item.version,
                source=item.kind,
                package=item.package,
                env=env_meta,
                args=argv,
                bin=item.bin,
            )
            row = await self._installer.install(entry, drawer, None, None, "你粘贴的配置")
            cid = row["id"]
        else:
            cid = f"k_{secrets.token_hex(4)}"
            now = datetime.now(UTC).isoformat(timespec="seconds")
            with transaction(self._conn):
                self._conn.execute(
                    "INSERT INTO connectors (id, name, title, source, package, version, drawer, status,"
                    " env, argv, tree_sha256, reason, created_at, kind, added_by, enabled, origin, paste_view)"
                    " VALUES (?, ?, ?, 'command', ?, '', ?, 'installed', ?, ?, NULL, '你粘贴的配置', ?,"
                    " 'local_command', 'user', 1, 'pasted', ?)",
                    (
                        cid,
                        item.name,
                        item.name,
                        argv[0] if argv else "",
                        drawer,
                        json.dumps(env_meta, ensure_ascii=False),
                        json.dumps(argv, ensure_ascii=False),
                        now,
                        json.dumps(updated_item.view(), ensure_ascii=False),
                    ),
                )

        for s in secs:
            if self._known is not None:
                self._known.add(s.value)
            skey = f"connector:{cid}:{s.ref}"
            if self._keychain is not None:
                await self._keychain.set(skey, s.value)
            if self._settings is not None:
                self._settings.mark_secret(skey)

        with transaction(self._conn):
            self._conn.execute(
                "UPDATE connectors SET added_by='user', origin='pasted', env=?, paste_view=? WHERE id=?",
                (
                    json.dumps(env_meta, ensure_ascii=False),
                    json.dumps(updated_item.view(), ensure_ascii=False),
                    cid,
                ),
            )
            record_event_in_txn(self._conn, cid, "user", "added", {"origin": "pasted", "kind": item.kind}, clock=self._clock)

        if self._host is not None:
            try:
                tools = await self._host.list_functions(cid)
                with transaction(self._conn):
                    self._store.merge_functions_in_txn(cid, _normalize_tools(tools))
            except Exception:
                pass
        return self._store.get(cid)

    async def add_from_registry(self, name: str, version: str | None, *, drawer: str) -> dict[str, Any]:
        if self._registry is None:
            raise RuntimeError("registry not configured")
        entry = await self._registry.get(name, version)
        if entry is None:
            raise KeyError(name)
        if entry.source == "remote":
            if not entry.remote_url:
                raise ValueError("missing remote_url")
            return await self.add_remote(entry.remote_url, drawer=drawer, by="user", entry=entry)
        if self._installer is None:
            raise RuntimeError("installer not configured")
        row = await self._installer.install(entry, drawer, None, None, "你从官方目录接的")
        cid = row["id"]
        with transaction(self._conn):
            self._conn.execute(
                "UPDATE connectors SET added_by='user', origin='registry' WHERE id=?",
                (cid,),
            )
            record_event_in_txn(self._conn, cid, "user", "added", {"origin": "registry"}, clock=self._clock)
        return self._store.get(cid)

    async def confirm_tiers(self, connector_id: str, tiers: dict[str, int]) -> None:
        c = self._store.get(connector_id)
        if c["status"] not in ("installed", "authorized"):
            raise ValueError(f"当前状态 {c['status']} 不能确认档位")
        missing = missing_secrets(c)
        if missing:
            raise ValueError(f"还缺令牌：{', '.join(missing)}")
        funcs = self._store.functions(connector_id)
        if not funcs:
            raise ValueError("还没有列出的功能")

        final_tiers: list[tuple[str, int]] = []
        for fn in funcs:
            fname = fn["name"]
            if is_payment(fname, fn["description"]):
                final_tiers.append((fname, 3))
                continue
            fl = floor_tier(fname, fn["description"])
            if fname in tiers:
                val = int(tiers[fname])
                if val not in (1, 2, 3) or val < fl:
                    raise ValueError(f"功能 {fname} 最低只能设为第 {fl} 档")
            else:
                val = max(int(fn["suggested_tier"]), fl)
            final_tiers.append((fname, val))

        now = datetime.now(UTC).isoformat(timespec="seconds")
        open_cids: list[str] = []
        with transaction(self._conn):
            for fname, val in final_tiers:
                self._conn.execute(
                    "UPDATE connector_functions SET tier=? WHERE connector_id=? AND name=?",
                    (val, connector_id, fname),
                )
            self._conn.execute(
                "UPDATE connectors SET status='authorized', authorized_at=? WHERE id=?",
                (now, connector_id),
            )
            record_event_in_txn(self._conn, connector_id, "user", "tiers_confirmed", clock=self._clock)
            conn_cards = [
                r[0]
                for r in self._conn.execute(
                    "SELECT id FROM cards WHERE kind IN ('connector_installed', 'connector_authorize')"
                    " AND status='open' AND json_extract(data, '$.connector_id')=?",
                    (connector_id,),
                ).fetchall()
            ]
            if conn_cards:
                open_cids = self._cards.void_ids_in_txn(conn_cards)
            if self._approvals is not None:
                self._approvals.bump_epoch_in_txn()
        if open_cids:
            await self._cards.announce_void(open_cids)
        await self._cards.push("home.changed", {})

    async def after_login(self, connector_id: str) -> None:
        tools: list[dict[str, Any]] = []
        if self._host is not None:
            tools = await self._host.list_functions(connector_id)

        open_cids: list[str] = []
        with transaction(self._conn):
            raised = self._store.merge_functions_in_txn(connector_id, _normalize_tools(tools))
            if raised and self._approvals is not None:
                for fname in raised:
                    open_cids.extend(self._void_connector_approvals_in_txn(connector_id, "tier_changed", function=fname))
                self._approvals.bump_epoch_in_txn()
            funcs = self._store.functions(connector_id)
            needs_confirm = any(
                f["tier"] is None and not is_payment(f["name"], f["description"]) for f in funcs
            )
            if needs_confirm or not funcs:
                self._conn.execute(
                    "UPDATE connectors SET status='installed' WHERE id=?",
                    (connector_id,),
                )
        if open_cids:
            await self._cards.announce_void(open_cids)
        if self._executor is not None:
            await self._executor.sweep(resume=True)

    async def login(
        self,
        connector_id: str,
        *,
        client_id: str | None = None,
        client_secret: str | None = None,
    ):
        if self._oauth is None:
            raise RuntimeError("oauth not configured")
        return await self._oauth.begin(connector_id, client_id=client_id, client_secret=client_secret)

    async def logout(self, connector_id: str) -> None:
        if self._oauth is None:
            raise RuntimeError("oauth not configured")
        await self._oauth.logout(connector_id, removing=False)

    async def remove(self, connector_id: str) -> None:
        c = self._store.get(connector_id)
        if c.get("auth") == "oauth" and self._oauth is not None:
            await self._oauth.logout(connector_id, removing=True)
        if self._installer is not None:
            await self._installer.remove(connector_id)
        else:
            with transaction(self._conn):
                self._store.set_status_in_txn(connector_id, "removed")
        with transaction(self._conn):
            record_event_in_txn(self._conn, connector_id, "user", "removed", clock=self._clock)
