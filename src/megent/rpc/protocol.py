"""本机接口的线上格式：JSON-RPC 2.0，一行一个对象（附录 E）。"""
import json
from typing import Any

MAX_LINE = 16 * 1024 * 1024        # 一行（不含结尾换行）最多 16 MiB，服务端、客户端一样

INVALID_REQUEST = -32600
METHOD_NOT_FOUND = -32601
INVALID_PARAMS = -32602
INTERNAL = -32603
STALE_LEASE = -32001
UNAUTHORIZED = -32003
PARKED = -32011


class RpcError(Exception):
    def __init__(self, code: int, message: str, data: Any = None):
        super().__init__(code, message)
        self.code = code
        self.message = message
        self.data = data

    def __str__(self) -> str:
        return f"[{self.code}] {self.message}"

    def to_dict(self) -> dict:
        d = {"code": self.code, "message": self.message}
        if self.data is not None:
            d["data"] = self.data
        return d


def encode(obj) -> bytes:
    return json.dumps(obj, ensure_ascii=False, separators=(",", ":")).encode("utf-8") + b"\n"


def line_too_long(line: bytes) -> bool:
    """`line` 是 encode() 的结果（带结尾换行）；去掉换行后超过 MAX_LINE 就算超长。"""
    return len(line) - 1 > MAX_LINE


def decode(line: bytes) -> dict:
    try:
        obj = json.loads(line)
    except (ValueError, UnicodeDecodeError):
        raise RpcError(INVALID_REQUEST, "invalid json") from None
    if not isinstance(obj, dict):
        raise RpcError(INVALID_REQUEST, "not a json object")
    return obj
