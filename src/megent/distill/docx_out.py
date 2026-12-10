"""把"关于你"初稿和"我的档案"写成 Word 文件（python-docx 1.2.0）。
这里只排版：所有文字（包括界面语言的标题）都由调用方给好。文件权限 0600，先写临时文件再改名。
"""
from __future__ import annotations
import os
from dataclasses import dataclass
from pathlib import Path
import docx
from docx.shared import Cm
@dataclass(frozen=True)
class Chapter:
    number: int
    title: str
    conclusion: str | None
    items: list[tuple[str, str, str]]     # (编号 "3.2", 正文（带"猜的"等标记）, 依据那一行)
    empty_line: str
    more_line: str | None
def write_docx(path: Path, title: str, generated: str, sketch_title: str, sketch_note: str | None,
               sketch_lines: list[str], chapters: list[Chapter], doc_marker: str) -> None:
    doc = docx.Document()
    doc.add_heading(title, 0)
    doc.add_paragraph(doc_marker)
    doc.add_paragraph(generated)
    doc.add_heading(sketch_title, 1)
    if sketch_note:
        doc.add_paragraph(sketch_note)
    for line in sketch_lines:
        doc.add_paragraph(line)
    doc.add_page_break()
    for ch in chapters:
        doc.add_heading(ch.title, 1)
        if ch.conclusion:
            doc.add_paragraph(ch.conclusion)
        for number, text, basis in ch.items:
            doc.add_paragraph(f"〔{number}〕 {text}")
            if basis:
                p = doc.add_paragraph(basis)
                p.paragraph_format.left_indent = Cm(0.5)
        if ch.more_line:
            doc.add_paragraph(ch.more_line)
        doc.add_paragraph(ch.empty_line)
    path = Path(path)
    tmp = path.with_name(path.name + ".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        with os.fdopen(fd, "wb") as f:
            doc.save(f)
            f.flush()
            os.fsync(f.fileno())
        os.chmod(tmp, 0o600)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except FileNotFoundError:
            pass
        raise
