import asyncio
import datetime
import logging
import os
import threading
import weakref
from collections.abc import Callable
from typing import TYPE_CHECKING

import pandas as pd

from data.cache.cache_manager import CacheManager
from data.domain_services.trade_calendar_service import TradeCalendarService
from data.external.tushare_client import TushareClient
from data.mixins.calendar_mixin import CalendarMixin
from data.mixins.health_mixin import HealthCheckMixin
from data.persistence.daos.base_dao import EngineDisposedError
from data.sync.base import ISyncStrategy, SyncContext, SyncResult, SyncStatus, safe_error
from data.sync.financial import FinancialSyncStrategy
from data.sync.historical import HistoricalSyncStrategy
from data.sync.holder import HolderSyncStrategy
from data.sync.macro import MacroSyncStrategy
from data.sync.name_change import NameChangeSyncStrategy
from data.sync.sw_industry import SwIndustrySyncStrategy
from core.i18n import I18n, Message
from utils.async_utils import await_cancel_aware, gather_return_exceptions_propagating_cancel
from utils.config_handler import ConfigHandler
from utils.error_classifier import classify_severity, log_classified
from utils.loop_local import del_loop_local, get_loop_local
from utils.log_decorators import PerfThreshold, log_async_operation
from utils.time_utils import get_now, parse_date, to_yyyymmdd_str

if TYPE_CHECKING:
    from data.sync.concept_sync import ConceptSyncResult

logger = logging.getLogger(__name__)


from utils.singleton_registry import register_singleton

# UIR-F14-003: 概念来源整源失败后的受控重试（一次、退避），仅覆盖网络瞬时故障。
# 与 TaskManager ``unique_key="concept_sync"`` 同键去重共同保证不并发、不紧密循环。
_CONCEPT_SOURCE_MAX_ATTEMPTS = 2
_CONCEPT_SOURCE_RETRY_DELAY_SECONDS = 2.0

# R02: 日更各阶段终态聚合的严重度序（单调升级，后一阶段不得降级前一阶段）。
_DAILY_STAGE_STATUS_SEVERITY = {
    SyncStatus.SUCCESS.value: 0,
    SyncStatus.PARTIAL.value: 1,
    SyncStatus.FAILED.value: 2,
    SyncStatus.CANCELLED.value: 3,
}


@register_singleton
class DataProcessor(HealthCheckMixin, CalendarMixin):
    """
    Main data processing class (Refactored Facade).
    Delegates complex sync logic to specific Strategies.
    Safeguarded with strict Singleton pattern.
    """

    _instance = None
    _lock = threading.Lock()
    _initialized = False

    def __new__(cls):
        if cls._instance is None:
            with cls._lock:
                if cls._instance is None:
                    cls._instance = super().__new__(cls)
        return cls._instance

    @classmethod
    def _reset_singleton(cls):
        """Reset singleton for testing only. NEVER call in production."""
        with cls._lock:
            cls._instance = None
            cls._initialized = False

        del_loop_local("processor_cancel_evt")

    @classmethod
    def _atexit_cleanup(cls):
        """C-P2-3: Centralized atexit cleanup via singleton_registry.
        Sets cancel event as a last-resort fallback when normal async
        shutdown is not taken. Uses strict=False because atexit runs
        outside any event loop.
        """
        inst = cls._instance
        if inst is not None:
            try:
                from utils.loop_local import get_loop_local

                evt = get_loop_local("processor_cancel_evt", lambda: None, strict=False)
                if evt is not None and hasattr(evt, "set"):
                    evt.set()
            except Exception as e:
                logger.warning("DataProcessor atexit cleanup failed: %s", safe_error(e), exc_info=True)

    def __init__(self):
        # Double-check initialization state with lock to prevent race conditions
        if self.__class__._initialized:
            # Check if token has changed since initialization
            current_token = ConfigHandler.get_token()
            if hasattr(self, "_current_token") and current_token != self._current_token:
                self.refresh_token(current_token)
            return

        with self.__class__._lock:
            if self.__class__._initialized:
                return

            self._health_cache = {"time": 0, "data": None}

            token = ConfigHandler.get_token()
            self._current_token = token
            logger.info("[DataProcessor] init: creating TushareClient")
            self.api = TushareClient(token=token)
            logger.info("[DataProcessor] init: TushareClient created, creating CacheManager")
            self.cache = CacheManager()

            logger.info("[DataProcessor] init: creating TradeCalendarService")
            self.trade_calendar = TradeCalendarService(self.cache, self.api)

            self._first_news_sync = True
            self._cancel_event = None  # ST-01: Lazy initialization to avoid loop binding issues
            self._quality_tier = None  # None=Uninitialized, 0=Critical, 1=Bronze, 2=Silver, 3=Gold
            # DS-03: per-table 质量等级门控表（策略要求逐表达标时使用）
            self._quality_tier_by_table: dict[str, int] = {}
            # D2-9: 采样质量扫描聚合出的缺失交易日集合（代理证据，供门控归因）。
            # frozenset 不可变、幂等，避免跨调用状态污染；每次 run_quality_scan 重建。
            self._scan_missing_dates: frozenset[str] = frozenset()

            # Initialize Context & Strategies
            logger.info("[DataProcessor] init: creating SyncContext")
            self.context = SyncContext(
                api=self.api,
                cache=self.cache,
                config=ConfigHandler,
            )
            self.context._processor_ref = weakref.ref(self)
            logger.info("[DataProcessor] init: creating sync strategies")
            self.strategies = {
                "financial": FinancialSyncStrategy(self.context),
                "historical": HistoricalSyncStrategy(self.context),
                "macro": MacroSyncStrategy(self.context),
                "holder": HolderSyncStrategy(self.context),
                "sw_industry": SwIndustrySyncStrategy(self.context),
                "name_change": NameChangeSyncStrategy(self.context),
            }
            logger.info("[DataProcessor] init: sync strategies created")

            # Memory Cache for high-frequency small data
            self._trade_cal_cache = {}  # Cache structure: {'start': str, 'end': str, 'df': DataFrame}
            self._trade_date_cache = {
                "ts": 0,
                "val": None,
            }  # TTL cache for get_latest_trade_date

            # Concurrency Control (Cross-Loop safe) - kept for basic locking if needed
            self._sync_lock = threading.Lock()
            self._is_syncing_basic = False

            self.__class__._initialized = True
            logger.info("[DataProcessor] init: completed")

    def _get_cancel_event(self):
        """Get or create cancel event dynamically per event loop."""

        def _factory():
            return asyncio.Event()

        return get_loop_local("processor_cancel_evt", _factory)

    async def request_cancel(self):
        """
        Request cancellation of current operation.
        Called by UI when user clicks cancel or closes window.
        """
        logger.debug("[DataProcessor] Stop | Cancel requested")
        self._get_cancel_event().set()
        # A4: 传播到 TaskManager 注入的 task-level cancel_event，确保
        # TaskManager 视角能看到取消信号。context.cancel_event 来自 DI
        # （initialize_system 注入轮次 asyncio.Event；run_concept_sync 注入
        # threading.Event），非类属性，R11 合规。
        if self.context.cancel_event is not None:
            self.context.cancel_event.set()
        self._quality_tier = None  # Reset to uninitialized; will re-evaluate on next strategy run

        # Propagate to all strategies
        for name, strategy in self.strategies.items():
            try:
                strategy.cancel()
                logger.debug("[DataProcessor] Stop | Cancelled strategy: %s", name)
            except Exception as e:
                logger.error(
                    "[DataProcessor] Stop | ❌ Failed to cancel %s: %s",
                    name,
                    safe_error(e),
                    exc_info=True,
                )

    def is_cancelled(self):
        """Check if cancellation has been requested."""
        return self._get_cancel_event().is_set()

    def clear_cancel(self):
        """Clear cancel state before starting new operation."""
        self._get_cancel_event().clear()
        # A4: 同步 clear context.cancel_event，避免取消信号残留导致后续 sync 误判
        if self.context.cancel_event is not None:
            self.context.cancel_event.clear()

    async def stop(self):
        """Signal all running tasks to stop. Async to ensure proper cleanup."""
        logger.debug("[DataProcessor] Stop | Global stop signal received.")
        self._get_cancel_event().set()
        # A4: 同 request_cancel，传播到 TaskManager 注入的 task-level cancel_event。
        if self.context.cancel_event is not None:
            self.context.cancel_event.set()

        # Delegate cancellation to strategies
        try:
            for name, strategy in self.strategies.items():
                try:
                    strategy.cancel()
                    logger.debug("[DataProcessor] Stop | Cancelled strategy: %s", name)
                except Exception as e:
                    logger.error(
                        "[DataProcessor] Stop | ❌ Failed to cancel %s: %s",
                        name,
                        safe_error(e),
                        exc_info=True,
                    )

        except Exception as e:
            logger.error(
                "[DataProcessor] Stop | ❌ Error during stop propagation: %s",
                safe_error(e),
                exc_info=True,
            )

    def refresh_token(self, new_token=None):
        """Refresh API token without recreating instance"""
        if new_token is None:
            new_token = ConfigHandler.get_token()
        self._current_token = new_token
        self.api = TushareClient(token=new_token)
        # Update context
        self.context.api = self.api
        logger.debug("[DataProcessor] Auth | Tushare token gracefully refreshed")

    async def close(self):
        """Gracefully close resources"""
        try:
            await self.stop()
            # ASYNC-009: Removed unconditional `await asyncio.sleep(1.0)`.
            # Pending task cancellation and DB lock release are handled by
            # shutdown step0 (``cancel_all_running_async(join_timeout=3.0)``)
            # in ``utils/shutdown.py``, which joins cancelled tasks with a
            # proper timeout. A fixed sleep here wastes shutdown budget.
            if self.cache:
                await self.cache.close()
        except Exception as e:
            logger.error(
                "[DataProcessor] State | ❌ Error during engine close: %s",
                safe_error(e),
                exc_info=True,
            )

    # ==========================================
    # Delegated Sync Methods
    # ==========================================

    @log_async_operation(
        operation_name="sync_historical",
        threshold_ms=PerfThreshold.DB_BULK_IO,
    )
    async def sync_historical_data(self, days=250, progress_callback=None):
        """Delegated to HistoricalSyncStrategy. `days` is trading days (250 ≈ 1 year)."""
        result = await self.strategies["historical"].run(
            days=days,
            progress_callback=progress_callback,
        )
        self._quality_tier = None
        self._health_cache = {"time": 0, "data": None}
        return result

    @log_async_operation(
        operation_name="sync_financial",
        threshold_ms=PerfThreshold.DB_BULK_IO,
    )
    async def sync_financial_reports(
        self,
        periods=None,
        progress_callback=None,
        force=False,
    ):
        """Delegated to FinancialSyncStrategy"""
        result = await self.strategies["financial"].run(
            periods=periods,
            force=force,
            progress_callback=progress_callback,
        )
        self._quality_tier = None
        self._health_cache = {"time": 0, "data": None}
        return result.added

    async def sync_comprehensive_fundamentals(
        self,
        progress_callback=None,
        force=False,
    ):
        """Delegated to FinancialSyncStrategy (Full Sync Mode)

        Returns:
            SyncResult: Full result object with status, added count, and errors
        """
        result = await self.strategies["financial"].run(
            force=force,
            progress_callback=progress_callback,
        )
        self._quality_tier = None
        self._health_cache = {"time": 0, "data": None}
        return result

    async def repair_financial_data(self, ts_codes, progress_callback=None):
        """Delegated to FinancialSyncStrategy"""
        return await self.strategies["financial"].repair_financial_data(
            ts_codes,
            progress_callback,
        )

    async def sync_daily_market_snapshot(self, trade_date=None, force=False, sync_result=None):
        """Delegated to HistoricalSyncStrategy"""
        if trade_date is None:
            trade_date = await self.trade_calendar.get_latest_trade_date()
        if trade_date is None:
            logger.error(
                "[DataProcessor] sync_daily_market_snapshot | All calendar sources unavailable. "
                "Returning cached screening data.",
            )
            if sync_result is not None:
                # D1-2: 关键表因日历不可用根本未执行。既非"成功"也非"可重试的失败"，
                # 但若留空会使 is_complete=True，调度器误写幂等键。
                # 显式标记未执行的关键表为失败，保守地不写入幂等键。
                for t in ("daily_quotes", "daily_indicators"):
                    if t not in sync_result.failed_critical_tables:
                        sync_result.failed_critical_tables.append(t)
            return await self.get_screening_data(get_now().date())

        await self.strategies["historical"].sync_daily_market_snapshot(
            trade_date,
            force=force,
            sync_result=sync_result,
        )

        self._quality_tier = None
        self._health_cache = {"time": 0, "data": None}

        # Clear caches to ensure fresh data visibility
        if hasattr(self, "_trade_date_cache"):
            self._trade_date_cache = {"ts": 0, "val": None}
        # For compatibility with some callers expecting data, we fetch it back from cache
        return await self.get_screening_data(trade_date)

    def _merge_daily_stage_result(
        self,
        aggregate: SyncResult,
        stage_result: SyncResult | None,
        stage_name: str,
    ) -> None:
        """R02: 把单个阶段的终态与诊断信息传播到日更聚合结果。

        仅传播终态/诊断（status、errors、warnings、失败表、说明），**不合并计数**：
        ``days_processed`` / ``rows_written`` 保持行情阶段语义，避免财务写入量稀释
        「本日行情 0 行」的空日告警。终态按 ``_DAILY_STAGE_STATUS_SEVERITY`` 单调
        升级，任一阶段取消/失败都不会被后续成功阶段覆盖；真正的
        ``asyncio.CancelledError`` 不在此处理，仍向上抛出（R2）。
        """
        if stage_result is None:
            return
        stage_status = getattr(stage_result, "status", None)
        if isinstance(stage_status, str):
            current_severity = _DAILY_STAGE_STATUS_SEVERITY.get(aggregate.status, 0)
            stage_severity = _DAILY_STAGE_STATUS_SEVERITY.get(stage_status, 0)
            if stage_severity > current_severity:
                aggregate.status = stage_status
            if stage_status != SyncStatus.SUCCESS.value:
                logger.warning(
                    "[DataProcessor] Daily update | stage %s ended as %s",
                    stage_name,
                    stage_status,
                )
        aggregate.errors.extend(getattr(stage_result, "errors", None) or [])
        aggregate.warnings.extend(getattr(stage_result, "warnings", None) or [])
        for table in getattr(stage_result, "failed_critical_tables", None) or []:
            if table not in aggregate.failed_critical_tables:
                aggregate.failed_critical_tables.append(table)
        for table in getattr(stage_result, "failed_optional_tables", None) or []:
            if table not in aggregate.failed_optional_tables:
                aggregate.failed_optional_tables.append(table)
        stage_message = getattr(stage_result, "message", "") or ""
        if stage_message:
            aggregate.message = f"{aggregate.message} | {stage_message}" if aggregate.message else stage_message

    async def run_daily_update(self, progress_callback=None):
        from data.persistence.review_manager import ReviewManager
        from data.sync.base import SyncResult

        await self.init_data()

        if progress_callback:
            progress_callback(0.2, 1.0, Message("init_sync_market_snapshot"))
        sync_result = SyncResult()
        await self.sync_daily_market_snapshot(sync_result=sync_result)
        # D1-2: 单日快照成功处理 = 1 个交易日（与 _run_historical_sync 的天语义一致）。
        # quotes+basic 全失败时策略已内部 raise，此处不会到达，完整性由 failed_critical_tables 承载。
        # D1-4: 已重命名为 days_processed（天数语义）；rows_written 已由 sync_daily_market_snapshot 透传填充。
        sync_result.days_processed = 1

        # R02/C14: 行情阶段取消/中止后不再执行财务与复盘——取消语义是「本次不再推进」，
        # 继续跑后续阶段既浪费配额，也会让「行情取消 + 财务成功」被误判为整轮成功。
        if sync_result.status == SyncStatus.CANCELLED.value:
            logger.info("[DataProcessor] Daily update | market stage cancelled; skipping financial & review stages.")
            return sync_result

        if progress_callback:
            progress_callback(0.5, 1.0, Message("init_sync_financial"))
        # R02: 财务阶段改用返回完整 SyncResult 的入口——旧 sync_financial_reports 只回传
        # added，会丢失 cancelled/failed/partial（其整数契约保留给其他调用方）。
        financial_result = await self.sync_comprehensive_fundamentals()
        self._merge_daily_stage_result(sync_result, financial_result, "financial")

        # 取消时停止后续复盘，且聚合终态 cancelled 使 is_complete=False（不推进整轮完成水位）。
        if sync_result.status == SyncStatus.CANCELLED.value:
            logger.info("[DataProcessor] Daily update | financial stage cancelled; skipping review stage.")
            return sync_result

        if progress_callback:
            progress_callback(0.8, 1.0, Message("init_sync_ai_review"))
        review_mgr = ReviewManager()
        await review_mgr.run_review()
        # MAJOR-02: 把本次复盘检出的「不可成交」（T+1 一字涨停）记录数透传到 SyncResult，
        # 供调度器任务结果与 UI snack 向用户呈现（ReviewManager 实例在此方法内创建，
        # 计数不经持久化；非 ReviewManager 替身返回非 int 时按 0 处理，避免污染观测）。
        untradable = getattr(review_mgr, "_untradable_count", 0)
        sync_result.review_untradable_count = untradable if isinstance(untradable, int) else 0

        if progress_callback:
            progress_callback(1.0, 1.0, Message("init_daily_update_done"))
        return sync_result

    @log_async_operation(
        operation_name="run_concept_sync",
        threshold_ms=PerfThreshold.EXTERNAL_NETWORK,
    )
    async def run_concept_sync(
        self,
        task_id: str | None = None,
        cancel_event: threading.Event | None = None,
        **kwargs,
    ) -> "ConceptSyncResult":
        """Orchestrate concept sync from the retained sources.

        Executes two strategies in sequence:
        1. AKShareConceptSyncStrategy — East-Money concept boards
        2. LimitListSyncStrategy — Tushare limit_list（review08-D3 起停写，仅做清理）

        Args:
            task_id: Optional task identifier for logging.
            cancel_event: Optional threading.Event for cancellation signaling.

        Returns:
            ``ConceptSyncResult``（按来源聚合的结构化结果）。调用方必须以
            ``is_complete``（所需来源全部 success）判定当日是否成功，禁止仅凭
            「未抛异常/返回非空」即认定成功（UIR-F14-003）。
        """
        from data.sync.concept_sync import (
            CONCEPT_SOURCE_AKSHARE,
            CONCEPT_SOURCE_LIMIT_LIST,
            AKShareConceptSyncStrategy,
            ConceptSyncResult,
            LimitListSyncStrategy,
            aggregate_concept_status,
        )

        # Propagate cancel_event to context so that long-running strategies
        # (e.g. AKShareConceptSyncStrategy, which checks every 2 seconds) can
        # poll cancel state, satisfying project memory's hard constraint.
        self.context.cancel_event = cancel_event

        def _cancelled() -> bool:
            if self.is_cancelled():
                return True
            return cancel_event is not None and hasattr(cancel_event, "is_set") and cancel_event.is_set()

        specs = (
            (CONCEPT_SOURCE_AKSHARE, AKShareConceptSyncStrategy),
            (CONCEPT_SOURCE_LIMIT_LIST, LimitListSyncStrategy),
        )
        result = ConceptSyncResult()

        if _cancelled():
            # 取消不吞（R2）：未启动任何来源即以 cancelled 终态返回，调用方不得推进水位。
            for name, _strategy_cls in specs:
                result.sources[name] = SyncStatus.CANCELLED.value
                result.failed_sources.append(name)
            result.status = SyncStatus.CANCELLED.value
            return result

        statuses: list[str] = []
        for index, (name, strategy_cls) in enumerate(specs):
            if _cancelled():
                result.sources[name] = SyncStatus.CANCELLED.value
                result.failed_sources.append(name)
                statuses.append(SyncStatus.CANCELLED.value)
                continue

            status, source_result = await self._run_concept_source(name, strategy_cls, _cancelled)
            result.sources[name] = status
            statuses.append(status)
            if status != SyncStatus.SUCCESS.value:
                result.failed_sources.append(name)
            if source_result is not None:
                result.added += source_result.added or 0
                result.errors.extend(source_result.errors)
                result.warnings.extend(source_result.warnings)

            if status == SyncStatus.CANCELLED.value:
                # 已取消则不再启动剩余来源，未执行来源显式登记为 cancelled（R2）。
                for rest_name, _rest_cls in specs[index + 1 :]:
                    result.sources[rest_name] = SyncStatus.CANCELLED.value
                    result.failed_sources.append(rest_name)
                    statuses.append(SyncStatus.CANCELLED.value)
                break

        result.status = aggregate_concept_status(statuses)
        logger.info("[DataProcessor] ConceptSync | done | %s", result.to_summary())
        return result

    async def _run_concept_source(
        self,
        name: str,
        strategy_cls: type[ISyncStrategy],
        is_cancelled: Callable[[], bool],
    ) -> tuple[str, SyncResult | None]:
        """执行单个概念来源；整源失败做一次退避重试（仅覆盖网络瞬时故障）。

        取消（R2）与引擎已释放（R5）不重试、直接向上传播；重试窗口内收到取消信号
        则返回 cancelled 终态，由调用方登记为未完成。
        """
        for attempt in range(_CONCEPT_SOURCE_MAX_ATTEMPTS):
            if is_cancelled():
                return SyncStatus.CANCELLED.value, None
            try:
                source_result = await strategy_cls(self.context).run()
            except asyncio.CancelledError:
                raise
            except EngineDisposedError:
                raise
            except Exception as e:
                logger.error(
                    "[DataProcessor] ConceptSync | %s failed (attempt %d/%d): %s",
                    name,
                    attempt + 1,
                    _CONCEPT_SOURCE_MAX_ATTEMPTS,
                    safe_error(e),
                    exc_info=True,
                )
                if attempt + 1 < _CONCEPT_SOURCE_MAX_ATTEMPTS and not is_cancelled():
                    await asyncio.sleep(_CONCEPT_SOURCE_RETRY_DELAY_SECONDS)
                    continue
                return SyncStatus.FAILED.value, None

            status = getattr(source_result, "status", SyncStatus.FAILED.value)
            # 仅整源 failed 重试；partial（部分板块失败）保留显式缺口，交由下次调度重跑。
            if status == SyncStatus.FAILED.value and attempt + 1 < _CONCEPT_SOURCE_MAX_ATTEMPTS and not is_cancelled():
                logger.warning(
                    "[DataProcessor] ConceptSync | %s reported failed, retrying once after %.1fs",
                    name,
                    _CONCEPT_SOURCE_RETRY_DELAY_SECONDS,
                )
                await asyncio.sleep(_CONCEPT_SOURCE_RETRY_DELAY_SECONDS)
                continue
            return status, source_result

        return SyncStatus.FAILED.value, None

    # ==========================================
    # Core Logic (Business/Orchestration)
    # Note: get_latest_trade_date, get_trade_dates, ensure_trade_cal,
    #       _ensure_trade_cal_impl → CalendarMixin
    # Note: _assign_basic_tier, check_data_health, run_quality_scan
    #       → HealthCheckMixin
    # ==========================================

    @log_async_operation(
        operation_name="init_data",
        threshold_ms=PerfThreshold.GLOBAL_INIT,
    )
    async def init_data(self):
        """Initialize DB with enhanced schema"""
        await self.cache.init_db()
        await self.sync_stock_basic()

    async def should_sync_financials(self, force=False):
        """Check if financial data sync is needed."""
        if force:
            return True, "force=True"

        try:
            status = await self.cache.sync_dao.get_sync_status("financial_reports")
            # NaT 在 pandas 中为真值，仅用 not 判定会把「未同步」误判为「已同步」。
            if status is None or not isinstance(status, dict):
                return True, I18n.get("status_never_synced")
            last_sync_raw = status.get("last_sync_date")
            if last_sync_raw is None or pd.isna(last_sync_raw):
                return True, I18n.get("status_never_synced")

            # sync_status.last_sync_date 为 DATE 列，get_sync_status 经 DataFrame 透传后
            # 可能是 datetime.date / pandas.Timestamp / str；统一经 parse_date 归一为
            # aware datetime，再去 tzinfo 相减（get_now() 为 CST aware），避免
            # date.replace(tzinfo=) 的 TypeError 被下方 except 吞成「永远需要同步」。
            last_sync = parse_date(last_sync_raw)
            days_since = (get_now().replace(tzinfo=None) - last_sync.replace(tzinfo=None)).days

            if days_since >= 30:
                return True, I18n.get("status_days_ago", days=days_since)

            current_month = get_now().month
            if current_month in [1, 4, 7, 10]:  # Earnings season
                if days_since >= 7:
                    return True, I18n.get("status_earnings_season")

            return False, I18n.get("status_recent")
        except Exception as e:
            # R9: safe_error 脱敏，避免异常对象泄露 DB 密码/API token 等敏感信息
            return True, f"error: {safe_error(e)}"

    # ... Other simple sync/get methods ...

    @log_async_operation(
        operation_name="sync_stock_basic",
        threshold_ms=PerfThreshold.EXTERNAL_NETWORK,
    )
    async def sync_stock_basic(self):
        """Sync stock basic info (Step 1 of initialization).

        Syncs both active stocks (list_status='L') and delisted stocks (list_status='D')
        to ensure accurate historical stock counts for data integrity validation.
        """
        if self.is_cancelled():
            return 0

        # Deduplication Lock - prevent concurrent runs
        should_run = False
        with self._sync_lock:
            if not self._is_syncing_basic:
                self._is_syncing_basic = True
                should_run = True

        if not should_run:
            logger.debug("[DataProcessor] Sync Basic | Already running, skipping")
            return 0

        try:
            logger.debug("[DataProcessor] Sync Basic | Starting...")

            # Single API call for all stocks (active + delisted)
            df_all = await self.api.get_stock_basic_all()

            if df_all is None or df_all.empty:
                logger.warning(
                    "[DataProcessor] Sync Basic | ⚠️ Remote API returned empty dataset",
                )
                return 0

            # DAT-08③：移除 Phase 3F-2 轨道 A 写时替换。stock_basic.industry 始终保存
            # Tushare API 原始值；申万二级行业改由 screener_dao 查询时经 LATERAL join
            # 计算为 industry_sw_l2 列，两套分类不再混合。反向 v1.7.0 S4 / v1.9.0 M-4 决策。
            count = await self.cache.stock_dao.save_stock_basic(df_all)
            if count > 0:
                active_count = len(df_all[df_all["list_status"] == "L"])
                delisted_count = len(df_all[df_all["list_status"] == "D"])
                total_count = count
                await self.cache.sync_dao.update_sync_status(
                    "stock_basic",
                    get_now().date(),  # type: ignore[arg-type]
                    total_count,
                )
                self._quality_tier = None
                self._health_cache = {"time": 0, "data": None}
                logger.info(
                    "[DataProcessor] Sync Basic | ✅ %s active + %s delisted = %s total stocks",
                    active_count,
                    delisted_count,
                    total_count,
                )
                return total_count

            logger.warning(
                "[DataProcessor] Sync Basic | ⚠️ No stocks saved to database",
            )
            return 0

        except Exception as e:
            # D2: 接入 classify_severity + log_classified 区分 system 与 recoverable/operational。
            # system 级（DB 连接失败、MemoryError 等）raise 传播至 initialize_system
            # except 块；recoverable/operational 级（网络错误、限流、数据格式错误等）
            # 降级返回 0。注：调用方 initialize_system 在 stock_count==0 时会 abort
            # 整个 phase（baseline 行为，D2 未改变），故 recoverable/operational 错误
            # 实际会触发 abort。
            severity = classify_severity(e, context="db")
            log_classified(
                logger,
                e,
                "db",
                "[DataProcessor] Sync Basic | Sync failed (%s): %s",
                exc_info=True,
            )
            if severity == "system":
                raise
            return 0
        finally:
            with self._sync_lock:
                self._is_syncing_basic = False

    @log_async_operation(
        operation_name="sync_concepts",
        threshold_ms=PerfThreshold.GLOBAL_INIT,
    )
    async def sync_concepts(self):
        """Sync stock concepts from Tushare."""
        if self.is_cancelled():
            return 0

        try:
            logger.debug("[DataProcessor] Sync Concepts | Starting...")
            # Strategy:
            # 1. Get all concepts: `df_concepts = pro.concept()`
            # 2. Parallel fetch `pro.concept_detail(id=c)` for all `c` using ThreadPool and Semaphore.
            # 3. Merge results and save atomically.

            # Fetch Concept List
            # Fetch Concept List (uses _handle_api_call for rate limiting)
            df_c = await self.api.get_concept_list()
            if df_c is None or df_c.empty:
                return 0

            c_codes = df_c["code"].tolist()

            # concept_detail 有独立的严格速率限制（~20 req/min）
            # P3-SyncConcepts-Dual-RateLimit 修复：移除 CONCEPT_DELAY=3.0 限速语义，
            # 让 _handle_api_call 的 per-API TokenBucket 成为唯一限速真相源。
            # CONCEPT_CONCURRENCY 上调至 5（与 TokenBucket capacity=max(5, ...) 对齐），
            # 仅作为并发上限保护，不参与限速。
            # cancel 响应：fetch_one 在 API 调用前后均检查 is_cancelled()，cancel_event
            # 被 set 后下一次 is_cancelled() 立即返回 True 并 raise CancelledError；
            # gather_return_exceptions_propagating_cancel 重新抛出（R2 合规）。
            # 不使用 wait_for(timeout=N) — 那会在 event 未 set 时强制等待 N 秒
            # （per-request 限速副作用，与"TokenBucket 唯一限速真相源"冲突）。
            CONCEPT_CONCURRENCY = 5
            sem = asyncio.Semaphore(CONCEPT_CONCURRENCY)

            async def fetch_one(c):
                # Check cancellation before acquiring semaphore to fail fast
                if self.is_cancelled():
                    return None
                async with sem:
                    # Double check inside semaphore
                    if self.is_cancelled():
                        return None
                    result = await await_cancel_aware(
                        self.api.get_concept_detail_by_id(c),
                        self.is_cancelled,
                    )
                    # Post-API cancel check: is_cancelled() 是 O(1) flag 读取，
                    # 无等待语义；cancel_event 被 set 后立即返回 True。
                    if self.is_cancelled():
                        raise asyncio.CancelledError()
                    return result

            # Create tasks eagerly but execute with semaphore
            # This avoids "coroutine never awaited" because we wrap in create_task
            tasks = [asyncio.create_task(fetch_one(c)) for c in c_codes]

            all_dfs = []
            # 任一子任务失败（异常）或返回空数据（软失败）即置位：此时不得走破坏性
            # overwrite_concepts（会清空全部 TS_ 行），改走非破坏性 save_concepts（R21）。
            had_fetch_failures = False
            try:
                # Wait for all tasks to complete or be cancelled
                results = await gather_return_exceptions_propagating_cancel(*tasks)

                # Check if we were cancelled during gather
                if self.is_cancelled():
                    return 0

                for r in results:
                    # R5: EngineDisposedError 必须优先传播，不作为普通 subtask 失败被静默吞没
                    if isinstance(r, EngineDisposedError):
                        raise r
                    if isinstance(r, pd.DataFrame) and not r.empty:
                        all_dfs.append(r)
                    elif isinstance(r, Exception):
                        # Log but don't stop everything for one failed concept
                        had_fetch_failures = True
                        logger.warning(
                            "[DataProcessor] Sync Concepts | ⚠️ Subtask failed: %s",
                            safe_error(r),
                        )
                    elif isinstance(r, pd.DataFrame):
                        # 空响应视为该概念取数不确定（R21），不得据此认定"该概念无成分"
                        had_fetch_failures = True
                        logger.warning(
                            "[DataProcessor] Sync Concepts | ⚠️ Empty result for a concept, treated as uncertain.",
                        )

            except asyncio.CancelledError:
                logger.debug("[DataProcessor] Sync Concepts | Cancelled during gather")
                raise
            finally:
                # Ensure all pending tasks are cancelled if we exit early
                for t in tasks:
                    if not t.done():
                        t.cancel()

            if not all_dfs:
                return 0

            full_df = pd.concat(all_dfs)

            # Rename cols to match Schema
            # API returns: id, concept_name, ts_code, name
            # Schema: ts_code, concept_name, concept_id

            full_df = full_df.rename(columns={"id": "concept_id"})
            # Ensure unique
            full_df = full_df[["ts_code", "concept_name", "concept_id"]].drop_duplicates()
            # R21: 关键键缺失的行不得生成 "TS_nan" 之类伪 id，直接剔除
            full_df = full_df.dropna(subset=["ts_code", "concept_id"])
            # MAJOR-06: Tushare 概念行加 TS_ 前缀，与 EM_/LIMIT_ 来源隔离
            full_df["concept_id"] = self.cache.stock_dao.TS_CONCEPT_PREFIX + full_df["concept_id"].astype(str)

            if had_fetch_failures:
                logger.warning(
                    "[DataProcessor] Sync Concepts | ⚠️ Partial fetch failures; using non-destructive upsert "
                    "to avoid wiping un-fetched concepts.",
                )
                count = await self.cache.stock_dao.save_concepts(full_df)
            else:
                # Atomic overwrite (refresh)
                count = await self.cache.stock_dao.overwrite_concepts(full_df)
            self._quality_tier = None
            self._health_cache = {"time": 0, "data": None}
            logger.info(
                "[DataProcessor] Sync Concepts | ✅ Saved %s structured mappings",
                count,
            )
            return count

        except Exception as e:
            # D2: 接入 classify_severity + log_classified 区分 system 与 recoverable/operational。
            # system 级（DB 连接失败、MemoryError 等）raise 传播；recoverable/operational
            # 级（网络错误、限流、数据格式错误等）降级返回 0。调用方 initialize_system
            # 未检查 sync_concepts 返回值，故 recoverable/operational 错误不打断初始化流程。
            severity = classify_severity(e, context="db")
            log_classified(
                logger,
                e,
                "db",
                "[DataProcessor] Sync Concepts | Sync failed (%s): %s",
                exc_info=True,
            )
            if severity == "system":
                raise
            return 0

    async def prepare_market_data(self):
        """解析供策略取数的目标交易日（只读诊断，不触发任何同步）。

        D7-3/MINOR-01: 原先在此内联调用 ``sync_daily_market_snapshot`` 会绕过
        ``daily_sync`` 去重键，与运行中的日更/补偿任务并发同步同一天（同一批 Tushare
        配额被重复消耗，并可能把半成品当日数据写入行情表）。当日数据的同步完整性由
        调度器水位线 ``_last_update_date`` 统一判定，夜间预测在同步完成前直接跳过
        （见 ``services/scheduled_jobs/nightly_prediction.py``），故本方法不再触发同步。
        """
        now = get_now()
        today_date = now.date()
        latest = await self.trade_calendar.get_latest_trade_date()
        if latest is None:
            logger.error(
                "[DataProcessor] prepare_market_data | All calendar sources unavailable; "
                "inline sync removed (daily_sync owns dedup), returning today",
            )
            return today_date
        if latest != today_date:
            return latest

        cached_date = await self.cache.quote_dao.get_latest_trade_date()
        if cached_date is not None and cached_date != today_date:
            logger.warning(
                "[DataProcessor] prepare_market_data | Today's quotes not yet synced "
                "(cached latest=%s); inline sync removed (daily_sync owns dedup)",
                cached_date,
            )

        return today_date

    async def get_screening_data(self, trade_date=None):
        return await self.cache.screener_dao.get_screening_data(trade_date)

    async def get_fundamental_screening_data(self, trade_date=None):
        return await self.cache.screener_dao.get_fundamental_screening_data(trade_date)

    async def initialize_system(self, progress_callback=None, quick=False):
        """
        Orchestrate system initialization with 6 distinct steps.

        Args:
            progress_callback: Optional callback for progress updates
            quick: If True, perform quick sync (skip historical data, only sync essential data)

        Steps and weights:
        - Step 1 (1%):  Sync stock list (+ concepts), then base dimensions
          (SW industry classify/member, name-change history). Base dimensions run
          in both full and quick mode: they are prerequisites for screening
          (industry_sw_l2) and as-of backtest restoration, not heavy history/financial loads.
        - Step 2 (1%):  Sync trade calendar
        - Step 3 (45%): Sync historical data (skipped if quick=True)
        - Step 4 (38%): Sync financial data (skipped if quick=True)
        - Step 5 (10%): Sync AI core data (macro/holders)
        - Step 6 (5%):  Health check

        Returns:
            dict: Health check result on success
            None: If cancelled or critical failure

        Note: Call request_cancel() to cancel this operation.
        """
        from data.data_dictionary import validate_schema_definitions
        from core.i18n import I18n, Message

        # Run schema validation (DD-01)
        # STRICT_SCHEMA_GATE defaults to "1" (strict enabled) to fail fast on
        # ORM ↔ data dictionary drift; set STRICT_SCHEMA_GATE=0 to bypass.
        validate_schema_definitions(strict=os.environ.get("STRICT_SCHEMA_GATE", "1") == "1")

        # Clear any previous cancel state
        self.clear_cancel()

        # D2-08：每轮注入共享的轮次取消事件。取消有两条通道（data-sync.md C18）：
        # 1) 原生 asyncio.CancelledError（TaskManager 取消 / 停机）→ 原样传播（R2）；
        # 2) 协作式 request_cancel()/stop() → 置位处理器事件并同步置位本事件。
        # 子策略（sw_industry/macro/holder/name_change）入口先读本事件再复位自身取消
        # 标志，避免「上一阶段已取消、下一阶段复位后仍发请求」。本事件由宿主本轮持有，
        # 子策略不得清除；每轮新建避免跨轮复用陈旧取消状态（finally 还原宿主原事件）。
        run_cancel_event = asyncio.Event()
        previous_cancel_event = self.context.cancel_event

        # Ensure schema exists before any sync step writes to it.
        # Onboarding path skips bootstrap.initialize_services (StartupController NEED_ONBOARDING
        # short-circuit), so init_db() must be called here. Idempotent (guarded by
        # _schema_initialized + _init_lock); DatabaseMigrationNeeded propagates to caller.
        await self.cache.init_db()

        # Step weights (must sum to 100)
        # Optimized based on user feedback (Steps 1 & 2 represent 2% total)
        # Added Step 5 (AI Data) -> 10%
        # For quick mode, redistribute weights (skip steps 3 & 4)
        STEP_WEIGHTS = [10, 10, 0, 0, 50, 30] if quick else [1, 1, 45, 38, 10, 5]
        current_step = 0
        # UIR-F14-006: 记录「未完整成功」的步骤（cancelled 已直接返回 None）。partial
        # 表示部分关键表未就绪，继续走完后续步骤尽量补数据，但最终不得上报完成。
        degraded_steps: list[str] = []

        def report_step(step_num, sub_progress=0, sub_total=1, sub_msg: Message | str | None = ""):
            """Report progress with weighted calculation."""
            nonlocal current_step
            current_step = step_num

            if not progress_callback:
                return

            # Calculate base progress (sum of completed step weights)
            base = sum(STEP_WEIGHTS[: step_num - 1])

            # Add sub-progress within current step
            step_weight = STEP_WEIGHTS[step_num - 1]
            current = base + (sub_progress / max(sub_total, 1)) * step_weight

            if isinstance(sub_msg, Message):
                msg = sub_msg
            elif sub_msg:
                # NOTE(lazy): 遗留 str 直接拼接. ceiling: 历史同步等旧调用点尚未 Message 化.
                #   upgrade: 全部 progress 调用点 Message 化后删除该分支.
                step_label = I18n.get(f"init_step_{step_num}")
                msg = f"{step_label} - {sub_msg}"
            else:
                msg = Message(f"init_step_{step_num}")
            progress_callback(current, 100, msg)

        # D2-08：赋值紧贴 try（中间无 await），确保 finally 一定覆盖本轮注入的还原。
        self.context.cancel_event = run_cancel_event

        try:
            # ===== Step 1: Stock List (5%) =====
            report_step(1)
            stock_count = await self.sync_stock_basic()
            if stock_count == 0:
                logger.error(
                    "[DataProcessor] Init | ❌ Critical failure: Stock Basic sync returned empty, aborting entire phase.",
                )
                return None
            if self.is_cancelled():
                return None

            # ===== Step 1.5: Concepts (runs as part of Step 1) =====
            report_step(1, 0.5, 1, Message("init_sync_concepts"))
            await self.sync_concepts()
            # D2-08：概念同步可能以 0 正常返回（fetch_one 预检短路）而非抛取消异常，
            # 阶段返回后必须统一复核取消信号，避免继续启动后续子阶段发请求。
            if self.is_cancelled():
                logger.warning(
                    "[DataProcessor] Init | ⏹️ Cancel requested after concepts sync; init not reported as complete.",
                )
                return None

            # ===== Step 1.6: Base Dimensions (SW industry / name history) =====
            # UIR-F14-002: sw_industry / name_change 模块契约声明「由 DataProcessor 在
            # 初始化显式调用」，此前仅注册于 self.strategies 而从未被调用，导致
            # sw_industry_classify / sw_industry_member / stock_name_history 三表在
            # 初始化上报完成时仍可能为空（as-of 行业归属、历史名称/ST 状态缺来源）。
            # 顺序：stock_basic 已落库 → 申万行业分类/成员 → 名称变更历史。
            # quick 模式同样执行：三者是筛选（industry_sw_l2）与回测 as-of 还原的前提，
            # 不属于历史行情/财务那类重负载。
            # 两策略均按自然主键 UPSERT：旧空表首跑即补填，失败后重入不产生重复行。
            # 权限不足/部分失败按可见降级处理（sync_status 记 skipped_permission，
            # 本方法最终不得上报完成，R21），但不中断后续步骤继续补数据。
            for dimension_key, sub_progress, msg_key in (
                ("sw_industry", 0.7, "init_sync_sw_industry"),
                ("name_change", 0.9, "init_sync_name_change"),
            ):
                # D2-08：每个子阶段启动前复核取消信号，已取消则不再启动。
                if self.is_cancelled():
                    return None
                report_step(1, sub_progress, 1, Message(msg_key))
                dimension_result = await self.strategies[dimension_key].run()
                if dimension_result.status == SyncStatus.CANCELLED.value:
                    logger.warning(
                        "[DataProcessor] Init | ⏹️ %s base dimension sync cancelled; init not reported as complete.",
                        dimension_key,
                    )
                    return None
                if self.is_cancelled():
                    return None
                if (
                    dimension_result.status in (SyncStatus.FAILED.value, SyncStatus.PARTIAL.value)
                    or dimension_result.errors
                ):
                    degraded_steps.append(dimension_key)
                    logger.warning(
                        "[DataProcessor] Init | ⚠️ %s base dimension not fully ready (status=%s, errors=%s); continuing, final status degraded.",
                        dimension_key,
                        dimension_result.status,
                        dimension_result.errors,
                    )

            # ===== Step 2: Trade Calendar (5%) =====
            report_step(2)
            from utils.config_handler import ConfigHandler

            years = ConfigHandler.get_init_history_years()
            end_date = get_now().date()
            rough_start = (get_now() - datetime.timedelta(days=365 * years + 30)).date()
            cal_success = await self.trade_calendar.ensure_calendar_range(
                rough_start,
                end_date,
            )
            if not cal_success:
                logger.error(
                    "[DataProcessor] Init | ❌ Critical failure: Trade calendar sync failed, aborting entire phase.",
                )
                return None
            if self.is_cancelled():
                return None

            # ===== Step 3: Historical Data (50%) =====
            if not quick:

                def step3_callback(current, total, msg):
                    report_step(3, current, total, msg)

                trade_days = 250 * years
                history_result = await self.sync_historical_data(
                    days=trade_days,
                    progress_callback=step3_callback,
                )
                if history_result and history_result.status == SyncStatus.FAILED.value:
                    logger.error(
                        "[DataProcessor] Init | ❌ Historical daily sync encountered errors: %s",
                        history_result.errors,
                    )
                    return None
                if history_result and history_result.status == SyncStatus.CANCELLED.value:
                    # UIR-F14-006: 取消不得当作成功完成。用户主动取消由下方 is_cancelled()
                    # 先行拦截；此处覆盖「策略轮次被判定 cancelled 但 processor 取消信号已清」
                    # 的残留场景（旧 `_cancelled` 未复位的历史版本或并发旧轮未退出）。
                    logger.warning(
                        "[DataProcessor] Init | ⏹️ Historical sync cancelled; init not reported as complete.",
                    )
                    return None
                if history_result and history_result.status == SyncStatus.PARTIAL.value:
                    degraded_steps.append("historical")
                    logger.warning(
                        "[DataProcessor] Init | ⚠️ Historical sync partial (%s); continuing, final status degraded.",
                        history_result.warnings,
                    )
                if self.is_cancelled():
                    return None

            # ===== Step 4: Financial Data (35%) =====
            if not quick:

                def step4_callback(current, total, msg):
                    report_step(4, current, total, msg)

                financial_result = await self.sync_comprehensive_fundamentals(
                    progress_callback=step4_callback,
                )
                if financial_result and financial_result.status == SyncStatus.FAILED.value:
                    logger.error(
                        "[DataProcessor] Init | ❌ Financial sync encountered errors: %s",
                        financial_result.errors,
                    )
                    return None
                if financial_result and financial_result.status == SyncStatus.CANCELLED.value:
                    # UIR-F14-006: 同 Step 3，取消不得当作成功完成。
                    logger.warning(
                        "[DataProcessor] Init | ⏹️ Financial sync cancelled; init not reported as complete.",
                    )
                    return None
                if financial_result and financial_result.status == SyncStatus.PARTIAL.value:
                    degraded_steps.append("financial")
                    logger.warning(
                        "[DataProcessor] Init | ⚠️ Financial sync partial (%s); continuing, final status degraded.",
                        financial_result.warnings,
                    )
                if self.is_cancelled():
                    return None

            # ===== Step 5: AI Alpha Data (10%) =====
            report_step(5, 0, 3, Message("init_sync_macro"))

            # D2-08：子阶段启动前复核取消信号；macro 返回 cancelled 时不得继续启动 holder
            # （holder 入口虽会识别轮次事件，但不应把已取消轮次的请求发出去）。
            if self.is_cancelled():
                return None
            macro_res = await self.strategies["macro"].run()
            if macro_res.status == SyncStatus.CANCELLED.value:
                logger.warning(
                    "[DataProcessor] Init | ⏹️ Macro sync cancelled; init not reported as complete.",
                )
                return None
            if self.is_cancelled():
                return None
            # D03-12：macro 结果必须参与降级判定——此前仅 warning，macro 失败/partial 仍上报
            # init_step_complete，等于把「宏观数据缺失」伪装成初始化完成（R21）。语义对齐
            # holder（D2-03）：权限不足是口径内可见降级（warnings-only partial，sync_status
            # 已记 skipped_permission），保留告警但不阻断；真实失败/残缺（errors 非空或
            # partial 无明细）计入 degraded_steps，最终不报完成。
            if macro_res.status == SyncStatus.FAILED.value:
                degraded_steps.append("macro")
                logger.warning(
                    "[DataProcessor] Init | ⚠️ Macro sync failed: %s; continuing, final status degraded.",
                    macro_res.errors,
                )
            elif macro_res.status == SyncStatus.PARTIAL.value:
                if macro_res.errors:
                    degraded_steps.append("macro")
                    logger.warning(
                        "[DataProcessor] Init | ⚠️ Macro sync not fully ready (status=%s, errors=%s); "
                        "continuing, final status degraded.",
                        macro_res.status,
                        macro_res.errors,
                    )
                elif macro_res.warnings:
                    logger.warning(
                        "[DataProcessor] Init | ⚠️ Macro sync tables skipped due to Tushare permission (%s); "
                        "keeping the degradation visible without failing init.",
                        "; ".join(macro_res.warnings),
                    )
                else:
                    degraded_steps.append("macro")
                    logger.warning(
                        "[DataProcessor] Init | ⚠️ Macro sync not fully ready (status=%s); "
                        "continuing, final status degraded.",
                        macro_res.status,
                    )

            report_step(5, 1, 3, Message("init_sync_holders"))

            if self.is_cancelled():
                return None
            holder_res = await self.strategies["holder"].run()
            # D05-F05：holder 少量表失败时策略上报 partial（errors 记录失败目标/期间）。
            # 此前仅检查 failed，导致 partial/errors 缺口被忽略并在初始化末段假报完整成功。
            # D2-03：Tushare 权限不可用属「可见降级」而非 IO/DB 失败——holder 策略把权限
            # 跳过聚合为 warnings-only partial（errors 为空、sync_status 已记
            # skipped_permission）。此时保留可见告警但不阻断初始化（不因权限受限表把
            # 其他已完成的表一并判失败），也不静默当作已完备（capability 指示器据此反映）。
            if holder_res.status == SyncStatus.CANCELLED.value:
                logger.warning(
                    "[DataProcessor] Init | ⏹️ Holder sync cancelled; init not reported as complete.",
                )
                return None
            # D2-08：阶段返回后统一复核取消信号（holder 可能正常返回但取消已生效）。
            if self.is_cancelled():
                return None
            if holder_res.status == SyncStatus.FAILED.value or holder_res.errors:
                degraded_steps.append("holder")
                logger.warning(
                    "[DataProcessor] Init | ⚠️ Holder sync not fully ready (status=%s, errors=%s); continuing, final status degraded.",
                    holder_res.status,
                    holder_res.errors,
                )
            elif holder_res.status == SyncStatus.PARTIAL.value:
                if holder_res.warnings:
                    logger.warning(
                        "[DataProcessor] Init | ⚠️ Holder sync tables skipped due to Tushare permission (%s); "
                        "keeping the degradation visible without failing init.",
                        "; ".join(holder_res.warnings),
                    )
                else:
                    degraded_steps.append("holder")
                    logger.warning(
                        "[DataProcessor] Init | ⚠️ Holder sync not fully ready (status=%s); continuing, final status degraded.",
                        holder_res.status,
                    )

            report_step(5, 2, 3, Message("init_step_5_done"))

            if self.is_cancelled():
                return None

            # ===== Step 6: Health Check (5%) =====
            report_step(6)
            result = await self.check_data_health()

            # UIR-F14-006: partial 属「部分关键表未就绪」，不得上报 init_step_complete
            # 伪装为完整完成（R21）。返回 None 让上层按未完成处理并允许重试补齐。
            if degraded_steps:
                logger.warning(
                    "[DataProcessor] Init | ⚠️ Completed with degraded sync steps: %s",
                    ", ".join(degraded_steps),
                )
                return None

            # Report completion
            if progress_callback:
                progress_callback(100, 100, Message("init_step_complete"))

            return result

        except Exception as e:
            step_label = I18n.get(f"init_step_{current_step}") if current_step > 0 else "Initialization"
            logger.error(
                "[DataProcessor] Init | ❌ System init unexpectedly failed at %s: %s",
                step_label,
                safe_error(e),
                exc_info=True,
            )
            raise  # Re-raise so UI can catch and display
        finally:
            # D2-08：归还宿主原有 cancel_event。仅当本轮仍是注入者时还原，
            # 避免并发轮次互相覆盖（后一轮已注入自己的事件时不得被前一轮覆盖）。
            if self.context.cancel_event is run_cancel_event:
                self.context.cancel_event = previous_cancel_event

    # ... get_stock_history, get_strategy_data ...
    async def get_stock_history(self, ts_code, days=365, end_date=None):
        try:
            if end_date is None:
                latest_closed_trade_date = await self.trade_calendar.get_latest_trade_date()
                if isinstance(latest_closed_trade_date, datetime.datetime):
                    end = latest_closed_trade_date.date()
                elif isinstance(latest_closed_trade_date, datetime.date):
                    end = latest_closed_trade_date
                elif latest_closed_trade_date:
                    end = parse_date(str(latest_closed_trade_date))
                else:
                    end = get_now().date()
                    logger.warning(
                        "[DataProcessor] get_stock_history | All calendar sources unavailable, using %s.",
                        end,
                    )
            else:
                if hasattr(end_date, "year"):
                    end = end_date if isinstance(end_date, datetime.date) else end_date.date()
                else:
                    end = parse_date(str(end_date))
        except Exception as e:
            logger.warning("[DataProcessor] get_stock_history fallback to natural date: %s", safe_error(e))
            end = get_now().date()

        # 2.0 multiplier ensures we fetch enough natural days to cover `days` number of trade days
        rough_start = end - datetime.timedelta(days=int(days * 2.0))
        all_dates = await self.trade_calendar.get_trade_dates(start_date=rough_start, end_date=end)
        start = all_dates[-days] if len(all_dates) >= days else (all_dates[0] if all_dates else rough_start)
        return await self.cache.quote_dao.get_daily_quotes(
            ts_code=ts_code,
            start_date=start,
            end_date=end,
        )

    async def get_strategy_data(self, trade_date=None, *, exclude_st: bool = True):
        return await self.prepare_screening_context(trade_date=trade_date, exclude_st=exclude_st)

    @staticmethod
    def _normalize_context_trade_date(value):
        """Normalize trade_date values used in screening context to YYYYMMDD strings."""
        if value is None or pd.isna(value):
            return None
        return to_yyyymmdd_str(value)

    @classmethod
    def _resolve_screening_trade_date(cls, explicit_trade_date, screening_data: pd.DataFrame):
        """Ensure context trade_date is present and consistent with screening data."""
        resolved_trade_date = cls._normalize_context_trade_date(explicit_trade_date)
        df_trade_date = None

        if screening_data is not None and not screening_data.empty and "trade_date" in screening_data.columns:
            unique_dates = {
                cls._normalize_context_trade_date(v) for v in screening_data["trade_date"].dropna().unique().tolist()
            }
            unique_dates.discard(None)
            if len(unique_dates) > 1:
                raise RuntimeError(
                    "Screening data contains multiple trade_date values; context cannot be built safely",
                )
            if unique_dates:
                df_trade_date = next(iter(unique_dates))

        if resolved_trade_date is None:
            resolved_trade_date = df_trade_date
        elif df_trade_date is not None and resolved_trade_date != df_trade_date:
            raise RuntimeError(
                f"Screening context trade_date mismatch: cache={resolved_trade_date} data={df_trade_date}",
            )

        if resolved_trade_date is None:
            raise RuntimeError("No analysis trade_date available for screening context")

        return resolved_trade_date

    @log_async_operation(
        operation_name="prepare_screening_context",
        threshold_ms=PerfThreshold.DB_BULK_IO,
    )
    async def prepare_screening_context(self, trade_date=None, *, exclude_st: bool = True):
        """Prepare context for screening execution.

        ``exclude_st``（默认 True）：在 is_tradable 行过滤之后、screening_data 定稿前，
        依据 SQL 派生列 is_st（as-of 名称含 ST/*ST）剔除风险警示股。is_st 为三态：name-history
        无 as-of 覆盖行时为 NULL（未知，D12-002）。**快照回填仅限实盘**：``trade_date is None``
        即本方法唯一实盘入口（get_strategy_data 由 VM / nightly 无参调用），决策日=最新收盘日/
        当前快照，当期名称即 as-of 名称（无前视），故用 is_st_current_snapshot 补齐 NULL；
        显式传 ``trade_date`` 表示调用方指定历史 as-of（回放/回溯），严禁用当前快照冒充，
        NULL 保持未知并告警（R21/R24）。回填在派生 screening_data **之前**完成，使
        ``screening_data`` 与 ``fundamental_screening_data`` 共享同一口径——后者经
        ``requires_fundamental_coverage`` 守卫被 4 个基本面策略消费，并由策略层
        ``PolarsBaseStrategy._apply_exclude_st`` 排除（DS-04 单独处理）。ST 排除为何须在数据层
        行过滤而非 SQL WHERE：get_screening_data / get_fundamental_screening_data 透传方法
        保持签名与行为不变（回测 data_provider 直接调用它们，必须拿到含 ST 的完整数据），
        排除仅作用于选股上下文。

        退市整理期排除（review09-24-dim01-major01，无条件生效）：在 ST 过滤之后，依据 SQL
        派生列 is_delisting（as-of 名称含「退」或 delist_date 落在 as-of 后 N 天窗口内）剔除
        退市整理期股票。与 ST 同理须在数据层行过滤而非 SQL WHERE——DAO 透传方法须保留完整
        数据供回测消费，排除仅作用于选股上下文（可推荐性）。为何不回写 stock_alive_condition：
        该函数判定的是「数据可见性」（退市整理期内确有行情，可见），本过滤判定的是
        「是否适合推荐」（可推荐），两者语义必须分离，混用会让回测丢失真实存在的行情。
        fundamental_screening_data 同样不受该过滤影响（与 ST 保持一致）。
        """

        if self._quality_tier is None:
            await self._assign_basic_tier()

        quality_tier = self._quality_tier
        if quality_tier is not None and quality_tier <= 1:
            try:
                await self.check_data_health()
            except Exception as e:
                logger.warning(
                    "[DataProcessor] Deep health check during screening prep failed, keeping fast-path tier=%s: %s",
                    quality_tier,
                    safe_error(e),
                )

        context = {}
        diagnostics = {
            "quality_tier": self._quality_tier,
            "trade_date": None,
            "base_complete": False,
            "strategy_ready": False,
            "table_status": {},
        }

        context_trade_date = trade_date
        if context_trade_date is None:
            latest_closed_trade_date = await self.trade_calendar.get_latest_trade_date()
            context_trade_date = self._normalize_context_trade_date(latest_closed_trade_date)
            if context_trade_date is None:
                cache_date = await self.cache.quote_dao.get_latest_trade_date()
                if cache_date is not None:
                    context_trade_date = self._normalize_context_trade_date(cache_date)
        # DS-05: screening_data ⊂ fundamental_screening_data（同模板唯差 close 条件），
        # 单查全集并在内存派生 screening，消除两遍几乎相同的全市场 JOIN。
        # SQL 层 q.close IS NOT NULL 与 pandas close.notna() 判定等价，派生严格等价。
        # 查询用 context_trade_date（与下方 resolve 一致；mismatch 时 resolve 负责抛错）。
        fundamental_data = await self.get_fundamental_screening_data(context_trade_date)

        # D3-03: ST 快照回填（仅实盘）。实盘入口不传 trade_date（决策日=最新收盘日/当前快照），
        # 当前名称即 as-of 名称（无前视）；显式 trade_date 属调用方指定的历史 as-of，
        # 不得用当前快照冒充（R24）。回填必须在派生 screening_data 之前，
        # 使 screening_data 与 fundamental_screening_data 共享同一口径——基本面策略经
        # _apply_exclude_st 消费后者，此前未回填导致全 NULL 时跳过排除、部分 NULL 时未知
        # 行被当作非 ST 放行（R21）。astype("boolean") 统一为可空布尔：polars 侧得到
        # Boolean（NULL 仍为未知），避免全 NULL object 列被推断为 String 而整体跳过排除。
        is_snapshot_as_of = trade_date is None
        diagnostics["is_snapshot_as_of"] = is_snapshot_as_of
        if fundamental_data is not None and not fundamental_data.empty and "is_st" in fundamental_data.columns:
            if is_snapshot_as_of and "is_st_current_snapshot" in fundamental_data.columns:
                fill_count = int(
                    (fundamental_data["is_st"].isna() & fundamental_data["is_st_current_snapshot"].notna()).sum()
                )
                fundamental_data = fundamental_data.assign(
                    is_st=fundamental_data["is_st"]
                    .where(fundamental_data["is_st"].notna(), fundamental_data["is_st_current_snapshot"])
                    .astype("boolean")
                )
                if fill_count > 0:
                    diagnostics["st_snapshot_backfilled"] = fill_count
            st_unknown_rows = int(fundamental_data["is_st"].isna().sum())
            diagnostics["st_unknown_rows"] = st_unknown_rows
            if st_unknown_rows > 0:
                if is_snapshot_as_of:
                    logger.warning(
                        "[DataProcessor] ST status unknown for %d fundamental rows after current-snapshot "
                        "backfill on live as_of=%s; these rows will NOT be excluded (R21)",
                        st_unknown_rows,
                        context_trade_date,
                    )
                else:
                    logger.warning(
                        "[DataProcessor] ST status unknown for %d fundamental rows on historical as_of=%s; "
                        "current snapshot is NOT used to backfill, NULL kept as unknown (R21/R24)",
                        st_unknown_rows,
                        context_trade_date,
                    )

        if fundamental_data is not None and not fundamental_data.empty and "close" in fundamental_data.columns:
            screening_data = fundamental_data[fundamental_data["close"].notna()].copy()
        else:
            screening_data = fundamental_data
        resolved_trade_date = self._resolve_screening_trade_date(context_trade_date, screening_data)

        if screening_data is not None and not screening_data.empty and "is_tradable" in screening_data.columns:
            suspended_count = int((~screening_data["is_tradable"]).sum())
            screening_data = screening_data[screening_data["is_tradable"]].copy()
            if suspended_count > 0:
                diagnostics["suspended_filtered"] = suspended_count
        elif screening_data is not None and not screening_data.empty and "is_tradable" not in screening_data.columns:
            logger.warning(
                "[DataProcessor] is_tradable column missing from screening_data; suspended stocks will NOT be filtered"
            )

        # DS-02: ST 风险警示股排除（数据层行过滤，默认开启）。is_st 为 SQL 派生列
        # （三态：as-of 名称 UPPER LIKE '%ST%'；name-history 缺覆盖行为 NULL 未知，D12-002）。
        # 快照回填已在派生 screening_data 之前完成（仅实盘），此处直接消费 is_st：
        # NULL 未知不剔除（fillna(False) 仅用于布尔化，并已由上方 st_unknown_rows 告警）。
        # 无该列（结构缺失/空表）时跳过并告警，保底回退不剔除。
        if exclude_st and screening_data is not None and not screening_data.empty and "is_st" in screening_data.columns:
            st_flags = screening_data["is_st"].fillna(False).astype(bool)
            st_count = int(st_flags.sum())
            if st_count > 0:
                screening_data = screening_data[~st_flags].copy()
                diagnostics["st_excluded"] = st_count
        elif (
            exclude_st
            and screening_data is not None
            and not screening_data.empty
            and "is_st" not in screening_data.columns
        ):
            logger.warning(
                "[DataProcessor] is_st column missing from screening_data; risk-warning stocks will NOT be excluded"
            )

        # review09-24-dim01-major01: 退市整理期排除（数据层行过滤，无条件生效）。is_delisting
        # 为 SQL 派生列（as-of 名称含「退」或 delist_date 落在 as-of 后 N 天窗口内）；无该列
        # （结构缺失/空表）时跳过并告警，保底回退不剔除（R21：不得把「未知」当作「未退市」掩埋）。
        if screening_data is not None and not screening_data.empty and "is_delisting" in screening_data.columns:
            delisting_count = int(screening_data["is_delisting"].sum())
            if delisting_count > 0:
                screening_data = screening_data[~screening_data["is_delisting"]].copy()
                diagnostics["delisting_excluded"] = delisting_count
        elif screening_data is not None and not screening_data.empty and "is_delisting" not in screening_data.columns:
            logger.warning(
                "[DataProcessor] is_delisting column missing from screening_data; "
                "delisting-period stocks will NOT be excluded"
            )

        context["screening_data"] = screening_data
        context["trade_date"] = resolved_trade_date
        # D3-07（R24）：显式历史 as-of 标记。不传 trade_date 是实盘唯一入口（决策日=最新
        # 收盘日/当前快照）；显式传参即调用方指定历史 as-of，AI 上下文须据此禁用当前快照
        # 维度（如 stock_concepts）并收紧学习样本成熟性判定。
        context["is_historical_as_of"] = not is_snapshot_as_of
        diagnostics["trade_date"] = resolved_trade_date

        base_complete = screening_data is not None and not screening_data.empty
        diagnostics["base_complete"] = base_complete

        # DS-05: fundamental_data 已在 prepare 开头随单查询获取（供 screening 派生），
        # 此处直接消费；is_tradable 过滤与 ST 纳入语义不变（fundamental 不受 exclude_st 影响，DS-02 docstring）。
        if fundamental_data is not None and not fundamental_data.empty:
            if "is_tradable" in fundamental_data.columns:
                fundamental_data = fundamental_data[fundamental_data["is_tradable"]].copy()
            context["fundamental_screening_data"] = fundamental_data
            diagnostics["table_status"]["fundamental_screening_data"] = {
                "ready": not fundamental_data.empty,
                "rows": len(fundamental_data),
            }
        else:
            diagnostics["table_status"]["fundamental_screening_data"] = {"ready": False, "rows": 0}

        diagnostics["table_status"]["screening_data"] = {
            "ready": base_complete,
            "rows": len(screening_data) if screening_data is not None else 0,
        }

        auxiliary_tables = {
            "northbound_data": self.cache.quote_dao.get_northbound,
            "northbound_flow_data": self.cache.market_dao.get_moneyflow_hsgt,
            "moneyflow_data": self.cache.quote_dao.get_moneyflow,
            "top_list": self.cache.quote_dao.get_top_list,
            "block_trade": self.cache.quote_dao.get_block_trade,
        }

        all_aux_ready = True
        for key, fetch_func in auxiliary_tables.items():
            data = await fetch_func(trade_date=resolved_trade_date)
            if data is not None:
                context[key] = data
                is_empty = hasattr(data, "empty") and data.empty
                diagnostics["table_status"][key] = {"ready": True, "rows": len(data) if not is_empty else 0}
            else:
                diagnostics["table_status"][key] = {"ready": False, "rows": 0}
                all_aux_ready = False

        diagnostics["strategy_ready"] = base_complete and all_aux_ready
        context["_diagnostics"] = diagnostics

        return context
