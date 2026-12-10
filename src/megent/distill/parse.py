"""导入时的文件解析：每个导入批次起一个断网的本机沙箱，原件不在沙箱读取范围里（Stage 2.5 §5.7）。
解析一份文件：把原件 APFS 克隆到工作目录的 in/ 下，在沙箱里跑 hostrun/scripts/doc_extract.py，用完就删副本。
一份文件解析失败或超时只算它自己失败（返回 ParseFailed），不往外抛，导入照常往下走。"""
from __future__ import annotations
import asyncio
import ctypes
import json
import logging
import os
import re
import shutil
import stat
import sys
from contextlib import ExitStack
from dataclasses import dataclass, replace
from pathlib import Path
from megent.hostrun.backend import EXIT_OUTPUT_TOO_LARGE, HostTaskSandbox
from megent.hostrun.procs import ProcRegistry
from megent.hostrun.profile import DOC_EXTRACT as _DOC_EXTRACT_PATH, parse_spec
from megent.materials.store import Segment, fingerprint_of
from megent.paths import Paths
log = logging.getLogger("megent.distill")
DOC_EXTRACT = str(_DOC_EXTRACT_PATH)
PARSE_TIMEOUT_S = 90.0
TEXT_MAX_BYTES = 2_000_000
JSON_MAX_BYTES = 4_000_000
_IN_DIR = "in"
_KIND_RE = re.compile(r"[a-z0-9]{1,10}")


@dataclass(frozen=True)
class FileSnapshot:
    fingerprint: str
    size: int


@dataclass(frozen=True)
class Parsed:
    kind: str
    meta: dict
    segments: list[Segment]
    email: dict | None
    truncated: bool
    snapshot: FileSnapshot | None = None


@dataclass(frozen=True)
class ParseFailed:
    error: str


def parsed_from_json(data: dict) -> Parsed | ParseFailed:
    """解析脚本那一行 JSON 转成 Parsed。作者姓名原样保留（没有就是 ""），这时还不是 user / other：
    Task 19 的 assign_authors 靠这个姓名判断哪些修订、批注是你写的。"""
    if not isinstance(data, dict):
        return ParseFailed("no result")
    if data.get("ok") is not True:
        err = data.get("error")
        return ParseFailed(err if isinstance(err, str) and err else "parser failed")
    kind, meta, email, segs = data.get("kind"), data.get("meta"), data.get("email"), data.get("segments")
    if not isinstance(kind, str) or not isinstance(meta, dict) or not (email is None or isinstance(email, dict)) \
            or not isinstance(segs, list):
        return ParseFailed("bad result")
    out: list[Segment] = []
    for s in segs:
        if not isinstance(s, dict):
            return ParseFailed("bad segments")
        loc, role, text, author = s.get("loc"), s.get("role"), s.get("text"), s.get("author")
        if not (isinstance(loc, str) and isinstance(role, str) and isinstance(text, str)
                and (author is None or isinstance(author, str))):
            return ParseFailed("bad segments")
        out.append(Segment(loc=loc, role=role, text=text, author=author or ""))
    return Parsed(kind=kind, meta=meta, segments=out, email=email, truncated=bool(data.get("truncated")))


def _clone(src: Path, dest: Path) -> None:
    """逐级打开目录，禁止符号链接。克隆和普通复制都从已核对的文件描述符读取。"""
    path = src.absolute()
    if sys.platform == "darwin" and path.parts[1:2] in (("tmp",), ("var",)):
        path = Path("/private", *path.parts[1:])
    if ".." in path.parts:
        raise OSError("invalid source path")
    with ExitStack() as stack:
        dir_flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
        parent = os.open(path.anchor, dir_flags)
        stack.callback(os.close, parent)
        for name in path.parts[1:-1]:
            parent = os.open(name, dir_flags, dir_fd=parent)
            stack.callback(os.close, parent)
        fd = os.open(path.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=parent)
        with os.fdopen(fd, "rb") as source:
            if not stat.S_ISREG(os.fstat(fd).st_mode):
                raise OSError("source is not a regular file")
            cloned = False
            if sys.platform == "darwin":
                target_dir = os.open(dest.parent, dir_flags)
                stack.callback(os.close, target_dir)
                clone = ctypes.CDLL(None).fclonefileat
                clone.argtypes = (ctypes.c_int, ctypes.c_int, ctypes.c_char_p, ctypes.c_uint32)
                cloned = clone(fd, target_dir, os.fsencode(dest.name), 0) == 0
            if not cloned:
                with dest.open("xb") as target:
                    shutil.copyfileobj(source, target)


def _stage(src: Path, dest: Path) -> FileSnapshot:
    _clone(src, dest)
    return FileSnapshot(fingerprint_of(dest), dest.stat().st_size)


class ParseRunner:
    def __init__(self, sandbox, workdir: Path) -> None:
        self._sandbox = sandbox          # HostTaskSandbox，或测试里的假对象
        self._workdir = workdir          # 解析沙箱工作目录
        self._seq = 0

    @property
    def sandbox(self):
        """解析沙箱："停"时交给 StopController 停掉、确认（Task 21）。"""
        return self._sandbox

    async def start(self) -> None:
        await self._sandbox.start()

    async def stop(self) -> bool:
        return await self._sandbox.stop()

    async def parse(self, src: Path, kind: str) -> Parsed | ParseFailed:
        if not _KIND_RE.fullmatch(kind):
            return ParseFailed("bad kind")
        indir = self._workdir / _IN_DIR
        indir.mkdir(exist_ok=True)
        self._seq += 1
        name = f"{self._seq}.{kind}"
        dest = indir / name
        try:
            try:
                copy = asyncio.create_task(asyncio.to_thread(_stage, src, dest))
                try:
                    snapshot = await asyncio.shield(copy)
                except asyncio.CancelledError:
                    await asyncio.gather(copy, return_exceptions=True)
                    raise
            except OSError as e:
                log.warning("distill.parse_copy_failed kind=%s error_type=%s", kind, type(e).__name__)
                return ParseFailed("could not copy file")
            parsed = await self.parse_in_sandbox(str(dest), kind)
            return replace(parsed, snapshot=snapshot) if isinstance(parsed, Parsed) else parsed
        finally:
            dest.unlink(missing_ok=True)

    async def parse_in_sandbox(self, path: str, kind: str) -> Parsed | ParseFailed:
        r = await self._sandbox.backend.exec_shell(
            [sys.executable, "-I", DOC_EXTRACT, path, str(TEXT_MAX_BYTES), str(JSON_MAX_BYTES)],
            timeout=PARSE_TIMEOUT_S)
        if r.exit_code == -1:
            result: Parsed | ParseFailed = ParseFailed("timed out")
        elif r.exit_code == EXIT_OUTPUT_TOO_LARGE:
            result = ParseFailed("output too large")
        elif r.exit_code != 0:
            result = ParseFailed(f"parser exited with {r.exit_code}")
        elif len(r.stdout) > JSON_MAX_BYTES:
            result = ParseFailed("output too large")         # 不去解析半截 JSON
        else:
            try:
                result = parsed_from_json(json.loads(r.stdout))
            except ValueError:
                result = ParseFailed("no result")
        if isinstance(result, ParseFailed):
            # 只记冒号前那一截（"timed out"、"BadZipFile" 这样的）：库的说明里可能带几个字原文，日志不抄正文
            log.info("distill.parse_failed kind=%s error=%s", kind, result.error.split(":", 1)[0][:80])
        return result


def make_parse_runner(paths: Paths, settings, registry: ProcRegistry, run_id: str) -> ParseRunner:
    """建断网、窄权限的本机解析沙箱：只读 Python/脚本和 in/，只写 out/。"""
    work = paths.task_dirs(run_id).work
    in_dir = work / _IN_DIR
    out_dir = work / "out"
    in_dir.mkdir(exist_ok=True)
    out_dir.mkdir(exist_ok=True)
    sandbox = HostTaskSandbox(
        paths,
        settings,
        registry,
        run_id,
        1,
        work,
        "work",
        spec_factory=lambda: parse_spec(paths, in_dir, out_dir),
    )
    return ParseRunner(sandbox, work)
