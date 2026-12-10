# tests/distill/test_parse.py
import hashlib
import json
import sys
from pathlib import Path
import pytest
from agentscope.tool._builtin._backend import ExecResult
from megent.distill.parse import DOC_EXTRACT, ParseFailed, Parsed, ParseRunner

class Backend:
    def __init__(self, results): self.results, self.calls = list(results), []
    async def exec_shell(self, argv, cwd=None, timeout=None):
        self.calls.append((argv, timeout)); return self.results.pop(0)

class Box:
    def __init__(self, backend): self.backend = backend; self.started = self.stopped = False
    async def start(self): self.started = True
    async def stop(self): self.stopped = True; return True

OK = json.dumps({"ok": True, "kind": "md", "meta": {}, "email": None, "truncated": False,
                 "segments": [{"loc": "p1", "role": "body", "text": "你好", "author": None}]}).encode()

async def test_fingerprint_tracks_the_staged_bytes_when_source_becomes_a_symlink(tmp_path):
    source = tmp_path / "original.md"
    original = "你好".encode()
    source.write_bytes(original)
    outside = tmp_path / "outside.md"
    outside.write_text("replacement text")
    work = tmp_path / "work"
    work.mkdir()

    class SwappingBackend(Backend):
        async def exec_shell(self, argv, cwd=None, timeout=None):
            source.unlink()
            source.symlink_to(outside)
            assert (work / "in" / Path(argv[3]).name).read_bytes() == original
            return await super().exec_shell(argv, cwd, timeout)

    runner = ParseRunner(Box(SwappingBackend([ExecResult(0, OK, b"")])), work)
    parsed = await runner.parse(source, "md")
    assert isinstance(parsed, Parsed)
    assert parsed.snapshot.fingerprint == hashlib.sha256(original).hexdigest()
    assert parsed.snapshot.size == len(original)
    assert list((work / "in").iterdir()) == []

async def test_clone_copy_then_cleanup(tmp_path):
    src = tmp_path / "orig.md"; src.write_text("你好", encoding="utf-8")
    work = tmp_path / "work"; work.mkdir()
    be = Backend([ExecResult(0, OK, b"")])
    pr = ParseRunner(Box(be), work)
    r = await pr.parse(src, "md")
    assert isinstance(r, Parsed) and r.segments[0].text == "你好" and r.segments[0].author == ""
    argv, timeout = be.calls[0]
    assert argv[:3] == [sys.executable, "-I", DOC_EXTRACT] and argv[3].startswith(str(work / "in") + "/")
    assert list((work / "in").iterdir()) == []                 # 副本用完就删
    assert src.read_text(encoding="utf-8") == "你好"            # 原件没动


@pytest.mark.parametrize("replace_parent", [False, True])
async def test_reject_link_substituted_after_inventory(tmp_path, replace_parent):
    from megent.distill.inventory import resolve_path, scan

    root = tmp_path / "import"
    folder = root / "selected"
    folder.mkdir(parents=True)
    file = folder / "document.md"
    file.write_text("selected")
    keys = tmp_path / "Keys"
    keys.mkdir()
    (keys / file.name).write_text("private")
    inventory = scan(root, tmp_path)
    selected = inventory.sources[0].files[0][0]
    source = resolve_path(root, tmp_path, selected)
    file.unlink()
    if replace_parent:
        folder.rmdir()
        folder.symlink_to(keys, target_is_directory=True)
    else:
        file.symlink_to(keys / file.name)
    with pytest.raises(ValueError, match="symbolic links"):
        resolve_path(root, tmp_path, selected)
    work = tmp_path / "work"
    work.mkdir()
    backend = Backend([])
    assert isinstance(await ParseRunner(Box(backend), work).parse(source, "md"), ParseFailed)
    assert backend.calls == [] and not list((work / "in").iterdir())

async def test_one_bad_file_does_not_stop_the_batch(tmp_path):
    work = tmp_path / "w"; work.mkdir()
    (tmp_path / "a.md").write_text("x"); (tmp_path / "b.md").write_text("y")
    pr = ParseRunner(Box(Backend([ExecResult(1, b"", b"boom"), ExecResult(0, OK, b"")])), work)
    assert isinstance(await pr.parse(tmp_path / "a.md", "md"), ParseFailed)
    assert isinstance(await pr.parse(tmp_path / "b.md", "md"), Parsed)

async def test_parser_timeout_is_per_file(tmp_path):
    work = tmp_path / "w"; work.mkdir(); (tmp_path / "a.pdf").write_bytes(b"%PDF")
    r = await ParseRunner(Box(Backend([ExecResult(-1, b"", b"timeout")])), work).parse(tmp_path / "a.pdf", "pdf")
    assert isinstance(r, ParseFailed) and "timed out" in r.error

async def test_output_too_large_and_garbage_are_failures(tmp_path):
    work = tmp_path / "w"; work.mkdir(); (tmp_path / "a.md").write_text("x")
    pr = ParseRunner(Box(Backend([ExecResult(0, b"x" * 4_000_001, b""), ExecResult(0, b"not json", b""),
                                  ExecResult(0, b'{"ok": false, "error": "not a zip (encrypted?)"}', b"")])), work)
    errs = [(await pr.parse(tmp_path / "a.md", "md")).error for _ in range(3)]
    assert errs == ["output too large", "no result", "not a zip (encrypted?)"]

async def test_raw_author_names_are_kept(tmp_path):
    work = tmp_path / "w"; work.mkdir(); (tmp_path / "a.docx").write_bytes(b"x")
    data = json.dumps({"ok": True, "kind": "docx", "meta": {}, "email": None, "truncated": False, "segments": [
        {"loc": "p1", "role": "body", "text": "正文", "author": None},
        {"loc": "ins1", "role": "insertion", "text": "加的", "author": "Alex Chen"}]}).encode()
    r = await ParseRunner(Box(Backend([ExecResult(0, data, b"")])), work).parse(tmp_path / "a.docx", "docx")
    assert [s.author for s in r.segments] == ["", "Alex Chen"]

async def test_bad_segments_rejected(tmp_path):
    work = tmp_path / "w"; work.mkdir(); (tmp_path / "a.md").write_text("x")
    bad = json.dumps({"ok": True, "kind": "md", "meta": {}, "email": None, "truncated": False,
                      "segments": [{"loc": 3, "text": None}]}).encode()
    assert isinstance(await ParseRunner(Box(Backend([ExecResult(0, bad, b"")])), work).parse(tmp_path / "a.md", "md"),
                      ParseFailed)
