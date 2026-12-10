"""取 unix 套接字对端的进程号和审计令牌（macOS）。签名核验（第 3.1 节"只认签过名的客户端"）。"""
import logging
import socket
import struct
from dataclasses import dataclass
from typing import Callable

import Security
from Foundation import NSData

from megent.logs import log_event

log = logging.getLogger("megent.rpc")

# 对照本机 <sys/un.h> 核实过
SOL_LOCAL = 0
LOCAL_PEERPID = 2
LOCAL_PEERTOKEN = 6
AUDIT_TOKEN_SIZE = 32


@dataclass(frozen=True)
class PeerInfo:
    pid: int
    audit_token: bytes


def peer_info(sock: socket.socket) -> PeerInfo:
    pid = struct.unpack("i", sock.getsockopt(SOL_LOCAL, LOCAL_PEERPID, 4))[0]
    audit_token = sock.getsockopt(SOL_LOCAL, LOCAL_PEERTOKEN, AUDIT_TOKEN_SIZE)
    return PeerInfo(pid=pid, audit_token=audit_token)


def check_code_requirement(audit_token: bytes, requirement: str) -> bool:
    """用审计令牌（不用 pid，免得 pid 被复用）取对方的代码，核对它满足签名要求。任何一步出错都算不满足。"""
    attrs = {Security.kSecGuestAttributeAudit: NSData.dataWithBytes_length_(audit_token, len(audit_token))}
    status, code = Security.SecCodeCopyGuestWithAttributes(None, attrs, Security.kSecCSDefaultFlags, None)
    if status != 0 or code is None:
        return False
    status, req = Security.SecRequirementCreateWithString(requirement, Security.kSecCSDefaultFlags, None)
    if status != 0 or req is None:
        return False
    return Security.SecCodeCheckValidity(code, Security.kSecCSDefaultFlags, req) == 0


class ClientAuthorizer:
    """客户端套接字的授权：要求为空（还没 trust-client）一律拒绝。"""

    def __init__(self, requirement_getter: Callable[[], str | None], check=check_code_requirement):
        self._requirement_getter = requirement_getter
        self._check = check

    async def authorize(self, peer: PeerInfo):
        from megent.rpc.server import Principal      # 放这里是避免和 server.py 循环导入
        requirement = self._requirement_getter()
        if requirement and self._check(peer.audit_token, requirement):
            return Principal(kind="client", pid=peer.pid)
        log_event(log, "rpc.client_rejected", pid=peer.pid)
        return None
