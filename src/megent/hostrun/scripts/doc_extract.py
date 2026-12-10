"""在导入容器里把一份文档转成分段文字，由控制服务的 ParseRunner 通过 `container exec` 调用（阶段 1 Task 17）。
用法：python3 -I doc_extract.py <文件路径> <文字最多多少字节> <整行 JSON 最多多少字节>
文件类型看扩展名（ParseRunner 把副本命名成 <序号>.<类型>）。
标准输出一行 JSON：
  {"ok": true, "kind": ..., "meta": {...}, "segments": [{"loc", "role", "text", "author"}, ...], "email": {...} | null,
   "truncated": bool}
或 {"ok": false, "error": "..."}。整行 JSON 超过第二个上限时改成 {"ok": false, "error": "output too large"}。
第三方库（openpyxl、pypdf、extract_msg）只在用到的分支里导入：本机测试只测标准库就能解析的格式。
作者姓名（Word 修订、批注的 w:author）原样输出，判断是不是你写的由控制服务做（Task 19）。"""
import json, re, resource, sys, zipfile

CPU_SECONDS = 60                     # 同 pdf_read.py：exec 那头超时被杀，容器里的这个进程也不会一直跑下去
MEMORY_BYTES = 1024 * 1024 * 1024
XML_MAX_BYTES = 256 * 1024 * 1024    # zip 里单个 XML 解压后的上限（防压缩炸弹）
XLSX_MAX_ROWS = 5000                 # 每个表最多读这么多行
PDF_MAX_PAGES = 300
ANTIWORD_TIMEOUT_S = 60
NOT_ZIP = {"ok": False, "error": "not a zip (encrypted?)"}

W_NS = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"
A_NS = "http://schemas.openxmlformats.org/drawingml/2006/main"
W = "{%s}" % W_NS
CORE_TAGS = {"creator": "{http://purl.org/dc/elements/1.1/}creator",
             "last_modified_by": "{http://schemas.openxmlformats.org/package/2006/metadata/core-properties}lastModifiedBy",
             "title": "{http://purl.org/dc/elements/1.1/}title",
             "created": "{http://purl.org/dc/terms/}created",
             "modified": "{http://purl.org/dc/terms/}modified"}


class _Out:
    """收集分段；文字累计（UTF-8 字节）到上限就停，置 truncated。"""
    def __init__(self, text_max):
        self.segments, self.used, self.max, self.truncated = [], 0, text_max, False

    def add(self, loc, role, text, author=None):
        """加一段；返回 False 表示已满，调用方应停下。空文字不算一段。"""
        if self.truncated:
            return False
        text = text.strip()
        if not text:
            return True
        b = len(text.encode())
        if self.used + b > self.max:
            room = self.max - self.used
            cut = text.encode()[:room].decode("utf-8", "ignore").strip() if room > 0 else ""
            if cut:
                self.segments.append({"loc": loc, "role": role, "text": cut, "author": author})
                self.used += len(cut.encode())
            self.truncated = True
            return False
        self.segments.append({"loc": loc, "role": role, "text": text, "author": author})
        self.used += b
        return True


def _result(kind, out, meta=None, email=None, truncated=False):
    return {"ok": True, "kind": kind, "meta": meta or {}, "segments": out.segments, "email": email,
            "truncated": bool(out.truncated or truncated)}


# ---------- 文字文件的解码 ----------

def _read_capped(path, limit):
    with open(path, "rb") as f:
        data = f.read(limit + 1)
    return (data[:limit], True) if len(data) > limit else (data, False)


def _decode(data, cut):
    """UTF-8 → GB18030 → UTF-8 加 replace。读的时候截过（cut）的，末尾可能有半个字，先去掉再试。"""
    for enc, tail in (("utf-8", 3), ("gb18030", 3)):
        for k in range(tail + 1 if cut else 1):
            try:
                return (data[:-k] if k else data).decode(enc)
            except UnicodeDecodeError:
                continue
    return data.decode("utf-8", errors="replace")


def _read_text(path, text_max):
    # GB18030 两个字节一个汉字、UTF-8 三个：读原文件的两倍上限就够填满文字上限，不把超大文件整个读进内存
    data, cut = _read_capped(path, text_max * 2 + 8)
    return _decode(data, cut).replace("\r\n", "\n").replace("\r", "\n"), cut


def _paragraphs(text):
    return [p for p in (x.strip() for x in re.split(r"\n\s*\n", text)) if p]


def _plain(path, kind, text_max):
    text, cut = _read_text(path, text_max)
    out = _Out(text_max)
    for i, p in enumerate(_paragraphs(text), 1):
        if not out.add(f"p{i}", "body", p):
            break
    return _result(kind, out, truncated=cut)


def _csv(path, kind, text_max):
    import csv, io
    text, cut = _read_text(path, text_max)
    out = _Out(text_max)
    try:
        rows = list(csv.reader(io.StringIO(text)))
        lines = [" | ".join(v.strip() for v in row if v.strip()) for row in rows]
    except csv.Error:
        lines = text.split("\n")
    for i, line in enumerate(lines, 1):
        if not out.add(f"r{i}", "cell", line):
            break
    return _result(kind, out, truncated=cut)


# ---------- html ----------

_BLOCK_TAGS = {"p", "div", "br", "li", "tr", "h1", "h2", "h3", "h4", "h5", "h6", "table", "ul", "ol",
               "blockquote", "pre", "section", "article", "header", "footer", "hr", "td", "th", "title"}


def _html_blocks(html, *, email=False):
    from html.parser import HTMLParser

    class P(HTMLParser):
        def __init__(self):
            super().__init__(convert_charrefs=True)
            self.blocks, self.cur, self.skip = [], [], 0
            self.quote_depth = 0
            self.quote_blocks = []

        def _flush(self):
            t = re.sub(r"\s+", " ", "".join(self.cur)).strip()
            if t:
                if self.quote_depth:
                    self.quote_blocks.append(t)
                else:
                    self.blocks.append(t)
            self.cur = []

        def handle_starttag(self, tag, attrs):
            if tag in ("script", "style"):
                self.skip += 1
            elif tag in _BLOCK_TAGS:
                self._flush()
                if email and tag == "blockquote":
                    self.quote_depth += 1

        def handle_startendtag(self, tag, attrs):
            if tag in _BLOCK_TAGS:
                self._flush()

        def handle_endtag(self, tag):
            if tag in ("script", "style"):
                self.skip = max(0, self.skip - 1)
            elif tag in _BLOCK_TAGS:
                self._flush()
                if email and tag == "blockquote":
                    self.quote_depth = max(0, self.quote_depth - 1)

        def handle_data(self, data):
            if not self.skip:
                self.cur.append(data)

    p = P()
    p.feed(html)
    p.close()
    p._flush()
    return (p.blocks, p.quote_blocks) if email else p.blocks


def _html(path, kind, text_max):
    text, cut = _read_text(path, text_max)
    out = _Out(text_max)
    for i, b in enumerate(_html_blocks(text), 1):
        if not out.add(f"p{i}", "body", b):
            break
    return _result(kind, out, truncated=cut)


# ---------- Office（zip + XML） ----------

def _zip_xml(z, name):
    """读 zip 里的一个 XML；不存在返回 None。解压后太大就报错，不读进内存。"""
    import xml.etree.ElementTree as ET
    try:
        info = z.getinfo(name)
    except KeyError:
        return None
    if info.file_size > XML_MAX_BYTES:
        raise ValueError(f"{name} too large")
    return ET.fromstring(z.read(info))


def _core_meta(z):
    meta = {k: "" for k in CORE_TAGS}
    root = _zip_xml(z, "docProps/core.xml")
    if root is not None:
        for k, tag in CORE_TAGS.items():
            el = root.find(tag)
            if el is not None and el.text:
                meta[k] = el.text.strip()
    return meta


def _open_zip(path):
    if not zipfile.is_zipfile(path):
        return None
    try:
        return zipfile.ZipFile(path)
    except (zipfile.BadZipFile, OSError):
        return None


def _docx_para(p, ins_del):
    """一个 w:p 的正文文字：w:t，包括 w:ins 里的，不包括 w:del 里的。
    w:ins、w:del 按出现顺序记进 ins_del。嵌套的段落（文本框）不往下走：调用方的 iter() 会单独轮到它。"""
    parts = []

    def walk(el, in_del):
        for c in el:
            if c.tag == W + "p":
                continue
            if c.tag == W + "ins":
                ins_del.append(("ins", c))
                walk(c, in_del)
            elif c.tag == W + "del":
                ins_del.append(("del", c))
                walk(c, True)
            elif c.tag == W + "t":
                if not in_del:
                    parts.append(c.text or "")
            elif c.tag in (W + "tab",):
                if not in_del:
                    parts.append("\t")
            elif c.tag in (W + "br", W + "cr"):
                if not in_del:
                    parts.append("\n")
            else:
                walk(c, in_del)

    walk(p, False)
    return "".join(parts)


def _change_text(el):
    return "".join(t.text or "" for t in el.iter() if t.tag in (W + "t", W + "delText"))


def _docx(path, kind, text_max):
    z = _open_zip(path)
    if z is None:
        return dict(NOT_ZIP)
    with z:
        meta = _core_meta(z)
        doc = _zip_xml(z, "word/document.xml")
        comments = _zip_xml(z, "word/comments.xml")
    out = _Out(text_max)
    n_p = n_ins = n_del = 0
    full = False
    if doc is not None:
        body = doc.find(W + "body")
        # iter() 已经包括嵌套的段落；_docx_para 遇到嵌套段落不往下走，同一段文字不会算两次
        for p in (body if body is not None else doc).iter(W + "p"):
            changes = []
            text = _docx_para(p, changes)
            if text.strip():
                n_p += 1
                if not out.add(f"p{n_p}", "body", text):
                    full = True
                    break
            for what, el in changes:
                t = _change_text(el)
                if not t.strip():
                    continue
                author = el.get(W + "author")
                if what == "ins":
                    n_ins += 1
                    ok = out.add(f"ins{n_ins}", "insertion", t, author)
                else:
                    n_del += 1
                    ok = out.add(f"del{n_del}", "deletion", t, author)
                if not ok:
                    full = True
                    break
            if full:
                break
    if comments is not None and not full:
        n_c = 0
        for c in comments.iter(W + "comment"):
            paras = ["".join(t.text or "" for t in p.iter(W + "t")) for p in c.iter(W + "p")]
            text = "\n".join(x for x in paras if x.strip())
            if not text.strip():
                continue
            n_c += 1
            if not out.add(f"comment{n_c}", "comment", text, c.get(W + "author")):
                break
    return _result(kind, out, meta)


def _pptx(path, kind, text_max):
    z = _open_zip(path)
    if z is None:
        return dict(NOT_ZIP)
    out = _Out(text_max)
    with z:
        meta = _core_meta(z)
        slides = []
        for name in z.namelist():
            m = re.fullmatch(r"ppt/slides/slide(\d+)\.xml", name)
            if m:
                slides.append((int(m.group(1)), name))
        for n, name in sorted(slides):
            root = _zip_xml(z, name)
            paras = ["".join(t.text or "" for t in p.iter("{%s}t" % A_NS)) for p in root.iter("{%s}p" % A_NS)]
            if not out.add(f"slide{n}", "slide", "\n".join(x for x in paras if x.strip())):
                break
    return _result(kind, out, meta)


def _cell_str(v):
    if v is None:
        return ""
    if hasattr(v, "isoformat"):
        return v.isoformat()
    return str(v).strip()


def _xlsx(path, kind, text_max):
    if not zipfile.is_zipfile(path):
        return dict(NOT_ZIP)
    import openpyxl
    wb = openpyxl.load_workbook(path, read_only=True, data_only=True)
    out, capped = _Out(text_max), False
    try:
        p = wb.properties
        meta = {"creator": _cell_str(p.creator), "last_modified_by": _cell_str(p.lastModifiedBy),
                "title": _cell_str(p.title), "created": _cell_str(p.created), "modified": _cell_str(p.modified)}
        full = False
        for ws in wb.worksheets:
            for i, row in enumerate(ws.iter_rows(values_only=True), 1):
                if i > XLSX_MAX_ROWS:
                    capped = True
                    break
                line = " | ".join(s for s in (_cell_str(v) for v in row) if s)
                if not out.add(f"{ws.title}!r{i}", "cell", line):
                    full = True
                    break
            if full:
                break
    finally:
        wb.close()
    return _result(kind, out, meta, truncated=capped)


def _pdf(path, kind, text_max):
    from pypdf import PdfReader
    reader = PdfReader(path)
    if reader.is_encrypted:
        try:
            if not reader.decrypt(""):
                return {"ok": False, "error": "encrypted pdf"}
        except Exception:
            return {"ok": False, "error": "encrypted pdf"}
    total = len(reader.pages)
    meta = {"creator": "", "last_modified_by": "", "title": "", "created": "", "modified": ""}
    try:
        md = reader.metadata
        if md is not None:
            meta["creator"] = _cell_str(md.author)
            meta["title"] = _cell_str(md.title)
            meta["created"] = _cell_str(md.creation_date)
            meta["modified"] = _cell_str(md.modification_date)
    except Exception:
        pass                         # 元数据坏了不影响正文
    out = _Out(text_max)
    for n in range(1, min(total, PDF_MAX_PAGES) + 1):
        try:
            text = reader.pages[n - 1].extract_text() or ""
        except Exception:
            continue                 # 这一页读不了，跳过
        if not out.add(f"page{n}", "page", text):
            break
    return _result(kind, out, meta, truncated=total > PDF_MAX_PAGES)


def _doc(path, kind, text_max):
    import subprocess
    try:
        r = subprocess.run(["antiword", "-w", "0", path], capture_output=True, timeout=ANTIWORD_TIMEOUT_S)
    except subprocess.TimeoutExpired:
        return {"ok": False, "error": "antiword timed out"}
    except FileNotFoundError:
        return {"ok": False, "error": "antiword not installed"}
    if r.returncode != 0:
        return {"ok": False, "error": f"antiword exited with {r.returncode}"}
    out = _Out(text_max)
    for i, p in enumerate(_paragraphs(_decode(r.stdout, False).replace("\r\n", "\n")), 1):
        if not out.add(f"p{i}", "body", p):
            break
    return _result(kind, out)


def _addr_list(s):
    return [x.strip() for x in re.split(r"[;,]", s or "") if x.strip()]


def _msg(path, kind, text_max):
    import extract_msg
    m = extract_msg.Message(path)
    try:
        email = {"from": _cell_str(m.sender), "to": _addr_list(m.to), "cc": _addr_list(m.cc),
                 "date": _cell_str(m.date), "subject": _cell_str(m.subject),
                 "message_id": _cell_str(getattr(m, "messageId", None))}
        body = m.body or ""
    finally:
        m.close()
    out = _Out(text_max)
    out.add("body", "email_body", body)
    return _result(kind, out, email=email)


def _eml(path, kind, text_max):
    from email import policy
    from email.parser import BytesParser
    data, cut = _read_capped(path, max(text_max * 4, 1024 * 1024))
    msg = BytesParser(policy=policy.default).parsebytes(data)

    def header(name):
        try:
            return str(msg.get(name) or "").strip()
        except Exception:
            return ""

    def addrs(name):
        try:
            h = msg.get(name)
            if h is None:
                return []
            return [str(a) for a in getattr(h, "addresses", ())] or _addr_list(str(h))
        except Exception:
            return _addr_list(header(name))

    email = {"from": header("From"), "to": addrs("To"), "cc": addrs("Cc"), "date": header("Date"),
             "subject": header("Subject"), "message_id": header("Message-ID")}

    def content(part):
        try:
            return part.get_content()
        except Exception:
            payload = part.get_payload(decode=True) or b""
            return payload.decode(part.get_content_charset() or "utf-8", errors="replace")

    body = ""
    quoted = []
    try:
        part = msg.get_body(preferencelist=("plain",))
        if part is not None:
            body = content(part)
        else:
            part = msg.get_body(preferencelist=("html",))
            if part is not None:
                blocks, quoted = _html_blocks(content(part), email=True)
                body = "\n\n".join(blocks)
    except Exception:
        body = ""
    out = _Out(text_max)
    out.add("body", "email_body", body if isinstance(body, str) else "")
    for i, block in enumerate(quoted, 1):
        if not out.add(f"quoted{i}", "email_quote", block):
            break
    return _result(kind, out, email=email, truncated=cut)


HANDLERS = {"docx": _docx, "pptx": _pptx, "xlsx": _xlsx, "pdf": _pdf, "doc": _doc, "msg": _msg, "eml": _eml,
            "html": _html, "htm": _html, "md": _plain, "txt": _plain, "csv": _csv}


def extract(path: str, text_max: int) -> dict:
    """按扩展名解析一份文件。出错返回 {"ok": False, "error": ...}，不往外抛。"""
    kind = path.rsplit(".", 1)[-1].lower() if "." in path.rsplit("/", 1)[-1] else ""
    handler = HANDLERS.get(kind)
    if handler is None:
        return {"ok": False, "error": f"unsupported kind {kind!r}"}
    try:
        return handler(path, kind, text_max)
    except MemoryError:
        return {"ok": False, "error": "out of memory"}
    except Exception as e:
        # 只给异常类型和简短说明；不同库的说明可能带几个字的原文，截短
        return {"ok": False, "error": f"{type(e).__name__}: {str(e)[:200]}"}


def main(argv):
    path, text_max, json_max = argv[1], int(argv[2]), int(argv[3])
    try:
        resource.setrlimit(resource.RLIMIT_CPU, (CPU_SECONDS, CPU_SECONDS))
        resource.setrlimit(resource.RLIMIT_AS, (MEMORY_BYTES, MEMORY_BYTES))
    except (ValueError, OSError):
        pass                         # 有的系统不让设，容器本身的 CPU、内存限制还在
    line = json.dumps(extract(path, text_max), ensure_ascii=False)
    if len(line.encode()) > json_max:
        line = json.dumps({"ok": False, "error": "output too large"})
    return line


if __name__ == "__main__":
    sys.stdout.write(main(sys.argv))
