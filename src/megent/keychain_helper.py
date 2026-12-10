"""钥匙串小助手：单独的小进程，真正调 keyring。

控制服务通过管道一行一个 JSON 和它说话。macOS 弹"允许访问"对话框时 keyring 会一直卡住，
所以不能在控制服务的进程里调。标准输入读到结尾就整个进程退出，不等卡在对话框上的线程。
标准错误不写任何值。
"""
import json
import os
import queue
import sys
import threading
import subprocess

import keyring
import keyring.errors


def keyring_get(service: str, name: str) -> str | None:
    return keyring.get_password(service, name)


def keyring_contains(service: str, name: str) -> bool:
    """Query item metadata only: no -g/-w, no password bytes cross the pipe."""
    result = subprocess.run(["/usr/bin/security", "find-generic-password", "-s", service, "-a", name],
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=10)
    if result.returncode == 44:  # errSecItemNotFound
        return False
    if result.returncode:
        raise keyring.errors.KeyringError("metadata query failed")
    return True


def keyring_set(service: str, name: str, value: str) -> None:
    keyring.set_password(service, name, value)


def keyring_delete(service: str, name: str) -> None:
    try:
        keyring.delete_password(service, name)
    except keyring.errors.PasswordDeleteError:
        pass


def _handle(req: dict) -> dict:
    # 每次调用才去模块里取函数：测试在 main() 之前把它们换掉
    mod = sys.modules[__name__]
    op, service, name = req["op"], req["service"], req["name"]
    if op == "get":
        return {"id": req["id"], "ok": True, "value": mod.keyring_get(service, name)}
    if op == "contains":
        return {"id": req["id"], "ok": True, "value": mod.keyring_contains(service, name)}
    if op == "set":
        mod.keyring_set(service, name, req["value"])
        return {"id": req["id"], "ok": True, "value": None}
    if op == "delete":
        mod.keyring_delete(service, name)
        return {"id": req["id"], "ok": True, "value": None}
    raise ValueError(f"unknown op {op}")


def main() -> None:
    q: queue.Queue = queue.Queue()
    out_lock = threading.Lock()

    def reply(obj: dict) -> None:
        with out_lock:
            sys.stdout.write(json.dumps(obj) + "\n")
            sys.stdout.flush()

    def worker() -> None:
        while True:
            req = q.get()
            try:
                resp = _handle(req)
            except Exception as e:  # 只回异常类名，不带任何值
                resp = {"id": req.get("id"), "ok": False, "error": type(e).__name__}
            reply(resp)

    threading.Thread(target=worker, daemon=True).start()
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            q.put(json.loads(line))
        except ValueError:
            continue
    # 控制服务那边没了：不等那个可能还卡在对话框上的线程
    os._exit(0)


if __name__ == "__main__":
    main()
