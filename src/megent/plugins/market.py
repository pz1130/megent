"""读插件市场清单，把能拿的插件标成同仓库文件夹或 GitHub 地址。"""
from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlparse


@dataclass(frozen=True)
class MarketEntry:
    name: str
    description: str
    source_kind: str
    source: str
    why: str | None


def _inside(root: Path, rel: str) -> Path | None:
    if rel.startswith("/") or rel.startswith("~"):
        return None
    path = (root / rel).resolve()
    try:
        path.relative_to(root.resolve())
    except ValueError:
        return None
    return path


def _github_from_repo(repo: str, ref: str | None = None, path: str | None = None) -> str:
    repo = repo.strip().strip("/")
    if repo.endswith(".git"):
        repo = repo[:-4]
    url = f"https://github.com/{repo}"
    if ref or path:
        url += "/tree/" + (ref or "HEAD")
        if path:
            url += "/" + path.strip("/")
    return url


def _github_from_git_url(url: str, ref: str | None = None, path: str | None = None) -> str | None:
    parsed = urlparse(url)
    if parsed.hostname not in ("github.com", "www.github.com"):
        return None
    parts = [p for p in parsed.path.split("/") if p]
    if len(parts) < 2:
        return None
    repo = "/".join(parts[:2])
    if repo.endswith(".git"):
        repo = repo[:-4]
    return _github_from_repo(repo, ref, path)


def _one(root: Path, item: dict) -> MarketEntry | None:
    name = str(item.get("name") or "").strip()
    if not name:
        return None
    description = str(item.get("description") or "")
    raw = item.get("source")
    unsupported = MarketEntry(name, description, "unsupported", "", "plugin.market.unsupported_source")
    if isinstance(raw, str):
        rel = raw[2:] if raw.startswith("./") else raw
        path = _inside(root, rel)
        if path is None or not path.is_dir():
            return unsupported
        return MarketEntry(name, description, "local", rel, None)
    if not isinstance(raw, dict):
        return unsupported
    kind = str(raw.get("source") or "")
    if kind == "local":
        rel = str(raw.get("path") or "")
        rel = rel[2:] if rel.startswith("./") else rel
        path = _inside(root, rel)
        if path is None or not path.is_dir():
            return unsupported
        return MarketEntry(name, description, "local", rel, None)
    if kind == "github":
        repo = str(raw.get("repo") or "")
        if not repo or "/" not in repo:
            return unsupported
        return MarketEntry(name, description, "github", _github_from_repo(repo, raw.get("ref"), raw.get("path")), None)
    if kind in ("url", "git-subdir"):
        url = str(raw.get("url") or "")
        built = _github_from_git_url(url, raw.get("ref"), raw.get("path") if kind == "git-subdir" else None)
        if built is None:
            return unsupported
        return MarketEntry(name, description, "github", built, None)
    return unsupported


def read_market(root: Path) -> list[MarketEntry]:
    path = root / ".claude-plugin" / "marketplace.json"
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return []
    plugins = data.get("plugins") if isinstance(data, dict) else None
    if not isinstance(plugins, list):
        return []
    out: list[MarketEntry] = []
    for item in plugins:
        if isinstance(item, dict):
            entry = _one(root, item)
            if entry is not None:
                out.append(entry)
    return out


def resolve_market_source(root: Path, entry: MarketEntry) -> Path:
    if entry.source_kind != "local":
        raise ValueError("这种来源暂不支持")
    path = _inside(root, entry.source)
    if path is None or not path.is_dir():
        raise ValueError("这种来源暂不支持")
    return path
