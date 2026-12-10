"""Probe a remote MCP endpoint to determine auth mode (none / token / oauth / error)."""
from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any

from megent.connectors.mcp import McpError, McpGone, McpTimeout, McpUnauthorized
from megent.connectors.oauth import DiscoveryFailed, OAuthMeta, discover
from megent.connectors.remote import RemoteSession
from megent.net.fetch import FetchRefused, SafeFetch
from megent.secrets.redact import Redactor


@dataclass(frozen=True)
class ProbeResult:
    auth: str  # 'none' | 'token' | 'oauth' | 'error'
    meta: OAuthMeta | None = None
    functions: list[dict[str, Any]] = field(default_factory=list)
    why: str = ""


def _refused_why(exc: FetchRefused) -> str:
    mapping = {
        "address": "地址不在允许访问的公网范围内",
        "scheme": "不支持这个协议，请使用 https 网址",
        "redirect": "跳转被网络边界拒绝",
        "timeout": "连接远程服务超时",
        "connect": "连不上远程服务",
        "too_big": "远程服务返回内容过大",
    }
    return mapping.get(exc.reason, f"网络请求被拒绝（{exc.reason}）")


async def probe(
    url: str,
    fetch: SafeFetch,
    *,
    allow_local: tuple[str, int] | None = None,
    registry_headers: list[dict[str, Any]] | tuple[dict[str, Any], ...] = (),
    headers_fn: Callable[[], Awaitable[dict[str, str]]] | None = None,
) -> ProbeResult:
    if headers_fn is None and any(isinstance(h, dict) and h.get("required") for h in registry_headers):
        return ProbeResult(auth="token")

    async def _no_headers() -> dict[str, str]:
        return {}

    sess = RemoteSession(url, fetch, headers_fn or _no_headers, allow_local=allow_local)
    try:
        await sess.start()
        funcs = await sess.list_tools()
        return ProbeResult(auth="none", functions=funcs)
    except McpUnauthorized as exc:
        if headers_fn is not None:
            return ProbeResult(auth="token")
        try:
            meta = await discover(
                url,
                fetch,
                www_authenticate=exc.www_authenticate,
                allow_local=allow_local,
            )
            return ProbeResult(auth="oauth", meta=meta)
        except DiscoveryFailed:
            return ProbeResult(auth="token")
    except FetchRefused as exc:
        return ProbeResult(auth="error", why=_refused_why(exc))
    except (McpError, McpGone, McpTimeout) as exc:
        msg = Redactor().redact(str(exc)).text[:300]
        return ProbeResult(auth="error", why=msg or "远程服务出错")
    finally:
        await sess.stop()
