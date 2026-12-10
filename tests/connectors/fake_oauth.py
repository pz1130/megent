import json
import urllib.parse

import httpx

from tests.connectors.fake_remote import FakeRemote


class FakeAuth:
    """mcp.example 是连接器，as.example 是授权服务器。"""

    def __init__(
        self,
        *,
        dcr=True,
        rotate=False,
        give_refresh_on_refresh=True,
        issuer="https://as.example",
        token_redirect=None,
        s256=True,
        auth_methods=None,
    ):
        self.dcr, self.rotate, self.give_refresh = dcr, rotate, give_refresh_on_refresh
        self.issuer, self.token_redirect, self.s256 = issuer, token_redirect, s256
        self.registered, self.token_posts, self.revoked = [], [], []
        self.auth_methods, self.token_auth = auth_methods, []
        self.n = 0
        self.remote = FakeRemote("json", token="A1")
        self.fail_refresh = False
        self.token_gate = None

    async def handler(self, req: httpx.Request) -> httpx.Response:
        host, path = req.headers["host"], req.url.path
        if host == "mcp.example" and path == "/.well-known/oauth-protected-resource/mcp":
            return httpx.Response(
                200,
                json={
                    "resource": "https://mcp.example/mcp",
                    "authorization_servers": ["https://as.example"],
                    "scopes_supported": ["read"],
                },
            )
        if host == "as.example" and path == "/.well-known/oauth-authorization-server":
            meta = {
                "issuer": self.issuer,
                "authorization_endpoint": "https://as.example/authorize",
                "token_endpoint": "https://as.example/token",
                "revocation_endpoint": "https://as.example/revoke",
                "code_challenge_methods_supported": ["S256"] if self.s256 else ["plain"],
            }
            if self.dcr:
                meta["registration_endpoint"] = "https://as.example/register"
            if self.auth_methods:
                meta["token_endpoint_auth_methods_supported"] = self.auth_methods
            return httpx.Response(200, json=meta)
        if host == "as.example" and path == "/register":
            body = json.loads(req.content)
            self.registered.append(body)
            return httpx.Response(201, json={"client_id": f"cid-{len(self.registered)}"})
        if host == "as.example" and path == "/token":
            if self.token_gate is not None:
                await self.token_gate.wait()
            if self.token_redirect:
                return httpx.Response(307, headers={"location": self.token_redirect})
            form = dict(urllib.parse.parse_qsl(req.content.decode()))
            self.token_posts.append(form)
            self.token_auth.append(req.headers.get("authorization"))
            if form["grant_type"] == "refresh_token":
                if self.fail_refresh:
                    return httpx.Response(400, json={"error": "invalid_grant"})
                self.n += 1
                out = {"access_token": f"A{self.n + 1}", "token_type": "Bearer", "expires_in": 3600}
                if self.give_refresh:
                    out["refresh_token"] = f"R{self.n + 1}" if self.rotate else form["refresh_token"]
                self.remote.token = out["access_token"]
                return httpx.Response(200, json=out)
            return httpx.Response(
                200,
                json={"access_token": "A1", "refresh_token": "R1", "token_type": "Bearer", "expires_in": 3600},
            )
        if host == "as.example" and path == "/revoke":
            self.revoked.append(dict(urllib.parse.parse_qsl(req.content.decode())))
            return httpx.Response(200)
        if host == "mcp.example":
            return await self.remote.handler(req)
        return httpx.Response(404)
