"""给 httpx.MockTransport 用的假 MCP 远程服务。mode: 'json' | 'sse' | 'legacy'。"""
import asyncio
import json

import httpx

TOOLS = [
    {"name": "search", "description": "find", "inputSchema": {"type": "object"}, "annotations": {"readOnlyHint": True}},
    {"name": "create", "description": "make", "inputSchema": {"type": "object"}},
]


class FakeRemote:
    def __init__(
        self,
        mode="json",
        token=None,
        sse_extra=(),
        slow_s=0.0,
        drop_after_head=False,
        heartbeat_every_s=0.0,
        fail_after_commit=None,
    ):
        self.mode, self.token, self.sse_extra, self.slow_s = mode, token, list(sse_extra), slow_s
        self.drop_after_head, self.heartbeat_every_s = drop_after_head, heartbeat_every_s
        self.calls, self.cancelled, self.server_request_answers, self.deleted = [], [], [], 0
        self.session, self.expired, self.inits = "sess-1", False, 0
        self.fail_after_commit = fail_after_commit
        self.fail_methods = {}

    def _result(self, msg):
        m = msg.get("method")
        if m == "initialize":
            return {"protocolVersion": "2025-06-18", "capabilities": {}, "serverInfo": {"name": "fake"}}
        if m == "tools/list":
            return {"tools": TOOLS}
        if m == "tools/call":
            self.calls.append(msg["params"])
            return {"content": [{"type": "text", "text": f"ok {json.dumps(msg['params']['arguments'], ensure_ascii=False)}"}]}
        return {}

    async def handler(self, req: httpx.Request) -> httpx.Response:
        if self.token and req.headers.get("authorization") != f"Bearer {self.token}":
            return httpx.Response(
                401,
                headers={"www-authenticate": 'Bearer resource_metadata="https://mcp.example/.well-known/oauth-protected-resource"'},
            )
        if req.method == "DELETE":
            self.deleted += 1
            return httpx.Response(200)
        msg = json.loads(req.content or b"{}")
        if isinstance(msg, dict) and msg.get("method") == "initialize":
            self.inits += 1
            self.expired = False
            self.session = f"sess-{self.inits}"
        elif self.expired and req.headers.get("mcp-session-id"):
            return httpx.Response(404)
        if isinstance(msg, dict) and msg.get("method") == "notifications/cancelled":
            self.cancelled.append(msg["params"])
            return httpx.Response(202)
        if isinstance(msg, dict) and "method" not in msg and "error" in msg:
            self.server_request_answers.append(msg)
            return httpx.Response(202)
        if isinstance(msg, dict) and msg.get("method", "").startswith("notifications/"):
            return httpx.Response(202)
        if msg.get("method") in self.fail_methods:
            return httpx.Response(self.fail_methods[msg["method"]])
        reply = {"jsonrpc": "2.0", "id": msg["id"], "result": self._result(msg)}
        if self.fail_after_commit and msg.get("method") == "tools/call":
            return httpx.Response(self.fail_after_commit)
        headers = {"mcp-session-id": self.session}
        if self.mode == "json":
            if self.slow_s:
                await asyncio.sleep(self.slow_s)
            return httpx.Response(200, json=reply, headers=headers)

        async def stream():
            for chunk in self.sse_extra:
                yield chunk
            if self.drop_after_head:
                raise httpx.ReadError("dropped")
            waited = 0.0
            while waited < self.slow_s:
                step = self.heartbeat_every_s or self.slow_s
                await asyncio.sleep(step)
                waited += step
                if self.heartbeat_every_s:
                    yield b": hb\n\n"
            yield f"event: message\ndata: {json.dumps(reply)}\n\n".encode()

        return httpx.Response(200, content=stream(), headers={**headers, "content-type": "text/event-stream"})
