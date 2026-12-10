import asyncio, socket
import pytest
from megent.rpc.peer import peer_info, check_code_requirement, ClientAuthorizer
from megent.rpc.server import RpcServer
from megent.rpc.client import RpcClient

def test_python_process_fails_client_requirement():
    a, b = socket.socketpair(socket.AF_UNIX)
    assert check_code_requirement(peer_info(a).audit_token, 'identifier "com.megent.client"') is False

def test_malformed_requirement_is_false():
    a, b = socket.socketpair(socket.AF_UNIX)
    assert check_code_requirement(peer_info(a).audit_token, "this is not a requirement (") is False

async def test_no_requirement_rejects_everyone():
    a, b = socket.socketpair(socket.AF_UNIX)
    auth = ClientAuthorizer(lambda: None, check=lambda tok, req: True)
    assert await auth.authorize(peer_info(a)) is None

async def test_passing_check_gives_client_principal():
    a, b = socket.socketpair(socket.AF_UNIX)
    p = await ClientAuthorizer(lambda: 'identifier "x"', check=lambda tok, req: True).authorize(peer_info(a))
    assert p.kind == "client"

async def test_unsigned_python_cannot_use_client_socket(tmp_path):
    async def h(p, params): return "should not get here"
    srv = RpcServer(tmp_path / "c.sock", {"home.get": h},
                    ClientAuthorizer(lambda: 'identifier "com.megent.client"'),
                    {"client": frozenset({"home.get"})})
    await srv.start()
    c = await RpcClient.connect(srv.socket_path)
    with pytest.raises(ConnectionError):
        await asyncio.wait_for(c.call("home.get", {}), 5)
    await srv.close()
