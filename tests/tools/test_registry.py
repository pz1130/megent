# tests/tools/test_registry.py
from megent.tools.registry import ToolRegistry, TOOL_GROUPS

def test_specs_for_group():
    specs = ToolRegistry().specs(["files_and_shell"])
    assert [s.name for s in specs] == TOOL_GROUPS["files_and_shell"]
    assert all(s.input_schema.get("type") == "object" and s.description for s in specs)

def test_make_binds_backend():
    from megent.tools.host_read import HostRead
    sentinel = object()
    tool = ToolRegistry().make("Read", sentinel)
    assert tool._backend is sentinel and isinstance(tool, HostRead)     # PDF 在本机沙箱里解析的那一版
