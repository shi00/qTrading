"""
日志装饰器工具集 - Log Decorators

提供装饰器和上下文管理器,实现:
- 自动操作日志记录
- 性能监控
- 参数和返回值脱敏
- 异常追踪
"""

import asyncio
import functools
import inspect
import logging
import time
from collections.abc import Callable
from typing import Any, TypeVar, cast

F = TypeVar("F", bound=Callable)

from utils.sanitizers import DataSanitizer

logger = logging.getLogger(__name__)

# R9 / D01-06: DataSanitizer.sanitize_args 仅在 sensitive_patterns 为 None 时启用
# 默认敏感键表。自定义 sanitize_params 必须与其取并集，避免覆盖基础脱敏键导致
# 默认脱敏失效；显式空列表同样不得关闭默认脱敏。
_DEFAULT_SENSITIVE_PARAMS: tuple[str, ...] = ("token", "password", "key", "secret")


class PerfThreshold:
    """标准性能红线界定（毫秒）"""

    MEMORY_COMPUTE = 50  # 内存与本地纯计算
    DB_SINGLE_QUERY = 200  # 数据库单行/少数读写
    EXTERNAL_NETWORK = 2000  # 外部公网接口调用 (如 Tushare)
    DB_BULK_IO = 5000  # 数据库大批量聚合插入
    AI_INFERENCE = 15000  # 本地大模型推理计算
    GLOBAL_INIT = 15000  # 全局大动作

    # review05-E18: DAO 三原语慢操作阈值（原 base_dao 内联常量上收，单一权威源）。
    # 不同于通用 DB_SINGLE_QUERY/DB_BULK_IO——DAO 单次写/批量 upsert 含结果集处理与
    # 参数绑定，量级与纯单查询不同，故以此为独立命名常量而非引用通用档位。
    DAO_READ_MS = 500  # _read_db 单次读原语
    DAO_WRITE_MS = 2000  # _write_sql 单次写原语
    DAO_UPSERT_MS = 20000  # _save_upsert 批量 upsert 原语
    # PRF-07 端到端实测校准（本机内置 PG 16.14.0，6 列 Numeric/date/datetime）：
    # _save_upsert 整趟（转换+真实批量 INSERT）10万行 median 8.2s / 20万行 median 12.5s、max 13.0s，
    # 耗时随行数近似线性。原 2000ms 使 ≥5万行真实批量常态化"Slow UPSERT"误报；取 20000ms 容纳
    # 实测最大批量并留 ~60% 余量以捕获显著退化。该常量仅 _save_upsert 使用（内层 elapsed + 外层
    # 装饰器，见 base_dao.py），不放大其它大量共用的通用批量档（DB_BULK_IO 覆盖 60+ 处，别碰）。


class UILogger:
    """UI 交互动作全量埋点专用日志"""

    _logger = logging.getLogger("ui.action")

    @classmethod
    def log_action(
        cls,
        component: str,
        action: str,
        target: str | None = None,
        details: str | None = None,
    ):
        """
        静态辅助方法：为匿名 Lambda 等无法挂接装饰器的场景准备的单行打点入口
        """
        msg = f"[UI_ACTION] {component} | action={action}"
        if target:
            msg += f" | target={target}"
        if details:
            msg += f" | {details}"
        cls._logger.info(msg)


def log_ui_action(
    component_name: str,
    action_type: str = "Click",
    target_name: str | None = None,
):
    """
    UI 动作强制埋点装饰器 (适用于绑定在类方法的 Event Handler)
    """

    def decorator(func: F) -> F:
        @functools.wraps(func)
        def sync_wrapper(*args, **kwargs):
            UILogger.log_action(component_name, action_type, target_name)
            return func(*args, **kwargs)

        @functools.wraps(func)
        async def async_wrapper(*args, **kwargs):
            UILogger.log_action(component_name, action_type, target_name)
            return await func(*args, **kwargs)

        return cast(F, async_wrapper if inspect.iscoroutinefunction(func) else sync_wrapper)

    return decorator


def log_async_operation(
    operation_name: str | None = None,
    sanitize_params: list[str] | None = None,
    log_args: bool = False,
    log_result: bool = False,
    log_exceptions: bool = True,
    threshold_ms: int | None = None,
    log_level: int = logging.DEBUG,
):
    """
    异步操作自动日志装饰器

    自动记录:
    - 操作开始和结束
    - 执行耗时
    - 参数(可选,脱敏)
    - 返回值摘要(可选)
    - 异常信息

    Args:
        operation_name: 操作名称(默认使用函数名)
        sanitize_params: 需要脱敏的参数名列表；为 None 时使用 DataSanitizer 默认
            敏感键表，传入自定义键时与默认键取并集（空列表亦无法关闭默认脱敏）
        log_args: 是否记录参数
        log_result: 是否记录返回值
        log_exceptions: 是否记录异常
        threshold_ms: 性能阈值(毫秒),超过则记录WARNING
        log_level: 默认日志级别，默认为 DEBUG，不打扰控制台

    Usage:
        @log_async_operation(operation_name="sync_data", threshold_ms=PerfThreshold.EXTERNAL_NETWORK)
        async def sync_daily_market_snapshot(self, trade_date=None):
            ...
    """

    # None 交由 sanitize_args 启用默认敏感键表；自定义键与默认键并集（R9 / D01-06）。
    effective_sanitize_params: list[str] | None = None
    if sanitize_params is not None:
        effective_sanitize_params = list(_DEFAULT_SENSITIVE_PARAMS)
        effective_sanitize_params.extend(
            pattern for pattern in sanitize_params if pattern not in effective_sanitize_params
        )

    def decorator(func: F) -> F:
        # 确定操作名称
        op_name = operation_name or func.__name__
        target_logger = logging.getLogger(func.__module__)

        @functools.wraps(func)
        async def wrapper(*args, **kwargs):
            start_time = time.perf_counter()

            # 构建参数日志
            if log_args:
                # Inspect signature to check if the first parameter is self or cls
                sig = inspect.signature(func)
                params = list(sig.parameters.keys())
                has_self = params[0] in ("self", "cls") if params else False

                clean_args, clean_kwargs = DataSanitizer.sanitize_args(
                    *(args[1:] if has_self and args else args),
                    sensitive_patterns=effective_sanitize_params,
                    **kwargs,
                )

                log_parts = []
                if clean_args:
                    log_parts.append(f"args: {clean_args}")
                if clean_kwargs:
                    log_parts.append(f"kwargs: {clean_kwargs}")

                args_msg = " | ".join(log_parts) if log_parts else "no args"
                target_logger.debug("[%s] %s", op_name, args_msg, stacklevel=2)

            target_logger.log(log_level, "[%s] started", op_name, stacklevel=2)

            try:
                # 执行原函数
                result = await func(*args, **kwargs)

                # 计算耗时
                elapsed_ms = (time.perf_counter() - start_time) * 1000
                elapsed_str = f"{elapsed_ms:.1f}ms" if elapsed_ms < 1000 else f"{elapsed_ms / 1000:.2f}s"

                # 记录成功到进程内运行时指标（review05-E19）
                from utils.metrics import metrics_registry

                metrics_registry.record(op_name, elapsed_ms)

                # 构建结果日志
                result_info = ""
                if log_result and result is not None:
                    if hasattr(result, "__len__"):
                        result_info = f" | result: {type(result).__name__}({len(result)} items)"
                    else:
                        result_info = f" | result: {type(result).__name__}"

                # 性能检查
                final_level = log_level
                perf_warning = ""
                if threshold_ms is not None and elapsed_ms > threshold_ms:
                    final_level = logging.WARNING
                    perf_warning = f" [SLOW: >{threshold_ms}ms threshold]"

                target_logger.log(
                    final_level,
                    "[%s] completed in %s%s%s",
                    op_name,
                    elapsed_str,
                    result_info,
                    perf_warning,
                    stacklevel=2,
                )

                return result

            except Exception as e:
                elapsed_ms = (time.perf_counter() - start_time) * 1000
                elapsed_str = f"{elapsed_ms:.1f}ms" if elapsed_ms < 1000 else f"{elapsed_ms / 1000:.2f}s"

                # 记录失败到进程内运行时指标（review05-E19）
                from utils.error_classifier import classify_error
                from utils.metrics import metrics_registry

                metrics_registry.record(op_name, elapsed_ms, classify_error(e).get("code", "unknown"))

                if log_exceptions:
                    # 脱敏异常信息
                    error_msg = DataSanitizer.sanitize_error(e)
                    from utils.error_classifier import classify_severity

                    severity = classify_severity(e)
                    if severity == "system":
                        target_logger.critical(
                            "[%s] system failure after %s: %s - %s",
                            op_name,
                            elapsed_str,
                            type(e).__name__,
                            error_msg,
                            exc_info=True,
                            stacklevel=2,
                        )
                    elif severity == "recoverable":
                        # 可恢复异常记为 WARNING，不打印长 traceback
                        target_logger.warning(
                            "[%s] recoverable failure after %s: %s - %s",
                            op_name,
                            elapsed_str,
                            type(e).__name__,
                            error_msg,
                            stacklevel=2,
                        )
                    else:
                        target_logger.error(
                            "[%s] failed after %s: %s - %s",
                            op_name,
                            elapsed_str,
                            type(e).__name__,
                            error_msg,
                            exc_info=True,
                            stacklevel=2,
                        )

                # 重新抛出异常
                raise

        return cast(F, wrapper)

    return decorator


def track_performance(
    threshold_ms: int = PerfThreshold.DB_BULK_IO,
    alert_level: str = "WARNING",
    operation_name: str | None = None,
):
    """
    性能追踪装饰器

    超过阈值时自动记录告警

    Args:
        threshold_ms: 性能阈值(毫秒)
        alert_level: 告警级别(INFO/WARNING/ERROR)
        operation_name: 操作名称(默认使用函数名)

    Usage:
        @track_performance(threshold_ms=PerfThreshold.EXTERNAL_NETWORK)
        async def slow_operation():
            ...
    """

    def decorator(func: F) -> F:
        op_name = operation_name or func.__name__
        level = getattr(logging, alert_level.upper(), logging.WARNING)
        target_logger = logging.getLogger(func.__module__)

        if inspect.iscoroutinefunction(func):

            @functools.wraps(func)
            async def async_wrapper(*args, **kwargs):
                start_time = time.perf_counter()
                try:
                    result = await func(*args, **kwargs)
                except Exception as e:
                    elapsed_ms = (time.perf_counter() - start_time) * 1000
                    from utils.error_classifier import classify_error
                    from utils.metrics import metrics_registry

                    metrics_registry.record(op_name, elapsed_ms, classify_error(e).get("code", "unknown"))
                    from utils.error_classifier import classify_severity
                    from utils.sanitizers import DataSanitizer

                    severity = classify_severity(e)
                    error_msg = DataSanitizer.sanitize_error(e)
                    if severity == "system":
                        target_logger.critical(
                            "[%s] system failure after %.1fms: %s - %s",
                            op_name,
                            elapsed_ms,
                            type(e).__name__,
                            error_msg,
                            exc_info=True,
                            stacklevel=2,
                        )
                    elif severity == "recoverable":
                        target_logger.warning(
                            "[%s] recoverable failure after %.1fms: %s - %s",
                            op_name,
                            elapsed_ms,
                            type(e).__name__,
                            error_msg,
                            stacklevel=2,
                        )
                    else:
                        target_logger.error(
                            "[%s] failed after %.1fms: %s - %s",
                            op_name,
                            elapsed_ms,
                            type(e).__name__,
                            error_msg,
                            exc_info=True,
                            stacklevel=2,
                        )
                    raise

                elapsed = time.perf_counter() - start_time
                elapsed_ms = elapsed * 1000

                from utils.metrics import metrics_registry

                metrics_registry.record(op_name, elapsed_ms)

                if elapsed_ms > threshold_ms:
                    target_logger.log(
                        level,
                        "[%s] took %.2fs (threshold: %dms)",
                        op_name,
                        elapsed,
                        threshold_ms,
                        stacklevel=2,
                    )

                return result

            return cast(F, async_wrapper)

        @functools.wraps(func)
        def sync_wrapper(*args, **kwargs):
            start_time = time.perf_counter()
            try:
                result = func(*args, **kwargs)
            except Exception as e:
                elapsed_ms = (time.perf_counter() - start_time) * 1000
                from utils.error_classifier import classify_error
                from utils.metrics import metrics_registry

                metrics_registry.record(op_name, elapsed_ms, classify_error(e).get("code", "unknown"))
                from utils.error_classifier import classify_severity
                from utils.sanitizers import DataSanitizer

                severity = classify_severity(e)
                error_msg = DataSanitizer.sanitize_error(e)
                if severity == "system":
                    target_logger.critical(
                        "[%s] system failure after %.1fms: %s - %s",
                        op_name,
                        elapsed_ms,
                        type(e).__name__,
                        error_msg,
                        exc_info=True,
                        stacklevel=2,
                    )
                elif severity == "recoverable":
                    target_logger.warning(
                        "[%s] recoverable failure after %.1fms: %s - %s",
                        op_name,
                        elapsed_ms,
                        type(e).__name__,
                        error_msg,
                        stacklevel=2,
                    )
                else:
                    target_logger.error(
                        "[%s] failed after %.1fms: %s - %s",
                        op_name,
                        elapsed_ms,
                        type(e).__name__,
                        error_msg,
                        exc_info=True,
                        stacklevel=2,
                    )
                raise

            elapsed = time.perf_counter() - start_time
            elapsed_ms = elapsed * 1000

            # 记录成功到进程内运行时指标（review05-E19），与 async 分支对齐，
            # 避免同步操作耗时在 diagnostics metrics 快照中缺失。
            from utils.metrics import metrics_registry

            metrics_registry.record(op_name, elapsed_ms)

            if elapsed_ms > threshold_ms:
                target_logger.log(
                    level,
                    "[%s] took %.2fs (threshold: %dms)",
                    op_name,
                    elapsed,
                    threshold_ms,
                    stacklevel=2,
                )

            return result

        return cast(F, sync_wrapper)

    return decorator


class AsyncOperationLogger:
    """
    异步操作上下文管理器

    用于复杂流程的分段日志记录

    Usage:
        async with AsyncOperationLogger("historical_sync", {"days": 365}) as op:
            op.log_milestone("fetched_dates", count=243)
            op.add_metric("failed", 5)
            # 自动在退出时汇总
    """

    def __init__(
        self,
        operation: str,
        context: dict | None = None,
        log_level: int = logging.DEBUG,
        logger_name: str | None = None,
    ):
        """
        Args:
            operation: 操作名称
            context: 上下文信息
            log_level: 日志级别
            logger_name: 日志记录器名称
        """
        self.operation = operation
        self.context = context or {}
        self.metrics = {}
        self.start_time = None
        self.logger = logging.getLogger(logger_name or __name__)
        self.log_level = log_level

    async def __aenter__(self):
        """进入上下文"""
        self.start_time = time.perf_counter()

        # 记录开始
        context_str = ", ".join(f"{k}={v}" for k, v in self.context.items())
        params_str = f" | {context_str}" if context_str else ""
        self.logger.log(self.log_level, "[%s] started%s", self.operation, params_str, stacklevel=2)

        return self

    async def __aexit__(self, exc_type, exc_val, exc_tb):
        """退出上下文"""
        elapsed = time.perf_counter() - self.start_time  # type: ignore[untyped]
        # 构建度量摘要
        metrics_str = ""
        if self.metrics:
            import datetime
            import json

            def _json_serial(obj):
                if isinstance(obj, (datetime.datetime, datetime.date)):
                    return obj.isoformat()
                raise TypeError(f"Type {type(obj)} not serializable")

            metrics_str = f" | metrics: {json.dumps(self.metrics, default=_json_serial)}"

        # 取消特判（UTILS-B-04）：async with 块内任务被取消时 CancelledError 会传入
        # __aexit__，属于控制流信号而非故障；classify_severity 会将其归为 operational
        # 走 ERROR 分支（含 exc_info），导致停机/任务取消污染错误信号。此处降级记
        # WARNING 并 return False 保持取消传播（不吞没，R2）；正常完成（exc_type 为
        # None）与真实异常路径不受影响。
        if exc_type is not None and issubclass(exc_type, asyncio.CancelledError):
            self.logger.warning(
                "[%s] cancelled after %.1fs%s",
                self.operation,
                elapsed,
                metrics_str,
                stacklevel=2,
            )
            return False

        # 记录完成
        if exc_type is None:
            self.logger.log(
                self.log_level,
                "[%s] completed in %.1fs%s",
                self.operation,
                elapsed,
                metrics_str,
                stacklevel=2,
            )
        else:
            # 异常情况
            error_msg = DataSanitizer.sanitize_error(exc_val)
            from utils.error_classifier import classify_severity

            severity = classify_severity(exc_val)
            if severity == "system":
                self.logger.critical(
                    "[%s] system failure after %.1fs: %s - %s%s",
                    self.operation,
                    elapsed,
                    exc_type.__name__,
                    error_msg,
                    metrics_str,
                    exc_info=True,
                    stacklevel=2,
                )
            elif severity == "recoverable":
                self.logger.warning(
                    "[%s] recoverable failure after %.1fs: %s - %s%s",
                    self.operation,
                    elapsed,
                    exc_type.__name__,
                    error_msg,
                    metrics_str,
                    stacklevel=2,
                )
            else:
                self.logger.error(
                    "[%s] failed after %.1fs: %s - %s%s",
                    self.operation,
                    elapsed,
                    exc_type.__name__,
                    error_msg,
                    metrics_str,
                    exc_info=True,
                    stacklevel=2,
                )

        return False  # 不抑制异常

    def log_milestone(self, milestone: str, **kwargs):
        """
        记录阶段性里程碑

        Args:
            milestone: 里程碑名称
            **kwargs: 附加信息
        """
        info_str = ", ".join(f"{k}={v}" for k, v in kwargs.items())
        params_str = f" | {info_str}" if info_str else ""
        self.logger.log(self.log_level, "[%s] %s%s", self.operation, milestone, params_str, stacklevel=2)

    def add_metric(self, key: str, value: Any):
        """
        添加度量指标

        Args:
            key: 指标名
            value: 指标值
        """
        self.metrics[key] = value
