import logging
import os
import queue
import tempfile
import threading
import time
import unittest
from logging.handlers import QueueHandler, QueueListener, RotatingFileHandler
from types import TracebackType
from typing import NoReturn
from unittest.mock import MagicMock, patch

from utils.logger import flush_logging, get_logger, setup_logging, update_log_level
import pytest


pytestmark = pytest.mark.unit


def _listener_file_handlers():
    """返回 QueueListener 后台承载的文件 handler 列表（文件写盘已迁至后台线程）。

    需经模块引用动态读取 _LISTENER（其为模块级可变全局，import 值绑定会读到旧值）。
    """
    import utils.logger as _ul

    return list(_ul._LISTENER.handlers) if _ul._LISTENER is not None else []


def _flush_and_get_logger_files(log_dir: str):
    """记录写入后刷新队列，返回 (listener文件handlers, app.log内容)。"""
    flush_logging()
    app_log = os.path.join(log_dir, "app.log")
    with open(app_log, encoding="utf-8") as _f:
        content = _f.read()
    return _listener_file_handlers(), content


class TestLogger(unittest.TestCase):
    def setUp(self):
        # Create a temporary directory for logs
        self.test_dir = tempfile.TemporaryDirectory()
        self.log_dir = os.path.join(self.test_dir.name, "logs")

        # Patch LOG_DIR in logger module
        self.patcher = patch("utils.logger.LOG_DIR", self.log_dir)
        self.patcher.start()

        # Ensure log dir exists
        if not os.path.exists(self.log_dir):
            os.makedirs(self.log_dir)

        # 回收上一个用例遗留的 listener 线程，再重置 handlers（R7 隔离）
        from utils.logger import stop_logging

        stop_logging()

        # Reset logger handlers to avoid interference
        self.root_logger = logging.getLogger()
        self.original_handlers = self.root_logger.handlers[:]
        self.root_logger.handlers = []

    def tearDown(self):
        # 先停 listener（排空队列并 join 后台线程），再恢复/清理，避免线程写已删目录
        from utils.logger import stop_logging

        stop_logging()
        # Restore handlers
        self.root_logger.handlers = self.original_handlers
        self.patcher.stop()
        self.test_dir.cleanup()

    def test_setup_logging_defaults(self):
        """Test logging setup with default settings"""
        # Mock ConfigHandler to return defaults
        with (
            patch("utils.config_handler.ConfigHandler.get_log_max_mb", return_value=5),
            patch(
                "utils.config_handler.ConfigHandler.get_log_backup_count",
                return_value=5,
            ),
        ):
            logger = setup_logging("test_logger")

            # 文件 handler 已迁至 QueueListener 后台；root 上为 console + QueueHandler
            self.assertEqual(len(logger.handlers), 2)  # Console + QueueHandler

            # Check file handlers properties (now on the listener)
            file_handler = [
                h
                for h in _listener_file_handlers()
                if isinstance(h, RotatingFileHandler) and "app.log" in h.baseFilename
            ][0]
            self.assertEqual(file_handler.maxBytes, 5 * 1024 * 1024)
            self.assertEqual(file_handler.backupCount, 5)

    def test_setup_logging_custom_config(self):
        """Test logging setup with custom configuration"""
        with (
            patch("utils.config_handler.ConfigHandler.get_log_max_mb", return_value=1),
            patch(
                "utils.config_handler.ConfigHandler.get_log_backup_count",
                return_value=2,
            ),
        ):
            setup_logging()

            file_handler = [
                h
                for h in _listener_file_handlers()
                if isinstance(h, RotatingFileHandler) and "app.log" in h.baseFilename
            ][0]
            self.assertEqual(file_handler.maxBytes, 1 * 1024 * 1024)
            self.assertEqual(file_handler.backupCount, 2)

    def test_logger_writing(self):
        """Test that logger actually writes to file"""
        setup_logging()
        logger = get_logger()

        message = "Test log message unique string"
        logger.info(message)

        # Verify log file content (drain queue so listener has written to disk)
        _, content = _flush_and_get_logger_files(self.log_dir)
        self.assertIn(message, content)

    def test_get_logger_name(self):
        """Test get_logger with name"""
        logger = get_logger("my_module")
        self.assertEqual(logger.name, "my_module")


if __name__ == "__main__":
    unittest.main()


class TestGetLogger:
    def test_get_root_logger(self):
        logger = get_logger()
        assert isinstance(logger, logging.Logger)

    def test_get_named_logger(self):
        logger = get_logger("test_module")
        assert logger.name == "test_module"


class TestSetupLoggingNoisyLibs:
    def test_noisy_libs_suppressed(self, tmp_path):
        with patch("utils.logger.LOG_DIR", str(tmp_path / "test_logs")):
            setup_logging()
        noisy_libs = ["urllib3", "requests", "flet", "apscheduler"]
        for lib in noisy_libs:
            assert logging.getLogger(lib).level >= logging.WARNING


class TestUpdateLogLevel:
    def setup_method(self):
        self.root_logger = logging.getLogger()
        self.original_handlers = self.root_logger.handlers[:]
        self.root_logger.handlers = []

    def teardown_method(self):
        self.root_logger.handlers = self.original_handlers

    def test_update_to_debug(self, tmp_path):
        with patch("utils.logger.LOG_DIR", str(tmp_path / "test_logs")):
            setup_logging()
        update_log_level("DEBUG")
        assert logging.getLogger().level == logging.DEBUG

    def test_update_to_warning(self, tmp_path):
        with patch("utils.logger.LOG_DIR", str(tmp_path / "test_logs")):
            setup_logging()
        update_log_level("WARNING")
        assert logging.getLogger().level == logging.WARNING

    def test_update_to_error(self, tmp_path):
        with patch("utils.logger.LOG_DIR", str(tmp_path / "test_logs")):
            setup_logging()
        update_log_level("ERROR")
        assert logging.getLogger().level == logging.ERROR

    def test_update_unknown_defaults_to_info(self, tmp_path):
        with patch("utils.logger.LOG_DIR", str(tmp_path / "test_logs")):
            setup_logging()
        update_log_level("UNKNOWN_LEVEL")
        assert logging.getLogger().level == logging.INFO


class TestSetupLoggingDegradation:
    def setup_method(self):
        self.root_logger = logging.getLogger()
        self.original_handlers = self.root_logger.handlers[:]
        self.root_logger.handlers = []

    def teardown_method(self):
        self.root_logger.handlers = self.original_handlers

    def test_makedirs_failure_continues(self, tmp_path):
        log_dir = str(tmp_path / "test_logs")
        with (
            patch("utils.logger.LOG_DIR", log_dir),
            patch("os.path.exists", return_value=False),
            patch("os.makedirs", side_effect=PermissionError("no access")),
            patch("utils.config_handler.ConfigHandler.get_log_level", return_value="INFO"),
            patch("utils.config_handler.ConfigHandler.get_log_max_mb", return_value=5),
            patch(
                "utils.config_handler.ConfigHandler.get_log_backup_count",
                return_value=5,
            ),
        ):
            logger = setup_logging("degradation_test")
        assert logger is not None
        console_handlers = [h for h in logger.handlers if type(h) is logging.StreamHandler]
        assert len(console_handlers) >= 1

    def test_config_log_level_exception_defaults_info(self, tmp_path):
        log_dir = str(tmp_path / "test_logs")
        with (
            patch("utils.logger.LOG_DIR", log_dir),
            patch(
                "utils.config_handler.ConfigHandler.get_log_level",
                side_effect=ValueError("bad config"),
            ),
            patch("utils.config_handler.ConfigHandler.get_log_max_mb", return_value=5),
            patch(
                "utils.config_handler.ConfigHandler.get_log_backup_count",
                return_value=5,
            ),
        ):
            logger = setup_logging("level_fallback_test")
        assert logger.level == logging.INFO

    def test_config_rotation_exception_defaults(self, tmp_path):
        log_dir = str(tmp_path / "test_logs")
        with (
            patch("utils.logger.LOG_DIR", log_dir),
            patch("utils.config_handler.ConfigHandler.get_log_level", return_value="INFO"),
            patch(
                "utils.config_handler.ConfigHandler.get_log_max_mb",
                side_effect=OSError("unreadable"),
            ),
            patch(
                "utils.config_handler.ConfigHandler.get_log_backup_count",
                side_effect=OSError("unreadable"),
            ),
        ):
            setup_logging("rotation_fallback_test")
        file_handlers = [
            h for h in _listener_file_handlers() if isinstance(h, RotatingFileHandler) and "app.log" in h.baseFilename
        ]
        assert len(file_handlers) == 1
        assert file_handlers[0].maxBytes == 5 * 1024 * 1024

    def test_no_app_log_rollover_on_startup(self, tmp_path):
        """验证启动时不再强制轮转日志，而是直接追加日志并输出运行周期标志"""
        log_dir = tmp_path / "test_logs"
        log_dir.mkdir()
        app_log = log_dir / "app.log"
        app_log.write_text("old log content\n", encoding="utf-8")
        with (
            patch("utils.logger.LOG_DIR", str(log_dir)),
            patch("utils.config_handler.ConfigHandler.get_log_level", return_value="INFO"),
            patch("utils.config_handler.ConfigHandler.get_log_max_mb", return_value=5),
            patch(
                "utils.config_handler.ConfigHandler.get_log_backup_count",
                return_value=5,
            ),
        ):
            setup_logging("no_rollover_test")
        flush_logging()

        # 验证 app.log.1 不应被创建 (即没有发生 rollover)
        assert not (log_dir / "app.log.1").exists()

        # 验证原 app.log 中依然保留旧内容，并追加了新会话日志
        content = app_log.read_text(encoding="utf-8")
        assert "old log content" in content
        assert "--- Log Session Started" in content

    def test_error_log_failure_writes_to_stderr(self, tmp_path, capsys):
        """ERR-M2 / SEC-L2: error.log handler failure must write to stderr, not silently pass."""
        log_dir = str(tmp_path / "test_logs")

        class FailingRotatingFileHandler(RotatingFileHandler):
            def __init__(self, *args, **kwargs):
                raise OSError("permission denied")

        with (
            patch("utils.logger.LOG_DIR", log_dir),
            patch("utils.config_handler.ConfigHandler.get_log_level", return_value="INFO"),
            patch("utils.config_handler.ConfigHandler.get_log_max_mb", return_value=5),
            patch(
                "utils.config_handler.ConfigHandler.get_log_backup_count",
                return_value=5,
            ),
            patch("utils.logger.RotatingFileHandler", FailingRotatingFileHandler),
        ):
            setup_logging("error_log_stderr_test")

        captured = capsys.readouterr()
        assert "Failed to setup error logging" in captured.err
        assert "permission denied" in captured.err


class TestJSONFormatter:
    def test_json_formatter_basic(self):
        import json

        from utils.logger import JSONFormatter

        formatter = JSONFormatter()
        record = logging.LogRecord(
            name="test",
            level=logging.INFO,
            pathname="test.py",
            lineno=10,
            msg="test message",
            args=(),
            exc_info=None,
        )
        record.threadName = "MainThread"
        record.correlation_id = "test-123"

        result = formatter.format(record)
        data = json.loads(result)

        assert data["level"] == "INFO"
        assert data["logger"] == "test"
        assert data["message"] == "test message"
        assert data["correlation_id"] == "test-123"
        assert data["thread"] == "MainThread"
        assert data["file"] == "test.py:10"

    def test_json_formatter_with_exception(self):
        import json
        import sys

        from utils.logger import JSONFormatter

        formatter = JSONFormatter()
        try:
            raise ValueError("test error")
        except ValueError:
            exc_info = sys.exc_info()
            record = logging.LogRecord(
                name="test",
                level=logging.ERROR,
                pathname="test.py",
                lineno=20,
                msg="error occurred",
                args=(),
                exc_info=exc_info,
            )
            record.threadName = "MainThread"

        result = formatter.format(record)
        data = json.loads(result)

        assert data["level"] == "ERROR"
        assert "exception" in data
        assert "ValueError" in data["exception"]

    def test_json_formatter_missing_correlation_id(self):
        import json

        from utils.logger import JSONFormatter

        formatter = JSONFormatter()
        record = logging.LogRecord(
            name="test",
            level=logging.INFO,
            pathname="test.py",
            lineno=10,
            msg="test message",
            args=(),
            exc_info=None,
        )
        record.threadName = "MainThread"

        result = formatter.format(record)
        data = json.loads(result)

        assert data["correlation_id"] == "-"


class TestLogFormatSelection:
    def setup_method(self):
        self.root_logger = logging.getLogger()
        self.original_handlers = self.root_logger.handlers[:]
        self.root_logger.handlers = []

    def teardown_method(self):
        self.root_logger.handlers = self.original_handlers

    def test_text_format_by_default(self, tmp_path):
        from utils.logger import _get_formatter

        formatter = _get_formatter(use_json=False)
        assert isinstance(formatter, logging.Formatter)
        assert not isinstance(formatter, type("JSONFormatter", (), {}))

    def test_json_format_when_configured(self, tmp_path):
        from utils.logger import JSONFormatter, _get_formatter

        formatter = _get_formatter(use_json=True)
        assert isinstance(formatter, JSONFormatter)

    def test_setup_logging_uses_json_format(self, tmp_path):
        from utils.logger import JSONFormatter

        log_dir = str(tmp_path / "test_logs")
        with (
            patch("utils.logger.LOG_DIR", log_dir),
            patch("utils.config_handler.ConfigHandler.get_log_level", return_value="INFO"),
            patch("utils.config_handler.ConfigHandler.get_log_format", return_value="json"),
            patch("utils.config_handler.ConfigHandler.get_log_max_mb", return_value=5),
            patch(
                "utils.config_handler.ConfigHandler.get_log_backup_count",
                return_value=5,
            ),
        ):
            setup_logging("json_format_test")

        file_handlers = [
            h for h in _listener_file_handlers() if isinstance(h, RotatingFileHandler) and "app.log" in h.baseFilename
        ]
        assert len(file_handlers) == 1
        assert isinstance(file_handlers[0].formatter, JSONFormatter)

    def test_setup_logging_uses_text_format(self, tmp_path):
        from utils.logger import JSONFormatter

        log_dir = str(tmp_path / "test_logs")
        with (
            patch("utils.logger.LOG_DIR", log_dir),
            patch("utils.config_handler.ConfigHandler.get_log_level", return_value="INFO"),
            patch("utils.config_handler.ConfigHandler.get_log_format", return_value="text"),
            patch("utils.config_handler.ConfigHandler.get_log_max_mb", return_value=5),
            patch(
                "utils.config_handler.ConfigHandler.get_log_backup_count",
                return_value=5,
            ),
        ):
            setup_logging("text_format_test")

        file_handlers = [
            h for h in _listener_file_handlers() if isinstance(h, RotatingFileHandler) and "app.log" in h.baseFilename
        ]
        assert len(file_handlers) == 1
        assert not isinstance(file_handlers[0].formatter, JSONFormatter)


class TestLatestLog:
    """latest.log 覆写机制与运行时行为验证"""

    def setup_method(self):
        self.root_logger = logging.getLogger()
        self.original_handlers = self.root_logger.handlers[:]
        self.root_logger.handlers = []

    def teardown_method(self):
        self.root_logger.handlers = self.original_handlers

    def test_latest_log_overwritten_on_startup(self, tmp_path):
        """验证启动时 latest.log 总是被覆写（清空），不保留历史日志"""
        log_dir = tmp_path / "test_logs"
        log_dir.mkdir()
        latest_log = log_dir / "latest.log"
        latest_log.write_text("old latest log content\n", encoding="utf-8")

        with (
            patch("utils.logger.LOG_DIR", str(log_dir)),
            patch("utils.config_handler.ConfigHandler.get_log_level", return_value="INFO"),
            patch("utils.config_handler.ConfigHandler.get_log_max_mb", return_value=5),
            patch(
                "utils.config_handler.ConfigHandler.get_log_backup_count",
                return_value=5,
            ),
        ):
            setup_logging("latest_overwrite_test")
        flush_logging()

        # 验证原 latest.log 内容被清空，只包含本次启动的日志
        content = latest_log.read_text(encoding="utf-8")
        assert "old latest log content" not in content
        assert "--- Log Session Started" in content

    def test_latest_log_receives_log_writes(self, tmp_path):
        """验证 latest.log 实际接收日志写入，且内容与 app.log 一致"""
        log_dir = tmp_path / "test_logs"
        log_dir.mkdir()

        with (
            patch("utils.logger.LOG_DIR", str(log_dir)),
            patch("utils.config_handler.ConfigHandler.get_log_level", return_value="INFO"),
            patch("utils.config_handler.ConfigHandler.get_log_max_mb", return_value=5),
            patch(
                "utils.config_handler.ConfigHandler.get_log_backup_count",
                return_value=5,
            ),
        ):
            setup_logging("latest_write_test")
            logger = get_logger()
            logger.info("unique_latest_log_marker_12345")
        flush_logging()

        latest_content = (log_dir / "latest.log").read_text(encoding="utf-8")
        app_content = (log_dir / "app.log").read_text(encoding="utf-8")
        assert "unique_latest_log_marker_12345" in latest_content
        assert "unique_latest_log_marker_12345" in app_content

    def test_update_log_level_affects_latest_log(self, tmp_path):
        """验证 update_log_level 运行时更新会同步作用于 latest.log handler"""
        log_dir = tmp_path / "test_logs"
        log_dir.mkdir()

        with (
            patch("utils.logger.LOG_DIR", str(log_dir)),
            patch("utils.config_handler.ConfigHandler.get_log_level", return_value="INFO"),
            patch("utils.config_handler.ConfigHandler.get_log_max_mb", return_value=5),
            patch(
                "utils.config_handler.ConfigHandler.get_log_backup_count",
                return_value=5,
            ),
        ):
            setup_logging("latest_level_update_test")
            latest_handler = [
                h
                for h in _listener_file_handlers()
                if type(h) is logging.FileHandler and "latest.log" in h.baseFilename
            ][0]
            assert latest_handler.level == logging.INFO

            update_log_level("WARNING")
            assert latest_handler.level == logging.WARNING

    def test_latest_log_not_duplicated_on_reinit(self, tmp_path):
        """验证重复调用 setup_logging 不会重复添加 latest.log handler，也不会二次截断文件"""
        log_dir = tmp_path / "test_logs"
        log_dir.mkdir()
        latest_log = log_dir / "latest.log"

        with (
            patch("utils.logger.LOG_DIR", str(log_dir)),
            patch("utils.config_handler.ConfigHandler.get_log_level", return_value="INFO"),
            patch("utils.config_handler.ConfigHandler.get_log_max_mb", return_value=5),
            patch(
                "utils.config_handler.ConfigHandler.get_log_backup_count",
                return_value=5,
            ),
        ):
            setup_logging("reinit_first")
            logger = get_logger()
            logger.info("first_session_marker")
            flush_logging()
            first_content = latest_log.read_text(encoding="utf-8")
            assert "first_session_marker" in first_content

            # 第二次调用：不应重建 handler，不应截断已写入内容
            setup_logging("reinit_second")
            latest_handlers = [
                h
                for h in _listener_file_handlers()
                if type(h) is logging.FileHandler and "latest.log" in h.baseFilename
            ]
            assert len(latest_handlers) == 1  # 唯一性：未重复添加

            logger.info("second_session_marker")
            flush_logging()
            second_content = latest_log.read_text(encoding="utf-8")
            # 第一次的内容必须保留（证明未二次截断）
            assert "first_session_marker" in second_content
            assert "second_session_marker" in second_content

    def test_latest_log_failure_writes_to_stderr(self, tmp_path, capsys):
        """latest.log handler 初始化失败时必须写入 stderr，不得静默吞没"""
        log_dir = str(tmp_path / "test_logs")

        class FailingFileHandler(logging.FileHandler):
            def __init__(self, *args, **kwargs):
                raise OSError("permission denied")

        # patch logging.FileHandler 仅影响 latest.log 的直接构造；
        # RotatingFileHandler 的 MRO 在类定义时已绑定原始 FileHandler，不受此 patch 影响。
        with (
            patch("utils.logger.LOG_DIR", log_dir),
            patch("utils.config_handler.ConfigHandler.get_log_level", return_value="INFO"),
            patch("utils.config_handler.ConfigHandler.get_log_max_mb", return_value=5),
            patch(
                "utils.config_handler.ConfigHandler.get_log_backup_count",
                return_value=5,
            ),
            patch("utils.logger.logging.FileHandler", FailingFileHandler),
        ):
            setup_logging("latest_log_stderr_test")

        captured = capsys.readouterr()
        assert "Failed to setup latest file logging" in captured.err
        assert "permission denied" in captured.err


class TestFileHandlingMovedToListenerThread:
    """OSS G1：文件写盘已迁至 QueueListener 后台线程（R16 事件循环不阻塞）。"""

    def _setup(self, tmp_path):
        log_dir = str(tmp_path / "test_logs")
        with (
            patch("utils.logger.LOG_DIR", log_dir),
            patch("utils.config_handler.ConfigHandler.get_log_level", return_value="INFO"),
            patch("utils.config_handler.ConfigHandler.get_log_max_mb", return_value=5),
            patch(
                "utils.config_handler.ConfigHandler.get_log_backup_count",
                return_value=5,
            ),
        ):
            setup_logging("queue_structure_test")
        return log_dir

    def test_file_handlers_not_on_calling_thread(self, tmp_path):
        """结构断言：RotatingFileHandler 不在 root（调用线程）上，写盘经 QueueHandler 委托后台线程。"""
        import threading

        from logging.handlers import QueueHandler

        import utils.logger as _ul

        self._setup(tmp_path)
        try:
            root_handlers = logging.getLogger().handlers
            assert not any(isinstance(h, RotatingFileHandler) for h in root_handlers)
            assert any(isinstance(h, QueueHandler) for h in root_handlers)
            assert len(_listener_file_handlers()) == 3  # app / error / latest 均挂在 listener
            assert _ul._LISTENER is not None
            assert _ul._LISTENER._thread is not threading.current_thread()
        finally:
            from utils.logger import stop_logging

            stop_logging()
        assert _ul._LISTENER is None  # 收尾后无残留 listener 线程

    def test_large_volume_non_blocking_and_flushed(self, tmp_path):
        """调用线程只 put 队列：大批量日志快速返回，flush 后全部落盘。"""
        self._setup(tmp_path)
        try:
            logger = get_logger()
            for i in range(400):
                logger.info("bulk_line_%d", i)
            flush_logging()
            content = (tmp_path / "test_logs" / "app.log").read_text(encoding="utf-8")
            for i in range(400):
                assert f"bulk_line_{i}" in content
        finally:
            from utils.logger import stop_logging

            stop_logging()

    def test_stop_logging_closes_file_handlers(self, tmp_path):
        """stop_logging 应关闭 listener 内的文件 handler，避免重复 setup 泄漏句柄（R7）。"""
        from utils.logger import stop_logging

        self._setup(tmp_path)
        file_handlers = _listener_file_handlers()
        assert len(file_handlers) == 3
        assert all(h.stream is not None for h in file_handlers)

        stop_logging()

        assert all(h.stream is None for h in file_handlers)


class TestQueueSanitization:
    """OSS G1：经 QueueHandler 链路写盘后脱敏仍生效（R9）。"""

    def test_queue_path_sanitizes_exception(self, tmp_path):
        import json

        log_dir = str(tmp_path / "test_logs")
        with (
            patch("utils.logger.LOG_DIR", log_dir),
            patch("utils.config_handler.ConfigHandler.get_log_level", return_value="INFO"),
            patch("utils.config_handler.ConfigHandler.get_log_format", return_value="json"),
            patch("utils.config_handler.ConfigHandler.get_log_max_mb", return_value=5),
            patch(
                "utils.config_handler.ConfigHandler.get_log_backup_count",
                return_value=5,
            ),
        ):
            setup_logging("queue_sanitize_test")
            logger = get_logger()
            try:
                raise ValueError("secret_value_boom")
            except ValueError:
                logger.exception("boom_message")
        flush_logging()

        content = (tmp_path / "test_logs" / "app.log").read_text(encoding="utf-8")
        line = next((sl for sl in content.splitlines() if "boom_message" in sl), None)
        assert line is not None
        data = json.loads(line)
        assert data["message"] == "boom_message"
        # 异常内容被保留
        assert "secret_value_boom" in data["exception"]
        # 脱敏生效：traceback 中的绝对路径已被替换为 <PATH>
        assert "<PATH>" in data["exception"]
        # 真实绝对路径不应以原始形态暴露
        assert os.path.dirname(os.path.abspath(__file__)) not in content

    def test_stop_drains_queued_records(self, tmp_path):
        """stop_logging 时队列中遗留记录被排空写盘，不残留队列任务（R7）。"""
        log_dir = str(tmp_path / "test_logs")
        with (
            patch("utils.logger.LOG_DIR", log_dir),
            patch("utils.config_handler.ConfigHandler.get_log_level", return_value="INFO"),
            patch("utils.config_handler.ConfigHandler.get_log_max_mb", return_value=5),
            patch(
                "utils.config_handler.ConfigHandler.get_log_backup_count",
                return_value=5,
            ),
        ):
            setup_logging("drain_test")
            logger = get_logger()
            logger.info("drain_marker_888")
            # 不 flush，直接 stop：stop 内部经 sentinel 排空队列
            from utils.logger import stop_logging

            stop_logging()

        content = (tmp_path / "test_logs" / "app.log").read_text(encoding="utf-8")
        assert "drain_marker_888" in content
        assert not _listener_file_handlers()  # listener 已回收，QueueHandler 已从 root 移除


class TestQueueCorrelationPropagation:
    """correlation_id 经 QueueHandler 链路传播到文件日志（UTILS-B-07）。

    QueueListener 后台线程不继承调用线程的 contextvars，CorrelationFilter 在该线程
    执行时读 ContextVar 恒为 None；修复后由 _QueueHandler.prepare 在入队线程固化
    值到 record，文件日志的关联 ID 不再恒为 "-"。
    """

    def test_file_log_carries_correlation_id(self, tmp_path):
        from utils.correlation import set_correlation_id, clear_correlation_id

        log_dir = str(tmp_path / "test_logs")
        with (
            patch("utils.logger.LOG_DIR", log_dir),
            patch("utils.config_handler.ConfigHandler.get_log_level", return_value="INFO"),
            patch("utils.config_handler.ConfigHandler.get_log_max_mb", return_value=5),
            patch(
                "utils.config_handler.ConfigHandler.get_log_backup_count",
                return_value=5,
            ),
        ):
            setup_logging("queue_corr_test")
            logger = get_logger()
            clear_correlation_id()
            # 字面量用小写：避免大写连字符数字形态被治理 ID 门禁（check_governance_id_glossary）误识别
            set_correlation_id("cid-e2e-42")
            try:
                logger.info("corr_e2e_marker_9001")
            finally:
                clear_correlation_id()
        flush_logging()

        content = (tmp_path / "test_logs" / "app.log").read_text(encoding="utf-8")
        matching = [sl for sl in content.splitlines() if "corr_e2e_marker_9001" in sl]
        assert len(matching) == 1
        assert "[cid-e2e-42]" in matching[0]

        # R7：停掉 listener，避免其文件句柄指向 tmp_path 残留到后续用例
        from utils.logger import stop_logging

        stop_logging()

    def test_queue_handler_prepare_fixes_correlation_id(self):
        """prepare 应在当前上下文把 correlation_id 固化到 record 拷贝，不改原 record。"""
        import queue as queue_mod

        import utils.logger as _ul
        from utils.correlation import clear_correlation_id, set_correlation_id

        handler = _ul._QueueHandler(queue_mod.Queue())

        clear_correlation_id()
        set_correlation_id("cid-prepare-1")
        try:
            record = logging.LogRecord("test", logging.INFO, "", 0, "msg", (), None)
            prepared = handler.prepare(record)
            assert prepared.correlation_id == "cid-prepare-1"
            # 原 record 不被污染（浅拷贝语义）
            assert not hasattr(record, "correlation_id")
            # 无 correlation_id 时回退 "-"
            clear_correlation_id()
            prepared_none = handler.prepare(logging.LogRecord("test", logging.INFO, "", 0, "msg", (), None))
            assert prepared_none.correlation_id == "-"
        finally:
            clear_correlation_id()
        # 拷贝语义与 stdlib 契约一致：返回新对象
        record2 = logging.LogRecord("test", logging.INFO, "", 0, "msg", (), None)
        assert handler.prepare(record2) is not record2


class TestListenerRespectsHandlerLevel:
    """X01-103：QueueListener 直调 handler.handle 会旁路级别门，error.log 曾收录 INFO。"""

    def test_listener_respects_handler_level(self, tmp_path):
        import utils.logger as _ul

        log_dir = str(tmp_path / "test_logs")
        with (
            patch("utils.logger.LOG_DIR", log_dir),
            patch("utils.config_handler.ConfigHandler.get_log_level", return_value="INFO"),
            patch("utils.config_handler.ConfigHandler.get_log_max_mb", return_value=5),
            patch(
                "utils.config_handler.ConfigHandler.get_log_backup_count",
                return_value=5,
            ),
        ):
            setup_logging("listener_level_test")
            logger = get_logger()
            logger.info("info_should_not_reach_error_log_777")
            logger.error("error_should_reach_error_log_777")
        flush_logging()

        assert _ul._LISTENER is not None
        assert _ul._LISTENER.respect_handler_level is True

        error_content = (tmp_path / "test_logs" / "error.log").read_text(encoding="utf-8")
        app_content = (tmp_path / "test_logs" / "app.log").read_text(encoding="utf-8")
        assert "info_should_not_reach_error_log_777" not in error_content
        assert "error_should_reach_error_log_777" in error_content
        # app.log 仍收全量（级别由 handler.setLevel 决定）
        assert "info_should_not_reach_error_log_777" in app_content

        from utils.logger import stop_logging

        stop_logging()


class TestLoggingListenerLifecycle:
    """OSS G1：listener 线程生命周期正确，多次 configure + stop 无线程泄漏（R7）。"""

    def test_repeated_setup_stop_no_thread_leak(self, tmp_path):
        from logging.handlers import QueueHandler

        import utils.logger as _ul
        from utils.logger import stop_logging

        for i in range(5):
            log_dir = str(tmp_path / f"run{i}")
            with (
                patch("utils.logger.LOG_DIR", log_dir),
                patch("utils.config_handler.ConfigHandler.get_log_level", return_value="INFO"),
                patch("utils.config_handler.ConfigHandler.get_log_max_mb", return_value=5),
                patch(
                    "utils.config_handler.ConfigHandler.get_log_backup_count",
                    return_value=5,
                ),
            ):
                setup_logging(f"lifecycle_{i}")
            assert _ul._LISTENER is not None
            thread = _ul._LISTENER._thread
            assert thread is not None and thread.is_alive()

            get_logger().info(f"cycle_{i}_marker")
            stop_logging()

            assert not thread.is_alive()  # 线程已 join，无悬挂监听线程
            assert _ul._LISTENER is None
            assert not any(isinstance(h, QueueHandler) for h in logging.getLogger().handlers)


class _BlockingOrderHandler(logging.Handler):
    """在 release_event 事件前阻塞 emit 的 handler，按发生顺序记录 emit/close。

    D04-003 用于制造「满队列 + 写盘阻塞」：stop_logging 必须在 listener 线程结束后
    才 close handler，故 events 中 close 必须晚于全部 emit。
    """

    def __init__(self) -> None:
        super().__init__()
        self.release_event = threading.Event()
        self.entered = threading.Event()
        self.events: list[str] = []

    def emit(self, record: logging.LogRecord) -> None:
        self.entered.set()
        self.release_event.wait(10)
        self.events.append(f"emit:{record.getMessage()}")

    def close(self) -> None:
        self.events.append("close")
        super().close()


def _make_record(message: str) -> logging.LogRecord:
    return logging.LogRecord("d04003", logging.INFO, "", 0, message, (), None)


@pytest.fixture
def bounded_queue_listener():
    """安装小容量队列 + 受控 listener，测试后强制释放并回收（R7 隔离）。"""
    import utils.logger as _ul

    root = logging.getLogger()
    saved_handlers = root.handlers[:]
    saved_listener, saved_queue = _ul._LISTENER, _ul._FILE_QUEUE
    created: list[tuple[QueueListener, _BlockingOrderHandler]] = []

    def _install(maxsize: int):
        handler = _BlockingOrderHandler()
        file_queue = queue.Queue(maxsize=maxsize)
        listener = _ul._DrainableQueueListener(file_queue, handler, respect_handler_level=True)
        listener.start()
        _ul._FILE_QUEUE = file_queue
        _ul._LISTENER = listener
        root.addHandler(_ul._QueueHandler(file_queue))
        created.append((listener, handler))
        return file_queue, listener, handler

    yield _install

    # 无论断言是否失败：先放行阻塞 handler，再回收 listener，避免线程/全局状态残留
    for _listener, handler in created:
        handler.release_event.set()
    _ul.stop_logging()
    root.handlers = saved_handlers
    _ul._LISTENER = saved_listener
    _ul._FILE_QUEUE = saved_queue


class TestStopLoggingBoundedDrain:
    """D04-003：有界队列满时 stop_logging 先停 listener 再关 handler；超时不假回收。"""

    def test_full_queue_stop_waits_for_listener_then_closes_in_order(self, bounded_queue_listener):
        import utils.logger as _ul

        file_queue, listener, handler = bounded_queue_listener(maxsize=2)
        file_queue.put_nowait(_make_record("a"))
        assert handler.entered.wait(2)  # listener 已阻塞在写盘
        file_queue.put_nowait(_make_record("b"))
        file_queue.put_nowait(_make_record("c"))
        assert file_queue.full()

        stopper = threading.Thread(target=_ul.stop_logging, daemon=True)
        stopper.start()
        stopper.join(0.2)
        assert stopper.is_alive()  # 满队列 + 阻塞 handler：不得关掉 handler 就返回

        handler.release_event.set()
        stopper.join(5)
        assert not stopper.is_alive()

        # 遗留记录按序全部写完，handler 在 listener 线程结束之后才关闭
        assert handler.events == ["emit:a", "emit:b", "emit:c", "close"]
        assert listener._thread is None
        assert _ul._LISTENER is None
        assert _ul._FILE_QUEUE is None
        assert not any(isinstance(h, QueueHandler) for h in logging.getLogger().handlers)
        assert file_queue.unfinished_tasks == 0

    def test_stop_timeout_keeps_listener_and_defers_handler_close(self, bounded_queue_listener, monkeypatch, caplog):
        import utils.logger as _ul

        file_queue, listener, handler = bounded_queue_listener(maxsize=2)
        file_queue.put_nowait(_make_record("a"))
        assert handler.entered.wait(2)
        file_queue.put_nowait(_make_record("b"))
        file_queue.put_nowait(_make_record("c"))
        assert file_queue.full()

        monkeypatch.setattr(_ul, "_STOP_DRAIN_TIMEOUT_SECONDS", 0.2)
        started = time.monotonic()
        with caplog.at_level(logging.WARNING):
            _ul.stop_logging()
        elapsed = time.monotonic() - started

        assert elapsed < 3.0  # 有界返回：停机路径不在满队列上无界阻塞
        assert _ul._LISTENER is listener
        assert _ul._FILE_QUEUE is file_queue
        assert listener._thread is not None
        assert listener._thread.is_alive()
        assert "close" not in handler.events  # 超时不假回收：handler 保持可用
        assert any("保留未停止" in record.getMessage() for record in caplog.records)
        # 准入已关闭：QueueHandler 已移除，不会继续向满队列写入
        assert not any(isinstance(h, QueueHandler) for h in logging.getLogger().handlers)

        # 阻塞解除后重试：排空、关 handler、清引用，证明超时状态可恢复
        handler.release_event.set()
        monkeypatch.setattr(_ul, "_STOP_DRAIN_TIMEOUT_SECONDS", 5.0)
        _ul.stop_logging()
        assert handler.events == ["emit:a", "emit:b", "emit:c", "close"]
        assert listener._thread is None
        assert _ul._LISTENER is None
        assert _ul._FILE_QUEUE is None

    def test_repeated_stop_is_idempotent(self, tmp_path):
        import utils.logger as _ul

        log_dir = str(tmp_path / "test_logs")
        with (
            patch("utils.logger.LOG_DIR", log_dir),
            patch("utils.config_handler.ConfigHandler.get_log_level", return_value="INFO"),
            patch("utils.config_handler.ConfigHandler.get_log_max_mb", return_value=5),
            patch("utils.config_handler.ConfigHandler.get_log_backup_count", return_value=5),
        ):
            setup_logging("idempotent_stop_test")
            assert _ul._LISTENER is not None
            _ul.stop_logging()
            _ul.stop_logging()  # 重复调用：不再入队 sentinel、不抛异常

        assert _ul._LISTENER is None
        assert _ul._FILE_QUEUE is None
        assert not any(isinstance(h, QueueHandler) for h in logging.getLogger().handlers)


class TestExceptionTextSanitization:
    """R9：formatter 对异常文本（含异常链消息）统一脱敏，不依赖调用方先脱敏。"""

    def setup_method(self):
        self.root_logger = logging.getLogger()
        self.original_handlers = self.root_logger.handlers[:]
        self.root_logger.handlers = []

    def teardown_method(self):
        from utils.logger import stop_logging

        stop_logging()
        self.root_logger.handlers = self.original_handlers

    @staticmethod
    def _raise_with_secrets() -> NoReturn:
        raise ValueError("request failed: url=https://api.example.com/data?token=sk-abc123xyz789 password=hunter2")

    def _exc_info_with_secrets(self) -> tuple[type[BaseException], BaseException, TracebackType | None]:
        try:
            self._raise_with_secrets()
        except ValueError as exc:
            return (type(exc), exc, exc.__traceback__)

    def test_text_formatter_sanitizes_credentials_in_exception_message(self):
        """异常消息中的 token / password 被脱敏，且 traceback 结构与行号保留。"""
        from utils.logger import _get_formatter

        formatter = _get_formatter(use_json=False)
        record = logging.LogRecord("test", logging.ERROR, __file__, 1, "task failed", (), self._exc_info_with_secrets())
        record.correlation_id = "test"

        out = formatter.format(record)

        assert "sk-abc123xyz789" not in out
        assert "hunter2" not in out
        assert "token=***" in out
        assert "password=***" in out
        # 可诊断性：异常类型 / 帧函数名 / 行号仍在（路径替换为 <PATH>）
        assert "ValueError" in out
        assert 'File "<PATH>", line ' in out
        assert ", in _raise_with_secrets" in out
        assert "Traceback (most recent call last)" in out

    def test_json_formatter_sanitizes_credentials_in_exception_message(self):
        """JSON 输出（exception 字段）同样脱敏异常链消息。"""
        import json

        from utils.logger import JSONFormatter

        record = logging.LogRecord("test", logging.ERROR, __file__, 1, "task failed", (), self._exc_info_with_secrets())
        record.threadName = "MainThread"

        data = json.loads(JSONFormatter().format(record))
        exception_text = data["exception"]

        assert "sk-abc123xyz789" not in exception_text
        assert "hunter2" not in exception_text
        assert "token=***" in exception_text
        assert "ValueError" in exception_text
        assert ", line " in exception_text

    def test_exception_chain_messages_sanitized(self):
        """__cause__ 链上每个异常的 message 均脱敏，链结构保留。"""
        from utils.logger import _get_formatter

        def _inner() -> None:
            raise RuntimeError("inner failed password=hunter2")

        try:
            try:
                _inner()
            except RuntimeError as exc:
                raise ValueError("outer failed token=sk-abc123xyz789") from exc
        except ValueError as exc:
            ei = (type(exc), exc, exc.__traceback__)

        out = _get_formatter(use_json=False).formatException(ei)

        assert "hunter2" not in out
        assert "sk-abc123xyz789" not in out
        assert "RuntimeError" in out
        assert "ValueError" in out
        assert "The above exception was the direct cause" in out

    def test_repeated_sanitization_is_idempotent(self):
        """二次清洗不产生 *** 叠加（避免 formatter 被多次调用时破坏文本）。"""
        from utils.logger import _SanitizingFormatter

        formatter = _SanitizingFormatter()
        ei = self._exc_info_with_secrets()

        first = formatter.formatException(ei)
        second = formatter.formatException(ei)

        assert first == second
        assert "token=***" in second
        assert "password=***" in second
        assert "****" not in second

    def test_foreign_cached_exc_text_is_sanitized(self):
        """stdlib 在 record 上缓存 exc_text；若由其他 Formatter 写入未脱敏文本，仍须清洗。"""
        from utils.logger import _SanitizingFormatter

        formatter = _SanitizingFormatter("%(message)s")
        record = logging.LogRecord("test", logging.ERROR, __file__, 1, "task failed", (), self._exc_info_with_secrets())
        # 模拟 handler 执行顺序导致的其他 Formatter 抢先写入未脱敏缓存
        record.exc_text = "ValueError: upstream call failed token=sk-abc123xyz789"

        out = formatter.format(record)

        assert "sk-abc123xyz789" not in out
        assert "token=***" in out
        # 缓存本身也须被替换，避免后续 handler 复用未脱敏文本
        assert record.exc_text is not None
        assert "sk-abc123xyz789" not in record.exc_text

    def test_own_formatted_cache_not_resanitized(self):
        """本 formatter 生成的 exc_text 缓存已脱敏且不重复清洗。"""
        from utils.logger import _SanitizingFormatter

        formatter = _SanitizingFormatter("%(message)s")
        ei = self._exc_info_with_secrets()
        record = logging.LogRecord("test", logging.ERROR, __file__, 1, "task failed", (), ei)

        formatter.format(record)

        assert record.exc_text is not None
        assert "sk-abc123xyz789" not in record.exc_text
        assert "****" not in record.exc_text
        # 缓存文本与单次清洗结果一致（未被二次清洗改写）
        assert record.exc_text == formatter.formatException(ei)

    def test_stack_info_paths_sanitized(self):
        """stack_info（源码回显）中的绝对路径被替换为 <PATH>，行号保留。"""
        from utils.logger import _get_formatter

        formatter = _get_formatter(use_json=False)
        record = logging.LogRecord("test", logging.ERROR, __file__, 1, "checkpoint", (), None)
        record.correlation_id = "test"
        record.stack_info = (
            'Stack (most recent call last):\n  File "C:\\Users\\alice\\proj\\app.py", line 42, in main\n'
        )

        out = formatter.format(record)

        assert "alice" not in out
        assert "<PATH>" in out
        assert "line 42" in out

    def test_file_log_sanitizes_exception_message(self, tmp_path):
        """端到端：文本格式写盘后异常消息中的凭证不落盘。"""
        log_dir = str(tmp_path / "test_logs")
        with (
            patch("utils.logger.LOG_DIR", log_dir),
            patch("utils.config_handler.ConfigHandler.get_log_level", return_value="INFO"),
            patch("utils.config_handler.ConfigHandler.get_log_max_mb", return_value=5),
            patch(
                "utils.config_handler.ConfigHandler.get_log_backup_count",
                return_value=5,
            ),
        ):
            setup_logging("exc_text_sanitize_test")
            try:
                self._raise_with_secrets()
            except ValueError:
                get_logger().exception("task failed")
        flush_logging()

        content = (tmp_path / "test_logs" / "app.log").read_text(encoding="utf-8")
        assert "sk-abc123xyz789" not in content
        assert "hunter2" not in content
        assert "ValueError" in content
        assert "<PATH>" in content


class TestFlushLoggingBounded:
    """D01-03：强退前的同步有界排空（QueueHandler.flush 为 no-op，队列记录会随 os._exit 丢失）。"""

    def test_drains_queued_records_without_unbounded_join(self, tmp_path):
        """不调用 flush_logging()（无界 join）时，已入队记录也必须已落盘。"""
        import utils.logger as _ul

        log_dir = str(tmp_path / "test_logs")
        with (
            patch("utils.logger.LOG_DIR", log_dir),
            patch("utils.config_handler.ConfigHandler.get_log_level", return_value="INFO"),
            patch("utils.config_handler.ConfigHandler.get_log_max_mb", return_value=5),
            patch("utils.config_handler.ConfigHandler.get_log_backup_count", return_value=5),
        ):
            setup_logging("bounded_flush_test")
            get_logger().critical("bounded_flush_marker_777")
            try:
                _ul.flush_logging_bounded(timeout_s=2.0)
                content = (tmp_path / "test_logs" / "app.log").read_text(encoding="utf-8")
            finally:
                _ul.stop_logging()

        assert "bounded_flush_marker_777" in content

    def test_returns_within_budget_when_listener_is_blocked(self, bounded_queue_listener):
        """listener 阻塞在写盘时，超时预算内返回且不抛错（不阻断退出）。"""
        import utils.logger as _ul

        file_queue, _listener, handler = bounded_queue_listener(maxsize=4)
        file_queue.put_nowait(_make_record("blocked"))
        assert handler.entered.wait(2)  # listener 已阻塞在写盘

        started = time.monotonic()
        _ul.flush_logging_bounded(timeout_s=0.1)
        elapsed = time.monotonic() - started

        assert 0.05 <= elapsed < 2.0  # 有界返回
        assert file_queue.unfinished_tasks == 1  # 未排空也不阻塞退出

    def test_noop_without_queue_and_listener(self, monkeypatch):
        """日志未初始化（无队列 / 无 listener）时立即返回。"""
        import utils.logger as _ul

        monkeypatch.setattr(_ul, "_FILE_QUEUE", None)
        monkeypatch.setattr(_ul, "_LISTENER", None)
        started = time.monotonic()
        _ul.flush_logging_bounded(timeout_s=1.0)
        assert time.monotonic() - started < 0.5

    def test_flushes_listener_handlers_when_drain_budget_exhausted(self):
        """排空预算耗尽后仍要 flush listener 的文件 handler（已写缓冲落盘）。"""
        import utils.logger as _ul

        flushed: list[str] = []

        class _RecordingHandler(logging.Handler):
            def emit(self, record: logging.LogRecord) -> None:
                pass

            def flush(self) -> None:
                flushed.append("flush")

        file_queue = queue.Queue()
        file_queue.put_nowait(_make_record("pending"))  # 无 task_done → unfinished_tasks 恒为 1
        listener = MagicMock()
        listener.handlers = (_RecordingHandler(),)

        with patch.object(_ul, "_FILE_QUEUE", file_queue), patch.object(_ul, "_LISTENER", listener):
            _ul.flush_logging_bounded(timeout_s=0.05)

        assert flushed == ["flush"]

    def test_handler_flush_errors_do_not_propagate(self, monkeypatch):
        """listener handler flush 抛 OSError/ValueError 时不得向调用方传播。"""
        import utils.logger as _ul

        class _BadHandler(logging.Handler):
            def emit(self, record: logging.LogRecord) -> None:
                pass

            def flush(self) -> None:
                raise OSError("flush failed")

        listener = MagicMock()
        listener.handlers = (_BadHandler(),)
        monkeypatch.setattr(_ul, "_FILE_QUEUE", None)
        monkeypatch.setattr(_ul, "_LISTENER", listener)

        _ul.flush_logging_bounded(timeout_s=0.05)  # 不抛异常即通过
