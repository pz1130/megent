import logging
from logging.handlers import RotatingFileHandler
from megent.logs import setup_logging, log_event
from megent.secrets.redact import Redactor

def test_secret_in_message_redacted(home):
    setup_logging(home, Redactor(lambda: ["feishu-secret-123456"]))
    log = logging.getLogger("megent.test")
    log.info("connecting with %s", "feishu-secret-123456")
    log.info("key sk-ant-api03-" + "a" * 40)
    for h in logging.getLogger("megent").handlers: h.flush()
    text = (home.logs / "megent.log").read_text()
    assert "feishu-secret-123456" not in text and "sk-ant-api03" not in text
    assert "[已脱敏:known]" in text and "[已脱敏:anthropic]" in text

def test_filter_is_on_the_handler_not_the_logger(home):
    setup_logging(home, Redactor())
    root = logging.getLogger("megent")
    assert not root.filters                                    # 挂在 logger 上会漏掉子 logger 的日志
    assert all(any(type(f).__name__ == "RedactingFilter" for f in h.filters) for h in root.handlers)

def test_log_file_private(home):
    setup_logging(home, Redactor())
    logging.getLogger("megent").info("x")
    assert (home.logs / "megent.log").stat().st_mode & 0o777 == 0o600

def test_setup_is_idempotent(home):
    setup_logging(home, Redactor()); setup_logging(home, Redactor())
    assert len([h for h in logging.getLogger("megent").handlers if isinstance(h, RotatingFileHandler)]) == 1

def test_log_event_format(home, caplog):
    caplog.set_level(logging.INFO, logger="megent")
    log_event(logging.getLogger("megent.x"), "task.started", task_id="t_1", generation=2)
    assert "task.started task_id=t_1 generation=2" in caplog.text

def test_rotated_files_stay_private(home):
    setup_logging(home, Redactor())
    log = logging.getLogger("megent")
    h = next(h for h in log.handlers if isinstance(h, RotatingFileHandler))
    h.maxBytes = 200
    for i in range(20):
        log.info("line %d %s", i, "x" * 30)
    assert (home.logs / "megent.log.1").exists()
    for name in ("megent.log", "megent.log.1"):
        assert (home.logs / name).stat().st_mode & 0o777 == 0o600

def test_traceback_and_stack_redacted(home):
    setup_logging(home, Redactor(lambda: ["feishu-secret-123456"]))
    log = logging.getLogger("megent.test")
    try:
        raise ValueError("bad key sk-ant-api03-" + "b" * 40 + " and feishu-secret-123456")
    except ValueError:
        log.exception("failed")
    log.info("with stack feishu-secret-123456", stack_info=True)
    for h in logging.getLogger("megent").handlers: h.flush()
    text = (home.logs / "megent.log").read_text()
    assert "Traceback" in text and "ValueError" in text
    # 回溯里会印出测试源码行（含被拼接的字面量），所以查拼出来的密钥体而不是前缀
    assert "b" * 40 not in text and "feishu-secret-123456" not in text
    assert "[已脱敏:anthropic]" in text

def test_setup_with_other_path_replaces_handler(home, tmp_path_factory, monkeypatch):
    setup_logging(home, Redactor())
    other = tmp_path_factory.mktemp("other")
    monkeypatch.setenv("MEGENT_HOME", str(other))
    from megent.paths import Paths
    home2 = Paths.from_env()
    setup_logging(home2, Redactor())
    files = [h.baseFilename for h in logging.getLogger("megent").handlers if isinstance(h, RotatingFileHandler)]
    assert files == [str(home2.logs / "megent.log")]
