"""Skill pack URL resolution (GitHub repo/tree/blob or .zip) and SafeFetch download."""
from __future__ import annotations

import urllib.parse
from pathlib import Path

from megent.harness.limits import (
    SKILL_DOWNLOAD_MAX_REDIRECTS,
    SKILL_DOWNLOAD_TIMEOUT_S,
    SKILL_MAX_BYTES,
)
from megent.net.fetch import Cred, Policy, SafeFetch


class UrlRefused(Exception):
    """User-facing reason why a skill URL is not supported."""


def resolve_skill_url(url: str) -> tuple[str, str | None]:
    """Resolve a user-supplied skill URL into `(download_zip_url, subdir_or_None)`.

    Known limitation: for GitHub `tree/<ref>/...` and `blob/<ref>/...` URLs,
    `<ref>` is taken as the single path segment immediately after `tree`/`blob`
    (branch names containing slashes are not disambiguated).
    """
    parts = urllib.parse.urlsplit((url or "").strip())
    if parts.scheme.lower() != "https" or not parts.hostname:
        raise UrlRefused("只认 https 的 .zip 地址，或 GitHub 仓库地址")

    host = parts.hostname.lower()
    segs = [s for s in parts.path.split("/") if s]

    if host == "github.com":
        if len(segs) == 2:
            owner, repo = segs[0], segs[1]
            if repo.endswith(".git"):
                repo = repo[:-4]
            if owner and repo:
                return f"https://codeload.github.com/{owner}/{repo}/zip/HEAD", None
        elif len(segs) >= 4 and segs[2] in ("tree", "blob"):
            owner, repo, kind, ref = segs[0], segs[1], segs[2], segs[3]
            if repo.endswith(".git"):
                repo = repo[:-4]
            rest = segs[4:]
            if kind == "blob":
                if not rest or rest[-1] != "SKILL.md":
                    raise UrlRefused("只认 .zip 地址，或 GitHub 仓库、仓库里某个文件夹的地址")
                rest = rest[:-1]
            subdir = "/".join(rest) if rest else None
            return f"https://codeload.github.com/{owner}/{repo}/zip/{ref}", subdir

    if parts.path.lower().endswith(".zip"):
        return url.strip(), None

    raise UrlRefused("只认 .zip 地址，或 GitHub 仓库、仓库里某个文件夹的地址")


async def download_skill(
    url: str,
    dest: Path,
    fetch: SafeFetch,
    *,
    max_bytes: int = SKILL_MAX_BYTES,
    timeout_s: float = SKILL_DOWNLOAD_TIMEOUT_S,
) -> None:
    policy = Policy(
        cred=Cred.NONE,
        max_redirects=SKILL_DOWNLOAD_MAX_REDIRECTS,
        total_timeout_s=timeout_s,
        max_bytes=max_bytes,
    )
    await fetch.download(url, dest, policy=policy)
