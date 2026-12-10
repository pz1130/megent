import sys
import pytest
from megent.distill.parse import Parsed, make_parse_runner
from megent.hostrun.procs import ProcRegistry


@pytest.mark.hostsandbox
async def test_docx_parsed_on_the_mac_offline(home, settings, tmp_path):
    from docx import Document

    f = tmp_path / "报告.docx"
    d = Document()
    d.add_paragraph("季度采购汇总")
    d.save(f)
    runner = make_parse_runner(home, settings, ProcRegistry(home, "b"), "imp_1")
    await runner.start()
    try:
        r = await runner.parse(f, "docx")
    finally:
        await runner.stop()
    assert isinstance(r, Parsed) and any("季度采购汇总" in seg.text for seg in r.segments)


@pytest.mark.hostsandbox
async def test_parser_cannot_reach_network_or_other_files(home, settings, tmp_path):
    secret = tmp_path / "secret.txt"
    secret.write_text("x")
    runner = make_parse_runner(home, settings, ProcRegistry(home, "b"), "imp_2")
    await runner.start()
    try:
        r = await runner.sandbox.backend.exec_shell(
            [sys.executable, "-I", "-c", f"open({str(secret)!r}).read()"]
        )
        assert r.exit_code != 0
        r = await runner.sandbox.backend.exec_shell(
            [sys.executable, "-I", "-c", "import socket; socket.create_connection(('1.1.1.1', 53), timeout=3)"]
        )
        assert r.exit_code != 0
    finally:
        await runner.stop()
