"""在任务容器里解析 PDF，由控制服务的 ContainedRead 通过 `container exec` 调用（Task 14）。
用法：python3 -I pdf_read.py <文件路径> <页码范围，没有就传空字符串> <不给范围时最多几页> <每次最多几页> <文字最多多少字节> <整行 JSON 最多多少字节>
标准输出一行 JSON：{"ok": true, "text": ..., "total_pages": n, "truncated": bool} 或 {"ok": false, "error": "..."}。
两个上限分开算：文字按 UTF-8 字节，JSON 按编码后的字节（引号、反斜杠、换行转义后会变长）。输出的整行 JSON 一定不超过第二个上限。"""
import json, re, resource, sys

CPU_SECONDS = 60                     # 自己给自己设 CPU 上限：exec 的那头超时被杀，容器里的这个进程也不会一直跑下去
MEMORY_BYTES = 1024 * 1024 * 1024


def main(argv):
    path, pages = argv[1], argv[2]
    max_no_range, max_per_read, max_text, max_json = int(argv[3]), int(argv[4]), int(argv[5]), int(argv[6])
    try:
        resource.setrlimit(resource.RLIMIT_CPU, (CPU_SECONDS, CPU_SECONDS))
        resource.setrlimit(resource.RLIMIT_AS, (MEMORY_BYTES, MEMORY_BYTES))
    except (ValueError, OSError):
        pass                         # 有的系统不让设，容器本身的 CPU、内存限制还在
    try:
        from pypdf import PdfReader
        reader = PdfReader(path)
        total = len(reader.pages)
    except Exception as e:
        return {"ok": False, "error": f"Error reading PDF: {e}"}
    if not pages:
        if total > max_no_range:
            return {"ok": False, "error": f"Error: PDF has {total} pages, more than {max_no_range}. "
                    f"You must provide the pages parameter (e.g. \"1-5\") to read specific pages, "
                    f"max {max_per_read} pages per request."}
        first, last = 1, total
    else:
        m = re.fullmatch(r"\s*(\d+)\s*(?:-\s*(\d+)\s*)?", pages)
        if not m:
            return {"ok": False, "error": f"Error: Invalid pages {pages!r}. Expected a page number or range like \"3\" or \"1-5\"."}
        first = int(m.group(1)); last = int(m.group(2)) if m.group(2) else first
        if first < 1 or first > last or first > total:
            return {"ok": False, "error": f"Error: Invalid pages {pages!r}. PDF has {total} page(s)."}
        last = min(last, total)
        if last - first + 1 > max_per_read:
            return {"ok": False, "error": f"Error: Requested {last - first + 1} pages, at most {max_per_read} pages can be read per request."}
    parts, text_bytes, json_bytes, truncated = [], 0, 200, False      # 200：JSON 外壳和其他字段留的余量
    for n in range(first, last + 1):
        try:
            text = reader.pages[n - 1].extract_text() or ""
        except Exception as e:
            text = f"[page {n} could not be read: {type(e).__name__}]"
        part = ("\n\n" if parts else "") + f"--- Page {n}/{total} ---\n{text}"
        tb = len(part.encode())
        jb = len(json.dumps(part, ensure_ascii=False).encode()) - 2
        if text_bytes + tb > max_text or json_bytes + jb > max_json:
            while part and (text_bytes + len(part.encode()) > max_text
                            or json_bytes + len(json.dumps(part, ensure_ascii=False).encode()) - 2 > max_json):
                part = part[: len(part) * 3 // 4]                       # 逐步截短，直到两个上限都放得下
            parts.append(part)
            truncated = True
            break
        parts.append(part); text_bytes += tb; json_bytes += jb
    return {"ok": True, "text": "".join(parts), "total_pages": total, "truncated": truncated}


if __name__ == "__main__":
    sys.stdout.write(json.dumps(main(sys.argv), ensure_ascii=False))
