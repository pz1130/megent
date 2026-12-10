"""生成 /usr/bin/sandbox-exec 的 SBPL 规则（任务、导入解析、阶段 3 连接器共用）。"""
from __future__ import annotations

import sys
import urllib.request
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlparse

from megent.drawers import Drawer
from megent.paths import Paths
from megent.skills.doctools import libreoffice_app, office_pipe_dir, user_fonts_dir
from megent.skills.doctools import root_of as doctools_root

SANDBOX_EXEC = "/usr/bin/sandbox-exec"
SCRIPTS_DIR = Path(__file__).resolve().parent / "scripts"
DOC_EXTRACT = SCRIPTS_DIR / "doc_extract.py"
PDF_READ = SCRIPTS_DIR / "pdf_read.py"

SYSTEM_READ = (
    "/System",
    "/usr",
    "/bin",
    "/sbin",
    "/Library",
    "/private/etc",
    "/private/var/db/timezone",
    "/dev",
)

PRIVATE = (
    "~/.ssh",
    "~/.gnupg",
    "~/.aws",
    "~/Library/Keychains",
    "~/Library/Mail",
    "~/Library/Messages",
)


@dataclass(frozen=True)
class ProfileSpec:
    read: tuple[Path, ...] = ()
    write: tuple[Path, ...] = ()
    network: str = "none"                            # "outbound" | "none"
    loopback: tuple[tuple[str, int], ...] = ()       # 仅本机代理端口：("localhost", port)
    own_read: tuple[Path, ...] = ()                  # 连接器自己的代码目录：要在挡掉 connectors_dir 之后只读放回
    sockets: tuple[Path, ...] = ()                   # 可读写、可在里面建本机套接字的目录（LibreOffice 的单实例管道）


def expand(p: str, user_home: Path) -> Path:
    """把 "~/" 换成 user_home，再用 resolve(strict=False) 消掉所有符号链接。"""
    home_r = user_home.resolve(strict=False)
    if p == "~":
        return home_r
    if p.startswith("~/"):
        return (home_r / p[2:]).resolve(strict=False)
    return Path(p).resolve(strict=False)


def agentscope_scripts_dir() -> Path:
    """agentscope 内置 Glob/Grep 辅助脚本所在目录（不存在时返回 _builtin 目录）。"""
    import agentscope.tool._builtin as builtin
    base = Path(builtin.__file__).resolve().parent
    scripts = base / "_scripts"
    return (scripts if scripts.exists() else base).resolve(strict=False)


def megent_python_roots() -> tuple[Path, ...]:
    """MEgent 当前 Python 环境与底版 Python 根目录。"""
    roots = [Path(sys.prefix).resolve(strict=False), Path(sys.base_prefix).resolve(strict=False)]
    return tuple(dict.fromkeys(roots))


def _sb_escape(path: Path) -> str:
    s = str(path.resolve(strict=False))
    return s.replace("\\", "\\\\").replace('"', '\\"')


def _unique_resolved(paths: Sequence[Path]) -> tuple[Path, ...]:
    return tuple(dict.fromkeys(Path(p).resolve(strict=False) for p in paths))


def build_profile(paths: Paths, user_home: Path, spec: ProfileSpec) -> str:
    """按固定先后顺序生成 SBPL 配置：先全拒，再放行，再挡数据/私人/连接器，再放回 own_read/write，最后网络。"""
    lines = [
        "(version 1)",
        "(allow default)",
        "(deny file-read* file-write*)",
        "(allow file-read-metadata)",
        '(allow file-read* (literal "/"))',
    ]
    for sys_dir in SYSTEM_READ:
        lines.append(f'(allow file-read* (subpath "{_sb_escape(Path(sys_dir))}"))')
    lines.append('(allow file-write* (literal "/dev/null") (literal "/dev/tty") (literal "/dev/dtracehelper"))')

    read_paths = _unique_resolved(spec.read)
    write_paths = _unique_resolved(spec.write)
    own_read_paths = _unique_resolved(spec.own_read)

    for p in read_paths:
        lines.append(f'(allow file-read* (subpath "{_sb_escape(p)}"))')
    for p in write_paths:
        lines.append(f'(allow file-read* file-write* (subpath "{_sb_escape(p)}"))')

    # 挡住 MEgent 数据目录、私人位置、连接器目录
    lines.append(f'(deny file-read* file-write* (subpath "{_sb_escape(paths.home)}"))')
    for priv in PRIVATE:
        lines.append(f'(deny file-read* file-write* (subpath "{_sb_escape(expand(priv, user_home))}"))')
    lines.append(f'(deny file-read* file-write* (subpath "{_sb_escape(paths.connectors_dir)}"))')

    # 放回自己的目录（它们在数据目录或连接器目录之下）
    for p in own_read_paths:
        lines.append(f'(allow file-read* (subpath "{_sb_escape(p)}"))')
    for p in write_paths:
        lines.append(f'(allow file-read* file-write* (subpath "{_sb_escape(p)}"))')
    socket_paths = _unique_resolved(spec.sockets)
    for p in socket_paths:
        lines.append(f'(allow file-read* file-write* (subpath "{_sb_escape(p)}"))')

    lines.append("(deny network*)")
    if spec.network == "outbound":
        # (allow network-outbound) 必须不带 (remote ip "*:*")，否则后方的 localhost:* 拒绝规则在 macOS 上不生效
        lines.append("(allow network-outbound)")
        lines.append('(deny network-outbound (regex #"^/"))')
        lines.append('(deny network-outbound (remote ip "localhost:*"))')
        lines.append('(allow network-outbound (literal "/private/var/run/mDNSResponder"))')
        for host, port in dict.fromkeys(spec.loopback):
            lines.append(f'(allow network-outbound (remote ip "{host}:{int(port)}"))')
    elif spec.network != "none":
        raise ValueError(f"unknown network mode: {spec.network!r}")
    for p in socket_paths:                            # 只放这个目录里的本机套接字，不碰网络
        lines.append(f'(allow network-bind network-inbound network-outbound (subpath "{_sb_escape(p)}"))')

    return "\n".join(lines) + "\n"


def system_proxy() -> dict[str, str]:
    """Mac 的系统代理（系统设置 → 网络 → 代理）；读不到或不是 Mac 就是空的。"""
    if sys.platform != "darwin":
        return {}
    try:
        got = urllib.request.getproxies_macosx_sysconf()
    except Exception:
        return {}
    return {k: got[k] for k in ("http", "https") if isinstance(got.get(k), str) and got[k]}


def task_proxy(settings) -> dict[str, str]:
    """沙盒里命令用的代理：设置里配了 host.proxy 就用它，否则跟 Mac 系统代理走。
    Python 会自己去读系统代理（连到本机端口，被沙盒挡住），curl 不读——统一成环境变量，两边走同一条路。"""
    proxy = settings.get("host.proxy")
    if isinstance(proxy, dict) and any(proxy.get(k) for k in ("http", "https")):
        return {k: str(proxy[k]) for k in ("http", "https") if proxy.get(k)}
    return system_proxy()


def task_spec(
    paths: Paths,
    settings,
    task_id: str,
    drawer: str | Drawer,
    *,
    user_home: Path | None = None,
    extra_read: Sequence[Path] = (),
) -> ProfileSpec:
    """构造任务沙箱的 ProfileSpec。"""
    parsed_drawer = Drawer.parse(str(drawer))
    if parsed_drawer is Drawer.BOTH:
        raise ValueError("drawer 'both' cannot run sandboxed commands")
    home_dir = (user_home if user_home is not None else Path.home()).resolve(strict=False)

    roots = [expand(p, home_dir) for p in (settings.get("host.tool_roots") or ())]
    folder_reads = [
        expand(item["path"], home_dir)
        for item in (settings.get("files.folders") or ())
        if item.get("drawer") == parsed_drawer.value
    ]
    office = libreoffice_app(home_dir)
    pipe = office_pipe_dir(task_id) if office is not None else None
    read = _unique_resolved([
        *roots, agentscope_scripts_dir(), *megent_python_roots(), SCRIPTS_DIR.parent, SCRIPTS_DIR,
        *folder_reads, *extra_read, *([office, user_fonts_dir(home_dir)] if office is not None else []),
    ])

    dirs = paths.task_dirs(task_id)
    write = _unique_resolved([dirs.work, dirs.home, dirs.tmp, dirs.tools, dirs.jobs])

    loopback: list[tuple[str, int]] = []
    for url in task_proxy(settings).values():
        u = urlparse(url)
        if u.hostname in ("127.0.0.1", "localhost") and u.port is not None:
            loopback.append(("localhost", u.port))

    return ProfileSpec(
        read=read,
        write=write,
        network="outbound",
        loopback=tuple(dict.fromkeys(loopback)),
        own_read=(doctools_root(paths),),       # 文档工具箱在数据目录里：挡掉数据目录之后只读放回
        sockets=(pipe,) if pipe is not None else (),
    )


def parse_spec(
    paths: Paths,
    in_dir: Path,
    out_dir: Path,
    *,
    extra_read: Sequence[Path] = (),
) -> ProfileSpec:
    """导入解析用的断网最小沙箱。"""
    del paths
    read = _unique_resolved([*megent_python_roots(), SCRIPTS_DIR, in_dir, *extra_read])
    own_read = _unique_resolved([in_dir])
    write = _unique_resolved([out_dir])
    return ProfileSpec(read=read, write=write, network="none", own_read=own_read)


def connector_spec(
    paths: Paths,
    own_dir: Path,
    runtime_roots: Sequence[Path],
    *,
    extra_read: Sequence[Path] = (),
) -> ProfileSpec:
    """阶段 3 连接器沙箱：只能读运行环境、自己目录，只能写自己的 home/tmp，能联网（回环禁）。"""
    del paths
    read = _unique_resolved([*runtime_roots, *extra_read])
    own_r = Path(own_dir).resolve(strict=False)
    write = _unique_resolved([own_r / "home", own_r / "tmp"])
    return ProfileSpec(read=read, write=write, network="outbound", own_read=(own_r,))
