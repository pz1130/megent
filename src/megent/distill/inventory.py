"""首次导入的盘点与估费（第 4.3 节；第 4.4 节第 1 步）。

scan 只用 os.scandir 和 stat 看名字和大小，从不打开文件。Keys 目录、依赖目录、隐藏文件、代码文件和
不认识的类型都不列，只记个数。健康、财务类按名字默认不选；~/.claude 里 AI 工具的记忆和 ~/Downloads
里的数据导出列成可选来源。estimate_files 按每字节 token 数粗估，用后台模型那家的单价算钱。
"""
from __future__ import annotations
import hashlib
import math
import os
import re
from collections.abc import Iterable, Sequence
from dataclasses import asdict, dataclass, field
from pathlib import Path
from megent.i18n import t
from megent.models.background import Spend, cost_of, format_cost
from megent.models.catalog import Slot, slot_choice

DOC_EXTS = frozenset({"md", "txt", "docx", "doc", "pdf", "xlsx", "csv", "pptx", "html", "htm", "msg", "eml"})
SKIP_DIRS = frozenset({"node_modules", ".venv", "venv", "__pycache__", ".git", "dist", "build", ".next",
                       "target", ".idea", ".tox"})
PROJECT_MARKERS = frozenset({"package.json", "pyproject.toml", "setup.py", "Cargo.toml", "go.mod", "pom.xml",
                             "build.gradle", ".git"})
TOKENS_PER_BYTE = {"md": 0.35, "txt": 0.35, "csv": 0.35, "html": 0.12, "htm": 0.12, "docx": 0.08, "doc": 0.25,
                   "pdf": 0.10, "xlsx": 0.05, "pptx": 0.04, "msg": 0.20, "eml": 0.30}
FILE_TOKEN_CAP = 600_000
CALL_TOKENS = 6000
TEMPLATE_OVERHEAD = 1500
OUTPUT_RATIO = 0.15
OUTPUT_PER_CALL = 300

# 附录 K（初始值，以后可以加）
HEALTH_WORDS = ("健康", "体检", "病历", "医院", "医疗", "就诊", "处方", "medical", "health", "clinic")
FINANCE_WORDS = ("财务", "账单", "工资", "流水", "报税", "个税", "理财", "投资", "房贷", "保单",
                 "finance", "invoice", "tax", "salary", "payslip", "bank statement")

DOC_BLOCKS = ["identity", "people", "projects", "expertise", "working", "speaking", "deciding"]
AI_MEMORY_BLOCKS = ["working", "collab", "speaking"]
DOWNLOADS_BLOCKS = ["life", "people"]
PROJECT_KEEP_NAMES = frozenset({"CLAUDE.md", "AGENTS.md"})
DOWNLOADS_RE = re.compile(r"(?i)(export|takeout|备份|导出)")
EXCLUDED_KINDS = ("keys", "deps", "code", "other_type", "hidden")
AI_MEMORY_PREFIX = "@ai_memory/"
DOWNLOADS_PREFIX = "@downloads/"
PICKED_PREFIX = "@picked/"            # 你在导入页自己加的文件夹：@picked/<编号>/<文件夹里的相对路径>
PICKED_MAX = 20
# 合成来源的名字：语言中立的路径样式，不是界面文字
ROOT_FILES_NAME = "./"
FLAGGED_NAME = "⚑"
AI_MEMORY_NAME = "~/.claude/projects"
DOWNLOADS_NAME = "~/Downloads"


@dataclass
class SourceEntry:
    no: int
    name: str
    kind: str                          # folder / picked / root_files / flagged / ai_memory / downloads
    part_key: str                      # import.part.*
    blocks: list[str]
    files: list[tuple[str, str, int]]  # (rel_path, kind, size)
    default_selected: bool
    unselected_reason: str | None      # health / finance / optional
    default_drawer: str                # work / personal
    est_input: int
    est_output: int


@dataclass(frozen=True)
class Estimate:
    input_tokens: int
    output_tokens: int
    cost: float | None
    currency: str | None


def _file_tokens(kind: str, size: int) -> tuple[int, int]:
    tokens = min(int(size * TOKENS_PER_BYTE[kind]), FILE_TOKEN_CAP)
    calls = max(1, math.ceil(tokens / CALL_TOKENS))
    return tokens + calls * TEMPLATE_OVERHEAD, int(tokens * OUTPUT_RATIO) + calls * OUTPUT_PER_CALL


def _tokens(files: Iterable[tuple[str, int]]) -> tuple[int, int]:
    total_in = total_out = 0
    for kind, size in files:
        i, o = _file_tokens(kind, size)
        total_in += i
        total_out += o
    return total_in, total_out


def _priced(settings, input_tokens: int, output_tokens: int) -> Estimate:
    choice = slot_choice(settings, Slot.BACKGROUND)
    c = cost_of(settings, choice.provider_id, input_tokens, output_tokens) if choice is not None else None
    if c is None:
        return Estimate(input_tokens, output_tokens, None, None)
    return Estimate(input_tokens, output_tokens, c[0], c[1])


def estimate_files(files: Iterable[tuple[str, int]], settings) -> Estimate:
    """files 是 (kind, size)。单价取后台模型那家的；没填单价 cost 为 None，只报 token。"""
    return _priced(settings, *_tokens(files))


def _format(e: Estimate) -> str:
    return format_cost(Spend(e.input_tokens, e.output_tokens, e.cost, e.currency))


@dataclass(frozen=True)
class PickedFolder:
    """导入页上你加的一个文件夹这次盘点的结果（给客户端显示）。"""
    path: str
    problem: str | None                # None / denied / missing / not_dir
    file_count: int


@dataclass
class Inventory:
    sources: list[SourceEntry]
    excluded: dict[str, int] = field(default_factory=lambda: dict.fromkeys(EXCLUDED_KINDS, 0))
    roots: dict[str, str] = field(default_factory=dict)          # 编号 → 你加的文件夹的绝对路径
    folders: list[PickedFolder] = field(default_factory=list)

    def to_json(self, settings=None) -> dict:
        """给客户端的清单，另带 `_full`（完整来源和文件列表，存库用；返回客户端前去掉）。
        给了 settings 就按后台模型那家的单价算钱，否则只报 token。"""
        def est(i: int, o: int) -> Estimate:
            return _priced(settings, i, o) if settings is not None else Estimate(i, o, None, None)

        out = []
        for s in self.sources:
            out.append({
                "no": s.no, "name": s.name, "kind": s.kind, "part": t(s.part_key),
                "blocks": [t(f"map.{b}") for b in s.blocks],
                "file_count": len(s.files), "bytes": sum(f[2] for f in s.files),
                "estimate": _format(est(s.est_input, s.est_output)),
                "default_selected": s.default_selected,
                "unselected_reason": (t(f"import.unselected.{s.unselected_reason}")
                                      if s.unselected_reason else None),
                "default_drawer": s.default_drawer,
            })
        chosen = [s for s in self.sources if s.default_selected]
        total = est(sum(s.est_input for s in chosen), sum(s.est_output for s in chosen))
        return {"sources": out, "total_estimate": _format(total), "excluded": dict(self.excluded),
                "folders": [asdict(f) for f in self.folders],
                "_full": {"sources": [asdict(s) for s in self.sources], "excluded": dict(self.excluded),
                          "roots": dict(self.roots)}}

    @classmethod
    def from_json(cls, d: dict) -> "Inventory":
        """只从库里存的完整版（`_full`）恢复，不从客户端读。"""
        full = d["_full"]
        sources = []
        for s in full["sources"]:
            s = dict(s)
            s["blocks"] = list(s["blocks"])
            s["files"] = [(str(p), str(k), int(n)) for p, k, n in s["files"]]
            sources.append(SourceEntry(**s))
        roots = {str(k): str(v) for k, v in (full.get("roots") or {}).items()}
        return cls(sources=sources, excluded={k: int(v) for k, v in full["excluded"].items()}, roots=roots)


@dataclass
class Selection:
    selected: list[int]
    mine: list[int]
    drawers: dict[int, str]
    names: list[str]
    extra_excludes: list[str]

    def to_json(self) -> dict:
        return {"selected": list(self.selected), "mine": list(self.mine),
                "drawers": {str(k): v for k, v in self.drawers.items()},
                "names": list(self.names), "extra_excludes": list(self.extra_excludes)}

    @classmethod
    def from_json(cls, d: dict) -> "Selection":
        def ints(v) -> list[int]:
            if not isinstance(v, list) or not all(isinstance(x, int) and not isinstance(x, bool) for x in v):
                raise ValueError("expected a list of integers")
            return list(v)

        def strs(v) -> list[str]:
            if not isinstance(v, list) or not all(isinstance(x, str) for x in v):
                raise ValueError("expected a list of strings")
            return list(v)

        drawers = d["drawers"]
        if not isinstance(drawers, dict):
            raise ValueError("drawers must be an object")
        parsed: dict[int, str] = {}
        from megent.drawers import Drawer
        for k, v in drawers.items():
            if not isinstance(v, str):
                raise ValueError(f"bad drawer: {v!r}")
            try:
                dv = Drawer.parse(v)
            except ValueError as e:
                raise ValueError(f"bad drawer: {v!r}") from e
            if dv not in (Drawer.WORK, Drawer.PERSONAL):
                raise ValueError(f"bad drawer: {v!r}")
            parsed[int(k)] = str(dv)
        return cls(selected=ints(d["selected"]), mine=ints(d["mine"]), drawers=parsed,
                   names=strs(d["names"]), extra_excludes=strs(d["extra_excludes"]))


# ---------- scan ----------

def _ext(name: str) -> str:
    stem, dot, ext = name.rpartition(".")
    return ext.lower() if dot and stem else ""


def _contains(text: str, words: Iterable[str]) -> bool:
    low = text.lower()
    return any(w.lower() in low for w in words)


def _sensitive(text: str) -> str | None:
    if _contains(text, HEALTH_WORDS):
        return "health"
    if _contains(text, FINANCE_WORDS):
        return "finance"
    return None


def _drawer(name: str, words: Sequence[str]) -> str:
    return "work" if _contains(name, words) else "personal"


def _is_project(entries: list[os.DirEntry]) -> bool:
    return any(e.name in PROJECT_MARKERS for e in entries)


def picked_id(path: str) -> str:
    """你加的文件夹的编号：由绝对路径算出，列表增删、换顺序都不变。"""
    return hashlib.sha256(path.encode()).hexdigest()[:10]


def folder_problem(path: Path) -> str | None:
    """能不能列出这个文件夹：None / denied（多半是没给完全磁盘访问权限）/ missing / not_dir。"""
    try:
        if path.is_symlink():
            return "not_dir"
        with os.scandir(path):
            return None
    except PermissionError:
        return "denied"
    except FileNotFoundError:
        return "missing"
    except NotADirectoryError:
        return "not_dir"
    except OSError:
        return "denied"


def _display(path: str, user_home: Path) -> str:
    home = str(user_home)
    if path == home or path.startswith(home + "/"):
        return "~" + path[len(home):]
    return path


def _list(path: Path) -> list[os.DirEntry]:
    try:
        with os.scandir(path) as it:
            return sorted(it, key=lambda e: e.name)
    except OSError:
        return []


def _walk(root: Path, rel: str, project_rel: str | None, excluded: dict[str, int],
          out: list[tuple[str, str, int]]) -> bool:
    """遍历 root（相对导入目录是 rel）。project_rel 是所在代码项目的根（相对导入目录），不在项目里为 None。
    返回 root 本身是不是代码项目的根。"""
    entries = _list(root)
    is_root = project_rel is None and _is_project(entries)
    if is_root:
        project_rel = rel
    for e in entries:
        child_rel = f"{rel}/{e.name}" if rel else e.name
        if e.is_symlink():                                 # 不跟链接：可能指出导入目录（比如指向 Keys）
            excluded["other_type"] += 1
            continue
        if e.is_dir(follow_symlinks=False):
            if e.name.lower() == "keys":
                excluded["keys"] += 1
            elif e.name in SKIP_DIRS:
                excluded["deps"] += 1
            elif e.name.startswith("."):
                excluded["hidden"] += 1
            else:
                _walk(Path(e.path), child_rel, project_rel, excluded, out)
            continue
        if not e.is_file(follow_symlinks=False):
            continue
        if e.name.startswith("."):
            excluded["hidden"] += 1
            continue
        kind = _ext(e.name)
        if project_rel is not None:
            inner = child_rel[len(project_rel) + 1:] if project_rel else child_rel
            keep = (e.name.startswith("README") or e.name in PROJECT_KEEP_NAMES
                    or inner.split("/", 1)[0] == "docs" and "/" in inner)
            if not keep:
                excluded["code"] += 1
                continue
        if kind not in DOC_EXTS:
            excluded["other_type"] += 1
            continue
        try:
            size = e.stat(follow_symlinks=False).st_size
        except OSError:
            continue
        out.append((child_rel, kind, size))
    return is_root


def _entry(name: str, kind: str, part_key: str, blocks: list[str], files: list[tuple[str, str, int]],
           selected: bool, reason: str | None, drawer: str) -> SourceEntry:
    files = sorted(files)
    est_in, est_out = _tokens((k, n) for _, k, n in files)
    return SourceEntry(no=0, name=name, kind=kind, part_key=part_key, blocks=list(blocks), files=files,
                       default_selected=selected, unselected_reason=reason, default_drawer=drawer,
                       est_input=est_in, est_output=est_out)


def _scan_ai_memory(user_home: Path) -> list[tuple[str, str, int]]:
    files = []
    for proj in _list(user_home / ".claude" / "projects"):
        if proj.name.startswith(".") or not proj.is_dir(follow_symlinks=False):
            continue
        for f in _list(Path(proj.path) / "memory"):
            if f.name.startswith(".") or _ext(f.name) != "md" or not f.is_file(follow_symlinks=False):
                continue
            try:
                size = f.stat(follow_symlinks=False).st_size
            except OSError:
                continue
            files.append((f"{AI_MEMORY_PREFIX}{proj.name}/{f.name}", "md", size))
    return files


def _scan_downloads(user_home: Path) -> list[tuple[str, str, int]]:
    files = []
    for f in _list(user_home / "Downloads"):
        kind = _ext(f.name)
        if (f.name.startswith(".") or kind not in DOC_EXTS or not DOWNLOADS_RE.search(f.name)
                or not f.is_file(follow_symlinks=False)):
            continue
        try:
            size = f.stat(follow_symlinks=False).st_size
        except OSError:
            continue
        files.append((f"{DOWNLOADS_PREFIX}{f.name}", kind, size))
    return files


def scan(import_dir: Path, user_home: Path, *, work_words: Sequence[str] = (),
         picked: Sequence[str] = ()) -> Inventory:
    """只看名字和大小，不打开任何文件。picked 是你在导入页加的文件夹（绝对路径），每个算一个来源。"""
    excluded = dict.fromkeys(EXCLUDED_KINDS, 0)
    folders: list[SourceEntry] = []
    root_files: list[tuple[str, str, int]] = []
    flagged: list[tuple[str, str, int, str]] = []          # (rel, kind, size, reason)

    def pull_flagged(files: list[tuple[str, str, int]]) -> list[tuple[str, str, int]]:
        keep = []
        for f in files:
            reason = next((r for seg in f[0].split("/") if (r := _sensitive(seg))), None)
            if reason:
                flagged.append((*f, reason))
            else:
                keep.append(f)
        return keep

    entries = _list(import_dir)
    root_is_project = _is_project(entries)
    if root_is_project:                                    # 导入目录本身就是代码项目：整棵树按项目规则
        _walk(import_dir, "", None, excluded, root_files)
        entries = []
    for e in entries:
        if e.is_symlink():
            excluded["other_type"] += 1
            continue
        if e.is_dir(follow_symlinks=False):
            if e.name.lower() == "keys":
                excluded["keys"] += 1
                continue
            if e.name in SKIP_DIRS:
                excluded["deps"] += 1
                continue
            if e.name.startswith("."):
                excluded["hidden"] += 1
                continue
            files: list[tuple[str, str, int]] = []
            is_project = _walk(Path(e.path), e.name, None, excluded, files)
            reason = _sensitive(e.name)
            if reason is None:
                files = pull_flagged(files)
            if files:
                folders.append(_entry(e.name, "folder", "import.part.code" if is_project else "import.part.docs",
                                      DOC_BLOCKS, files, reason is None, reason, _drawer(e.name, work_words)))
            continue
        if not e.is_file(follow_symlinks=False):
            continue
        if e.name.startswith("."):
            excluded["hidden"] += 1
            continue
        kind = _ext(e.name)
        if kind not in DOC_EXTS:
            excluded["other_type"] += 1
            continue
        try:
            root_files.append((e.name, kind, e.stat(follow_symlinks=False).st_size))
        except OSError:
            continue

    roots: dict[str, str] = {}
    picked_out: list[PickedFolder] = []
    for raw in list(dict.fromkeys(picked))[:PICKED_MAX]:
        path = Path(raw)
        problem = folder_problem(path) if path.is_absolute() else "missing"
        files = []
        is_project = False
        if problem is None:
            pid = picked_id(raw)
            roots[pid] = raw
            is_project = _walk(path, f"{PICKED_PREFIX}{pid}", None, excluded, files)
        reason = _sensitive(path.name)
        if reason is None:
            files = pull_flagged(files)
        picked_out.append(PickedFolder(raw, problem, len(files)))
        if files:
            folders.append(_entry(_display(raw, user_home), "picked",
                                  "import.part.code" if is_project else "import.part.docs",
                                  DOC_BLOCKS, files, reason is None, reason, _drawer(raw, work_words)))

    sources = list(folders)
    root_files = pull_flagged(root_files)
    if root_files:
        sources.append(_entry(ROOT_FILES_NAME, "root_files",
                              "import.part.code" if root_is_project else "import.part.docs",
                              DOC_BLOCKS, root_files, True, None, "personal"))
    if flagged:
        flagged.sort()
        sources.append(_entry(FLAGGED_NAME, "flagged", "import.part.docs", DOC_BLOCKS,
                              [f[:3] for f in flagged], False, flagged[0][3], "personal"))
    if ai := _scan_ai_memory(user_home):
        sources.append(_entry(AI_MEMORY_NAME, "ai_memory", "import.part.ai_memory", AI_MEMORY_BLOCKS, ai,
                              False, "optional", "personal"))
    if dl := _scan_downloads(user_home):
        sources.append(_entry(DOWNLOADS_NAME, "downloads", "import.part.downloads", DOWNLOADS_BLOCKS, dl,
                              False, "optional", "personal"))
    for i, s in enumerate(sources, start=1):
        s.no = i
    return Inventory(sources=sources, excluded=excluded, roots=roots, folders=picked_out)


# ---------- 选择 ----------

def _excluded_by(path: str, excludes: list[str]) -> bool:
    for ex in excludes:
        ex = ex.rstrip("/")
        if ex and (path == ex or path.startswith(ex + "/")):
            return True
    return False


def selected_files(inv: Inventory, sel: Selection) -> list[tuple[int, str, str, int, str, bool]]:
    """(source_no, rel_path, kind, size, drawer, mine)，按来源编号、路径的顺序。"""
    chosen = set(sel.selected)
    mine = set(sel.mine)
    rows = []
    for s in inv.sources:
        if s.no not in chosen:
            continue
        drawer = sel.drawers.get(s.no, s.default_drawer)
        for rel, kind, size in s.files:
            if not _excluded_by(rel, sel.extra_excludes):
                rows.append((s.no, rel, kind, size, drawer, s.no in mine))
    return rows


def _safe_join(base: Path, rel: str) -> Path:
    parts = rel.split("/")
    if not rel or rel.startswith("/") or any(p in ("", ".", "..") for p in parts):
        raise ValueError(f"bad relative path: {rel!r}")
    path = base
    for part in parts:
        path = path / part
        if path.is_symlink():
            raise ValueError("symbolic links are not valid import sources")
    return path


def resolve_path(import_dir: Path, user_home: Path, rel_path: str, roots: dict[str, str] | None = None) -> Path:
    """'@ai_memory/<项目>/<文件>' → user_home/.claude/projects/<项目>/memory/<文件>；
    '@downloads/<文件>' → user_home/Downloads/<文件>；'@picked/<编号>/<路径>' → 那次盘点时你加的文件夹里；
    其余相对 import_dir。拒绝 '..' 和绝对路径。"""
    if rel_path.startswith(PICKED_PREFIX):
        pid, sep, rest = rel_path[len(PICKED_PREFIX):].partition("/")
        root = (roots or {}).get(pid)
        if not sep or root is None:
            raise ValueError(f"unknown picked folder: {rel_path!r}")
        return _safe_join(Path(root), rest)
    if rel_path.startswith(AI_MEMORY_PREFIX):
        rest = rel_path[len(AI_MEMORY_PREFIX):]
        proj, sep, name = rest.partition("/")
        if not sep or "/" in name:
            raise ValueError(f"bad ai_memory path: {rel_path!r}")
        return _safe_join(user_home / ".claude" / "projects", f"{proj}/memory/{name}")
    if rel_path.startswith(DOWNLOADS_PREFIX):
        name = rel_path[len(DOWNLOADS_PREFIX):]
        if "/" in name:
            raise ValueError(f"bad downloads path: {rel_path!r}")
        return _safe_join(user_home / "Downloads", name)
    return _safe_join(import_dir, rel_path)


def display_path(rel_path: str, roots: dict[str, str], user_home: Path) -> str:
    """给人看的路径：你加的文件夹里的文件显示成 ~/文稿/… 这样的完整路径，其余原样。"""
    if rel_path.startswith(PICKED_PREFIX):
        pid, _, rest = rel_path[len(PICKED_PREFIX):].partition("/")
        root = roots.get(pid)
        if root is not None:
            return _display(f"{root}/{rest}" if rest else root, user_home)
    return rel_path


def normalize_excludes(excludes: Sequence[str], roots: dict[str, str], import_dir: Path,
                       user_home: Path) -> list[str]:
    """"要排除的路径"里写成 ~/… 或 /… 的，换成清单里用的相对路径（导入目录里的、你加的文件夹里的）；
    换不了的、本来就是相对路径的原样留着。"""
    def norm(p: Path) -> Path:
        return Path(os.path.normpath(p))

    imp = norm(import_dir.absolute())
    out = []
    for raw in excludes:
        text = raw.strip()
        if text == "~" or text.startswith("~/"):
            path = norm(user_home / text[2:])
        elif text.startswith("/"):
            path = norm(Path(text))
        else:                                   # 相对路径，或 ~别人 这种写法：原样
            out.append(text)
            continue
        mapped = None
        if path != imp and path.is_relative_to(imp):
            mapped = path.relative_to(imp).as_posix()
        else:
            for pid, root in roots.items():
                r = norm(Path(root))
                if path == r:
                    mapped = f"{PICKED_PREFIX}{pid}"
                elif path.is_relative_to(r):
                    mapped = f"{PICKED_PREFIX}{pid}/{path.relative_to(r).as_posix()}"
                if mapped:
                    break
        out.append(mapped or text)
    return out
