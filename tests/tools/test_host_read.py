import asyncio
import sys
import time
import pytest
from agentscope.tool import LocalBackend
from agentscope.tool._builtin._backend import ExecResult
from megent.hostrun.backend import HostTaskSandbox
from megent.hostrun.procs import ProcRegistry
from megent.hostrun.profile import PDF_READ
from megent.tools.host_read import HostRead
from tests.pdfgen import make_pdf


def text_of(chunk):
    return "".join(getattr(b, "text", "") for b in chunk.content)


async def run(tool, **args):
    out = await tool(**args)
    if hasattr(out, "__aiter__"):
        last = None
        async for c in out:
            last = c
        return last
    return out


@pytest.fixture
def no_pypdf_in_this_process(monkeypatch):
    import pypdf

    def boom(*a, **kw):
        raise AssertionError("PDF parsed inside the control service process")

    monkeypatch.setattr(pypdf, "PdfReader", boom)


@pytest.mark.hostsandbox
async def test_pdf_read_in_task_sandbox(home, settings, tmp_path):
    from pypdf import PdfWriter

    work = home.task_dirs("t1").work
    w = PdfWriter()
    w.add_blank_page(100, 100)
    with open(work / "a.pdf", "wb") as f:
        w.write(f)
    sb = HostTaskSandbox(home, settings, ProcRegistry(home, "b"), "t1", 1, work, "work", user_home=tmp_path)
    await sb.start()
    try:
        tool = HostRead(sb.backend)
        chunk = await run(tool, file_path=str(work / "a.pdf"))
        assert chunk.state != "error"
    finally:
        await sb.stop()


async def test_pdf_text_comes_from_the_subprocess(tmp_path, no_pypdf_in_this_process):
    f = tmp_path / "a.pdf"
    make_pdf(f, ["Hello page one", "Second page here"])
    tool = HostRead(LocalBackend(), interpreter=sys.executable, script=str(PDF_READ))
    chunk = await run(tool, file_path=str(f))
    assert chunk.state.value != "error"
    assert "--- Page 1/2 ---\nHello page one" in text_of(chunk) and "Second page here" in text_of(chunk)


async def test_page_limits_same_as_agentscope(tmp_path):
    f = tmp_path / "big.pdf"
    make_pdf(f, [f"p{i}" for i in range(25)])
    tool = HostRead(LocalBackend(), interpreter=sys.executable, script=str(PDF_READ))
    assert "more than 10" in text_of(await run(tool, file_path=str(f)))
    assert "--- Page 12/25 ---\np11" in text_of(await run(tool, file_path=str(f), pages="12"))
    assert "at most 20 pages" in text_of(await run(tool, file_path=str(f), pages="1-25"))


class SlowBackend(LocalBackend):
    def __init__(self, delay, result=None):
        super().__init__()
        self.delay, self.result, self.calls = delay, result, []

    async def exec_shell(self, command, *, cwd=None, timeout=None):
        del cwd
        self.calls.append((command, timeout))
        await asyncio.sleep(self.delay)
        return self.result or ExecResult(
            exit_code=0,
            stdout=b'{"ok": true, "text": "x", "total_pages": 1, "truncated": false}',
            stderr=b"",
        )


async def test_slow_parse_keeps_loop_responsive_and_is_cancellable(tmp_path):
    f = tmp_path / "a.pdf"
    make_pdf(f, ["x"])
    backend = SlowBackend(delay=30)
    tool = HostRead(backend)
    gaps, stop = [], asyncio.Event()

    async def beat():
        last = time.monotonic()
        while not stop.is_set():
            await asyncio.sleep(0.02)
            now = time.monotonic()
            gaps.append(now - last)
            last = now

    b = asyncio.create_task(beat())
    reading = asyncio.create_task(run(tool, file_path=str(f)))
    await asyncio.sleep(0.3)
    t0 = time.monotonic()
    reading.cancel()
    with pytest.raises(asyncio.CancelledError):
        await reading
    stop.set()
    await b
    assert time.monotonic() - t0 < 0.5 and max(gaps) < 0.1
    cmd, timeout = backend.calls[0]
    assert cmd[:3] == [sys.executable, "-I", str(PDF_READ)] and cmd[3] == str(f) and timeout == 60.0


@pytest.mark.parametrize(
    "result,expect",
    [
        (ExecResult(exit_code=-1, stdout=b"", stderr=b"timeout"), "timed out"),
        (ExecResult(exit_code=137, stdout=b"", stderr=b""), "exited with 137"),
        (ExecResult(exit_code=0, stdout=b"not json", stderr=b""), "no result"),
    ],
)
async def test_parser_failures_are_errors(tmp_path, result, expect):
    f = tmp_path / "a.pdf"
    make_pdf(f, ["x"])
    chunk = await run(HostRead(SlowBackend(0, result)), file_path=str(f))
    assert chunk.state.value == "error" and expect in text_of(chunk)


async def test_plain_agentscope_read_would_parse_in_process(tmp_path, no_pypdf_in_this_process):
    from agentscope.tool import Read

    f = tmp_path / "a.pdf"
    make_pdf(f, ["x"])
    chunk = await run(Read(backend=LocalBackend()), file_path=str(f))
    assert "PDF parsed inside the control service process" in text_of(chunk)


async def test_images_still_read_like_the_original(tmp_path):
    from agentscope.message import DataBlock

    f = tmp_path / "a.png"
    f.write_bytes(b"\x89PNG\r\n\x1a\n" + b"\x00" * 32)
    chunk = await run(HostRead(LocalBackend(), interpreter=sys.executable), file_path=str(f))
    assert isinstance(chunk.content[0], DataBlock) and chunk.content[0].source.media_type == "image/png"
    tool = HostRead(LocalBackend(), model_input_types=["image/*", "application/pdf"])
    assert "Text is extracted per page" in tool.description and "image/*" in tool.description


async def test_quote_heavy_pdf_is_not_lost_to_json_escaping(tmp_path):
    f = tmp_path / "q.pdf"
    make_pdf(f, ['a""' * 12000] * 20)
    chunk = await run(HostRead(LocalBackend(), interpreter=sys.executable, script=str(PDF_READ)), file_path=str(f), pages="1-20")
    text = text_of(chunk)
    assert chunk.state.value != "error" and len(text.encode()) > 700_000 and "--- Page 20/20 ---" in text
    assert "只给出了前一部分" not in text


async def test_both_budgets_enforced_by_the_script(tmp_path):
    f = tmp_path / "q.pdf"
    make_pdf(f, ['a""' * 300] * 5)
    small = HostRead(LocalBackend(), interpreter=sys.executable, script=str(PDF_READ), text_max_bytes=100_000, output_max_bytes=3_000)
    chunk = await run(small, file_path=str(f))
    assert chunk.state.value != "error" and "只给出了前一部分" in text_of(chunk)


async def test_oversized_parser_output_is_an_error_not_garbage(tmp_path):
    f = tmp_path / "a.pdf"
    make_pdf(f, ["x"])
    big = ExecResult(exit_code=0, stdout=b'{"ok": true, "text": "' + b"x" * 5_000_000 + b'"}', stderr=b"")
    chunk = await run(HostRead(SlowBackend(0, big)), file_path=str(f))
    assert chunk.state.value == "error" and "too large" in text_of(chunk)


async def test_large_image_is_a_tool_error_not_a_dead_connection(tmp_path):
    f = tmp_path / "big.png"
    f.write_bytes(b"\x89PNG\r\n\x1a\n" + b"\x00" * (13 * 1024 * 1024))
    chunk = await run(HostRead(LocalBackend(), interpreter=sys.executable), file_path=str(f))
    assert chunk.state.value == "error" and "image too large (13.0 MiB" in text_of(chunk)
