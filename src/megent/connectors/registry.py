"""Official MCP Registry client filtering local stdio npm/PyPI connectors."""
from __future__ import annotations

import asyncio
import json
import urllib.parse
import urllib.request
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any

from megent.harness.limits import REGISTRY_LIMIT, REGISTRY_URL


@dataclass(frozen=True)
class RegistryEntry:
    name: str
    title: str
    description: str
    version: str
    source: str
    package: str
    env: list[dict[str, Any]]
    args: list[str] = field(default_factory=list)
    remote_url: str | None = None
    remote_type: str | None = None
    headers: list[dict[str, Any]] = field(default_factory=list)
    bin: str | None = None


def _default_fetch(url: str) -> dict[str, Any]:
    req = urllib.request.Request(url, headers={"Accept": "application/json", "User-Agent": "MEgent/3"})
    with urllib.request.urlopen(req, timeout=20.0) as resp:
        return json.loads(resp.read().decode("utf-8"))


def _parse_entry(raw_item: dict[str, Any]) -> RegistryEntry | None:
    srv = raw_item.get("server") if isinstance(raw_item.get("server"), dict) else raw_item
    if not isinstance(srv, dict):
        return None
    name = str(srv.get("name") or "").strip()
    if not name:
        return None
    packages = srv.get("packages") or ()
    chosen = None
    for pkg in packages:
        if not isinstance(pkg, dict):
            continue
        reg_type = pkg.get("registryType")
        transport = pkg.get("transport") or {}
        if reg_type in ("npm", "pypi") and transport.get("type") == "stdio":
            chosen = pkg
            break
    if chosen is None:
        remotes = srv.get("remotes") or ()
        chosen_remote = None
        for rem in remotes:
            if not isinstance(rem, dict):
                continue
            rtype = rem.get("type")
            rurl = str(rem.get("url") or "").strip()
            if rtype in ("streamable-http", "sse") and rurl.startswith("https://"):
                chosen_remote = rem
                break
        if chosen_remote is None:
            return None
        headers = [
            {
                "name": str(h["name"]),
                "description": str(h.get("description") or ""),
                "required": bool(h.get("isRequired", h.get("required", False))),
                "secret": bool(h.get("isSecret", h.get("secret", True))),
            }
            for h in (chosen_remote.get("headers") or ())
            if isinstance(h, dict) and h.get("name")
        ]
        return RegistryEntry(
            name=name,
            title=name.rsplit("/", 1)[-1],
            description=str(srv.get("description") or ""),
            version=str(srv.get("version") or "remote").strip() or "remote",
            source="remote",
            package="",
            env=[],
            args=[],
            remote_url=str(chosen_remote["url"]).strip(),
            remote_type=str(chosen_remote["type"]),
            headers=headers,
        )

    package = str(chosen.get("identifier") or "").strip()
    if not package:
        return None
    version = str(chosen.get("version") or srv.get("version") or "").strip()
    if not version:
        return None

    env = [
        {
            "name": str(v["name"]),
            "description": str(v.get("description") or ""),
            "required": bool(v.get("isRequired")),
            "secret": bool(v.get("isSecret")),
        }
        for v in (chosen.get("environmentVariables") or ())
        if isinstance(v, dict) and v.get("name")
    ]
    args = [
        str(a["value"])
        for a in (chosen.get("packageArguments") or ())
        if isinstance(a, dict) and a.get("type") == "positional" and a.get("value") is not None
    ]
    return RegistryEntry(
        name=name,
        title=name.rsplit("/", 1)[-1],
        description=str(srv.get("description") or ""),
        version=version,
        source=str(chosen["registryType"]),
        package=package,
        env=env,
        args=args,
    )


class Registry:
    """Queries the official MCP server registry for local npm/PyPI stdio packages."""

    def __init__(self, fetch: Callable[[str], Awaitable[dict[str, Any]]] | None = None) -> None:
        self._fetch = fetch

    async def _get_json(self, url: str) -> dict[str, Any]:
        if self._fetch is not None:
            return await self._fetch(url)
        return await asyncio.to_thread(_default_fetch, url)

    async def search(self, query: str) -> list[RegistryEntry]:
        q = urllib.parse.quote(query, safe="")
        data = await self._get_json(f"{REGISTRY_URL}?search={q}&limit={REGISTRY_LIMIT}")
        entries: list[RegistryEntry] = []
        for item in data.get("servers") or ():
            entry = _parse_entry(item)
            if entry is not None:
                entries.append(entry)
        return entries

    async def get(self, name: str, version: str | None = None) -> RegistryEntry | None:
        q = urllib.parse.quote(name, safe="")
        data = await self._get_json(f"{REGISTRY_URL}?search={q}&limit=50")
        for item in data.get("servers") or ():
            entry = _parse_entry(item)
            if entry is None or entry.name != name:
                continue
            if version is not None and entry.version != version:
                continue
            return entry
        return None
