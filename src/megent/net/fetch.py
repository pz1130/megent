"""统一安全取数函数 SafeFetch：只连公网、建连层固定 IP、按凭证类别管跳转（设计 §4.3、§5.6）。"""
from __future__ import annotations

import asyncio
import ipaddress
import os
import socket
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path
from typing import Any

import httpcore
import httpx

from megent.harness.limits import (
    NET_CONNECT_TIMEOUT_S,
    NET_MAX_REDIRECTS,
    NET_META_MAX_BYTES,
    NET_META_TIMEOUT_S,
)

_REDIRECT_CODES = frozenset({301, 302, 303, 307, 308})
_GET_REDIRECT_CODES = frozenset({301, 302, 303})


class FetchRefused(Exception):
    def __init__(self, reason: str, detail: str = "") -> None:
        self.reason = reason
        self.detail = detail
        super().__init__(f"{reason}: {detail}" if detail else reason)


class Cred(StrEnum):
    NONE = "none"
    SECRET = "secret"
    RESOURCE = "resource"


@dataclass(frozen=True)
class Policy:
    cred: Cred
    max_redirects: int = NET_MAX_REDIRECTS
    total_timeout_s: float | None = NET_META_TIMEOUT_S
    max_bytes: int = NET_META_MAX_BYTES
    allow_local: tuple[str, int] | None = None


@dataclass
class FetchResponse:
    status: int
    headers: httpx.Headers
    url: str
    body: bytes


Resolver = Callable[[str, int], Awaitable[list[str]]]


def is_public_ip(ip: str) -> bool:
    """只放行公网单播地址；IPv4 映射的 IPv6 按映射出的 IPv4 判断。"""
    try:
        addr = ipaddress.ip_address(ip)
    except ValueError:
        return False
    if isinstance(addr, ipaddress.IPv6Address) and addr.ipv4_mapped is not None:
        addr = addr.ipv4_mapped
    return bool(addr.is_global and not addr.is_multicast)


async def system_resolver(host: str, port: int) -> list[str]:
    loop = asyncio.get_running_loop()
    infos = await loop.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    seen: list[str] = []
    for _, _, _, _, sockaddr in infos:
        ip = str(sockaddr[0])
        if ip not in seen:
            seen.append(ip)
    return seen


class PinnedBackend(httpcore.AsyncNetworkBackend):
    """建连层固定 IP：连接池仍按域名分，只在开 TCP 时换成核过的 IP。"""

    def __init__(self, inner: httpcore.AsyncNetworkBackend | None = None) -> None:
        self._inner = inner or httpcore.AnyIOBackend()
        self._pins: dict[tuple[str, int], str] = {}

    def pin(self, host: str, port: int, ip: str) -> None:
        self._pins[(host.lower(), int(port))] = ip

    async def connect_tcp(
        self,
        host: str,
        port: int,
        timeout: float | None = None,
        local_address: str | None = None,
        socket_options: Any = None,
    ) -> httpcore.AsyncNetworkStream:
        ip = self._pins.get((host.lower(), int(port)))
        if ip is None:
            raise httpcore.ConnectError(f"no pinned address for {host}:{port}")
        return await self._inner.connect_tcp(
            ip, port, timeout=timeout, local_address=local_address, socket_options=socket_options
        )

    async def connect_unix_socket(self, *args: Any, **kwargs: Any) -> httpcore.AsyncNetworkStream:
        raise httpcore.ConnectError("unix sockets are disabled in SafeFetch")

    async def sleep(self, seconds: float) -> None:
        await self._inner.sleep(seconds)


class PinnedTransport(httpx.AsyncHTTPTransport):
    """httpx 0.28.1 专用：把底层连接池替换成使用 PinnedBackend 的 AsyncConnectionPool。"""

    def __init__(self, backend: PinnedBackend) -> None:
        super().__init__(http1=True, http2=False)
        self._pool = httpcore.AsyncConnectionPool(
            ssl_context=httpx.create_ssl_context(),
            network_backend=backend,
            http1=True,
            http2=False,
            max_connections=20,
            keepalive_expiry=30.0,
        )


def _origin_of(url: httpx.URL) -> tuple[str, str, int]:
    scheme = url.scheme.lower()
    host = (url.host or "").lower()
    port = url.port
    if port is None:
        port = 443 if scheme == "https" else (80 if scheme == "http" else 0)
    return scheme, host, port


def _is_loopback_ip(ip: str) -> bool:
    try:
        addr = ipaddress.ip_address(ip)
    except ValueError:
        return False
    if isinstance(addr, ipaddress.IPv6Address) and addr.ipv4_mapped is not None:
        addr = addr.ipv4_mapped
    return bool(addr.is_loopback)


class SafeFetch:
    def __init__(
        self,
        resolver: Resolver = system_resolver,
        transport: httpx.AsyncBaseTransport | None = None,
        backend: httpcore.AsyncNetworkBackend | None = None,
    ) -> None:
        self._resolver = resolver
        if transport is not None:
            self._pinned: PinnedBackend | None = None
            tx = transport
        else:
            self._pinned = PinnedBackend(backend)
            tx = PinnedTransport(self._pinned)
        self._client = httpx.AsyncClient(
            transport=tx,
            follow_redirects=False,
            trust_env=False,
        )

    async def aclose(self) -> None:
        await self._client.aclose()

    async def _check_hop(self, url: str, policy: Policy) -> tuple[httpx.URL, tuple[str, str, int]]:
        try:
            parsed = httpx.URL(url)
        except Exception as exc:
            raise FetchRefused("scheme", str(exc)) from exc
        scheme, host, port = _origin_of(parsed)
        if not host or port <= 0:
            raise FetchRefused("scheme", f"invalid url: {url}")

        local_ok = (
            policy.allow_local is not None
            and host in ("localhost", "127.0.0.1")
            and host == policy.allow_local[0].lower()
            and port == policy.allow_local[1]
        )
        if scheme == "https":
            pass
        elif scheme == "http":
            if not local_ok:
                raise FetchRefused("scheme", f"http not allowed: {url}")
        else:
            raise FetchRefused("scheme", f"unsupported scheme: {scheme}")

        try:
            ipaddress.ip_address(host)
            ips = [host]
        except ValueError:
            try:
                ips = await self._resolver(host, port)
            except Exception as exc:
                raise FetchRefused("resolve", str(exc)) from exc
        if not ips:
            raise FetchRefused("resolve", f"no address for {host}")

        if local_ok:
            if not all(_is_loopback_ip(ip) for ip in ips):
                raise FetchRefused("address", f"local host resolved to non-loopback: {ips}")
        else:
            if not all(is_public_ip(ip) for ip in ips):
                raise FetchRefused("address", f"non-public address refused: {ips}")

        if self._pinned is not None:
            self._pinned.pin(host, port, ips[0])
        return parsed, (scheme, host, port)

    async def _send_following(
        self,
        method: str,
        url: str,
        *,
        policy: Policy,
        headers: dict[str, str] | None = None,
        content: bytes | None = None,
        data: dict[str, str] | None = None,
        json_body: Any = None,
    ) -> tuple[httpx.Response, str]:
        cur_method = method.upper()
        cur_url = url
        cur_headers = dict(headers or {})
        cur_content = content
        cur_data = data
        cur_json = json_body
        initial_origin: tuple[str, str, int] | None = None

        for hop in range(policy.max_redirects + 1):
            parsed, origin = await self._check_hop(cur_url, policy)
            if initial_origin is None:
                initial_origin = origin

            self._client.cookies.clear()
            req = self._client.build_request(
                cur_method,
                cur_url,
                headers=cur_headers,
                content=cur_content,
                data=cur_data,
                json=cur_json,
                extensions={
                    "timeout": {
                        "connect": NET_CONNECT_TIMEOUT_S,
                        "read": None,
                        "write": NET_CONNECT_TIMEOUT_S,
                        "pool": NET_CONNECT_TIMEOUT_S,
                    }
                },
            )
            try:
                resp = await self._client.send(req, stream=True, follow_redirects=False)
            except (httpx.TimeoutException, TimeoutError) as exc:
                raise FetchRefused("timeout", str(exc)) from exc
            except (httpx.HTTPError, httpcore.NetworkError, OSError) as exc:
                raise FetchRefused("connect", str(exc)) from exc
            finally:
                self._client.cookies.clear()

            if resp.status_code in _REDIRECT_CODES and "location" in resp.headers:
                location = resp.headers["location"]
                await resp.aclose()
                if policy.cred is Cred.SECRET:
                    raise FetchRefused("redirect", "redirects not allowed for secret requests")
                if hop >= policy.max_redirects:
                    raise FetchRefused("redirect", "max redirects exceeded")
                next_url = str(parsed.join(location))
                if policy.cred is Cred.RESOURCE:
                    if _origin_of(httpx.URL(next_url)) != initial_origin:
                        raise FetchRefused("redirect", "cross-origin redirect not allowed for resource token")
                if resp.status_code in _GET_REDIRECT_CODES:
                    cur_method = "GET"
                    cur_content = None
                    cur_data = None
                    cur_json = None
                cur_url = next_url
                continue

            return resp, cur_url

        raise FetchRefused("redirect", "max redirects exceeded")

    async def request(
        self,
        method: str,
        url: str,
        *,
        policy: Policy,
        headers: dict[str, str] | None = None,
        content: bytes | None = None,
        data: dict[str, str] | None = None,
        json_body: Any = None,
    ) -> FetchResponse:
        async def _run() -> FetchResponse:
            resp, final_url = await self._send_following(
                method, url, policy=policy, headers=headers,
                content=content, data=data, json_body=json_body,
            )
            chunks: list[bytes] = []
            total = 0
            try:
                async for chunk in resp.aiter_bytes():
                    total += len(chunk)
                    if total > policy.max_bytes:
                        raise FetchRefused("too_big", f"response exceeded {policy.max_bytes} bytes")
                    chunks.append(chunk)
            except FetchRefused:
                raise
            except (httpx.TimeoutException, TimeoutError) as exc:
                raise FetchRefused("timeout", str(exc)) from exc
            except (httpx.HTTPError, httpcore.NetworkError, OSError) as exc:
                raise FetchRefused("connect", str(exc)) from exc
            finally:
                await resp.aclose()
            return FetchResponse(
                status=resp.status_code,
                headers=resp.headers,
                url=final_url,
                body=b"".join(chunks),
            )

        if policy.total_timeout_s is None:
            return await _run()
        try:
            async with asyncio.timeout(policy.total_timeout_s):
                return await _run()
        except TimeoutError as exc:
            raise FetchRefused("timeout", "request timed out") from exc

    @asynccontextmanager
    async def stream(
        self,
        method: str,
        url: str,
        *,
        policy: Policy,
        headers: dict[str, str] | None = None,
        json_body: Any = None,
    ) -> AsyncIterator[httpx.Response]:
        resp, _ = await self._send_following(
            method, url, policy=policy, headers=headers, json_body=json_body,
        )
        try:
            yield resp
        finally:
            await resp.aclose()

    async def download(self, url: str, dest: Path, *, policy: Policy) -> str:
        part = dest.with_suffix(dest.suffix + ".part")

        async def _run() -> str:
            resp, final_url = await self._send_following("GET", url, policy=policy)
            total = 0
            try:
                with open(part, "wb") as fh:
                    async for chunk in resp.aiter_bytes():
                        total += len(chunk)
                        if total > policy.max_bytes:
                            raise FetchRefused("too_big", f"download exceeded {policy.max_bytes} bytes")
                        fh.write(chunk)
            except BaseException:
                try:
                    if part.exists():
                        part.unlink()
                except OSError:
                    pass
                raise
            finally:
                await resp.aclose()
            os.replace(part, dest)
            return final_url

        if policy.total_timeout_s is None:
            return await _run()
        try:
            async with asyncio.timeout(policy.total_timeout_s):
                return await _run()
        except TimeoutError as exc:
            try:
                if part.exists():
                    part.unlink()
            except OSError:
                pass
            raise FetchRefused("timeout", "download timed out") from exc
