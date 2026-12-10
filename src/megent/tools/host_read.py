import fnmatch, json, sys
from agentscope.message import TextBlock, ToolResultState
from agentscope.tool import Read, ToolChunk
from agentscope.tool._builtin._read import (
    _DEFAULT_MODEL_INPUT_TYPES, _PDF_MAX_PAGES_PER_READ, _PDF_MAX_PAGES_WITHOUT_RANGE)
from megent.hostrun.profile import PDF_READ

PDF_SCRIPT = str(PDF_READ)
PDF_TIMEOUT_S = 60.0
PDF_TEXT_MAX_BYTES = 1_000_000          # 给模型的文字最多这么多（之后工具网关还会截到 TOOL_RESULT_MAX_CHARS）
PDF_OUTPUT_MAX_BYTES = 4_000_000        # 解析脚本输出的整行 JSON 最多这么多；超过就算出错，不去解析半截 JSON
IMAGE_MAX_BYTES = 5 * 1024 * 1024       # 图片原文件最多 5 MiB（base64 后约 6.7 MiB），远在本机接口一行 16 MiB 以内


class HostRead(Read):
    """和 AgentScope 的 Read 一样，只是 PDF 交给本机沙箱里的 pdf_read.py 解析，控制服务进程里不碰 pypdf。"""
    def __init__(self, backend, *, model_input_types=None, interpreter=sys.executable, script=PDF_SCRIPT,
                 timeout_s=PDF_TIMEOUT_S, text_max_bytes=PDF_TEXT_MAX_BYTES, output_max_bytes=PDF_OUTPUT_MAX_BYTES,
                 image_max_bytes=IMAGE_MAX_BYTES, **kw):
        types = _DEFAULT_MODEL_INPUT_TYPES if model_input_types is None else model_input_types
        # 图片照原版（默认四种图片类型照常读）；只去掉 PDF 类型，PDF 一律由下面的方法给文字，工具说明也就照实写"按页给文字"
        super().__init__(backend=backend, model_input_types=[t for t in types if not fnmatch.fnmatch("application/pdf", t)], **kw)
        self._interpreter, self._script, self._timeout_s = interpreter, script, timeout_s
        self._text_max, self._output_max, self._image_max = text_max_bytes, output_max_bytes, image_max_bytes

    async def _read_image_file(self, file_path, ext):
        """先在容器里看文件多大，超过上限就返回一个工具错误，不把整张图读回来、塞进响应。"""
        r = await self._backend.exec_shell(
            [self._interpreter, "-I", "-c", "import os, sys; print(os.path.getsize(sys.argv[1]))", file_path], timeout=10.0)
        try:
            size = int(r.stdout.strip()) if r.exit_code == 0 else None
        except ValueError:
            size = None
        if size is None:
            return ToolChunk(content=[TextBlock(text="Error reading image: could not get its size")],
                             state=ToolResultState.ERROR, is_last=True)
        if size > self._image_max:
            return ToolChunk(content=[TextBlock(
                text=f"Error: image too large ({size / 1048576:.1f} MiB; at most {self._image_max / 1048576:.0f} MiB can be shown).")],
                state=ToolResultState.ERROR, is_last=True)
        return await super()._read_image_file(file_path, ext)

    async def _read_pdf(self, file_path, pages=None):
        def error(text):
            return ToolChunk(content=[TextBlock(text=text)], state=ToolResultState.ERROR, is_last=True)
        r = await self._backend.exec_shell(
            [self._interpreter, "-I", self._script, file_path, pages or "",
             str(_PDF_MAX_PAGES_WITHOUT_RANGE), str(_PDF_MAX_PAGES_PER_READ), str(self._text_max), str(self._output_max)],
            timeout=self._timeout_s)
        if r.exit_code != 0:
            why = "timed out" if r.exit_code == -1 else f"parser exited with {r.exit_code}"
            return error(f"Error reading PDF: {why}")
        if len(r.stdout) > self._output_max:
            return error("Error reading PDF: parser output too large")      # 不截半截 JSON 去解析
        try:
            data = json.loads(r.stdout)
        except ValueError:
            return error("Error reading PDF: parser returned no result")
        if not data.get("ok"):
            return error(data.get("error") or "Error reading PDF")
        text, truncated = data["text"], bool(data.get("truncated"))
        if len(text.encode()) > self._text_max:                            # 再核一遍文字大小
            text = text.encode()[: self._text_max].decode("utf-8", "ignore"); truncated = True
        text += "\n[PDF 文字太多，只给出了前一部分]" if truncated else ""
        return ToolChunk(content=[TextBlock(text=text)], state=ToolResultState.RUNNING, is_last=True)
