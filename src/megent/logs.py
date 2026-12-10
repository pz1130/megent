"""日志（设计第 9.2 节"日志不抄正文"）。

过滤器挂在 handler 上，不挂在 logger 上：logger 上的过滤器管不到子 logger
（megent.outbox 等）往上传的日志，会原样写进文件。以后再加别的 handler 也要挂。
"""
from __future__ import annotations

import logging
import os
from logging.handlers import RotatingFileHandler

from megent.paths import Paths
from megent.secrets.redact import Redactor

_FORMAT = "%(asctime)s %(levelname)s %(name)s %(message)s"


class _PrivateRotatingFileHandler(RotatingFileHandler):
    """每次（含轮转后新建）打开日志文件都以 0600 创建，没有先建后改权限的空窗。"""

    def _open(self):
        fd = os.open(self.baseFilename, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
        return os.fdopen(fd, "a", encoding=self.encoding, errors=self.errors)


class RedactingFilter(logging.Filter):
    def __init__(self, redactor: Redactor):
        super().__init__()
        self._redactor = redactor

    def filter(self, record: logging.LogRecord) -> bool:
        record.msg = self._redactor.redact(record.getMessage()).text
        record.args = ()
        # 异常回溯和调用栈是格式化时才从 exc_info / stack_info 渲染的，这里先渲染、脱敏再清掉原对象
        if record.exc_info:
            rendered = logging.Formatter().formatException(record.exc_info)
            record.exc_text = self._redactor.redact(rendered).text
            record.exc_info = None
        elif record.exc_text:
            record.exc_text = self._redactor.redact(record.exc_text).text
        if record.stack_info:
            record.stack_info = self._redactor.redact(record.stack_info).text
        return True


def setup_logging(paths: Paths, redactor: Redactor, level: int = logging.INFO, filename: str = "megent.log") -> None:
    """filename：每个进程写自己的文件（看门狗写 watchdog.log），两个进程轮转同一个文件会互相踩。"""
    logger = logging.getLogger("megent")
    logger.setLevel(level)
    target = str(paths.logs / filename)
    for h in list(logger.handlers):
        if isinstance(h, RotatingFileHandler):
            if h.baseFilename == os.path.abspath(target):
                return
            logger.removeHandler(h)
            h.close()
    paths.logs.mkdir(parents=True, exist_ok=True)
    handler = _PrivateRotatingFileHandler(target, maxBytes=5_000_000, backupCount=5, encoding="utf-8")
    handler.setFormatter(logging.Formatter(_FORMAT))
    handler.addFilter(RedactingFilter(redactor))
    logger.addHandler(handler)


def log_event(logger: logging.Logger, event: str, **fields) -> None:
    """写一行 `event key=value`。fields 只放 id、类型、状态、数字、错误种类，不放正文。"""
    logger.info(" ".join([event, *(f"{k}={v}" for k, v in fields.items())]))
