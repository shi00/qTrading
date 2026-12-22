import atexit
import contextlib
import copy
import json
import logging
import os
import queue
import sys
import time
from logging.handlers import QueueHandler, QueueListener, RotatingFileHandler

import config
from utils.config_handler import ConfigHandler
from utils.time_utils import get_now

LOG_DIR = os.path.join(config.USER_DATA_ROOT, "logs")
# D8-4：旧日志目录（APP_ROOT 即安装/源码目录）——升级迁移的一次性复制源。
_LOG_DIR_LEGACY = os.path.join(config.APP_ROOT, "logs")

# OSS G1：文件写盘经 QueueHandler + QueueListener 解耦到后台线程（见 setup_logging）。
# _QUEUE_MAXSIZE：队列满时 QueueHandler 以 put_nowait 直接丢弃并提供 handleError 提示，
# 事件循环线程绝不因写盘阻塞（CLAUDE.md R16）；日志为尽力而为，极端突发峰值时的少量
# 丢弃相对于回阻主循环可接受。
_QUEUE_MAXSIZE = 1000
# D04-003：stop_logging 的受控排空预算。sentinel 入队与 listener 线程 join 共用该
# 预算；超时保留「未停止」状态并告警，不在 atexit / 事件循环路径无界阻塞。
_STOP_DRAIN_TIMEOUT_SECONDS = 5.0
# sentinel 入队重试间隔：队列满时按该间隔重试 put_nowait，直到预算耗尽（有界轮询，
# 不引入忙等；关闭准入后队列只减不增，正常一次即可入队）。
_STOP_ENQUEUE_RETRY_INTERVAL_SECONDS = 0.01
_FILE_QUEUE: queue.Queue | None = None
_LISTENER: QueueListener | None = None

logger = logging.getLogger(__name__)


def _migrate_legacy_log_dir() -> None:
    """把 APP_ROOT 下的旧 logs 目录一次性迁移到 USER_DATA_ROOT/logs。

    仅在新日志目录不存在而旧目录存在时复制；保留源目录（不删除），防降级安装
    丢失日志。惰性在 setup_logging 前触发；幂等。
    """
    if os.path.isdir(LOG_DIR) or not os.path.isdir(_LOG_DIR_LEGACY):
        return
    try:
        os.makedirs(LOG_DIR, exist_ok=True)
        import shutil

        for name in os.listdir(_LOG_DIR_LEGACY):
            src = os.path.join(_LOG_DIR_LEGACY, name)
            dst = os.path.join(LOG_DIR, name)
            if os.path.isfile(src) and not os.path.exists(dst):
                shutil.copy2(src, dst)
    except OSError as e:
        logger.error("Failed to migrate legacy log dir: %s", e, exc_info=True)


class _SanitizingFormatter(logging.Formatter):
    """对 exc_info / stack_info 输出文本统一脱敏（R9）的 logging.Formatter。

    - ``formatException``：traceback 全文（异常链类型、消息、帧路径）经
      ``DataSanitizer.sanitize_error`` 清洗（路径 → ``<PATH>``、凭证 / PII → ``***``），
      异常类型、帧顺序与行号保持不变，可诊断性不降级。
    - ``formatStack``：``stack_info`` 为源码回显，仅做路径脱敏（``sanitize_paths``），
      与既有 traceback 路径脱敏口径一致，不改写源码文本。
    - ``format``：stdlib 在 record 上缓存 ``exc_text`` 供多 handler 复用；本类保证
      缓存文本始终已脱敏（其他 Formatter 抢先写入未脱敏文本时先清洗），并打标记
      避免重复清洗导致 ``***`` 叠加。清洗只在异常路径执行，普通日志热路径无正则开销。
    - ``extra`` 字段：文本格式只输出 ``%(message)s``，``JSONFormatter`` 只输出白名单键，
      extra 不进入日志，无需额外处理。

    __init__ 透传 logging.Formatter，无额外初始化参数。
    """

    # exc_text 脱敏标记（写入 record.__dict__），记录「当前缓存文本已由本类清洗」
    _EXC_TEXT_SANITIZED_FLAG = "_exc_text_sanitized"

    @staticmethod
    def _sanitize_text(text: str) -> str:
        from utils.sanitizers import DataSanitizer

        return DataSanitizer.sanitize_error(text)

    def formatException(self, ei):
        return self._sanitize_text(super().formatException(ei))

    def formatStack(self, stack_info):
        from utils.sanitizers import DataSanitizer

        return DataSanitizer.sanitize_paths(super().formatStack(stack_info))

    def format(self, record):
        if record.exc_info and not record.exc_text:
            # 预格式化并脱敏：父类命中 exc_text 缓存后不会再次调用 formatException
            record.exc_text = self.formatException(record.exc_info)
            record.__dict__[self._EXC_TEXT_SANITIZED_FLAG] = True
        elif record.exc_text and not record.__dict__.get(self._EXC_TEXT_SANITIZED_FLAG):
            # 其他 Formatter 可能已把未脱敏文本写入缓存（handler 执行顺序决定），
            # 父类会直接追加缓存文本而绕过 formatException，故先清洗再交还
            record.exc_text = self._sanitize_text(record.exc_text)
            record.__dict__[self._EXC_TEXT_SANITIZED_FLAG] = True
        return super().format(record)


class _QueueHandler(QueueHandler):
    """保留结构化输出与脱敏（R9）的 QueueHandler。

    stdlib ``QueueHandler.prepare`` 会用默认 formatter 把记录重写为纯文本字符串
    （将 traceback 拼进 message）并清空 exc_info，从而绕过 JSONFormatter /
    _SanitizingFormatter 的结构化输出与路径脱敏。本项目队列为单进程内线程间引用
    传递（无跨进程 pickling 需求），无需该改写；这里仅做浅拷贝入队，exc_info 保留
    到 listener 线程由文件 handler 的 formatter 负责格式化与脱敏。
    """

    def prepare(self, record: logging.LogRecord) -> logging.LogRecord:
        # correlation_id 是 ContextVar，QueueListener 后台线程不继承调用线程/task 的
        # context；其上的 CorrelationFilter 会读到 None 并把 record 覆盖为 "-"，导致
        # 文件日志（app/error/latest）关联 ID 恒失效（S5-3 追踪目的落空）。在入队前
        # （仍在调用线程 context 内）将当前值固化到 record 拷贝，随队列携带到
        # listener 线程；CorrelationFilter 对已携带值的 record 不再覆盖。
        from utils.correlation import (
            correlation_id,
        )  # lazy-import: 与 setup_logging 内 CorrelationFilter 同源，避免模块加载序依赖

        new_record = copy.copy(record)
        new_record.correlation_id = correlation_id.get() or "-"
        return new_record


class _DrainableQueueListener(QueueListener):
    """有界队列下可受控停止的 QueueListener。

    stdlib ``QueueListener.enqueue_sentinel`` 使用 ``put_nowait``：容量固定的队列一旦
    写满，``stop()`` 直接抛 ``queue.Full``，后台线程收不到 sentinel 继续存活；调用方若在
    finally 关闭 handler，会与仍在写盘的 listener 线程竞争（句柄关闭后写失败/丢日志）。
    本类在有界预算内重试 sentinel 入队，并用同一预算 join 线程；超时抛 ``TimeoutError``，
    由 ``stop_logging`` 保留未停止状态并告警。普通运行期「队列满丢日志」路径
    （``_QueueHandler`` + put_nowait）不变。
    """

    def stop(self, timeout: float | None = None) -> None:
        """停止后台线程；sentinel 入队与 join 共享 ``timeout`` 预算。

        线程已结束（重复调用）时直接返回，保证幂等；超时抛 ``TimeoutError`` 且不清空
        ``_thread``，使调用方可保留未停止状态并重试。
        """
        thread = self._thread
        if thread is None:
            return
        budget = _STOP_DRAIN_TIMEOUT_SECONDS if timeout is None else timeout
        deadline = time.monotonic() + budget
        while True:
            try:
                self.enqueue_sentinel()
                break
            except queue.Full:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise TimeoutError("日志队列持续满，sentinel 未能在截止时间内入队") from None
                time.sleep(min(_STOP_ENQUEUE_RETRY_INTERVAL_SECONDS, remaining))
        thread.join(max(0.0, deadline - time.monotonic()))
        if thread.is_alive():
            raise TimeoutError(f"日志 listener 未能在 {budget:.1f}s 内结束")
        self._thread = None


class JSONFormatter(_SanitizingFormatter):
    """
    JSON formatter for structured logging.
    Outputs logs in JSON format suitable for centralized log systems
    (Loki, ELK, Datadog, CloudWatch, etc.).
    """

    def format(self, record):
        log_data = {
            "timestamp": self.formatTime(record, self.datefmt),
            "level": record.levelname,
            "logger": record.name,
            "correlation_id": getattr(record, "correlation_id", "-"),
            "thread": record.threadName,
            "file": f"{record.filename}:{record.lineno}",
            "message": record.getMessage(),
        }
        if record.exc_info:
            log_data["exception"] = self.formatException(record.exc_info)
        return json.dumps(log_data, ensure_ascii=False)


def _get_formatter(use_json: bool = False) -> logging.Formatter:
    """
    Get the appropriate formatter based on configuration.

    Args:
        use_json: If True, use JSON formatter; otherwise use text formatter.

    Returns:
        logging.Formatter instance.
    """
    if use_json:
        return JSONFormatter(datefmt="%Y-%m-%d %H:%M:%S")
    return _SanitizingFormatter(
        "%(asctime)s [%(levelname)s] [%(correlation_id)s] [%(threadName)s] [%(filename)s:%(lineno)d] - %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )


def setup_logging(name="astock_screener"):
    """
    Setup structured logging with rotation.
    - Console: user configured level (default: INFO)
    - File: user configured level (default: INFO)
    - Supports JSON format via ConfigHandler.get_log_format()
    """
    global _FILE_QUEUE, _LISTENER
    _migrate_legacy_log_dir()
    if not os.path.exists(LOG_DIR):
        try:
            os.makedirs(LOG_DIR)
        # NOTE(lazy): 日志目录创建失败兜底(权限/磁盘满). ceiling: 系统级磁盘故障无法恢复. upgrade: 引入启动预检或告警上报.
        except Exception as e:
            sys.stderr.write(f"Failed to create log directory {LOG_DIR}: {e}\n")

    try:
        current_level = ConfigHandler.get_log_level()
    except (ValueError, OSError, RuntimeError):
        current_level = "INFO"

    level_map = {
        "DEBUG": logging.DEBUG,
        "INFO": logging.INFO,
        "WARNING": logging.WARNING,
        "ERROR": logging.ERROR,
    }
    logging_level = level_map.get(current_level, logging.INFO)

    try:
        log_format = ConfigHandler.get_log_format()
    except (ValueError, OSError, RuntimeError):
        log_format = "text"
    use_json = log_format.lower() == "json"

    logger = logging.getLogger()
    logger.setLevel(logging_level)

    has_console = any(type(h) is logging.StreamHandler for h in logger.handlers)

    formatter = _get_formatter(use_json)

    from utils.correlation import CorrelationFilter

    correlation_filter = CorrelationFilter()

    # Load config limits
    try:
        max_mb = ConfigHandler.get_log_max_mb()
        backup_count = ConfigHandler.get_log_backup_count()
    except (ValueError, OSError, RuntimeError):
        max_mb = 5
        backup_count = 10
    max_bytes = int(max_mb * 1024 * 1024)

    # 3. Console Handler (user configured level)
    if not has_console:
        console_handler = logging.StreamHandler(sys.stdout)
        console_handler.setLevel(logging_level)
        console_handler.setFormatter(formatter)
        console_handler.addFilter(correlation_filter)
        logger.addHandler(console_handler)

    # 4-6. File Handlers 经 QueueHandler + QueueListener 解耦到后台写盘线程
    # 调用线程仅 put 队列；RotatingFileHandler/FileHandler（含轮转 rename）在
    # listener 后台线程执行，事件循环线程不再同步写盘（CLAUDE.md R16）。
    # 首次 setup 构建文件 handler 并启动 listener；重复 setup 复用既有 listener
    # 及其 handler（保证 latest.log 不二次截断、handler 不重复）。
    has_queue_handler = any(isinstance(h, QueueHandler) for h in logger.handlers)

    if _LISTENER is None:
        file_handlers: list[logging.Handler] = []

        # 4. App File Handler (DEBUG+, Rotating)
        log_file_path = os.path.join(LOG_DIR, "app.log")
        try:
            app_handler = RotatingFileHandler(
                log_file_path,
                maxBytes=max_bytes,
                backupCount=backup_count,
                encoding="utf-8",
            )
            app_handler.setLevel(logging_level)
            app_handler.setFormatter(formatter)
            app_handler.addFilter(correlation_filter)
            file_handlers.append(app_handler)
        # NOTE(lazy): app.log 文件 handler 创建失败兜底(权限/磁盘满). ceiling: 系统级磁盘故障无法恢复. upgrade: 引入启动预检或降级到仅控制台输出.
        except Exception as e:
            sys.stderr.write(f"Failed to setup file logging: {e}\n")

        # 5. Separate Error Log (ERROR+)
        error_log_path = os.path.join(LOG_DIR, "error.log")
        try:
            error_handler = RotatingFileHandler(
                error_log_path,
                maxBytes=max_bytes,
                backupCount=backup_count,
                encoding="utf-8",
            )
            error_handler.setLevel(logging.ERROR)
            error_handler.setFormatter(formatter)
            error_handler.addFilter(correlation_filter)
            file_handlers.append(error_handler)
        except (OSError, ValueError) as e:
            sys.stderr.write(f"Failed to setup error logging: {e}\n")

        # 6. Latest Log File Handler (Overwrite on startup, mode='w')
        latest_log_path = os.path.join(LOG_DIR, "latest.log")
        try:
            latest_handler = logging.FileHandler(
                latest_log_path,
                mode="w",
                encoding="utf-8",
            )
            latest_handler.setLevel(logging_level)
            latest_handler.setFormatter(formatter)
            latest_handler.addFilter(correlation_filter)
            file_handlers.append(latest_handler)
        # NOTE(lazy): latest.log 文件 handler 创建失败兜底(权限/磁盘满). ceiling: 系统级磁盘故障无法恢复. upgrade: 引入启动预检或降级到仅控制台输出.
        except Exception as e:
            sys.stderr.write(f"Failed to setup latest file logging: {e}\n")

        if file_handlers and not has_queue_handler:
            _FILE_QUEUE = queue.Queue(maxsize=_QUEUE_MAXSIZE)
            # handlers 以元组承载（CPython 3.13 QueueListener.handlers 不可变），
            # 首次启动即纳入全部文件 handler。
            # respect_handler_level=True：QueueListener.handle 直接调用 handler.handle，
            # 不经 Logger.callHandlers 的级别门——缺此参数时 error.log 会收录 INFO/DEBUG
            # 记录（handler.setLevel 被旁路），错误日志不再只含 ERROR+（R21 诊断出口失真）。
            _LISTENER = _DrainableQueueListener(_FILE_QUEUE, *file_handlers, respect_handler_level=True)
            _LISTENER.start()
            queue_handler = _QueueHandler(_FILE_QUEUE)
            queue_handler.setLevel(logging_level)
            logger.addHandler(queue_handler)
    elif _LISTENER is not None:
        # 复用已启动的 listener：仅按当前配置同步既有文件 handler 的级别
        for h in _LISTENER.handlers:
            is_error_log = hasattr(h, "baseFilename") and "error.log" in h.baseFilename  # type: ignore[attr-defined]  # pyright 无法经 hasattr 收窄任意 logging.Handler 的 baseFilename
            h.setLevel(logging.ERROR if is_error_log else logging_level)

    # 7. Suppress noisy third-party logs
    noisy_libs = [
        "urllib3",
        "requests",
        "asyncio",
        "flet",
        "apscheduler",
        "PIL",
        "websockets",
        "litellm",
    ]
    for lib in noisy_libs:
        logging.getLogger(lib).setLevel(logging.WARNING)

    logger.info("--- Log Session Started: %s ---", get_now())
    return logger


def update_log_level(level_str):
    """
    Update log level at runtime.

    Note: The error.log handler is always kept at ERROR level regardless of the
    new setting, ensuring monitoring tools can reliably capture errors even when
    the runtime level is lowered to DEBUG/INFO.
    """
    level_map = {
        "DEBUG": logging.DEBUG,
        "INFO": logging.INFO,
        "WARNING": logging.WARNING,
        "ERROR": logging.ERROR,
    }
    new_level = level_map.get(level_str.upper(), logging.INFO)
    logger = logging.getLogger()
    logger.setLevel(new_level)

    # root 上的 console/QueueHandler 与 listener 内的文件 handler 一并更新级别
    # （error.log 始终保留 ERROR，供监控工具可靠捕获错误）。
    file_handlers = list(_LISTENER.handlers) if _LISTENER is not None else []
    for h in list(logger.handlers) + file_handlers:
        # Update file handler (excluding error.log which is always ERROR for monitoring tools)
        is_error_log = hasattr(h, "baseFilename") and "error.log" in h.baseFilename  # type: ignore[attr-defined]
        if not is_error_log:
            h.setLevel(new_level)

    logger.info("Log level updated to %s", level_str)


def get_logger(name=None):
    """
    Get a logger instance with the specified name.
    If name is None, returns the root logger.
    """
    return logging.getLogger(name)


def flush_logging() -> None:
    """阻塞等待已入队的日志全部被 listener 后台线程处理完毕。

    依赖 queue.Queue 的 task_done 计数：QueueListener 在每条记录实际写完后调用
    task_done()，join() 在其归零时返回。仅用于测试与退出前确定性断言；生产高频
    路径不调用（不阻塞调用线程）。
    """
    if _FILE_QUEUE is None:
        return
    _FILE_QUEUE.join()


# D01-03：强退前同步排空的默认预算（秒）。``QueueHandler.flush`` 为 no-op，root handler
# 的 flush 循环无法保证队列中的记录已写盘；退出路径只能同步等待队列归零，同时必须以
# 预算封顶——磁盘/下游卡死时宁可丢尾部日志，也不得让退出无界阻塞。
_FLUSH_DRAIN_TIMEOUT_SECONDS = 0.5


def flush_logging_bounded(timeout_s: float = _FLUSH_DRAIN_TIMEOUT_SECONDS) -> None:
    """同步、有界地排空日志队列并 flush listener 侧文件 handler（D01-03）。

    与 ``flush_logging()`` 的差别是**有界**：``flush_logging()`` 用 ``queue.Queue.join()``
    无界等待，只能用于测试；本函数按 ``timeout_s`` 截止，供强退（``os._exit``）前的
    ``asyncio.CancelledError`` 分支使用——该分支不得含 ``await``（二次取消会跳过强退），
    故必须是同步实现。

    步骤：
    ① 在截止时间内等待 ``_FILE_QUEUE`` 的 ``unfinished_tasks`` 归零（等价于
       ``Queue.join()`` 但带 deadline）；
    ② 逐一 flush ``_LISTENER.handlers``（文件 handler 的缓冲落盘）。

    排空失败（队列持续满、listener 线程已死、handler 已关闭）只意味着尾部日志可能丢失，
    不得阻断退出：超时即返回，handler flush 的 ``OSError`` / ``ValueError`` 被吞掉。
    本函数不写日志——经 logging 报告自身失败会再次入队，形成递归。
    """
    deadline = time.monotonic() + max(0.0, timeout_s)
    file_queue = _FILE_QUEUE
    listener = _LISTENER

    if file_queue is not None:
        # 与 queue.Queue.join() 同构（持 mutex 等 all_tasks_done），仅多一个截止时间；
        # Condition.wait 释放 mutex，不会与 listener 线程的 task_done() 互锁。
        with file_queue.all_tasks_done:
            while file_queue.unfinished_tasks:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    break
                file_queue.all_tasks_done.wait(remaining)

    if listener is None:
        return
    for handler in listener.handlers:
        try:
            handler.flush()
        except (OSError, ValueError):
            pass


def stop_logging() -> None:
    """停止并回收日志队列 listener 线程及其 QueueHandler（幂等）。

    顺序为「关闭准入 → 受控排空/join → 关 handler → 清引用」：
    ① 先从 root 移除 QueueHandler，队列只减不增，新记录仅走 console；
    ② 交给 ``_DrainableQueueListener.stop`` 在 ``_STOP_DRAIN_TIMEOUT_SECONDS`` 预算内
       把 sentinel 入队并 join，确认后台线程结束后才关闭文件 handler（避免与仍在写盘
       的线程竞争句柄）；
    ③ 预算内未停止（磁盘/下游阻塞）时保留 ``_LISTENER`` / ``_FILE_QUEUE`` 与未关闭的
       handler，仅告警，供后续重试或进程退出兜底，不在 atexit / 事件循环路径无界阻塞。
       该状态下新记录准入已关闭、文件日志暂停（仅剩 console），避免向可能即将退出的
       listener 继续入队造成静默丢弃；恢复文件日志需先再次 stop_logging 成功清空全局
       引用，再由 setup_logging 重建 listener。

    生产在进程退出（atexit）时调用；测试在 teardown 调用以保证不泄漏线程、不残留队列
    任务（CLAUDE.md R7 测试隔离）。
    """
    global _FILE_QUEUE, _LISTENER
    root = logging.getLogger()
    # ① 关闭新记录准入：必须先于等待队列腾空，否则并发写入可能持续填满队列
    for queue_handler in [h for h in root.handlers if isinstance(h, QueueHandler)]:
        root.removeHandler(queue_handler)

    listener = _LISTENER
    if listener is None:
        return

    # ② 受控等待 sentinel 入队并 join；超时不关闭 handler、不清引用
    try:
        listener.stop()
    except TimeoutError as exc:
        logger.warning("stop_logging: %s；保留未停止的日志 listener 待重试", exc)
        return

    # ③ QueueListener.stop() 只停止后台线程、不关闭 handler；重复 setup_logging
    # （测试隔离/进程内重启）会累积未关闭的文件句柄，Windows 下还会锁定
    # app.log/error.log 影响轮转与清理。此处按「先停线程、再关 handler」关闭。
    for file_handler in listener.handlers:
        with contextlib.suppress(Exception):
            file_handler.close()
    _LISTENER = None
    _FILE_QUEUE = None


atexit.register(stop_logging)
