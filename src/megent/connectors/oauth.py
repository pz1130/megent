"""OAuth 2.1 web login for remote MCP connectors: discovery, DCR, PKCE, loopback callback, refresh, logout, auth_epoch."""
from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import logging
import re
import secrets
import time
import urllib.parse
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any

import httpx

from megent.connectors.mcp import McpUnauthorized
from megent.connectors.store import ConnectorStore, record_event_in_txn
from megent.db import transaction
from megent.harness.limits import (
    LOGIN_EXPIRED_NOTICE_EVERY_S,
    OAUTH_LOGIN_TTL_S,
    OAUTH_REFRESH_BEFORE_S,
)
from megent.i18n import t as tr
from megent.keychain import KnownSecrets
from megent.net.fetch import Cred, FetchRefused, Policy, SafeFetch

log = logging.getLogger("megent.connectors.oauth")

_RES_META_RE = re.compile(r'resource_metadata="([^"]+)"')
_SCOPE_RE = re.compile(r'scope="([^"]+)"')


@dataclass(frozen=True)
class OAuthMeta:
    resource: str
    issuer: str
    authorization_endpoint: str
    token_endpoint: str
    registration_endpoint: str | None
    revocation_endpoint: str | None
    scopes: list[str]
    token_endpoint_auth_methods_supported: list[str] = field(default_factory=list)

    def to_json(self) -> dict[str, Any]:
        return {
            "resource": self.resource,
            "issuer": self.issuer,
            "authorization_endpoint": self.authorization_endpoint,
            "token_endpoint": self.token_endpoint,
            "registration_endpoint": self.registration_endpoint,
            "revocation_endpoint": self.revocation_endpoint,
            "scopes": list(self.scopes),
            "token_endpoint_auth_methods_supported": list(self.token_endpoint_auth_methods_supported),
        }

    @staticmethod
    def from_json(d: dict[str, Any]) -> OAuthMeta:
        return OAuthMeta(
            resource=str(d["resource"]),
            issuer=str(d["issuer"]),
            authorization_endpoint=str(d["authorization_endpoint"]),
            token_endpoint=str(d["token_endpoint"]),
            registration_endpoint=d.get("registration_endpoint"),
            revocation_endpoint=d.get("revocation_endpoint"),
            scopes=list(d.get("scopes") or []),
            token_endpoint_auth_methods_supported=list(d.get("token_endpoint_auth_methods_supported") or []),
        )


class DiscoveryFailed(Exception):
    def __init__(self, why: str) -> None:
        self.why = why
        super().__init__(why)


@dataclass(frozen=True)
class LoginStart:
    url: str
    host: str


class NeedsClient(Exception):
    """Server does not support dynamic client registration and no client_id was supplied."""


def _canonical_resource(url: str) -> str:
    parts = urllib.parse.urlsplit(url)
    scheme = parts.scheme.lower()
    host = (parts.hostname or "").lower()
    port = parts.port
    default_port = 443 if scheme == "https" else 80
    netloc = host if (port is None or port == default_port) else f"{host}:{port}"
    return urllib.parse.urlunsplit((scheme, netloc, parts.path, parts.query, ""))


def _is_https(url: str | None) -> bool:
    if not url:
        return False
    return urllib.parse.urlsplit(url).scheme.lower() == "https"


def _load_json_dict(val: Any) -> dict[str, Any]:
    if isinstance(val, dict):
        return dict(val)
    if isinstance(val, str) and val.strip():
        try:
            d = json.loads(val)
            if isinstance(d, dict):
                return d
        except Exception:
            pass
    return {}


def _load_json_list(val: Any) -> list[Any]:
    if isinstance(val, list):
        return list(val)
    if isinstance(val, str) and val.strip():
        try:
            lst = json.loads(val)
            if isinstance(lst, list):
                return lst
        except Exception:
            pass
    return []


async def discover(
    url: str,
    fetch: SafeFetch,
    *,
    www_authenticate: str = "",
    allow_local: tuple[str, int] | None = None,
) -> OAuthMeta:
    resource = _canonical_resource(url)
    parsed = urllib.parse.urlsplit(resource)
    base = f"{parsed.scheme}://{parsed.netloc}"

    rm_match = _RES_META_RE.search(www_authenticate or "")
    scope_match = _SCOPE_RE.search(www_authenticate or "")

    prm_candidates: list[str] = []
    if rm_match:
        prm_candidates.append(rm_match.group(1))
    path = parsed.path.rstrip("/")
    if path:
        cand_with_path = f"{base}/.well-known/oauth-protected-resource{path}"
        if cand_with_path not in prm_candidates:
            prm_candidates.append(cand_with_path)
    cand_root = f"{base}/.well-known/oauth-protected-resource"
    if cand_root not in prm_candidates:
        prm_candidates.append(cand_root)

    prm_data: dict[str, Any] | None = None
    for cand in prm_candidates:
        try:
            resp = await fetch.request("GET", cand, policy=Policy(Cred.NONE, allow_local=allow_local))
        except FetchRefused:
            continue
        if resp.status == 200:
            try:
                data = json.loads(resp.body.decode("utf-8"))
                if isinstance(data, dict) and data.get("authorization_servers"):
                    prm_data = data
                    break
            except Exception:
                continue

    if prm_data is None:
        raise DiscoveryFailed("找不到受保护资源的授权配置")

    auth_servers = prm_data.get("authorization_servers")
    if not isinstance(auth_servers, list) or not auth_servers:
        raise DiscoveryFailed("未提供授权服务器地址")
    issuer = str(auth_servers[0])
    if not _is_https(issuer):
        raise DiscoveryFailed("授权服务器地址不是 HTTPS")

    scopes: list[str] = []
    if isinstance(prm_data.get("scopes_supported"), list):
        scopes = [str(s) for s in prm_data["scopes_supported"] if s]
    elif scope_match:
        scopes = [s for s in scope_match.group(1).split() if s]

    iu = urllib.parse.urlsplit(issuer)
    i_base = f"{iu.scheme}://{iu.netloc}"
    i_path = iu.path.rstrip("/")
    as_candidates: list[str] = []
    if i_path:
        as_candidates.append(f"{i_base}/.well-known/oauth-authorization-server{i_path}")
        as_candidates.append(f"{i_base}{i_path}/.well-known/openid-configuration")
    as_candidates.append(f"{i_base}/.well-known/oauth-authorization-server")
    as_candidates.append(f"{i_base}/.well-known/openid-configuration")

    as_data: dict[str, Any] | None = None
    for cand in as_candidates:
        try:
            resp = await fetch.request("GET", cand, policy=Policy(Cred.NONE))
        except FetchRefused:
            continue
        if resp.status == 200:
            try:
                data = json.loads(resp.body.decode("utf-8"))
                if isinstance(data, dict) and data.get("authorization_endpoint") and data.get("token_endpoint"):
                    as_data = data
                    break
            except Exception:
                continue

    if as_data is None:
        raise DiscoveryFailed("找不到授权服务器说明")

    if as_data.get("issuer") != issuer:
        raise DiscoveryFailed("授权服务器声明的身份和请求的不一致")

    methods = as_data.get("code_challenge_methods_supported") or []
    if "S256" not in methods:
        raise DiscoveryFailed("不支持 PKCE")

    auth_ep = str(as_data["authorization_endpoint"])
    token_ep = str(as_data["token_endpoint"])
    reg_ep = str(as_data["registration_endpoint"]) if as_data.get("registration_endpoint") else None
    rev_ep = str(as_data["revocation_endpoint"]) if as_data.get("revocation_endpoint") else None

    for ep in (auth_ep, token_ep):
        if not _is_https(ep):
            raise DiscoveryFailed("授权地址不是 HTTPS")
    if reg_ep is not None and not _is_https(reg_ep):
        raise DiscoveryFailed("注册地址不是 HTTPS")
    if rev_ep is not None and not _is_https(rev_ep):
        raise DiscoveryFailed("撤销地址不是 HTTPS")

    auth_methods = [str(m) for m in (as_data.get("token_endpoint_auth_methods_supported") or []) if m]
    return OAuthMeta(
        resource=resource,
        issuer=issuer,
        authorization_endpoint=auth_ep,
        token_endpoint=token_ep,
        registration_endpoint=reg_ep,
        revocation_endpoint=rev_ep,
        scopes=scopes,
        token_endpoint_auth_methods_supported=auth_methods,
    )


@dataclass
class _PendingLogin:
    connector_id: str
    epoch: int
    verifier: str
    port: int
    deadline: float
    server: asyncio.AbstractServer | None = None


class OAuthFlows:
    def __init__(
        self,
        conn,
        store: ConnectorStore,
        keychain,
        settings,
        known: KnownSecrets,
        fetch: SafeFetch,
        *,
        notify: Callable[[str, dict[str, Any]], Awaitable[None]] | None = None,
        on_login: Callable[[str], Awaitable[None]] | None = None,
        clock: Callable[[], float] = time.time,
        bind_host: str = "127.0.0.1",
    ) -> None:
        self._conn = conn
        self._store = store
        self._keychain = keychain
        self._settings = settings
        self._known = known
        self._fetch = fetch
        self._notify = notify
        self._on_login = on_login
        self._clock = clock
        self._bind_host = bind_host

        self._locks: dict[str, asyncio.Lock] = {}
        self._pending: dict[str, _PendingLogin] = {}
        self._refreshing: dict[str, asyncio.Task[bool]] = {}

    def lock(self, connector_id: str) -> asyncio.Lock:
        lk = self._locks.get(connector_id)
        if lk is None:
            lk = asyncio.Lock()
            self._locks[connector_id] = lk
        return lk

    def bump_in_txn(self, connector_id: str) -> int:
        self._conn.execute(
            "UPDATE connectors SET auth_epoch = auth_epoch + 1 WHERE id=?",
            (connector_id,),
        )
        row = self._conn.execute("SELECT auth_epoch FROM connectors WHERE id=?", (connector_id,)).fetchone()
        if row is None:
            raise KeyError(connector_id)
        return int(row[0])

    def pending_states(self) -> int:
        return len(self._pending)

    def _close_pending_for(self, connector_id: str) -> None:
        for st, item in list(self._pending.items()):
            if item.connector_id == connector_id:
                self._pending.pop(st, None)
                if item.server is not None:
                    item.server.close()

    def _allow_local_for(self, c: dict[str, Any]) -> tuple[str, int] | None:
        if not c.get("local_ok") or not c.get("url"):
            return None
        u = httpx.URL(c["url"])
        if not u.host:
            return None
        port = u.port if u.port is not None else (443 if u.scheme.lower() == "https" else 80)
        return (u.host.lower(), port)

    async def _client_auth(self, connector_id: str, meta_dict: dict[str, Any]) -> tuple[dict[str, str], dict[str, str]]:
        client_id = str(meta_dict.get("client_id") or "")
        secret_key = f"connector:{connector_id}:client_secret"
        client_secret = await self._keychain.get(secret_key)
        if not client_secret:
            return ({"client_id": client_id} if client_id else {}, {})

        method = meta_dict.get("token_endpoint_auth_method")
        if not method:
            supported = meta_dict.get("token_endpoint_auth_methods_supported") or []
            if not supported or "client_secret_basic" in supported:
                method = "client_secret_basic"
            elif "client_secret_post" in supported:
                method = "client_secret_post"
            else:
                method = "client_secret_basic"
            meta_dict["token_endpoint_auth_method"] = method
            with transaction(self._conn):
                self._conn.execute(
                    "UPDATE connectors SET oauth_meta=? WHERE id=?",
                    (json.dumps(meta_dict, ensure_ascii=False), connector_id),
                )

        if method == "client_secret_post":
            return ({"client_id": client_id, "client_secret": client_secret}, {})
        enc_id = urllib.parse.quote(client_id, safe="")
        enc_sec = urllib.parse.quote(client_secret, safe="")
        token = base64.b64encode(f"{enc_id}:{enc_sec}".encode("utf-8")).decode("ascii")
        return ({}, {"Authorization": f"Basic {token}"})

    async def _revoke_token(self, connector_id: str, meta_dict: dict[str, Any], token: str, hint: str = "refresh_token") -> None:
        rev_ep = meta_dict.get("revocation_endpoint")
        if not rev_ep or not token:
            return
        try:
            form_auth, hdr_auth = await self._client_auth(connector_id, meta_dict)
            form = {"token": token, "token_type_hint": hint, **form_auth}
            await self._fetch.request(
                "POST",
                str(rev_ep),
                policy=Policy(Cred.SECRET),
                headers=hdr_auth,
                data=form,
            )
        except Exception:
            pass

    async def _start_loopback(self, preferred_port: int | None) -> tuple[asyncio.AbstractServer, int]:
        async def _handle_conn(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
            try:
                raw = await asyncio.wait_for(reader.readline(), timeout=5.0)
                line = raw.decode("utf-8", errors="replace").strip()
                parts = line.split(" ")
                method = parts[0] if parts else ""
                target = parts[1] if len(parts) > 1 else "/"
                parsed = urllib.parse.urlsplit(target)
                if method == "GET" and parsed.path == "/callback":
                    qs = dict(urllib.parse.parse_qsl(parsed.query))
                    body_text = await self.handle_callback(
                        qs.get("state", ""),
                        qs.get("code"),
                        qs.get("error"),
                    )
                    body_bytes = body_text.encode("utf-8")
                    resp = (
                        b"HTTP/1.1 200 OK\r\n"
                        b"Content-Type: text/plain; charset=utf-8\r\n"
                        b"Connection: close\r\n"
                        + f"Content-Length: {len(body_bytes)}\r\n\r\n".encode("ascii")
                        + body_bytes
                    )
                else:
                    resp = b"HTTP/1.1 404 Not Found\r\nConnection: close\r\nContent-Length: 0\r\n\r\n"
                writer.write(resp)
                await writer.drain()
            except Exception:
                pass
            finally:
                try:
                    writer.close()
                except Exception:
                    pass

        server: asyncio.AbstractServer | None = None
        if preferred_port:
            try:
                server = await asyncio.start_server(_handle_conn, self._bind_host, int(preferred_port))
            except OSError:
                server = None
        if server is None:
            server = await asyncio.start_server(_handle_conn, self._bind_host, 0)
        port = int(server.sockets[0].getsockname()[1])
        return server, port

    async def begin(
        self,
        connector_id: str,
        *,
        client_id: str | None = None,
        client_secret: str | None = None,
    ) -> LoginStart:
        async with self.lock(connector_id):
            c = self._store.get(connector_id)
            self._close_pending_for(connector_id)
            with transaction(self._conn):
                epoch = self.bump_in_txn(connector_id)

            meta_dict = _load_json_dict(c.get("oauth_meta"))
            if not meta_dict.get("authorization_endpoint") or not meta_dict.get("token_endpoint"):
                meta = await discover(c["url"], self._fetch, allow_local=self._allow_local_for(c))
                meta_dict.update(meta.to_json())

            if client_secret is not None:
                self._known.add(client_secret)
                skey = f"connector:{connector_id}:client_secret"
                await self._keychain.set(skey, client_secret)
                self._settings.mark_secret(skey)

            prev_port = meta_dict.get("redirect_port")
            server, port = await self._start_loopback(prev_port)
            redirect_uri = f"http://127.0.0.1:{port}/callback"

            cid_val = meta_dict.get("client_id") or client_id
            reg_ep = meta_dict.get("registration_endpoint")
            need_dcr = False
            if not cid_val:
                if reg_ep:
                    need_dcr = True
                else:
                    server.close()
                    raise NeedsClient("server does not support dynamic registration and no client_id provided")
            elif reg_ep and meta_dict.get("registered_dynamically") and prev_port != port:
                need_dcr = True

            if need_dcr and reg_ep:
                reg_body = {
                    "client_name": "MEgent",
                    "redirect_uris": [redirect_uri],
                    "grant_types": ["authorization_code", "refresh_token"],
                    "response_types": ["code"],
                    "token_endpoint_auth_method": "none",
                }
                try:
                    reg_resp = await self._fetch.request(
                        "POST",
                        str(reg_ep),
                        policy=Policy(Cred.SECRET),
                        json_body=reg_body,
                    )
                except Exception:
                    server.close()
                    raise
                if reg_resp.status not in (200, 201):
                    server.close()
                    raise DiscoveryFailed(f"动态注册失败（HTTP {reg_resp.status}）")
                reg_data = json.loads(reg_resp.body.decode("utf-8"))
                cid_val = str(reg_data["client_id"])
                meta_dict["client_id"] = cid_val
                meta_dict["redirect_port"] = port
                meta_dict["registered_dynamically"] = True
                if reg_data.get("token_endpoint_auth_method"):
                    meta_dict["token_endpoint_auth_method"] = str(reg_data["token_endpoint_auth_method"])
                if reg_data.get("client_secret"):
                    cs = str(reg_data["client_secret"])
                    self._known.add(cs)
                    skey = f"connector:{connector_id}:client_secret"
                    await self._keychain.set(skey, cs)
                    self._settings.mark_secret(skey)
            else:
                meta_dict["client_id"] = cid_val
                meta_dict["redirect_port"] = port

            with transaction(self._conn):
                self._conn.execute(
                    "UPDATE connectors SET oauth_meta=? WHERE id=?",
                    (json.dumps(meta_dict, ensure_ascii=False), connector_id),
                )

            state = secrets.token_urlsafe(24)
            verifier = secrets.token_urlsafe(48)
            digest = hashlib.sha256(verifier.encode("ascii")).digest()
            challenge = base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")

            q_params: dict[str, str] = {
                "response_type": "code",
                "client_id": str(cid_val),
                "redirect_uri": redirect_uri,
                "code_challenge": challenge,
                "code_challenge_method": "S256",
                "state": state,
                "resource": str(meta_dict["resource"]),
            }
            scopes = meta_dict.get("scopes") or []
            if scopes:
                q_params["scope"] = " ".join(str(s) for s in scopes)

            auth_ep = str(meta_dict["authorization_endpoint"])
            sep = "&" if "?" in auth_ep else "?"
            login_url = f"{auth_ep}{sep}{urllib.parse.urlencode(q_params)}"
            host = urllib.parse.urlsplit(auth_ep).hostname or ""

            self._pending[state] = _PendingLogin(
                connector_id=connector_id,
                epoch=epoch,
                verifier=verifier,
                port=port,
                deadline=self._clock() + OAUTH_LOGIN_TTL_S,
                server=server,
            )
            return LoginStart(url=login_url, host=host)

    async def handle_callback(self, state: str, code: str | None, error: str | None) -> str:
        item = self._pending.pop(state, None)
        if item is None:
            return tr("connector.login_stale")
        if item.server is not None:
            item.server.close()
        if self._clock() > item.deadline:
            return tr("connector.login_stale")
        if error:
            return f"登录未完成：{error}"
        if not code:
            return tr("connector.login_stale")

        cid = item.connector_id
        try:
            c = self._store.get(cid)
        except KeyError:
            return tr("connector.login_stale")
        meta_dict = _load_json_dict(c.get("oauth_meta"))
        token_ep = str(meta_dict.get("token_endpoint") or "")
        if not token_ep:
            return tr("connector.login_stale")

        redirect_uri = f"http://127.0.0.1:{item.port}/callback"
        form_auth, hdr_auth = await self._client_auth(cid, meta_dict)
        form = {
            "grant_type": "authorization_code",
            "code": code,
            "redirect_uri": redirect_uri,
            "code_verifier": item.verifier,
            "resource": str(meta_dict.get("resource") or ""),
            **form_auth,
        }
        try:
            resp = await self._fetch.request(
                "POST",
                token_ep,
                policy=Policy(Cred.SECRET),
                headers=hdr_auth,
                data=form,
            )
        except FetchRefused as exc:
            return f"换取令牌被拒绝：{exc.reason}"
        if resp.status != 200:
            return f"换取令牌失败（HTTP {resp.status}）"
        try:
            tok_data = json.loads(resp.body.decode("utf-8"))
        except Exception:
            return "换取令牌失败：回应格式不对"

        access = tok_data.get("access_token")
        refresh = tok_data.get("refresh_token")
        if not access:
            return "换取令牌失败：未返回访问令牌"

        expires_in = tok_data.get("expires_in")
        expires_at = (self._clock() + float(expires_in)) if expires_in is not None else None

        should_call_on_login = False
        async with self.lock(cid):
            try:
                cur = self._store.get(cid)
            except KeyError:
                cur = None
            valid_statuses = {"awaiting_login", "login_expired", "authorized", "installed"}
            if cur is None or cur["status"] not in valid_statuses or int(cur.get("auth_epoch", 0)) != item.epoch:
                await self._revoke_token(cid, meta_dict, str(refresh or access), "refresh_token" if refresh else "access_token")
                return tr("connector.login_stale")

            self._known.add(str(access))
            if refresh:
                self._known.add(str(refresh))
            payload = {
                "access_token": str(access),
                "refresh_token": str(refresh) if refresh else None,
                "token_type": str(tok_data.get("token_type") or "Bearer"),
                "expires_at": expires_at,
                "scope": tok_data.get("scope"),
            }
            skey = f"connector:{cid}:oauth"
            await self._keychain.set(skey, json.dumps(payload, ensure_ascii=False))
            self._settings.mark_secret(skey)

            funcs = self._store.functions(cid)
            new_status = "authorized" if (funcs and all(f["tier"] is not None for f in funcs)) else "installed"
            with transaction(self._conn):
                self.bump_in_txn(cid)
                self._conn.execute(
                    "UPDATE connectors SET status=?, login_notice_at=NULL WHERE id=?",
                    (new_status, cid),
                )
                record_event_in_txn(self._conn, cid, "user", "login")
            should_call_on_login = True

        if should_call_on_login and self._on_login is not None:
            await self._on_login(cid)
        return tr("connector.login_done_page")

    async def headers_for(self, connector_id: str) -> dict[str, str]:
        c = self._store.get(connector_id)
        auth = c.get("auth") or "none"
        if auth == "none":
            return {}
        if auth == "token":
            hdrs: dict[str, str] = {}
            for item in _load_json_list(c.get("headers")):
                name = str(item.get("name") or "") if isinstance(item, dict) else str(item)
                if not name:
                    continue
                val = await self._keychain.get(f"connector:{connector_id}:{name}")
                if val is None:
                    raise McpUnauthorized("")
                if name.lower() == "authorization" and not val.startswith("Bearer "):
                    val = f"Bearer {val}"
                hdrs[name] = val
            return hdrs

        # auth == "oauth"
        skey = f"connector:{connector_id}:oauth"
        raw = await self._keychain.get(skey)
        if not raw:
            raise McpUnauthorized("")
        try:
            tok = json.loads(raw)
        except Exception:
            raise McpUnauthorized("")
        expires_at = tok.get("expires_at")
        if expires_at is not None and float(expires_at) < self._clock() + 30.0:
            ok = await self.refresh(connector_id)
            if not ok:
                raise McpUnauthorized("")
            raw = await self._keychain.get(skey)
            if not raw:
                raise McpUnauthorized("")
            tok = json.loads(raw)
        access = tok.get("access_token")
        if not access:
            raise McpUnauthorized("")
        return {"authorization": f"Bearer {access}"}

    async def mark_expired(
        self,
        connector_id: str,
        *,
        expected_epoch: int | None = None,
        expected_refresh: str | None = None,
    ) -> None:
        notify_payload: tuple[str, dict[str, Any]] | None = None
        async with self.lock(connector_id):
            try:
                cur = self._store.get(connector_id)
            except KeyError:
                return
            if cur["status"] != "authorized":
                return
            if expected_epoch is not None and int(cur.get("auth_epoch", 0)) != expected_epoch:
                return
            if expected_refresh is not None:
                raw_now = await self._keychain.get(f"connector:{connector_id}:oauth")
                if not raw_now:
                    return
                try:
                    tok_now = json.loads(raw_now)
                except Exception:
                    return
                if tok_now.get("refresh_token") != expected_refresh:
                    return

            now = self._clock()
            last_notice = cur.get("login_notice_at")
            should_notify = (last_notice is None) or (float(last_notice) < now - LOGIN_EXPIRED_NOTICE_EVERY_S)
            with transaction(self._conn):
                if should_notify:
                    self._conn.execute(
                        "UPDATE connectors SET status='login_expired', login_notice_at=? WHERE id=?",
                        (now, connector_id),
                    )
                else:
                    self._conn.execute(
                        "UPDATE connectors SET status='login_expired' WHERE id=?",
                        (connector_id,),
                    )
                record_event_in_txn(self._conn, connector_id, "system", "expired")
            if should_notify and self._notify is not None:
                notify_payload = (
                    connector_id,
                    {"text_key": "connector.login_expired_card", "params": {"title": cur["title"]}},
                )

        if notify_payload is not None and self._notify is not None:
            await self._notify(notify_payload[0], notify_payload[1])

    async def refresh(self, connector_id: str) -> bool:
        task = self._refreshing.get(connector_id)
        if task is None or task.done():
            task = asyncio.create_task(self._do_refresh(connector_id))
            self._refreshing[connector_id] = task

            def _cleanup(_t: asyncio.Task[bool], cid: str = connector_id) -> None:
                if self._refreshing.get(cid) is _t:
                    self._refreshing.pop(cid, None)

            task.add_done_callback(_cleanup)
        return await asyncio.shield(task)

    async def _do_refresh(self, connector_id: str) -> bool:
        try:
            c = self._store.get(connector_id)
        except KeyError:
            return False
        epoch = int(c.get("auth_epoch", 0))
        meta_dict = _load_json_dict(c.get("oauth_meta"))
        token_ep = str(meta_dict.get("token_endpoint") or "")
        skey = f"connector:{connector_id}:oauth"
        raw = await self._keychain.get(skey)
        if not raw:
            await self.mark_expired(connector_id, expected_epoch=epoch)
            return False
        try:
            tok = json.loads(raw)
        except Exception:
            await self.mark_expired(connector_id, expected_epoch=epoch)
            return False
        r_used = tok.get("refresh_token")
        if not r_used or not token_ep:
            await self.mark_expired(connector_id, expected_epoch=epoch, expected_refresh=r_used)
            return False

        form_auth, hdr_auth = await self._client_auth(connector_id, meta_dict)
        form = {
            "grant_type": "refresh_token",
            "refresh_token": str(r_used),
            "resource": str(meta_dict.get("resource") or ""),
            **form_auth,
        }
        try:
            resp = await self._fetch.request(
                "POST",
                token_ep,
                policy=Policy(Cred.SECRET),
                headers=hdr_auth,
                data=form,
            )
        except FetchRefused as exc:
            if exc.reason in ("connect", "timeout"):
                return False
            await self.mark_expired(connector_id, expected_epoch=epoch, expected_refresh=str(r_used))
            return False

        if resp.status in (400, 401):
            await self.mark_expired(connector_id, expected_epoch=epoch, expected_refresh=str(r_used))
            return False
        if resp.status != 200:
            return False

        try:
            new_data = json.loads(resp.body.decode("utf-8"))
        except Exception:
            return False
        new_access = new_data.get("access_token")
        if not new_access:
            return False
        new_refresh = new_data.get("refresh_token") or r_used
        expires_in = new_data.get("expires_in")
        new_expires_at = (self._clock() + float(expires_in)) if expires_in is not None else tok.get("expires_at")

        async with self.lock(connector_id):
            try:
                cur = self._store.get(connector_id)
            except KeyError:
                cur = None
            raw_now = await self._keychain.get(skey)
            cur_refresh = None
            if raw_now:
                try:
                    cur_refresh = json.loads(raw_now).get("refresh_token")
                except Exception:
                    cur_refresh = None
            if (
                cur is None
                or cur["status"] != "authorized"
                or int(cur.get("auth_epoch", 0)) != epoch
                or cur_refresh != r_used
            ):
                await self._revoke_token(connector_id, meta_dict, str(new_refresh), "refresh_token")
                return False

            self._known.add(str(new_access))
            if new_refresh:
                self._known.add(str(new_refresh))
            updated = {
                "access_token": str(new_access),
                "refresh_token": str(new_refresh),
                "token_type": str(new_data.get("token_type") or tok.get("token_type") or "Bearer"),
                "expires_at": new_expires_at,
                "scope": new_data.get("scope", tok.get("scope")),
            }
            await self._keychain.set(skey, json.dumps(updated, ensure_ascii=False))
            self._settings.mark_secret(skey)
            return True

    async def refresh_due(self) -> int:
        rows = self._conn.execute(
            "SELECT id FROM connectors WHERE auth='oauth' AND status='authorized'"
        ).fetchall()
        refreshed = 0
        now = self._clock()
        for (cid,) in rows:
            raw = await self._keychain.get(f"connector:{cid}:oauth")
            if not raw:
                continue
            try:
                tok = json.loads(raw)
            except Exception:
                continue
            exp = tok.get("expires_at")
            if exp is not None and float(exp) < now + OAUTH_REFRESH_BEFORE_S:
                if await self.refresh(str(cid)):
                    refreshed += 1
        return refreshed

    async def logout(self, connector_id: str, *, removing: bool = False) -> None:
        meta_dict: dict[str, Any] = {}
        old_refresh: str | None = None
        async with self.lock(connector_id):
            try:
                c = self._store.get(connector_id)
                meta_dict = _load_json_dict(c.get("oauth_meta"))
            except KeyError:
                c = None

            skey = f"connector:{connector_id}:oauth"
            raw = await self._keychain.get(skey)
            if raw:
                try:
                    tok = json.loads(raw)
                    old_refresh = tok.get("refresh_token") or tok.get("access_token")
                except Exception:
                    old_refresh = None

            with transaction(self._conn):
                if c is not None:
                    self.bump_in_txn(connector_id)
                    if not removing:
                        self._conn.execute(
                            "UPDATE connectors SET status='awaiting_login' WHERE id=?",
                            (connector_id,),
                        )
                    record_event_in_txn(self._conn, connector_id, "user", "logout")

            await self._keychain.delete(skey)
            self._settings.unmark_secret(skey)
            self._close_pending_for(connector_id)

        if old_refresh:
            await self._revoke_token(connector_id, meta_dict, old_refresh, "refresh_token")
