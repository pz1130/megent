# tests/signed/test_signed_client.py
import asyncio, json, shutil, subprocess
from pathlib import Path
import pytest
from megent.cli import parse_designated
from megent.rpc.peer import ClientAuthorizer
from megent.rpc.server import RpcServer

pytestmark = pytest.mark.signed
APP = Path(__file__).resolve().parents[2] / "client" / "MEgent.app"

async def run_probe(app, home_dir):
    p = await asyncio.create_subprocess_exec(str(app / "Contents/MacOS/MEgent"), "--probe",
                                             env={"MEGENT_HOME": str(home_dir)},
                                             stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
    out, _ = await asyncio.wait_for(p.communicate(), 20)
    return p.returncode, out

async def test_signed_client_accepted_unsigned_and_adhoc_rejected(home, tmp_path):
    r = subprocess.run(["codesign", "-d", "-r-", str(APP)], capture_output=True, text=True)
    req = parse_designated(r.stdout + r.stderr)            # 这一版 macOS 把 designated 写在 stdout，旧版在 stderr
    assert req is not None
    from megent.control.client_api import API_VERSION
    version = {"v": API_VERSION}
    async def home_get(p, params):                     # 和真的 home.get 一样带 api_version，不带的话 --probe 退出码是 2
        return {"api_version": version["v"], "needs_you": [], "health": {"ok": True, "problems": []}, "recent": []}
    srv = RpcServer(home.client_socket, {"home.get": home_get}, ClientAuthorizer(lambda: req),
                    {"client": frozenset({"home.get"})})
    await srv.start()
    code, out = await run_probe(APP, home.home)
    assert code == 0 and b"needs_you" in out
    version["v"] = 999                                 # 接口版本对不上：签名照样被接受，退出码 2
    assert (await run_probe(APP, home.home))[0] == 2
    version["v"] = API_VERSION
    unsigned = tmp_path / "Unsigned.app"; shutil.copytree(APP, unsigned)
    subprocess.run(["codesign", "--remove-signature", str(unsigned / "Contents/MacOS/MEgent")], check=True)
    assert (await run_probe(unsigned, home.home))[0] != 0     # 苹果芯片上去掉签名的程序根本启动不了（被系统杀掉，退出码为负），也算没连上
    adhoc = tmp_path / "Adhoc.app"; shutil.copytree(APP, adhoc)
    subprocess.run(["codesign", "--force", "-s", "-", str(adhoc)], check=True)
    assert (await run_probe(adhoc, home.home))[0] == 1
    p = await asyncio.create_subprocess_exec(str(APP / "Contents/MacOS/MEgent"), "--strings", stdout=asyncio.subprocess.PIPE)
    strings = json.loads((await asyncio.wait_for(p.communicate(), 20))[0])
    assert strings["bundle"].startswith(str(APP.resolve()))           # 文字从 app 里的资源包取，不靠编译目录
    assert strings["zh-Hans"] == "首页" and strings["en"] == "Home"     # 不是键名；两种界面语言都切得到
    await srv.close()
