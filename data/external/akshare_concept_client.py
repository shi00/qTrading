"""AKShare East-Money concept board client.

Wraps sync AKShare concept board APIs as async, rate-limited, thread-pool-offloaded
coroutines for use inside the application's async pipeline.

Design notes:
- Singleton registered via @register_singleton (R15).
- AKShare is lazily imported to avoid forcing a hard startup dependency on the SDK.
- All sync AKShare calls are submitted to ThreadPoolManager IO pool (R16).
- TokenBucket limits call rate to 1 QPS (capacity=2 to absorb short bursts).
- @log_async_operation triggers slow-operation warnings past EXTERNAL_NETWORK threshold.
- asyncio.CancelledError is never caught: BaseException bypasses ``except Exception``
  in the decorator, so it propagates naturally (R2).
- 出站请求统一施加 ``AKSHARE_CONCEPT_REQUEST_TIMEOUT_SECONDS`` 超时（R003-D03-11）：
  AKShare 东财接口自身不带超时，网络挂起会把 IO 线程与上层概念同步一起拖死。
"""

import asyncio
import importlib
import logging
import threading
from collections.abc import Callable
from typing import Any

import pandas as pd

from data.external.akshare_rate_limiter import (
    AKSHARE_RATE_LIMIT_CAPACITY,
    AKSHARE_RATE_LIMIT_PER_SEC,
    get_akshare_rate_limiter,
)
from utils.log_decorators import PerfThreshold, log_async_operation
from utils.singleton_registry import register_singleton
from utils.thread_pool import TaskType, ThreadPoolManager

logger = logging.getLogger(__name__)

# 单个 AKShare 出站请求的等待上限（秒，R003-D03-11）：集中定义，禁止在调用点散落魔数。
# 东财概念板块列表为单次大响应、成分接口按板块逐个调用，30s 已覆盖正常慢响应；
# 超时后由上层的板块级重试（3 次指数退避）承担恢复。
AKSHARE_CONCEPT_REQUEST_TIMEOUT_SECONDS = 30.0


@register_singleton
class AkshareConceptClient:
    """Singleton client for AKShare East-Money concept board APIs.

    Provides async wrappers around ``ak.stock_board_concept_name_em()`` (list of
    concept boards) and ``ak.stock_board_concept_cons_em(symbol=...)`` (constituents
    of a concept board).

    Rate limiting: module-level shared TokenBucket (1 QPS with burst capacity of 2,
    review08-B4) — NewsFetcher's sync akshare kernel consumes the same bucket, so
    all akshare outbound calls share one limiter (东财公开接口反爬较松，仍需限速).
    """

    _instance: "AkshareConceptClient | None" = None
    _initialized: bool = False
    _lock = threading.Lock()

    def __new__(cls, *args: Any, **kwargs: Any) -> "AkshareConceptClient":
        with cls._lock:
            if cls._instance is None:
                cls._instance = super().__new__(cls)
            return cls._instance

    @classmethod
    def _reset_singleton(cls) -> None:
        """Reset singleton for testing only. NEVER call in production."""
        with cls._lock:
            cls._instance = None
            cls._initialized = False

    @classmethod
    def _atexit_cleanup(cls) -> None:
        """No persistent resources to release; defined for registry protocol compliance.

        TokenBucket holds only in-process state, so there is nothing to dispose at
        process exit. Defined as a no-op so ``singleton_registry._atexit_cleanup_all``
        can iterate uniformly over all registered singletons.
        """
        return

    def __init__(self) -> None:
        # R003-D03-11: ``_initialized`` 是**类级**标志（唯一权威）。旧实现由 ``__new__``
        # 写实例属性、``__init__`` 读实例属性却写类属性，实例属性恒为 False，导致每次
        # 取单例都重复初始化。此处读写一律走类属性，与 ``_reset_singleton`` 对称。
        if self.__class__._initialized:
            return
        with self._lock:
            if self.__class__._initialized:
                return
            self.__class__._initialized = True
            logger.info(
                "[AkshareConceptClient] initialized: rate=%.1f QPS, capacity=%.0f (module-level shared)",
                AKSHARE_RATE_LIMIT_PER_SEC,
                AKSHARE_RATE_LIMIT_CAPACITY,
            )

    @staticmethod
    def _get_akshare() -> Any:
        """Lazy-import the akshare module.

        Imported lazily so that the application startup path does not pay the
        (significant) import cost of akshare unless concept data is actually
        requested. Tests patch this method to inject a mock module.
        """
        import akshare as ak  # local import: avoid startup-time hard dependency

        return ak

    @staticmethod
    def _clear_concept_list_cache() -> None:
        """Clear AKShare's process-level lru_cache on the East-Money concept list.

        AKShare's ``stock_board_concept_name_em()`` returns
        ``__stock_board_concept_name_em().copy()`` where the inner loader is
        ``@lru_cache``-decorated (default ``maxsize=128``) with no TTL; being a
        zero-arg loader its single cache key makes it effectively a one-entry
        cache. That cache outlives the whole process (no ``cache_clear`` call
        anywhere in the module), so a second call in a long-lived run would
        otherwise return the first-call snapshot instead of hitting the network
        — silently freezing the concept list (review08-B1, P0).

        We therefore clear it right before each fetch so scheduler / nightly
        jobs always see fresh data. Depending on AKShare's private function name
        is intentional and differs from the review08-B3 anti-pattern: B3 coupled
        four layers of internals and degraded *silently* to the (correct-by-luck)
        value it wanted; here we depend on a single internal symbol, and
        ``pyproject.toml`` pins ``akshare==1.20.2``. A structure change only
        breaks the cache-clear (logged at WARNING), never silently corrupts the
        fetched data.

        akshare 1.20 起该模块自 ``akshare.stock`` 迁移至 ``akshare.stock.board``
        （1.18.x 的旧路径已不存在）。该路径属 akshare 私有实现，故经
        ``importlib`` 动态解析：静态 import 会把私有模块升级成类型检查期的硬依赖。
        """
        try:
            _em = importlib.import_module("akshare.stock.board.stock_board_concept_em")

            # 必须经 getattr 取 "__stock_board_concept_name_em"：在类方法内直接写
            # ``_em.__stock_board_concept_name_em`` 会被 Python name-mangle 成
            # ``_em._AkshareConceptClient__stock_board_concept_name_em``，永远
            # AttributeError，导致缓存清理静默失效。字符串字面量不做 mangle。
            getattr(_em, "__stock_board_concept_name_em").cache_clear()
        except (ImportError, AttributeError) as exc:
            # AKShare 内部实现变化/被裁剪时降级：仅记录，不让同步流程崩溃。
            logger.warning(
                "[AkshareConceptClient] 无法清理概念列表缓存（akshare 结构变更?），本次可能返回陈旧列表: %s",
                exc,
            )

    @log_async_operation(
        operation_name="akshare_get_concept_list",
        threshold_ms=PerfThreshold.EXTERNAL_NETWORK,
    )
    async def get_concept_list(self) -> pd.DataFrame:
        """Fetch the list of East-Money concept boards (东财概念板块列表).

        AKShare's ``stock_board_concept_name_em()`` wraps a module-level
        ``@lru_cache``-decorated zero-arg loader with no TTL whose single cache
        key makes it effectively a one-entry cache (see
        ``_clear_concept_list_cache``). This client clears that internal cache
        before each fetch so long-lived processes (scheduler + nightly jobs)
        always get fresh data instead of the first-call snapshot.

        Returns:
            DataFrame with concept board metadata (板块名称, 板块代码, ...).

        Raises:
            TimeoutError: 等待超过 ``AKSHARE_CONCEPT_REQUEST_TIMEOUT_SECONDS`` 秒
                （消息含 "timed out"，经 ``classify_error`` 归为 timeout/可重试）。
            Exception: Any AKShare/transport error propagates to the caller after
                being logged by ``@log_async_operation``.
        """
        # review08-B4-FIND-04: 不缓存实例桶，每次调用动态解析模块级共享桶，
        # 使 reset_akshare_rate_limiter() 重绑全局后本客户端立即使用新桶。
        await get_akshare_rate_limiter().consume_async(1)

        def _fetch() -> pd.DataFrame:
            ak = self._get_akshare()
            self._clear_concept_list_cache()
            return ak.stock_board_concept_name_em()

        return await self._run_pooled("concept_list", _fetch)

    @log_async_operation(
        operation_name="akshare_get_concept_constituents",
        threshold_ms=PerfThreshold.EXTERNAL_NETWORK,
    )
    async def get_concept_constituents(self, symbol: str) -> pd.DataFrame:
        """Fetch constituents of a specific East-Money concept board.

        Args:
            symbol: Concept board name (e.g. ``"锂电池"``).

        Returns:
            DataFrame with constituent stock metadata (代码, 名称, ...).

        Raises:
            TimeoutError: 等待超过 ``AKSHARE_CONCEPT_REQUEST_TIMEOUT_SECONDS`` 秒
                （消息含 "timed out"，经 ``classify_error`` 归为 timeout/可重试）。
            Exception: Any AKShare/transport error propagates to the caller after
                being logged by ``@log_async_operation``.
        """
        # review08-B4-FIND-04: 同 get_concept_list，动态解析共享桶，不缓存实例。
        await get_akshare_rate_limiter().consume_async(1)

        def _fetch() -> pd.DataFrame:
            ak = self._get_akshare()
            return ak.stock_board_concept_cons_em(symbol=symbol)

        return await self._run_pooled("concept_constituents", _fetch)

    async def _run_pooled(self, operation: str, func: Callable[[], pd.DataFrame]) -> pd.DataFrame:
        """IO 线程池执行同步 AKShare 调用，并施加出站等待上限（R003-D03-11）。

        超时按项目错误分类规范转译：抛 ``TimeoutError`` 且消息含 "timed out"，使
        ``classify_error`` 命中 ``code="timeout"``（``common_err_timeout``）、
        ``classify_severity`` 归为 recoverable，由调用方的板块级重试承担恢复。
        原始超时异常经 ``from exc`` 保留为 ``__cause__``。

        NOTE(lazy): ``asyncio.wait_for`` 只取消「等待」，无法终止线程池中已启动的同步
        akshare 调用（``ThreadPoolManager.run_async`` 取消语义，线程不可外部中断）.
        ceiling: 单个挂死的 akshare 请求仍会占用 1 个 IO worker 线程，直至其自身
        网络行为结束（本超时只保证编排层在 30s 内脱身，不回收线程）.
        upgrade: 需要真正回收线程时，改为带 ``threading.Event`` 协作取消的 akshare
        调用封装，或改用可设置超时的 requests 会话（akshare 不暴露超时参数）.
        """
        try:
            return await asyncio.wait_for(
                ThreadPoolManager().run_async(TaskType.IO, func),
                timeout=AKSHARE_CONCEPT_REQUEST_TIMEOUT_SECONDS,
            )
        except TimeoutError as exc:
            logger.warning(
                "[AkshareConceptClient] akshare %s 出站请求超时（%.0fs），放弃等待",
                operation,
                AKSHARE_CONCEPT_REQUEST_TIMEOUT_SECONDS,
            )
            raise TimeoutError(
                f"AKShare {operation} timed out after {AKSHARE_CONCEPT_REQUEST_TIMEOUT_SECONDS:g}s"
            ) from exc
