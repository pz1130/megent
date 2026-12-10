"""工具注册表：哪些组里有哪些工具，怎么把工具绑到某个任务容器的 backend 上（Task 14）。"""
from __future__ import annotations

from collections.abc import Collection
from dataclasses import asdict, dataclass

from agentscope.tool._builtin._backend import BackendBase

try:
    from agentscope.tool import Bash, Edit, Glob, Grep, ToolBase, Write
except ImportError:                                   # 导不到就从内部模块导
    from agentscope.tool import ToolBase
    from agentscope.tool._builtin import Bash, Edit, Glob, Grep, Write

from megent.hostrun.backend import SandboxUnavailable
from megent.tools.host_read import HostRead

TOOL_GROUPS = {"files_and_shell": ["Read", "Write", "Edit", "Glob", "Grep", "Bash"],
               # 服务端工具：在控制服务里执行，不经容器（service_tools.py）
               "memory": ["SearchMemory", "SearchHistory", "SearchMaterials", "Remember"],
               # 阶段 2 的服务端工具（附录 E.3）
               "plan": ["Plan"],
               "ask": ["Ask"],
               "deliver": ["Deliver"],
               "notes": ["Note"],
               "install": ["InstallPackages"],
               "jobs": ["JobStatus", "JobWait", "JobStop"],
               "mail": ["MailSearch", "MailRead", "MailSaveAttachment", "MailSaveDraft", "MailArchive", "MailMove"],
               "mail_out": ["MailPrepareSend", "MailPrepareTrash"],
               "connectors": ["ConnectorFind", "ConnectorInstall", "ConnectorList", "ConnectorCall"],
               "files_out": ["FilePrepareWrite"],
               "computer": ["ComputerScreenshot", "ComputerAct", "ComputerOpenApp", "ComputerChooseFile",
                            "ComputerSaveFile", "ComputerFetchDownload", "ComputerPrepareAct"],
               "skills": ["SkillRead", "SkillCopy", "SkillFind"]}

# 记忆搜索选"不搜"时拿掉的三个工具（Remember 留着）
MEMORY_SEARCH_TOOLS = frozenset({"SearchMemory", "SearchHistory", "SearchMaterials"})

_FACTORIES = {
    "Read": lambda backend: HostRead(backend),   # 不是原版 Read：PDF 在本机沙箱里解析
    "Write": lambda backend: Write(backend=backend),
    "Edit": lambda backend: Edit(backend=backend),
    "Glob": lambda backend: Glob(backend=backend),
    "Grep": lambda backend: Grep(backend=backend),
    "Bash": lambda backend: Bash(backend=backend, cwd=getattr(backend, "workdir", "/")),
}


@dataclass(frozen=True)
class ToolSpec:
    name: str
    description: str
    input_schema: dict

    def to_dict(self) -> dict:
        return asdict(self)


class UnusableBackend(BackendBase):
    """只用来构造工具实例、读它的名字、说明和参数 Schema；真去读写、执行就抛 SandboxUnavailable。"""
    workdir = "/"

    async def exec_shell(self, command, *, cwd=None, timeout=None):
        raise SandboxUnavailable("no sandbox bound")

    async def read_file(self, path):
        raise SandboxUnavailable("no sandbox bound")

    async def write_file(self, path, data):
        raise SandboxUnavailable("no sandbox bound")


class ToolRegistry:
    def __init__(self) -> None:
        backend = UnusableBackend()
        self._specs: dict[str, ToolSpec] = {}
        for name in _FACTORIES:
            tool = self.make(name, backend)
            self._specs[name] = ToolSpec(tool.name, tool.description, tool.input_schema)

    def specs(self, groups: list[str], *, exclude: Collection[str] = ()) -> list[ToolSpec]:
        """按组里的顺序；同一个工具出现在几个组里只算一次。未知的组抛 KeyError。"""
        excluded = set(exclude)
        names: list[str] = []
        for g in groups:
            names += [n for n in TOOL_GROUPS[g] if n not in names and n not in excluded]
        from megent.tools.service_tools import SERVICE_SPECS   # 晚导入：service_tools 也导入本模块
        service = {s.name: s for s in SERVICE_SPECS}
        specs = [self._specs[n] if n in self._specs else service[n] for n in names]
        return specs

    def make(self, name: str, backend: BackendBase) -> ToolBase:
        """只认容器工具；服务端工具不在这里造。"""
        return _FACTORIES[name](backend)
