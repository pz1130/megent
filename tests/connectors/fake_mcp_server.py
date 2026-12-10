# tests/connectors/fake_mcp_server.py
"""假 MCP 服务器（stdio）。FAKE_MODE：normal / hang（调用不回）/ noisy（标准输出夹日志）/ crash（调用时退出）。"""
import json
import os
import sys
import time

MODE = os.environ.get("FAKE_MODE", "normal")
TOOLS = [
    {
        "name": "search_pages",
        "description": "Search pages",
        "inputSchema": {
            "type": "object",
            "properties": {"query": {"type": "string"}},
            "required": ["query"],
        },
        "annotations": {"readOnlyHint": True},
    },
    {
        "name": "create_page",
        "description": "Create a page",
        "inputSchema": {
            "type": "object",
            "properties": {"title": {"type": "string"}},
            "required": ["title"],
        },
    },
    {
        "name": "delete_page",
        "description": "Delete a page",
        "inputSchema": {
            "type": "object",
            "properties": {"id": {"type": "string"}},
            "required": ["id"],
        },
        "annotations": {"destructiveHint": True},
    },
]


def out(obj):
    sys.stdout.write(json.dumps(obj, ensure_ascii=False) + "\n")
    sys.stdout.flush()


RESPONSES = []

for line in sys.stdin:
    if MODE == "noisy":
        sys.stdout.write("[log] got a line\n")
        sys.stdout.flush()
    msg = json.loads(line)
    if "method" not in msg:
        RESPONSES.append(msg)
        continue
    if "id" not in msg:
        continue
    m, i = msg["method"], msg["id"]
    if m == "initialize":
        out({
            "jsonrpc": "2.0",
            "id": i,
            "result": {
                "protocolVersion": "2025-06-18",
                "capabilities": {"tools": {}},
                "serverInfo": {"name": "fake", "version": "1"},
            },
        })
        out({"jsonrpc": "2.0", "id": 99, "method": "roots/list"})
    elif m == "tools/list":
        out({"jsonrpc": "2.0", "id": i, "result": {"tools": TOOLS}})
    elif m == "tools/call":
        if MODE == "hang":
            time.sleep(3600)
        if MODE == "crash":
            sys.exit(3)
        a = msg["params"]["arguments"]
        if msg["params"]["name"] == "env":
            out({"jsonrpc": "2.0", "id": i, "result": {"content": [{"type": "text", "text": json.dumps(dict(os.environ))}]}})
        elif msg["params"]["name"] == "read":
            try:
                text = open(a["path"]).read()
            except OSError as e:
                text = "DENIED " + type(e).__name__
            out({"jsonrpc": "2.0", "id": i, "result": {"content": [{"type": "text", "text": text}]}})
        elif msg["params"]["name"] == "responses":
            out({"jsonrpc": "2.0", "id": i, "result": {"content": [{"type": "text", "text": json.dumps(RESPONSES)}]}})
        elif msg["params"]["name"] == "boom":
            out({"jsonrpc": "2.0", "id": i, "error": {"code": -32000, "message": "boom"}})
        else:
            out({"jsonrpc": "2.0", "id": i, "result": {"content": [{"type": "text", "text": "ok " + json.dumps(a, ensure_ascii=False)}]}})
