import io
import zipfile

import httpx
import pytest

from megent.net.fetch import FetchRefused, SafeFetch
from megent.skills.fetch import UrlRefused, download_skill, resolve_skill_url


@pytest.mark.parametrize(
    "url,expected",
    [
        ("https://github.com/acme/skills", ("https://codeload.github.com/acme/skills/zip/HEAD", None)),
        ("https://github.com/acme/skills.git", ("https://codeload.github.com/acme/skills/zip/HEAD", None)),
        ("https://github.com/acme/skills/tree/main/ppt/maker", ("https://codeload.github.com/acme/skills/zip/main", "ppt/maker")),
        ("https://github.com/acme/skills/blob/v2/ppt/SKILL.md", ("https://codeload.github.com/acme/skills/zip/v2", "ppt")),
        ("https://example.com/files/ppt.zip", ("https://example.com/files/ppt.zip", None)),
    ],
)
def test_resolve(url, expected):
    assert resolve_skill_url(url) == expected


@pytest.mark.parametrize("url", ["http://github.com/a/b", "https://example.com/page.html", "ftp://x/y.zip"])
def test_resolve_refused(url):
    with pytest.raises(UrlRefused):
        resolve_skill_url(url)


async def test_download_redirect_to_internal_refused(tmp_path):
    hits = []

    def handler(req):
        hits.append(req.url.host)
        return httpx.Response(302, headers={"location": "https://meta.internal/latest"})

    async def resolve(host, port):
        return {
            "github.com": ["140.82.112.3"],
            "codeload.github.com": ["140.82.112.10"],
            "meta.internal": ["169.254.169.254"],
        }[host]

    with pytest.raises(FetchRefused) as e:
        await download_skill(
            "https://codeload.github.com/a/b/zip/HEAD",
            tmp_path / "s.zip",
            SafeFetch(resolver=resolve, transport=httpx.MockTransport(handler)),
        )
    assert e.value.reason == "address" and hits == ["codeload.github.com"]


async def test_download_follows_github_redirect(tmp_path):
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("b-main/SKILL.md", "---\nname: b\ndescription: d\n---\n")

    def handler(req):
        if req.headers["host"] == "github.com":
            return httpx.Response(302, headers={"location": "https://codeload.github.com/a/b/zip/HEAD"})
        return httpx.Response(200, content=buf.getvalue())

    async def resolve(host, port):
        return {"github.com": ["140.82.112.3"], "codeload.github.com": ["140.82.112.10"]}[host]

    await download_skill(
        "https://github.com/a/b/archive/HEAD.zip",
        tmp_path / "s.zip",
        SafeFetch(resolver=resolve, transport=httpx.MockTransport(handler)),
    )
    assert zipfile.is_zipfile(tmp_path / "s.zip")
