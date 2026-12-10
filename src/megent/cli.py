"""命令行：megentctl。run、trust-client；后面的任务加 doctor、watchdog、install-launchd、exam 等。"""
from __future__ import annotations

import argparse
import asyncio
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path
from xml.sax.saxutils import escape

from megent.selfcheck import run_checks

CLIENT_IDENTIFIER = 'identifier "com.megent.client"'
LEAF_CERT = 'certificate leaf = H"'


def _run(args: argparse.Namespace) -> int:
    from megent.control.service import ControlService
    from megent.paths import Paths
    return asyncio.run(ControlService(Paths.from_env()).run())


def parse_designated(output: str) -> str | None:
    """codesign -d -r- 的输出里 `designated => ` 后面那一段。"""
    for line in output.splitlines():
        if line.startswith("designated => "):
            return line[len("designated => "):].strip() or None
    return None


def requirement_acceptable(req: str | None) -> bool:
    """要同时绑死包名和那张签名证书；只有 cdhash 的（临时签名）每次重编都变，也谁都能做出来，不收。"""
    return bool(req) and CLIENT_IDENTIFIER in req and LEAF_CERT in req


def _trust_client(args: argparse.Namespace) -> int:
    from megent.db import connect, migrate
    from megent.paths import Paths
    from megent.settings import Settings
    try:
        r = subprocess.run(["codesign", "-d", "-r-", args.app], capture_output=True, text=True, timeout=30)
    except (OSError, subprocess.TimeoutExpired) as e:
        print(f"codesign failed: {e}", file=sys.stderr)
        return 1
    req = parse_designated(r.stdout + "\n" + r.stderr)   # codesign 把这段写在 stderr
    if not requirement_acceptable(req):
        print("请用 MEgent Local Signing 签名（client/scripts/build_app.sh）；"
              f"现在的签名要求是：{req or '(没有签名)'}", file=sys.stderr)
        return 1
    conn = connect(Paths.from_env().db)
    try:
        migrate(conn)
        Settings(conn).set("client.requirement", req)
    finally:
        conn.close()
    print(f"已信任：{req}")
    return 0


def _doctor(args: argparse.Namespace) -> int:
    import json
    from megent.connectors.install import Installer
    from megent.connectors.registry import Registry
    from megent.connectors.store import ConnectorStore
    from megent.control.service import InstanceLock
    from megent.db import connect, migrate
    from megent.i18n import set_default_lang, t
    from megent.keychain import Keychain
    from megent.paths import Paths
    from megent.selfcheck import CheckContext, task_path
    from megent.settings import Settings
    paths = Paths.from_env()
    conn = connect(paths.db)
    try:
        migrate(conn)
        settings = Settings(conn)
        set_default_lang(settings.get("ui.language"))
        tpath = task_path(settings)
        rt = Installer(conn, paths, settings, ConnectorStore(conn), None, Registry()).runtime()

        async def go():
            keychain = Keychain()
            try:
                return await run_checks(CheckContext(paths, conn, settings, keychain))
            finally:
                await keychain.aclose()
        results = asyncio.run(go())
    finally:
        conn.close()
    running = InstanceLock.is_held(paths.lock_file)
    rt_text = ", ".join(f"{k}={str(v) if v else 'missing'}" for k, v in rt.items())
    from megent.skills.doctools import DocTools
    dt = DocTools(paths, lambda: rt).status()
    dt_text = (f"{'ready' if dt['up_to_date'] else 'outdated'} ({dt['current']})" if dt["state"] == "ready"
               else "not ready yet (the service builds it in the background)")
    dt_text += f", node={'ok' if dt['node'] else 'missing'}, libreoffice={'ok' if dt['libreoffice'] else 'missing'}"
    rows = [{"name": r.name, "ok": r.ok, "text_key": r.text_key, "text": t(r.text_key, **r.params)} for r in results]
    if args.json:
        print(json.dumps(
            rows
            + [{"name": "connectors_runtime", "ok": True, "text": rt_text}]
            + [{"name": "doc_tools", "ok": dt["state"] == "ready", "text": dt_text}]
            + [{"name": "service_running", "ok": True, "text": "running" if running else "not running"}],
            ensure_ascii=False,
        ))
    else:
        width = max(len(r["name"]) for r in rows + [{"name": "connectors_runtime"}, {"name": "service_running"}])
        for r in rows:
            print(f"{r['name']:<{width}}  {'OK ' if r['ok'] else 'NG '} {r['text']}")
        print(f"{'connectors_runtime':<{width}}  --  {rt_text}")
        print(f"{'doc_tools':<{width}}  --  {dt_text}")
        if not dt["libreoffice"]:
            print(f"{'libreoffice':<{width}}  --  optional (document to PDF / previews): brew install --cask libreoffice")
        print(f"{'service_running':<{width}}  --  {'running' if running else 'not running'}")
        if shutil.which("antiword", path=tpath) is None:
            print(f"{'antiword':<{width}}  --  optional (only for legacy .doc files): brew install antiword")
    return 0 if all(r.ok for r in results) else 1


BOOTSTRAP_ATTEMPTS = 3
BOOTSTRAP_RETRY_S = 1.0
LAUNCHD_LABELS = ("com.megent.control", "com.megent.watchdog", "com.megent.client", "com.megent.computer")
LAUNCHD_TEMPLATES = Path(__file__).resolve().parents[2] / "launchd"     # 仓库里的 launchd/（uv 以可编辑方式安装）


def render_plists(megentctl: str, logs: str, app: str,
                  computer_app: str | None = None, socket: str | None = None) -> dict[str, str]:
    """标签 → plist 文本。路径先做 XML 转义（里面可能有 & 或 <）。"""
    values = {"{{MEGENTCTL}}": megentctl, "{{LOGS}}": logs, "{{APP}}": app}
    labels = tuple(lb for lb in LAUNCHD_LABELS if lb != "com.megent.computer")
    if computer_app is not None:
        if not socket:
            raise ValueError("computer socket is required")
        labels += ("com.megent.computer",)
        values.update({"{{COMPUTER_APP}}": computer_app, "{{SOCKET}}": socket})
    out = {}
    for label in labels:
        text = (LAUNCHD_TEMPLATES / f"{label}.plist.tmpl").read_text(encoding="utf-8")
        for k, v in values.items():
            text = text.replace(k, escape(v))
        out[label] = text
    return out


def _install_launchd(args: argparse.Namespace) -> int:
    from megent.paths import Paths
    megentctl = shutil.which("megentctl")
    if not megentctl:
        print("找不到 megentctl：请在装好 MEgent 的那个环境里运行", file=sys.stderr)
        return 1
    # 和 Paths.from_env 同一个规则；--dry-run 不调它（它会建目录）
    env_home = os.environ.get("MEGENT_HOME")
    logs = str(Path(env_home) / "logs") if env_home else str(Path.home() / "Library" / "Logs" / "MEgent")
    if not args.dry_run:
        logs = str(Paths.from_env().logs)
    computer_app = getattr(args, "computer_app", None)
    socket = None
    if computer_app:
        if not args.dry_run and not (Path(computer_app) / "Contents/MacOS/MEgentComputer").is_file():
            print("电脑助手尚未构建：请先运行 client/scripts/build_computer.sh", file=sys.stderr)
            return 1
        home = Path(env_home) if env_home else Path.home() / "Library/Application Support/MEgent"
        socket = str(home / "run/computer.sock")
    plists = render_plists(os.path.abspath(megentctl), logs, os.path.abspath(args.app),
                          os.path.abspath(computer_app) if computer_app else None, socket)
    if args.dry_run:
        for label, text in plists.items():
            print(f"==> {label}.plist\n{text}")
        return 0
    agents = Path.home() / "Library" / "LaunchAgents"
    agents.mkdir(parents=True, exist_ok=True)
    domain = f"gui/{os.getuid()}"
    for label, text in plists.items():
        path = agents / f"{label}.plist"
        path.write_text(text, encoding="utf-8")
        subprocess.run(["launchctl", "bootout", f"{domain}/{label}"], capture_output=True)   # 没装过时会报错，忽略
        # 刚 bootout 完马上 bootstrap，launchctl 偶尔报 "5: Input/output error"：等一下再试
        for attempt in range(BOOTSTRAP_ATTEMPTS):
            r = subprocess.run(["launchctl", "bootstrap", domain, str(path)], capture_output=True, text=True)
            if r.returncode == 0:
                break
            time.sleep(BOOTSTRAP_RETRY_S)
        else:
            print(f"launchctl bootstrap {label} failed: {r.stderr.strip()}（可以直接再运行一次 install-launchd）",
                  file=sys.stderr)
            return 1
        print(f"已装好：{path}")
    return 0


async def watchdog_once(paths) -> int:
    """控制服务没在跑时清掉所有还在跑的 MEgent 任务进程。清理时拿着控制服务的那把锁，
    这期间控制服务起不来，不会误删它刚起的进程。"""
    import logging
    from megent.control.service import InstanceLock
    from megent.hostrun.janitor import HostJanitor
    from megent.hostrun.procs import ProcRegistry
    from megent.logs import log_event
    log = logging.getLogger("megent.watchdog")
    lock = InstanceLock(paths.lock_file)
    if not lock.acquire():
        log_event(log, "watchdog.ok")
        return 0
    try:
        reg = ProcRegistry(paths, boot_id="watchdog")
        n = len(reg.find())
        if n:
            ok = await HostJanitor(reg).cleanup_all()
            log_event(log, "watchdog.cleaned", count=n, ok=ok)
        else:
            log_event(log, "watchdog.cleaned", count=0)
        return n
    finally:
        lock.release()


def _watchdog(args: argparse.Namespace) -> int:
    from megent.logs import setup_logging
    from megent.paths import Paths
    from megent.secrets.redact import Redactor
    paths = Paths.from_env()
    setup_logging(paths, Redactor(), filename="watchdog.log")
    try:
        asyncio.run(watchdog_once(paths))
    except Exception as e:    # 看门狗一律退出码 0：launchd 按 StartInterval 再跑
        print(f"watchdog failed: {type(e).__name__}", file=sys.stderr)
    return 0


def _probe_mail(args: argparse.Namespace) -> int:
    import json
    from megent.db import connect, migrate
    from megent.keychain import Keychain, KeychainLocked
    from megent.paths import Paths
    from megent.probes.mail import accounts, append_findings, probe
    from megent.settings import Settings
    conn = connect(Paths.from_env().db)
    try:
        migrate(conn)
        acc = accounts(Settings(conn)).get(args.account)
    finally:
        conn.close()
    if acc is None:
        print(f"设置里没有叫 {args.account} 的邮箱账户", file=sys.stderr)
        return 1

    async def go():
        keychain = Keychain()
        try:
            password = await keychain.get(f"mail:{args.account}")
        except KeychainLocked:
            return None, "钥匙串用不了：先在 Mac mini 上点“允许”"
        finally:
            await keychain.aclose()
        if not password:
            return None, f"钥匙串里没有 mail:{args.account}：先在客户端设置页填授权码"
        return await probe(acc, password), None
    rep, err = asyncio.run(go())
    if rep is None:
        print(err, file=sys.stderr)
        return 1
    print(json.dumps(rep.to_dict(), ensure_ascii=False, indent=2))
    if args.append_findings:
        append_findings(args.append_findings, rep)
    return 0


def _snapshot(args: argparse.Namespace) -> int:
    from megent.backup import Snapshots
    from megent.db import connect, migrate
    from megent.paths import Paths
    paths = Paths.from_env()
    conn = connect(paths.db)
    try:
        migrate(conn)
        info = Snapshots(paths, conn).take()
    finally:
        conn.close()
    print(info.path)
    return 0
def restore_factories(paths):
    """恢复和启动时使用的本机清理、索引工厂。"""
    from megent.exam.holdout import ExamBank
    from megent.history.search import entry_search_text
    from megent.history.store import HistoryStore
    from megent.materials.store import MaterialStore
    from megent.memory.asklist import AskList
    from megent.memory.forget import ForgetList, Forgetter
    from megent.memory.forget_stage2 import stage2_drops
    from megent.memory.index import IndexWorker
    from megent.memory.sketch import Sketch
    from megent.memory.store import MemoryStore
    from megent.secrets.redact import Redactor
    from megent.weekly.forget import weekly_drops
    from megent.skills.forget import skill_drops
    def make_forgetter(c):
        r = Redactor()
        materials = MaterialStore(c, r)
        memory = MemoryStore(c)
        exam = ExamBank(c, materials)
        sketch = Sketch(c, memory, None)          # 只用 drop_record：不调模型
        f = Forgetter(c, memory, HistoryStore(c, r), materials, paths,
                      ForgetList(paths.forget_list_file), AskList(c), sketch_drop=sketch.drop_record,
                      exam_drop=exam.on_material_forgotten, exam_drop_record=exam.on_record_forgotten)
        e2, a2, r2 = stage2_drops(c, paths)   # 从备份恢复后重放忘掉清单：阶段 2 的联动也重做
        e3, a3, r3 = weekly_drops(c, paths)
        e4, a4, r4 = skill_drops(c, paths)
        f.entry_drops, f.any_drops, f.record_drops = e2 + e3 + e4, a2 + a3 + a4, r2 + r3 + r4
        return f
    def make_index(c):
        history, materials = HistoryStore(c, Redactor()), MaterialStore(c, Redactor())
        def history_text(eid):
            try:
                return entry_search_text(history.get(eid))
            except KeyError:
                return None
        return IndexWorker(c, history_text=history_text,
                           chunk_text=lambda cid: (ch.text if (ch := materials.chunk(cid)) else None))
    return make_forgetter, make_index
def _restore(args: argparse.Namespace) -> int:
    from megent.backup import BadSnapshot, ServiceRunning, restore
    from megent.control.service import InstanceLock
    from megent.db import SchemaTooNew
    from megent.paths import Paths
    paths = Paths.from_env()
    bootout = "launchctl bootout gui/$(id -u)/com.megent.control"
    if InstanceLock.is_held(paths.lock_file):
        print(f"控制服务还在运行：先 {bootout}", file=sys.stderr)
        return 2
    snapshot = Path(args.file).expanduser().resolve()
    if not snapshot.is_file():
        print(f"找不到快照文件：{snapshot}", file=sys.stderr)
        return 1
    print(f"会用这份快照覆盖现在的数据：{snapshot}\n"
          f"现在的库另存为 {paths.db}.before-restore-<UTC 时间>\n输入 yes 继续：", end="", flush=True)
    try:
        answer = input()
    except EOFError:
        answer = ""
    if answer.strip() != "yes":
        print("没有恢复。")
        return 1
    try:
        rep = restore(paths, snapshot, *restore_factories(paths))
    except ServiceRunning:
        print(f"控制服务还在运行：先 {bootout}", file=sys.stderr)
        return 2
    except (BadSnapshot, SchemaTooNew) as e:
        print(f"这份快照用不了，现在的数据没动：{e}", file=sys.stderr)
        return 1
    print(f"已恢复。原来的库在 {rep.before_copy}；按忘掉清单补做了 {rep.reapplied} 处。")
    return 0
def _exam_runner(conn, settings, bg):
    """在控制服务进程之外拼一个 ExamRunner：消息只登记、不推送（没有开着的渠道）。"""
    from megent.cards import CardService
    from megent.exam.holdout import ExamBank
    from megent.exam.run import ExamRunner
    from megent.history.search import HistorySearch
    from megent.history.store import HistoryStore
    from megent.materials.store import MaterialStore
    from megent.memory.recall import Recall
    from megent.memory.sketch import Sketch
    from megent.memory.store import MemoryStore
    from megent.outbox import Notifier
    from megent.secrets.redact import Redactor
    async def push(method, params):
        pass
    redactor = Redactor()
    materials, memory = MaterialStore(conn, redactor), MemoryStore(conn)
    notifier = Notifier(conn, lambda: [], push, redactor=redactor)
    recall = Recall(conn, memory, HistorySearch(conn), materials, HistoryStore(conn, redactor),
                    sketch_text=Sketch(conn, memory, bg).text_for)
    return ExamRunner(conn, ExamBank(conn, materials), bg, recall, memory, materials, settings,
                      CardService(conn, notifier, push), notifier)
def _exam_run(args: argparse.Namespace) -> int:
    import json
    from megent.db import connect, migrate
    from megent.i18n import set_default_lang
    from megent.keychain import Keychain
    from megent.models.background import BackgroundModel
    from megent.paths import Paths
    from megent.secrets.redact import Redactor
    from megent.settings import Settings
    paths = Paths.from_env()
    conn = connect(paths.db)
    try:
        migrate(conn)
        settings = Settings(conn)
        set_default_lang(settings.get("ui.language"))
        async def go():
            keychain = Keychain()
            try:
                runner = _exam_runner(conn, settings, BackgroundModel(conn, settings, keychain, Redactor()))
                return await runner.run()
            finally:
                await keychain.aclose()
        run_id = asyncio.run(go())
        totals = conn.execute("SELECT totals FROM exam_runs WHERE id=?", (run_id,)).fetchone()[0]
    finally:
        conn.close()
    print(run_id)
    print(json.dumps(json.loads(totals or "{}"), ensure_ascii=False, indent=2))
    return 0
def _exam_compare(args: argparse.Namespace) -> int:
    from megent.db import connect, migrate
    from megent.paths import Paths
    from megent.settings import Settings
    paths = Paths.from_env()
    conn = connect(paths.db)
    try:
        migrate(conn)
        settings = Settings(conn)
        runner = _exam_runner(conn, settings, bg=None)
        try:
            worse = runner.compare(args.current, args.new)
        except ValueError as e:
            print(f"比不了：{e}", file=sys.stderr)
            return 2
    finally:
        conn.close()
    if not worse:
        print("没有变差的项目。")
        return 0
    for name, mean, new in worse:
        print(f"{name}\t{mean:.4f}\t{new:.4f}")
    return 1


def _computer_doctor(args: argparse.Namespace) -> int:
    import json
    from megent.computer.diagnostics import diagnose
    from megent.paths import Paths
    socket = Path(args.socket) if args.socket else Paths.from_env().computer_socket
    result = asyncio.run(diagnose(socket))
    if args.json:
        print(json.dumps(result, ensure_ascii=False))
    elif "error" in result:
        print(f"电脑助手未连接：{result['error']} ({result['socket']})")
    else:
        print(f"电脑助手：{result['helper']['version']}")
        for key, ok in result["checks"].items():
            print(f"  {key}: {'OK' if ok else 'NG'}")
        if not all(result["checks"][key] for key in ("accessibility", "screen_recording", "input_monitoring")):
            print("请在系统设置 → 隐私与安全性中为 MEgentComputer 授予所缺权限，然后重启助手。")
        if not result["checks"]["screen"]:
            print("没有可用的 1280 点宽屏幕：请检查图形登录会话、显示器/HDMI 假显示器和分辨率。")
    return 0 if result["ok"] else 1


def _computer_serve(args: argparse.Namespace) -> int:
    from megent.paths import Paths
    app = Path(args.app).resolve()
    binary = app / "Contents/MacOS/MEgentComputer"
    if not binary.is_file():
        print("电脑助手尚未构建：请先运行 client/scripts/build_computer.sh", file=sys.stderr)
        return 1
    socket = Path(args.socket).absolute() if args.socket else Paths.from_env().computer_socket
    # Custom socket parents are deliberately not chmod'ed: never change an
    # existing directory's permissions just to get the helper to start.
    socket.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    os.execv(str(binary), [str(binary), "--socket", str(socket)])
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="megentctl")
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("run", help="run the control service in the foreground").set_defaults(func=_run)
    t = sub.add_parser("trust-client", help="trust the signed client app (writes client.requirement)")
    t.add_argument("app", help="path to MEgent.app")
    t.set_defaults(func=_trust_client)
    d = sub.add_parser("doctor", help="run the self-checks and print the results")
    d.add_argument("--json", action="store_true")
    d.set_defaults(func=_doctor)
    i = sub.add_parser("install-launchd", help="install the launchd agents (control service, watchdog, client)")
    i.add_argument("--app", required=True, help="path to MEgent.app")
    i.add_argument("--dry-run", action="store_true")
    i.add_argument("--computer-app", help="also install the OCU-backed MEgentComputer.app helper")
    i.set_defaults(func=_install_launchd)
    computer = sub.add_parser("computer", help="native computer helper (OCU backend)")
    cs = computer.add_subparsers(dest="computer_command", required=True)
    cd = cs.add_parser("doctor", help="check helper permissions without reading or controlling the screen")
    cd.add_argument("--socket", help="override the helper socket path")
    cd.add_argument("--json", action="store_true")
    cd.set_defaults(func=_computer_doctor)
    serve = cs.add_parser("serve", help="run the signed helper in the foreground")
    serve.add_argument("--app", default=str(Path(__file__).resolve().parents[2] / "client/MEgentComputer.app"))
    serve.add_argument("--socket", help="override the helper socket path")
    serve.set_defaults(func=_computer_serve)
    sub.add_parser("watchdog", help="clean leftover task processes when the control service is down").set_defaults(func=_watchdog)
    pm = sub.add_parser("probe-mail", help="check what a mailbox does with Message-ID, Sent and Chinese search")
    pm.add_argument("--account", required=True)
    pm.add_argument("--append-findings", metavar="FILE")
    pm.set_defaults(func=_probe_mail)
    sub.add_parser("snapshot", help="take a snapshot of the database now").set_defaults(func=_snapshot)
    r = sub.add_parser("restore", help="restore the database from a snapshot (stop the control service first)")
    r.add_argument("file", help="snapshot file (snapshots/megent-YYYYMMDD-HHMMSS.db)")
    r.set_defaults(func=_restore)
    ex = sub.add_parser("exam", help="the 'is it like you' exam")
    exsub = ex.add_subparsers(dest="exam_command", required=True)
    exsub.add_parser("run", help="run the exam once with the current settings; print run_id and totals").set_defaults(
        func=_exam_run)
    ec = exsub.add_parser("compare", help="list measures where the new label is worse than the current baseline")
    ec.add_argument("current", help="current label (needs two finished runs)")
    ec.add_argument("new", help="new label (its latest finished run is compared)")
    ec.set_defaults(func=_exam_compare)
    args = parser.parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
