import typing

"""
Historical Sync Strategy.
Handles daily market snapshots, historical backfill, and retry logic.
"""

import asyncio
import datetime
import inspect
import logging
import threading
from collections import deque

import pandas as pd

from data.constants import (
    CRITICAL_EMPTY_TABLES,
    SYNC_RESULT_EMPTY,
    SYNC_RESULT_FETCH_FAILED,
    SYNC_RESULT_HAS_DATA,
    SYNC_RESULT_SAVE_FAILED,
    SYNC_RESULT_SKIPPED_PERMISSION,
    WATERMARK_KEY_PREFIXES,
    indices_to_sync,
)
from data.sync.base import ISyncStrategy, SyncResult, SyncStatus, _get_seasonal_adjustments, safe_error
from data.persistence.daos.base_dao import EngineDisposedError
from data.persistence.app_state_service import get_app_state, set_app_state_max
from data.external.tushare_client import TushareAPIPermissionError, TushareClient
from core.i18n import Message
from utils.async_utils import gather_return_exceptions_propagating_cancel
from utils.config_handler import ConfigHandler
from utils.error_classifier import classify_severity, log_classified
from utils.loop_local import get_loop_local
from utils.log_decorators import PerfThreshold, log_async_operation
from utils.time_utils import get_now, to_date

logger = logging.getLogger(__name__)

_CALENDAR_DAY_MULTIPLIER = 365 / 250
_CALENDAR_DAY_BUFFER = 30

# D1-1：断点续传"已完成日期"判定仅使用被 date_col_map 支持且每交易日必有的 DENSE 表。
# 其余表（稀疏事件表 / 官方停止披露表 / 无权限表）不参与完成度判定，但仍正常同步。
_DENSE_TABLES = frozenset({"daily_quotes", "daily_indicators"})

# "已尝试水位"存储键前缀（D1-1）：key 形如 sync_attempted_upto:<table>，value 为 YYYYMMDD。
# MAJOR-03 后仅作 SYNC-04 遥测（稀疏表水位缺失告警），不再参与质量豁免——豁免改由
# sync_empty_days 按 (表, 日) 精确登记驱动。前缀为 R22 水位键白名单（D3-m1），
# 单一真相源在 data/constants.py。
_WATERMARK_KEY_PREFIX = WATERMARK_KEY_PREFIXES[0]

# UIR-F14-001：单日快照「完整性」判定的结果状态分类（SyncResult.is_complete 的数据源）。
# 关键表（quotes/basic）在每个交易日必有数据且有权限，故 EMPTY（fetch 成功但无数据）、
# SKIPPED_PERMISSION（无权限，等效于无数据）与取数/落库失败一律视为「本日不可就绪」——
# 否则会让空数据或权限被拒的交易日被判为完整，调度器据此推进水位并放行夜间预测
# （R21：已知不可信不得伪装为完整成功）。
_CRITICAL_NOT_READY_STATUSES = (
    SYNC_RESULT_FETCH_FAILED,
    SYNC_RESULT_SAVE_FAILED,
    SYNC_RESULT_EMPTY,
    SYNC_RESULT_SKIPPED_PERMISSION,
)
# 可选表（稀疏事件表）只把真实取数/落库失败记为失败：其「合法空日」由 sync_empty_days
# 按 (表, 日) 登记，不得误判为不完整；权限不可用仅降级到 sync_status=skipped_permission。
_OPTIONAL_FAILED_STATUSES = (SYNC_RESULT_FETCH_FAILED, SYNC_RESULT_SAVE_FAILED)


class _FailureWindow:
    """并发友好的滑动窗口失败率熔断判据（D1-3）。

    替代 ``consecutive_failures`` 整型计数：并发任务交错时"连续失败"概念失真
    （成功会清零计数掩盖真实失败密度，极端场景 9 败 1 成导致熔断永不触发）。
    改为统计最近 ``size`` 次同步结果的失败率，样本未满窗口时不熔断以避免
    启动期误判。同步循环运行在单一事件循环线程上，``deque.append`` 无需加锁；
    若未来改为跨线程须经 ``ThreadPoolManager`` 提交并配 ``threading.Lock``。
    """

    def __init__(self, size: int, threshold: float = 0.8) -> None:
        self._size = size
        self._recent: deque[bool] = deque(maxlen=size)
        self._threshold = threshold

    def record(self, ok: bool) -> None:
        self._recent.append(ok)

    @property
    def should_trip(self) -> bool:
        if len(self._recent) < self._size:
            return False
        fails = sum(1 for r in self._recent if not r)
        return fails / len(self._recent) >= self._threshold

    @property
    def failure_rate_pct(self) -> float:
        if not self._recent:
            return 0.0
        fails = sum(1 for r in self._recent if not r)
        return round(fails / len(self._recent) * 100, 1)


class HistoricalSyncStrategy(ISyncStrategy):
    """
    Strategy for syncing historical market data (Quotes, Indicators, MoneyFlow, etc.)
    """

    SYNCED_TABLES: typing.ClassVar[list] = [
        "daily_quotes",
        "daily_indicators",
        "moneyflow_daily",
        "limit_list",
        "suspend_d",
        "margin_daily",
        "northbound_holding",
        "moneyflow_hsgt",
        "top_list",
        "top_inst",
        "block_trade",
        "index_daily",
        "index_dailybasic",
        "stk_limit",
    ]

    CORE_RESUME_TABLES = SYNCED_TABLES

    def __init__(self, context: typing.Any):
        super().__init__(context)
        self._tasks_lock = threading.Lock()
        self._active_tasks = set()
        # UIR-F14-006: 执行轮次计数。取消信号只对发起它的那一轮有效，故仅当无并发
        # 旧轮次（本实例是新一轮唯一执行者）时才复位上一轮遗留的取消状态。
        self._run_state_lock = threading.Lock()
        self._active_runs = 0

    @property
    def _shutdown_event(self):
        """Get or create shutdown event dynamically per event loop."""

        def _factory():
            return asyncio.Event()

        return get_loop_local("hist_shutdown_evt", _factory)

    def cancel(self):
        """Signal cancellation."""
        super().cancel()
        try:
            self._shutdown_event.set()
        except RuntimeError:
            logger.debug("[HistoricalSync] Shutdown event unavailable (no event loop).")
        logger.debug("[HistoricalSync] Stop | Cancellation signal received.")
        with self._tasks_lock:
            for task in self._active_tasks:
                if not task.done():
                    task.cancel()

    def _begin_execution_round(self) -> bool:
        """登记一次执行轮次；返回 True 表示此前无并发轮次（本实例属新一轮）。

        UIR-F14-006：`_cancelled` 是实例级标志（`DataProcessor.request_cancel` 对所有策略
        置位），若不区分轮次，取消后同会话再次初始化会被旧标志立即判定 cancelled，首批
        行情不再补抓。以轮次计数判定归属：只有上一轮已退出时才允许复位，旧轮仍在运行时
        不得清除其取消意图（避免「粗暴清除其他仍运行任务的取消信号」）。
        """
        with self._run_state_lock:
            is_new_round = self._active_runs == 0
            self._active_runs += 1
            return is_new_round

    def _end_execution_round(self) -> None:
        with self._run_state_lock:
            self._active_runs = max(0, self._active_runs - 1)

    def _is_execution_active(self) -> bool:
        """当前是否有活动的历史同步 run 轮次（独立单日同步不登记轮次）。"""
        with self._run_state_lock:
            return self._active_runs > 0

    @staticmethod
    def _completed_dates(cached_dates_per_table: dict[str, set]) -> set:
        """已完成日期 = 全部 DENSE 表都有数据的日期，SPARSE 表不参与判定（D1-1）。

        语义边界（如实描述）：
        - 无任何 DENSE 表可判定时（cached_dates 为空或被能力探测全部过滤），返回空集触发全量重扫；
        - 若仅部分 DENSE 表 key 存在（如 daily_quotes 被能力过滤而 daily_indicators 仍在），
          用剩余存在的 DENSE 表交集判定——此时返回的可能非空，不属于"全量重扫"，
          而是"用可用 DENSE 表判定"。核心价格源 daily_quotes 缺失属异常账户，
          由 capability 探测与 quality 兜底共同暴露。
        """
        dense = [d for t, d in cached_dates_per_table.items() if t in _DENSE_TABLES]
        if not dense:
            return set()
        return set.intersection(*dense)

    @log_async_operation(threshold_ms=PerfThreshold.DB_SINGLE_QUERY)
    async def _get_effective_trade_date(self) -> datetime.date:
        """Prefer the latest closed trade date for default sync operations.

        review03-C14: 委托共享回退链（交易日历服务 → 已同步行情最大日期 → 显式抛错），
        不再回退到本地日历日（避免时区/非交易日导致的错误同步窗口）。
        """
        from data.domain_services.trade_calendar_service import get_effective_trade_date

        return await get_effective_trade_date(getattr(self.context, "processor", None))

    @log_async_operation(
        operation_name="HistoricalSyncStrategy.run",
        threshold_ms=PerfThreshold.DB_BULK_IO,
    )
    async def _run_impl(
        self,
        days: int = 250,
        progress_callback: typing.Callable | None = None,
        **kwargs: typing.Any,
    ) -> SyncResult:
        """
        Main entry point for historical sync.
        Note: Cancellation is handled via cancel() method called by DataProcessor.request_cancel()
        """
        is_new_round = self._begin_execution_round()
        try:
            if is_new_round:
                # UIR-F14-006：上一轮已退出，上一轮收到的取消信号随之失效；复位避免
                # 取消后同会话再次初始化被旧 `_cancelled` 直接判定 cancelled。
                # 旧轮仍在运行时（is_new_round=False）不复位，保留其仍生效的取消意图。
                self._cancelled = False
                self._shutdown_event.clear()
            return await self._run_round(days, progress_callback)
        finally:
            self._end_execution_round()

    async def _run_round(
        self,
        days: int,
        progress_callback: typing.Callable | None,
    ) -> SyncResult:
        """执行单轮历史同步并汇聚质量报告；取消/失败终态由本轮结果承载（R2 不吞取消）。"""
        result = SyncResult()

        try:
            await self._run_historical_sync(days, progress_callback, result)

            if result.status in ["success", "partial"]:
                try:
                    # D1-6：用本次实际触及日期范围代替按 days 推算的全区间聚合。
                    # 断点续传已跳过多数已完成/高质日期，全区间重算成本随历史长度线性增长；
                    # 本次无候选（全部被续传跳过）时跳过 report 聚合。
                    if result.touched_start is not None and result.touched_end is not None:
                        effective_report_tables = TushareClient().get_effective_synced_tables(self.CORE_RESUME_TABLES)
                        quality_results = await self.context.cache.get_bulk_sync_quality_scores(
                            start_date=result.touched_start,
                            end_date=result.touched_end,
                            tables=list(effective_report_tables),
                        )
                        for date, quality in quality_results.items():
                            result.quality_scores[date] = quality.get("score", 0)
                            result.expected_bases[date] = quality.get("expected_base", 0)
                            if quality.get("issues"):
                                result.warnings.extend([f"{date}: {issue}" for issue in quality["issues"][:2]])

                            tables_info = quality.get("tables", {})
                            for table, info in tables_info.items():
                                if table not in result.table_stats:
                                    result.table_stats[table] = {"count": 0}
                                result.table_stats[table]["count"] += info.get("count", 0)

                except EngineDisposedError:
                    raise
                except Exception as qe:
                    severity = classify_severity(qe, context="general")
                    log_classified(
                        logger,
                        qe,
                        "general",
                        "[HistoricalSync] Report | Failed to collect quality scores (%s): %s",
                        exc_info=True,
                    )
                    if severity == "system":
                        raise

        except asyncio.CancelledError:
            result.status = "cancelled"
            raise
        except EngineDisposedError:
            logger.warning("[HistoricalSync] Run | Engine disposed, stopping sync.")
            result.status = "failed"
            result.errors.append("Engine disposed during sync")
            raise
        except Exception as e:
            severity = classify_severity(e, context="general")
            error_info = log_classified(
                logger,
                e,
                "general",
                "[HistoricalSync] Run | failed (%s): %s",
                exc_info=True,
            )
            if severity == "system":
                raise
            result.status = "failed"
            result.errors.append(error_info["message_key"])

        if self._cancelled and result.status not in ("failed", "cancelled"):
            result.status = "cancelled"

        return result

    @log_async_operation(threshold_ms=PerfThreshold.DB_BULK_IO)
    async def _run_historical_sync(
        self,
        days: typing.Any,
        progress_callback: typing.Callable | None,
        result: SyncResult,
    ):
        """
        Sync historical data for the last N trading days.
        `days` is interpreted as trading days (250 ≈ 1 year).
        We convert to calendar days using a ~1.46x multiplier (365/250)
        to ensure the date range covers enough trading days.
        """
        # Reset any loop-local cancellation state so direct calls remain reusable.
        # UIR-F14-006：仅在无活动轮次（直接调用本方法、未经 run 包装）时复位；经 run
        # 驱动时轮次边界已按归属判定复位，此处不得清除并发旧轮次仍生效的取消信号。
        if not self._is_execution_active():
            self._cancelled = False
            self._shutdown_event.clear()

        end_date = await self._get_effective_trade_date()
        calendar_days = int(days * _CALENDAR_DAY_MULTIPLIER) + _CALENDAR_DAY_BUFFER
        start_date = end_date - datetime.timedelta(days=calendar_days)

        try:
            trade_date_objs = await self.context.processor.trade_calendar.get_trade_dates(  # type: ignore[union-attr]
                start_date, end_date
            )
            trade_dates = list(reversed(trade_date_objs))
        except EngineDisposedError:
            raise
        except Exception as e:
            severity = classify_severity(e, context="general")
            log_classified(
                logger,
                e,
                "general",
                "[HistoricalSync] Calendar | ⚠️ Trade calendar retrieval failed (%s): %s",
                exc_info=True,
            )
            if severity == "system":
                raise
            trade_dates = []

        if not trade_dates:
            result.status = "failed"
            result.errors.append("No trade dates found")
            return

        if len(trade_dates) < days:
            logger.warning(
                "[HistoricalSync] Calendar | ⚠️ Only %s trade dates returned, "
                "fewer than the requested %s trading days. Sync range may be insufficient.",
                len(trade_dates),
                days,
            )

        # Breakpoint Resume (Check Cache for all Critical tables)
        # All tables that are synced in sync_daily_market_snapshot
        # Enhanced: Quality Score Verification (Phase 2.4)
        # D1-8: 进度分母用过滤前交易日总数；跳过日期列表供进度回调逐条上报。
        # 置于 resume try 之前，异常回退时也保持可用（无跳过时与原分母一致）。
        original_count = len(trade_dates)
        skipped_dates: list = []
        try:
            sync_integrity_config = ConfigHandler.get_sync_integrity_config()
            QUALITY_THRESHOLD = sync_integrity_config.get("quality_threshold", 80)
        except EngineDisposedError:
            raise
        except Exception as e:
            severity = classify_severity(e, context="general")
            log_classified(
                logger,
                e,
                "general",
                "[HistoricalSync] Config | ⚠️ Failed to load integrity config, using defaults (%s): %s",
                exc_info=True,
            )
            if severity == "system":
                raise
            QUALITY_THRESHOLD = 80

        effective_synced_tables = TushareClient().get_effective_synced_tables(self.SYNCED_TABLES)
        effective_resume_tables = effective_synced_tables

        try:
            cached_dates_per_table = {}
            # MINOR-01：完成度判定只消费 DENSE 表（_completed_dates 仅取 _DENSE_TABLES 交集），
            # 非 dense 表的缓存日期查询结果从未被使用。仅对 dense 表发起查询，避免全表 N+1。
            for table in effective_synced_tables:
                if table not in _DENSE_TABLES:
                    continue
                cached_dates_per_table[table] = await self.context.cache.get_cached_dates_for_table(table)

            existing = self._completed_dates(cached_dates_per_table)

            def normalize_date(d):
                if isinstance(d, datetime.date):
                    return d.strftime("%Y%m%d")
                return str(d)

            def to_date_key(d):
                if isinstance(d, datetime.date):
                    return d
                if isinstance(d, str):
                    try:
                        return datetime.datetime.strptime(d, "%Y%m%d").date()  # noqa: DTZ007  YYYYMMDD 业务日期字符串无时区语义
                    except ValueError:
                        return d
                return d

            existing_str = {normalize_date(d) for d in existing}
            trade_dates_str = {normalize_date(d) for d in trade_dates}
            existing_in_range = existing_str & trade_dates_str

            dates_to_verify = sorted([d for d in trade_dates if normalize_date(d) in existing_in_range])
            low_quality_dates = []

            if dates_to_verify:
                try:
                    # SYNC-04：读取各稀疏表"已尝试水位"（MAJOR-03 后为纯遥测，不再参与质量豁免），
                    # 收集缺失读数并告警——读循环仅在 dates_to_verify 非空（缓存数据已存在，
                    # 非首次运行）时执行，全部缺失即属异常（水位从未建立或 app_state 读取异常）。
                    # 质量豁免改由 sync_empty_days 按 (表, 日) 精确登记驱动，见 get_bulk_sync_quality_scores。
                    resume_sparse = [t for t in effective_resume_tables if t not in _DENSE_TABLES]
                    missing_watermark_tables: list[str] = []
                    for table in resume_sparse:
                        wm = await get_app_state(
                            self.context.cache.engine,
                            f"{_WATERMARK_KEY_PREFIX}:{table}",
                        )
                        if not wm:
                            missing_watermark_tables.append(table)

                    if resume_sparse and len(missing_watermark_tables) == len(resume_sparse):
                        logger.warning(
                            "[HistoricalSync] Resume | 全部稀疏表水位线缺失，本次将按全量重扫处理。"
                            "若非首次同步，可能是水位从未建立或 app_state 不可读，请核对质量评分走势。"
                        )
                        if result is not None:
                            result.warnings.append("watermark_all_missing")
                    elif missing_watermark_tables:
                        logger.warning(
                            "[HistoricalSync] Resume | 部分稀疏表水位线缺失（%s）：%s，这些表本次按全量重扫处理。",
                            len(missing_watermark_tables),
                            ", ".join(sorted(missing_watermark_tables)),
                        )

                    quality_results = await self.context.cache.get_bulk_sync_quality_scores(
                        start_date=dates_to_verify[0],
                        end_date=dates_to_verify[-1],
                        tables=list(effective_resume_tables),
                    )

                    for date in dates_to_verify:
                        date_key = to_date_key(date)
                        quality = quality_results.get(date_key)
                        if quality is None:
                            low_quality_dates.append(date)
                            logger.debug(
                                "[HistoricalSync] QualityCheck | %s missing quality result, mark for re-sync", date
                            )
                            continue

                        if quality.get("score", 0) < QUALITY_THRESHOLD:
                            low_quality_dates.append(date)
                            issues_str = ", ".join(quality.get("issues", [])[:3])
                            logger.debug(
                                "[HistoricalSync] QualityCheck | %s score=%s < %s, expected_base=%s, issues: [%s]",
                                date,
                                quality.get("score"),
                                QUALITY_THRESHOLD,
                                quality.get("expected_base"),
                                issues_str,
                            )

                    if low_quality_dates:
                        logger.info(
                            "[HistoricalSync] QualityCheck | Found %s low-quality dates, will re-sync",
                            len(low_quality_dates),
                        )
                        for d in low_quality_dates:
                            existing.discard(d)
                            existing_str.discard(normalize_date(d))
                except EngineDisposedError:
                    raise
                except Exception as qe:
                    severity = classify_severity(qe, context="general")
                    log_classified(
                        logger,
                        qe,
                        "general",
                        "[HistoricalSync] QualityCheck | Failed (%s): %s",
                        exc_info=True,
                    )
                    if severity == "system":
                        raise
                    # D03-07（R21）：校验结论未知时不得据此跳过缓存日，改按未校验重扫。
                    self._mark_quality_unverified(existing, existing_str, len(dates_to_verify), result)

            original_count = len(trade_dates)
            # D1-8: 收集被跳过的缓存日期列表，供进度上报逐条回调（skip 段）。
            skipped_dates = [d for d in trade_dates if normalize_date(d) in existing_str]
            trade_dates = [d for d in trade_dates if normalize_date(d) not in existing_str]
            skipped = len(skipped_dates)
            result.skipped += skipped

            # D1-6：断点续传筛选后的候选日期即"本次实际触及日期"。取其 min/max 作为 report
            # 聚合区间，替代 _run_impl 中按 days 推算的全区间重算。筛选后无需再排序（取极值即可），
            # 但候选可能不连续，中间非触及日期由 get_bulk_sync_quality_scores 返回低分而非抛错。
            if trade_dates:
                result.touched_start = min(trade_dates)
                result.touched_end = max(trade_dates)

            if skipped > 0:
                logger.debug(
                    "[HistoricalSync] Resume | Skipped %s high-quality dates (threshold=%s).",
                    skipped,
                    QUALITY_THRESHOLD,
                )
        except EngineDisposedError:
            raise
        except Exception as e:
            severity = classify_severity(e, context="general")
            log_classified(
                logger,
                e,
                "general",
                "[HistoricalSync] Resume | ⚠️ Cache check failed (%s): %s",
                exc_info=True,
            )
            if severity == "system":
                raise

        total_days = len(trade_dates)
        # D1-8: 进度分母用过滤前交易日总数；被跳过的缓存日也推进进度，避免增量同步时
        # （多数日期已缓存）进度条停滞。批次成功段以 progress_base 为基准继续，单调递增且不超 100%。
        progress_total = original_count
        progress_base = 0
        for _sd in skipped_dates:
            progress_base += 1
            if progress_callback:
                progress_callback(
                    progress_base,
                    progress_total,
                    Message("sync_skip_cached", {"date": to_date(_sd).strftime("%Y%m%d")}),
                )
        # D1-7：seasonal 通过 concurrency_factor 降载；delay_multiplier 服务串行披露同步
        # （financial.py），此处丢弃 —— historical 并发批同步频率由令牌桶限速管理，
        # 不再拉长请求间隔，避免与限速叠加导致过慢。
        concurrency_factor, _ = _get_seasonal_adjustments()
        concurrency = max(1, ConfigHandler.get_sync_max_concurrent_heavy() // concurrency_factor)
        semaphore = asyncio.Semaphore(max(1, concurrency))

        failed_dates = []
        failure_window_size = min(50, max(3, int(total_days * 0.2) if total_days > 0 else 3))
        failure_window = _FailureWindow(size=failure_window_size)
        retry_round = 0
        abort_sync = False
        processed_count = 0
        BATCH_SIZE = ConfigHandler.get_sync_batch_size()
        counter_lock = get_loop_local("hist_counter_lock", asyncio.Lock)
        # SYNC-02：批处理驱动的稀疏表水位聚合桶（纯遥测，MAJOR-03 后仅供 SYNC-04 告警）。
        # 各日成功 fetch 的表合并进此处（取 max），批次边界统一 flush，避免每天每表一次独立事务。
        # 用 set_app_state_max 单调写，后续批次更旧日期不会回退已落高水位。
        pending_watermarks: dict[str, datetime.date] = {}
        # MAJOR-03：批处理驱动的"已核实合法为空"聚合桶（表名 -> 交易日集合）。
        # 批次边界统一经 sync_dao.mark_empty_days 批量落库，避免每天每表一次独立 upsert。
        pending_empty_days: dict[str, set[datetime.date]] = {}
        # D03-07：每个单日同步使用独立临时 SyncResult，成功日立即聚合、失败日保留最后一次尝试，
        # 批尾统一聚合后才判定终态。复用共享 result 会让主批次写入的 failed_critical_tables /
        # status 永久残留：Smart Retry 成功后无法撤销，批尾据此把已恢复的批次误降级为 partial（R21）。
        day_results: dict[datetime.date, SyncResult] = {}

        async def sync_one_day(date: datetime.date | str):
            nonlocal abort_sync, processed_count
            if self._shutdown_event.is_set() or abort_sync:
                return

            date_obj = to_date(date)

            async with semaphore:
                async with counter_lock:
                    if self._shutdown_event.is_set() or abort_sync:
                        return
                    # D1-3: 滑动窗口失败率熔断，取代并发语义失真的连续失败计数。
                    if failure_window.should_trip:
                        abort_sync = True
                        result.status = "failed"
                        result.errors.append(
                            f"Circuit breaker triggered: failure_rate {failure_window.failure_rate_pct}% "
                            f"in last {failure_window_size} attempts",
                        )
                        logger.error(
                            "[HistoricalSync] CircuitBreaker | ❌ Abort: failure_rate=%s%% in last %s attempts",
                            failure_window.failure_rate_pct,
                            failure_window_size,
                        )
                        return

                day_result = SyncResult()
                try:
                    # P0-1: 检查返回值，False 表示取消信号触发，部分写入不应计为成功
                    success = await self.sync_daily_market_snapshot(
                        date_obj,
                        force=True,
                        sync_result=day_result,
                        watermark_sink=pending_watermarks,
                        empty_day_sink=pending_empty_days,
                    )
                    if not success:
                        self._commit_day_result(result, day_results, date_obj, day_result, ok=False)
                        async with counter_lock:
                            failure_window.record(ok=False)
                            failed_dates.append(date_obj)
                        return
                    self._commit_day_result(result, day_results, date_obj, day_result, ok=True)
                    async with counter_lock:
                        processed_count += 1
                        result.days_processed += 1
                        failure_window.record(ok=True)
                    if progress_callback:
                        progress_callback(
                            progress_base + processed_count,
                            progress_total,
                            Message("progress_sync_market", {"date": date_obj.strftime("%Y%m%d")}),
                        )
                except EngineDisposedError:
                    raise
                except Exception as e:
                    severity = classify_severity(e, context="general")
                    log_classified(
                        logger,
                        e,
                        "general",
                        "[HistoricalSync] DaySync | ⚠️ Failed (%s): %s for %s",
                        date_obj,
                        exc_info=True,
                    )
                    if severity == "system":
                        raise
                    self._commit_day_result(result, day_results, date_obj, day_result, ok=False)
                    async with counter_lock:
                        failure_window.record(ok=False)
                        failed_dates.append(date_obj)

        async def _flush_watermarks() -> None:
            """SYNC-02：把聚合桶中累积的表水位单调写库后清空。

            仅在驱动方提供了 watermark_sink（批处理路径）时才有累积数据；
            独立单日调用不走此处。水位属关键断点，写库失败（strict=True）向上抛出，
            不清空待写桶，避免把"未持久化"当成"已完成"。
            硬取消/异常传播时本次待写水位被跳过——因单调自愈，下次运行会重设为真实 max，
            不产生错误持久值（区别于旧无条件覆盖 bug 的"永久写坏"）。
            """
            engine = getattr(self.context.cache, "engine", None)
            if engine is None or not pending_watermarks:
                return
            for table, date in pending_watermarks.items():
                # D05-002：水位为关键断点，须确认落库后才清空待写桶（写失败不推进完成）
                await set_app_state_max(
                    engine,
                    f"{_WATERMARK_KEY_PREFIX}:{table}",
                    date.strftime("%Y%m%d"),
                    strict=True,
                )
            pending_watermarks.clear()

        async def _flush_empty_days() -> None:
            """MAJOR-03：把聚合桶中累积的 (表, 空日) 批量落库后清空。

            仅在驱动方提供了 empty_day_sink（批处理路径）时才有累积数据；独立单日调用
            在 sync_daily_market_snapshot 内直接落库。落库经 sync_dao.mark_empty_days
            幂等 upsert，普通写失败由该 DAO 经 suppress_errors 吞掉（不阻断同步主流程），
            但 asyncio.CancelledError（R2）与 EngineDisposedError（R5）仍会传播。
            """
            if not pending_empty_days:
                return
            sync_dao = getattr(self.context.cache, "sync_dao", None)
            if sync_dao is None:
                return
            for table, dates in pending_empty_days.items():
                await sync_dao.mark_empty_days(table, sorted(dates))
            pending_empty_days.clear()

        # Batch Processing
        for batch_start in range(0, len(trade_dates), BATCH_SIZE):
            if self._shutdown_event.is_set() or abort_sync or self._check_cancelled(result):
                break

            batch = trade_dates[batch_start : batch_start + BATCH_SIZE]
            tasks = [asyncio.create_task(sync_one_day(d)) for d in batch]

            with self._tasks_lock:
                self._active_tasks.update(tasks)

            try:
                batch_results = await gather_return_exceptions_propagating_cancel(*tasks)
                # M-DATA-11/D1: sync_one_day 对 EngineDisposedError 与系统级异常
                # （severity==system）会 re-raise，经 gather 封装转为返回值；不回检将被静默
                # 丢弃——EngineDisposedError 传播中断违反 R5，系统级失败无痕且该日不进
                # failed_dates 无法重试。对齐 sync_daily_market_snapshot 内层 fetch 的统一
                # 回检模式：BaseException 一律重抛，由 _run_impl 既有异常分支接管终态。
                for _raised in batch_results:
                    if isinstance(_raised, BaseException):
                        raise _raised
            finally:
                with self._tasks_lock:
                    self._active_tasks.difference_update(tasks)

            # SYNC-02：批次边界 flush 本批水位（含本批内有失败也照常刷成功日的表）。
            await _flush_watermarks()
            # MAJOR-03：批次边界 flush 本批"已核实合法为空"登记。
            await _flush_empty_days()

            batch_failures = sum(1 for d in batch if d in set(failed_dates))
            if batch_failures > 0:
                retry_round += 1
                backoff = min(30, 2**retry_round)
                logger.info(
                    "[HistoricalSync] Backoff | %s failures in batch, waiting %ss (round %s)",
                    batch_failures,
                    backoff,
                    retry_round,
                )
                # S3: backoff 期间可被取消信号中断，避免长达 30s 不可取消等待
                # asyncio.wait_for 在 task 被 cancel 时 raise CancelledError 自动传播（R2 合规）
                try:
                    await asyncio.wait_for(self._shutdown_event.wait(), timeout=backoff)
                except TimeoutError:
                    pass  # backoff 正常结束，未收到取消信号
                else:
                    break  # backoff 期间收到取消信号，退出 batch 循环
            else:
                retry_round = 0

            await asyncio.sleep(0)

        # Smart Retry
        if failed_dates and not self._shutdown_event.is_set() and not abort_sync and not self._cancelled:
            MAX_RETRIES = ConfigHandler.get_sync_retry_count()
            logger.debug(
                "[HistoricalSync] Retry | Retrying %s failed dates...",
                len(failed_dates),
            )

            for _retry_round in range(MAX_RETRIES):
                if not failed_dates or self._shutdown_event.is_set() or abort_sync:
                    break
                await asyncio.sleep(2)

                current_batch = failed_dates[:]
                failed_dates = []
                retry_sem = asyncio.Semaphore(2)

                async def retry_one(date: datetime.date | str, sem: asyncio.Semaphore, failed_list: list):
                    nonlocal abort_sync, processed_count
                    if self._shutdown_event.is_set() or abort_sync:
                        return
                    date = to_date(date)  # E3: 归一化 datetime.date（与 sync_one_day:516 一致，str 无 strftime）
                    async with sem:
                        # SYNC-05: 熔断检查与主批次路径一致。重试阶段若失败率已触发熔断，
                        # 立即中止重试（否则会老实把 MAX_RETRIES 轮全部跑完，无谓消耗 API 配额）。
                        async with counter_lock:
                            if failure_window.should_trip:
                                abort_sync = True
                                result.status = "failed"
                                result.errors.append(
                                    f"Circuit breaker triggered during retry: failure_rate "
                                    f"{failure_window.failure_rate_pct}% in last {failure_window_size} attempts",
                                )
                                logger.error(
                                    "[HistoricalSync] Retry CircuitBreaker | ❌ Abort: failure_rate=%s%% in last %s attempts",
                                    failure_window.failure_rate_pct,
                                    failure_window_size,
                                )
                                return
                        day_result = SyncResult()
                        try:
                            # P0-1: 检查返回值，False 表示取消信号触发，不计为成功
                            success = await self.sync_daily_market_snapshot(
                                date,
                                force=True,
                                sync_result=day_result,
                                watermark_sink=pending_watermarks,
                                empty_day_sink=pending_empty_days,
                            )
                            if not success:
                                self._commit_day_result(result, day_results, date, day_result, ok=False)
                                async with counter_lock:
                                    failure_window.record(ok=False)
                                failed_list.append(date)
                                return
                            # D03-07：重试成功即用本次独立结果覆盖该日主批次遗留的失败表/降级态。
                            self._commit_day_result(result, day_results, date, day_result, ok=True)
                            logger.debug("[HistoricalSync] Retry | ✅ Recovered %s", date)
                            result.days_processed += 1
                            # SYNC-05: 重试成功推进进度并记录熔断窗口（与主批次路径一致）
                            async with counter_lock:
                                processed_count += 1
                                failure_window.record(ok=True)
                            if progress_callback:
                                progress_callback(
                                    progress_base + processed_count,
                                    progress_total,
                                    Message("progress_sync_market", {"date": date.strftime("%Y%m%d")}),
                                )
                        except EngineDisposedError:
                            raise
                        except Exception as retry_e:
                            severity = classify_severity(retry_e, context="general")
                            log_classified(
                                logger,
                                retry_e,
                                "general",
                                "[HistoricalSync] Retry | ⚠️ Failed (%s): %s for %s",
                                date,
                                exc_info=True,
                            )
                            if severity == "system":
                                raise
                            self._commit_day_result(result, day_results, date, day_result, ok=False)
                            # SYNC-05: 重试失败记录熔断窗口
                            async with counter_lock:
                                failure_window.record(ok=False)
                            failed_list.append(date)

                # Batch Retry
                for r_start in range(0, len(current_batch), BATCH_SIZE):
                    if self._shutdown_event.is_set() or abort_sync:
                        break
                    r_batch = current_batch[r_start : r_start + BATCH_SIZE]
                    r_tasks = [asyncio.create_task(retry_one(d, retry_sem, failed_dates)) for d in r_batch]

                    with self._tasks_lock:
                        self._active_tasks.update(r_tasks)
                    try:
                        retry_results = await gather_return_exceptions_propagating_cancel(*r_tasks)
                        # UIR-F14-005: retry_one 对 EngineDisposedError 与系统级异常
                        # （severity==system）会 re-raise，经 gather 封装转为返回值；不回检
                        # 将被静默丢弃——R5 传播中断、系统级失败不改变终态，且重试阶段累积的
                        # 水位仍会在循环结束后 flush。与主批次路径同模式统一重抛，由 _run_impl
                        # 既有异常分支接管终态（不在此 flush 水位，单调自愈）。
                        for _raised in retry_results:
                            if isinstance(_raised, BaseException):
                                raise _raised
                    finally:
                        with self._tasks_lock:
                            self._active_tasks.difference_update(r_tasks)

                    # Cooperative yield: same as main batch path
                    await asyncio.sleep(0)

        # SYNC-02：重试阶段获得的水位同样落库（主路径每批已 flush，此处兜底重试新增）。
        await _flush_watermarks()
        # MAJOR-03：重试阶段获得的空日登记兜底落库。
        await _flush_empty_days()

        # D03-07：未成功日（含重试耗尽）的最后一次尝试结果在终态判定前统一聚合；
        # 已恢复日的结果已在成功时合并并从待聚合表移除，不再把残留失败表带入终态。
        self._flush_pending_day_results(result, day_results)

        if failed_dates:
            result.errors.append(f"{len(failed_dates)} dates failed after retries")
            # UIR-F14-001：取消/停机中止的批次不得被降级为 partial。取消可能发生在关键表
            # 已成功之后（可选表段），此时 failed_critical_tables 为空，若把 status 置为
            # partial，is_complete 会误判为 True（半途中止被当成完整成功）。保持
            # cancelled/failed 主导，is_complete 对该二者恒为假。
            if result.status not in (SyncStatus.FAILED, SyncStatus.CANCELLED):
                result.status = SyncStatus.PARTIAL.value
        elif result.status == SyncStatus.SUCCESS.value and result.failed_critical_tables:
            # D03-04：关键表 EMPTY / 权限不可用 / 严格短写等「未就绪」不触发熔断与重试
            # （避免把合法空日当失败），故 failed_dates 可能为空；此处按完整性兜底降级，
            # 防止批终态停留在 success 而被下游误报为初始化成功（R21）。
            result.status = SyncStatus.PARTIAL.value
            result.warnings.append(f"critical tables not ready: {', '.join(result.failed_critical_tables)}")

        if result.status == "failed":
            pass  # Already logged by CircuitBreaker ERROR above
        elif result.status == "partial":
            logger.warning(
                "[HistoricalSync] Run | ⚠️ Partial. Days=%s, FailedDates=%s",
                result.days_processed,
                len(failed_dates),
            )
        elif result.status == SyncStatus.CANCELLED.value:
            logger.warning(
                "[HistoricalSync] Run | ⏹️ Cancelled. Days=%s, FailedDates=%s",
                result.days_processed,
                len(failed_dates),
            )
        else:
            logger.info(
                "[HistoricalSync] Run | ✅ Complete. Days=%s, FailedDates=%s",
                result.days_processed,
                len(failed_dates),
            )

    @staticmethod
    def _mark_quality_unverified(completed: set, completed_str: set, pending: int, result: SyncResult) -> None:
        """D03-07（R21）：质量校验不可用时按 fail-closed 处理。

        清空「已完成」集合，令本区间缓存日期全部按"未校验"处理、本次重扫。旧实现吞掉
        非系统级异常后集合保持不变，仅含 ≥1 行的残缺日会被当作高质量跳过并上报 success
        ——把"未知"伪装成"高质量"。
        """
        completed.clear()
        completed_str.clear()
        result.warnings.append("quality_check_unavailable")
        logger.warning(
            "[HistoricalSync] QualityCheck | ⚠️ Quality check unavailable, fallback to fail-closed: "
            "%s cached dates will be re-synced",
            pending,
        )

    @staticmethod
    def _commit_day_result(
        result: SyncResult,
        day_results: dict[datetime.date, SyncResult],
        day: datetime.date,
        day_result: SyncResult,
        *,
        ok: bool,
    ) -> None:
        """D03-07：成功日立即并入批结果；未成功日暂存最后一次尝试（覆盖式，不累积残留）。"""
        if ok:
            result.merge(day_result)
            day_results.pop(day, None)
        else:
            day_results[day] = day_result

    @staticmethod
    def _flush_pending_day_results(result: SyncResult, day_results: dict[datetime.date, SyncResult]) -> None:
        """D03-07：批尾聚合未成功日（含重试耗尽）的最后一次尝试结果，避免真实失败被聚合吞掉。"""
        for day in sorted(day_results):
            result.merge(day_results[day])
        day_results.clear()

    @log_async_operation(threshold_ms=PerfThreshold.DB_BULK_IO)
    async def sync_daily_market_snapshot(
        self,
        trade_date: datetime.date | str | None,
        force: bool = False,
        sync_result: SyncResult | None = None,
        watermark_sink: dict[str, datetime.date] | None = None,
        empty_day_sink: dict[str, set[datetime.date]] | None = None,
    ):
        """
        Sync ALL data types for a single day.

        `watermark_sink`（可选，SYNC-02）：批处理驱动方传入的聚合桶，本日 fetch 成功
        （含合法空）的稀疏表水位合并进其中（取 max），不在本方法内直接写库；
        由调用方在批次边界统一 flush。不传时回退为直接单调写库（独立单日调用，
        事务数少，无需聚合）。MAJOR-03 后水位仅作 SYNC-04 遥测，不参与质量豁免。

        `empty_day_sink`（可选，MAJOR-03）：批处理驱动方传入的"已核实合法为空"聚合桶
        （表名 -> 交易日集合）。本日 result_status 恰为 EMPTY 的稀疏表日期并入其中，
        不在本方法内直接写库；由调用方在批次边界经 sync_dao.mark_empty_days 批量落库。
        不传时回退为直接写库（独立单日调用）。
        """
        if trade_date is not None:
            trade_date = to_date(trade_date)

        def _abort_not_ready(reason: str) -> bool:
            """取消/停机使本日快照未执行或半途中止：不得记为「当日完整成功」。

            返回 False 供调用方按未成功处理；并向调用方传入的 SyncResult 标记
            ``cancelled``（``SyncResult.is_complete`` 对 cancelled/failed 恒为假），
            使调度器不推进水位、不放行夜间预测（FR-UX-006；R21：未知不可伪装为完整）。
            """
            if sync_result is not None:
                sync_result.status = SyncStatus.CANCELLED.value
            logger.debug("[HistoricalSync] DaySync | Aborted %s for %s", reason, trade_date)
            return False

        # UIR-F14-006：独立单日调用（无活动 run 轮次）时，上一轮遗留的取消状态已失效，
        # 须复位，否则取消后同会话的日更会在入口永久 abort。run 内部调用时 active>0，
        # 不得复位——那会清除仍在生效的取消信号。
        if not self._is_execution_active():
            self._cancelled = False
            self._shutdown_event.clear()

        # S2: 入口取消检查，避免取消后仍启动 14+ IO
        if self._shutdown_event.is_set():
            return _abort_not_ready("(shutdown signaled before sync)")

        # Check cache (Test compatibility & Efficiency)
        if not force:
            # Check ALL synced tables exist before skipping
            # This ensures data integrity - only skip if all tables have data
            if await self.context.cache.quote_dao.check_data_exists(trade_date):
                logger.debug("[HistoricalSync] DaySync | Cache hit for %s, skipping.", trade_date)
                return True

        # Define fetch config
        # (key, func, name)
        task_configs = [
            ("quotes", self.context.api.get_daily_quotes, "Daily Quotes"),
            ("basic", self.context.api.get_daily_basic, "Daily Indicators"),
            ("limit", self.context.api.get_limit_list, "Limit List"),
            ("suspend", self.context.api.get_suspend_d, "Suspend List"),
            ("margin", self.context.api.get_margin_detail, "Margin Detail"),
            ("mf", self.context.api.get_moneyflow, "Money Flow"),
            ("north", self.context.api.get_hk_hold, "Northbound"),
            ("hsgt_flow", self.context.api.get_moneyflow_hsgt, "HSGT Flow"),
            ("lhb", self.context.api.get_top_list, "Dragon Tiger"),
            ("lhb_inst", self.context.api.get_top_inst, "Dragon Tiger Institutional"),
            ("block", self.context.api.get_block_trade, "Block Trade"),
            ("index_basic", self.context.api.get_index_dailybasic, "Index Indicators"),
            ("stk_limit", self.context.api.get_stk_limit, "Daily Limit Price"),
        ]

        async def fetch_wrapper(key: typing.Any, func: typing.Callable, name: typing.Any):
            try:
                return (key, await func(trade_date=trade_date), None)
            except EngineDisposedError:
                raise
            except TushareAPIPermissionError as e:
                # cached unavailable 由 _handle_api_call 的 DEBUG + mark_api_unavailable 的 WARNING 充分记录；
                # 首次真实权限错误由 _handle_api_call 的 ERROR 记录。此处仅标记本日跳过，避免按日循环刷屏。
                logger.debug("[HistoricalSync] DaySync | PERMISSION_DENIED for %s (skipped): %s", name, safe_error(e))
                return (key, None, "permission_denied")
            except Exception as e:
                severity = classify_severity(e, context="general")
                log_classified(
                    logger,
                    e,
                    "general",
                    "[HistoricalSync] DaySync | ⚠️ Fetch %s failed (%s): %s for %s",
                    name,
                    trade_date,
                    exc_info=True,
                )
                if severity == "system":
                    raise
                return (key, None, e)

        async def fetch_indices():
            try:
                # DS-01: 同步目标由 indices_to_sync() 派生（MAJOR_INDICES ∪ 当前配置基准），
                # 确保设置的基准指数必然被写入 index_daily，否则健康检查永远检不出来。
                tasks = [self.context.api.get_index_daily(ts_code=c, trade_date=trade_date) for c in indices_to_sync()]
                results = await gather_return_exceptions_propagating_cancel(*tasks)
                # D05-F03：过滤 DataFrame 之前先遍历异常。系统级失败（EngineDisposedError、
                # severity==system、非 Exception 的 BaseException）必须先按既有传播边界抛出，
                # 不得被随后的权限跳过或普通失败遮蔽。
                for r in results:
                    if isinstance(r, EngineDisposedError):
                        raise r
                    if isinstance(r, BaseException) and not isinstance(r, Exception):
                        raise r
                    if (
                        isinstance(r, Exception)
                        and not isinstance(r, TushareAPIPermissionError)
                        and classify_severity(r, context="general") == "system"
                    ):
                        raise r
                # S9: 检测 TushareAPIPermissionError，标记 skipped_permission 避免下次重试
                for r in results:
                    if isinstance(r, TushareAPIPermissionError):
                        logger.debug(
                            "[HistoricalSync] DaySync | PERMISSION_DENIED for indices (skipped): %s",
                            safe_error(r),
                        )
                        return ("index", None, "permission_denied")
                # D05-F03：普通取数失败不得被丢弃成「合法空」。指数集合不完整时本次不落库，
                # 返回明确的 FETCH_FAILED（进 failed_optional_tables，且不登记 empty day），
                # 避免 save_if_ok 把空 DataFrame 判为 EMPTY 而豁免真实缺口（R21）。
                failures = [r for r in results if isinstance(r, Exception)]
                if failures:
                    primary = failures[0]
                    log_classified(
                        logger,
                        primary,
                        "general",
                        "[HistoricalSync] DaySync | ⚠️ Fetch indices failed (%s): %s for %s",
                        trade_date,
                        exc_info=True,
                    )
                    return ("index", None, primary)
                valid = [r for r in results if isinstance(r, pd.DataFrame) and not r.empty]
                if valid:
                    return ("index", pd.concat(valid, ignore_index=True), None)
                # M-DATA-11/D6: 全空属「合法空」（与 fetch_wrapper 成功返回空 DataFrame 的
                # 语义一致）。旧实现返回 None 会被 save_if_ok 的 df-is-None 分支误归类为
                # FETCH_FAILED，把「当日无指数数据」伪装成取数失败（R21 精神）。
                return ("index", pd.DataFrame(), None)
            except EngineDisposedError:
                raise
            except Exception as e:
                severity = classify_severity(e, context="general")
                log_classified(
                    logger,
                    e,
                    "general",
                    "[HistoricalSync] DaySync | ⚠️ Fetch indices failed (%s): %s for %s",
                    trade_date,
                    exc_info=True,
                )
                if severity == "system":
                    raise
                return ("index", None, e)

        # Launch
        futures = [fetch_wrapper(*c) for c in task_configs]
        futures.append(fetch_indices())

        # SYNC-03: 改用项目 R2 合规的 gather 封装，等待全部 14 路 fetch 完成并收集异常，
        # 不再用裸 asyncio.gather（后者在首个异常立即抛出，其余协程沦为孤儿任务——继续
        # 消耗 Tushare API 配额且异常永不回收）。
        results_list = await gather_return_exceptions_propagating_cancel(*futures)
        # 系统级失败决策上提：EngineDisposedError / system 异常在此统一中止本日（与原有
        # "severity==system 即 raise"语义一致，触发上层记失败/熔断），同时所有 fetch 协程
        # 已由 gather 封装安全回收，不再是孤儿任务。CancelledError 已被该封装重抛，不在其中。
        for _raised in results_list:
            if isinstance(_raised, BaseException):
                raise _raised
        # S2: fetch 完成后检查取消信号，避免取消后仍执行 14+ DB 写入
        if self._shutdown_event.is_set():
            return _abort_not_ready("(shutdown signaled after fetch)")
        # Parse results: Map key -> (data, error_type)
        # error_type can be: None, "permission_denied", or Exception
        data_map = {k: v for k, v, e in results_list}
        permission_denied_map = {k: e for k, v, e in results_list if e == "permission_denied"}
        error_map = {k: e for k, v, e in results_list if isinstance(e, Exception)}

        if "quotes" in error_map:
            logger.warning(
                "[HistoricalSync] DaySync | ⚠️ Critical fetch failed for quotes (%s), "
                "continuing other tables (S8: error isolation)",
                safe_error(error_map["quotes"]),
            )
        if "basic" in error_map:
            logger.warning(
                "[HistoricalSync] DaySync | ⚠️ Critical fetch failed for basic (%s), "
                "continuing other tables (S8: error isolation)",
                safe_error(error_map["basic"]),
            )

        # Save Logic
        cache = self.context.cache

        async def save_if_ok(key: typing.Any, method: typing.Any, critical: typing.Any = False):
            """
            Save data for a given key if available.
            Returns a dict with:
              - 'saved': number of rows actually persisted (0 if empty, None if unknown/failed).
                       CRITICAL-02: 取 save 方法实际落库行数（重复冲突键被 UPSERT 静默合并后
                       会小于 fetched），不得回退为 len(df)，否则行数完整性校验形同虚设。
              - 'fetched': number of rows fetched from API
              - 'success': True if save succeeded (including empty data), False if failed
              - 'result_status': SYNC_RESULT_* constant indicating the outcome
            """
            df = data_map.get(key)

            # Check for permission denied first
            if key in permission_denied_map:
                return {
                    "saved": None,
                    "fetched": 0,
                    "success": False,
                    "result_status": SYNC_RESULT_SKIPPED_PERMISSION,
                    "error_type": "permission_denied",
                }

            if df is None:
                if key in error_map:
                    logger.warning("[HistoricalSync] DaySync | ⚠️ Fetch failed for %s, skipping sync_status update", key)
                return {"saved": None, "fetched": 0, "success": False, "result_status": SYNC_RESULT_FETCH_FAILED}

            fetched_count = len(df)

            if df is not None and not df.empty:
                target_func = method
                while hasattr(target_func, "__wrapped__"):
                    target_func = target_func.__wrapped__

                try:
                    sig = inspect.signature(target_func)

                    if "suppress_errors" in sig.parameters:
                        row_count = await method(df, suppress_errors=not critical)
                    else:
                        row_count = await method(df)
                    # CRITICAL-02: saved 必须取 save 方法返回的实际落库行数，不得回退为 len(df)。
                    # 回退会让 saved 恒等于 fetched，使 verify_data_integrity 的行数完整性校验
                    # 与核心表 ">5% 标记 PARTIAL" 成为死代码。返回 None 表示「未知」（R21：不伪装为
                    # fetched），此时 verify_data_integrity 按未知跳过而非误判为无问题。
                    saved = row_count
                    return {
                        "saved": saved,
                        "fetched": fetched_count,
                        "success": True,
                        "result_status": SYNC_RESULT_HAS_DATA,
                    }
                except EngineDisposedError:
                    raise
                except Exception as e:
                    severity = classify_severity(e, context="general")
                    log_classified(
                        logger,
                        e,
                        "general",
                        "[HistoricalSync] DaySync | ⚠️ Save %s failed (%s): %s, "
                        "continuing other tables (S8: error isolation)",
                        key,
                        exc_info=True,
                    )
                    if severity == "system":
                        raise
                    if critical:
                        # S8: critical 表 save 失败不 raise，返回 SAVE_FAILED 让其他表继续同步；
                        # 仅当所有 critical 表都失败时才在方法末尾 raise 触发 circuit breaker
                        return {
                            "saved": None,
                            "fetched": fetched_count,
                            "success": False,
                            "result_status": SYNC_RESULT_SAVE_FAILED,
                        }
                    return {
                        "saved": None,
                        "fetched": fetched_count,
                        "success": False,
                        "result_status": SYNC_RESULT_SAVE_FAILED,
                    }

            if df is not None and df.empty:
                logger.debug("[HistoricalSync] DaySync | %s returned empty data, will update sync_status with 0", key)
            return {"saved": 0, "fetched": fetched_count, "success": True, "result_status": SYNC_RESULT_EMPTY}

        # 1. Quotes (Critical)
        quotes_rows = await save_if_ok("quotes", cache.quote_dao.save_daily_quotes, critical=True)

        # Yield control between heavy table saves
        await asyncio.sleep(0)

        # 2. Check critical columns for data integrity
        df_quotes = data_map.get("quotes")
        if df_quotes is not None and not df_quotes.empty:
            required_quote_cols = ["ts_code", "trade_date", "close", "pct_chg", "vol"]
            missing_cols = [c for c in required_quote_cols if c not in df_quotes.columns]
            if missing_cols:
                logger.warning(
                    "[HistoricalSync] DaySync | ⚠️ Critical columns missing in quotes for %s: %s",
                    trade_date,
                    missing_cols,
                )
            adj_col = df_quotes.get("adj_factor")
            adj_factor_unavailable = (
                bool(df_quotes.attrs.get("adj_factor_failed")) or adj_col is None or bool(adj_col.isna().all())
            )
            if adj_factor_unavailable:
                logger.warning(
                    "[HistoricalSync] DaySync | ⚠️ adj_factor unavailable (fetch failed / column missing / all-NULL) "
                    "for %s; daily_quotes marked NOT READY so the day is retried instead of reported as success.",
                    trade_date,
                )
                if sync_result is not None:
                    sync_result.warnings.append(f"adj_factor missing for {trade_date}")
                if quotes_rows.get("success"):
                    # D03-03（R21/R22）：行情行已落库（adj_factor 为 NULL），但复权价格不可用，
                    # 本日不得视为已同步。saved 置 None 使 sync_status 写 fetch_failed（不再推
                    # success），result_status 置 FETCH_FAILED 使 daily_quotes 进入
                    # failed_critical_tables 且本方法返回 False → 进入 Smart Retry；重拉时
                    # adj_factor 为 null_protected，可把已有 NULL 行补写为真实因子。
                    quotes_rows = {
                        "saved": None,
                        "fetched": quotes_rows.get("fetched", 0),
                        "success": False,
                        "result_status": SYNC_RESULT_FETCH_FAILED,
                        "error_type": "adj_factor_unavailable",
                    }

        df_basic = data_map.get("basic")
        if df_basic is not None and not df_basic.empty:
            required_basic_cols = ["ts_code", "trade_date", "pe", "pb"]
            missing_basic_cols = [c for c in required_basic_cols if c not in df_basic.columns]
            if missing_basic_cols:
                logger.warning(
                    "[HistoricalSync] DaySync | ⚠️ Critical columns missing in basic for %s: %s",
                    trade_date,
                    missing_basic_cols,
                )

        # Yield control
        await asyncio.sleep(0)

        # 3. Basic / Daily Indicators (Critical)
        basic_rows = await save_if_ok(
            "basic",
            cache.market_dao.save_daily_indicators,
            critical=True,
        )

        # Yield control
        await asyncio.sleep(0)
        # S2: critical 表 save 完成后检查取消信号
        if self._shutdown_event.is_set():
            return _abort_not_ready("(shutdown signaled after critical saves)")

        # 4. Others (Non-critical, can fail silently or log)
        limit_result = await save_if_ok("limit", cache.quote_dao.save_limit_list)
        suspend_result = await save_if_ok("suspend", cache.quote_dao.save_suspend_d)
        await asyncio.sleep(0)
        margin_result = await save_if_ok("margin", cache.quote_dao.save_margin_daily)
        lhb_result = await save_if_ok("lhb", cache.quote_dao.save_top_list)
        lhb_inst_result = await save_if_ok("lhb_inst", cache.save_top_inst)
        stk_limit_result = await save_if_ok("stk_limit", cache.save_stk_limit)
        await asyncio.sleep(0)
        # S2: 非关键表 save 中间检查取消信号
        if self._shutdown_event.is_set():
            return _abort_not_ready("(shutdown signaled during non-critical saves)")
        block_result = await save_if_ok("block", cache.quote_dao.save_block_trade)
        mf_result = await save_if_ok("mf", cache.quote_dao.save_moneyflow)
        await asyncio.sleep(0)
        hsgt_result = await save_if_ok("hsgt_flow", cache.market_dao.save_moneyflow_hsgt)
        index_result = await save_if_ok("index", cache.quote_dao.save_index_daily)
        index_basic_result = await save_if_ok("index_basic", cache.quote_dao.save_index_dailybasic)

        # Yield before northbound special processing
        await asyncio.sleep(0)
        # S2: northbound 处理前检查取消信号
        if self._shutdown_event.is_set():
            return _abort_not_ready("(shutdown signaled before northbound)")

        # 北向结果必须携带 result_status（与 save_if_ok 语义一致）：safe_update_status 与末尾
        # 统一登记据此区分权限拒绝 / 取数失败 / 落库失败 / 合法空，避免无权限或失败被伪装成
        # 成功空（R21），并让真实失败能进入 failed_optional_tables。
        north_result = {
            "saved": None,
            "fetched": 0,
            "success": False,
            "result_status": SYNC_RESULT_FETCH_FAILED,
        }
        try:
            df_north = data_map.get("north")
            # 权限拒绝优先判定：fetch_wrapper 对权限错误返回 None，且只落 permission_denied_map、
            # 不进 error_map；若不前置判定会落入下方"无数据即成功"分支伪装成功（R21）。
            if "north" in permission_denied_map:
                north_result = {
                    "saved": None,
                    "fetched": 0,
                    "success": False,
                    "result_status": SYNC_RESULT_SKIPPED_PERMISSION,
                    "error_type": "permission_denied",
                }
            elif df_north is None:
                # 取数失败（error_map 命中）或 API 无异常却返回 None（未知失败）：均不得视作
                # 合法空，统一标记 FETCH_FAILED（与 save_if_ok 对 None 的处理保持一致）。
                if "north" in error_map:
                    logger.warning("[HistoricalSync] DaySync | ⚠️ Fetch failed for north, skipping sync_status update")
                north_result = {
                    "saved": None,
                    "fetched": 0,
                    "success": False,
                    "result_status": SYNC_RESULT_FETCH_FAILED,
                }
            elif df_north.empty:
                # fetch 成功但当日无任何北向记录：合法空（登记 empty day，不参与失败清单）。
                north_result = {
                    "saved": 0,
                    "fetched": 0,
                    "success": True,
                    "result_status": SYNC_RESULT_EMPTY,
                }
            else:
                original_count = len(df_north)
                df_north = df_north[df_north["ts_code"].astype(str).str.endswith((".SH", ".SZ"))]
                filtered_count = original_count - len(df_north)
                if filtered_count > 0:
                    if len(df_north) == 0:
                        sample_codes = data_map.get("north")["ts_code"].head(5).tolist()  # type: ignore[optional-subscript]
                        logger.debug(
                            "[HistoricalSync] DaySync | %s records filtered (southbound HK stocks, not northbound A-shares). "
                            "Sample ts_codes: %s",
                            filtered_count,
                            sample_codes,
                        )
                    else:
                        logger.debug(
                            "[HistoricalSync] DaySync | Filtered %s non-A-share records from northbound data",
                            filtered_count,
                        )
                if not df_north.empty:
                    north_rows = await cache.quote_dao.save_northbound(df_north)
                    # CRITICAL-02：saved 取 save 实际返回值，None 表示未知，不回退为 len(df)；
                    # 回退会让 verify_data_integrity 的行数完整性校验形同虚设。
                    north_result = {
                        "saved": north_rows,
                        "fetched": len(df_north),
                        "success": True,
                        "result_status": SYNC_RESULT_HAS_DATA,
                    }
                else:
                    # 全部为南向港股被过滤：API 成功返回但本表无 A 股数据，属合法空。
                    north_result = {
                        "saved": 0,
                        "fetched": 0,
                        "success": True,
                        "result_status": SYNC_RESULT_EMPTY,
                    }
        except EngineDisposedError:
            raise
        except Exception as e:
            severity = classify_severity(e, context="general")
            log_classified(
                logger,
                e,
                "general",
                "[HistoricalSync] DaySync | ⚠️ Northbound save failed (non-critical) (%s): %s",
                exc_info=True,
            )
            if severity == "system":
                raise
            # 落库（或过滤）阶段异常：明确标记 SAVE_FAILED，避免被 safe_update_status 误标
            # 为 fetch_failed，进而失真地进入失败统计。
            north_result = {
                "saved": None,
                "fetched": 0,
                "success": False,
                "result_status": SYNC_RESULT_SAVE_FAILED,
            }

        async def safe_update_status(table_name: str, result: typing.Any, trade_date: str | datetime.date | None):
            saved = result.get("saved") if isinstance(result, dict) else result
            result_status = result.get("result_status") if isinstance(result, dict) else None
            error_type = result.get("error_type") if isinstance(result, dict) else None

            # Handle permission denied - mark as skipped_permission, not as failure
            if error_type == "permission_denied" or result_status == SYNC_RESULT_SKIPPED_PERMISSION:
                await cache.sync_dao.update_sync_status(
                    table_name,
                    trade_date,
                    0,
                    status="skipped_permission",
                    last_result_status=SYNC_RESULT_SKIPPED_PERMISSION,
                )
                logger.debug("[HistoricalSync] Recorded skipped_permission for %s", table_name)
                return

            if saved is not None:
                effective_status = "success"
                if table_name in CRITICAL_EMPTY_TABLES and result_status == SYNC_RESULT_EMPTY:
                    effective_status = "empty"
                    logger.warning(
                        "[HistoricalSync] DaySync | ⚠️ Critical table %s returned EMPTY for %s, "
                        "marking sync_status as 'empty' instead of 'success'",
                        table_name,
                        trade_date,
                    )
                await cache.sync_dao.update_sync_status(
                    table_name,
                    trade_date,
                    saved or 0,
                    status=effective_status,
                    last_result_status=result_status,
                )
            else:
                is_save_failed = result_status == SYNC_RESULT_SAVE_FAILED
                await cache.sync_dao.update_sync_status(
                    table_name,
                    trade_date or get_now().date(),
                    0,
                    status="save_failed" if is_save_failed else "fetch_failed",
                    last_result_status=result_status
                    or (SYNC_RESULT_SAVE_FAILED if is_save_failed else SYNC_RESULT_FETCH_FAILED),
                )
                logger.debug(
                    "[HistoricalSync] Recorded %s for %s",
                    "save_failed" if is_save_failed else "fetch_failed",
                    table_name,
                )

        def verify_data_integrity(
            key: str,
            result_data: typing.Any,
            strict: bool = False,
            table: str | None = None,
        ):
            if not isinstance(result_data, dict):
                return
            saved = result_data.get("saved")
            fetched = result_data.get("fetched")
            if saved is not None and fetched is not None and fetched > 0 and saved != fetched:
                warning_msg = (
                    f"[HistoricalSync] DaySync | ⚠️ Data integrity issue for {key} on {trade_date}: "
                    f"fetched={fetched} rows but saved={saved} rows"
                )
                logger.warning(warning_msg)
                if sync_result is not None:
                    sync_result.warnings.append(warning_msg)
                    # strict mode: data loss > 5% on critical tables must flag PARTIAL
                    # instead of just warning, so downstream consumers can react.
                    if strict and saved < fetched * 0.95:
                        sync_result.status = SyncStatus.PARTIAL.value
                        # UIR-F14-001: 仅置 PARTIAL 时 is_complete 仍为 True，调度器会推进
                        # 水位并放行夜间预测（用残缺行情出结论）。严格短写同样属「本日
                        # 不可就绪」，须登记到关键表清单（只增不减，R21/R22）。
                        if table is not None and table not in sync_result.failed_critical_tables:
                            sync_result.failed_critical_tables.append(table)
                        logger.warning(
                            "[HistoricalSync] DaySync | ⚠️ Strict mode: %s data loss > 5%% "
                            "(saved=%s, fetched=%s), marking sync_result as PARTIAL%s",
                            key,
                            saved,
                            fetched,
                            f" and {table} not ready" if table is not None else "",
                        )

        await safe_update_status("daily_quotes", quotes_rows, trade_date)
        verify_data_integrity("quotes", quotes_rows, strict=True, table="daily_quotes")
        await safe_update_status("daily_indicators", basic_rows, trade_date)
        verify_data_integrity("basic", basic_rows, strict=True, table="daily_indicators")
        await safe_update_status("moneyflow_daily", mf_result, trade_date)
        verify_data_integrity("mf", mf_result)
        await safe_update_status("northbound_holding", north_result, trade_date)
        verify_data_integrity("north", north_result)
        await safe_update_status("moneyflow_hsgt", hsgt_result, trade_date)
        verify_data_integrity("hsgt_flow", hsgt_result)
        await safe_update_status("margin_daily", margin_result, trade_date)
        verify_data_integrity("margin", margin_result)
        await safe_update_status("suspend_d", suspend_result, trade_date)
        verify_data_integrity("suspend", suspend_result)
        await safe_update_status("limit_list", limit_result, trade_date)
        verify_data_integrity("limit", limit_result)
        await safe_update_status("top_list", lhb_result, trade_date)
        verify_data_integrity("lhb", lhb_result)
        await safe_update_status("top_inst", lhb_inst_result, trade_date)
        verify_data_integrity("lhb_inst", lhb_inst_result)
        await safe_update_status("stk_limit", stk_limit_result, trade_date)
        verify_data_integrity("stk_limit", stk_limit_result)
        await safe_update_status("block_trade", block_result, trade_date)
        verify_data_integrity("block", block_result)
        await safe_update_status("index_daily", index_result, trade_date)
        verify_data_integrity("index", index_result)
        await safe_update_status("index_dailybasic", index_basic_result, trade_date)
        verify_data_integrity("index_basic", index_basic_result)

        logger.debug(
            "[HistoricalSync] Sync status update for %s: "
            "quotes=%s, basic=%s, mf=%s, "
            "limit=%s, lhb=%s, lhb_inst=%s, block=%s, "
            "index=%s, index_basic=%s, stk_limit=%s",
            trade_date,
            quotes_rows,
            basic_rows,
            mf_result,
            limit_result,
            lhb_result,
            lhb_inst_result,
            block_result,
            index_result,
            index_basic_result,
            stk_limit_result,
        )

        # D1-2: 填充完整性维度。仅 sync_result 非空时记录（与 warnings 填充模式一致）。
        # 显式表名→结果变量映射（不用 locals().get(key+"_result")——变量名不统一，hsgt_flow≠hsgt）。
        # append 段为同步无 await 的尾部块，asyncio 下单任务整段执行不交错，逐项去重即幂等。
        if sync_result is not None:

            def _record_not_ready(
                target: list[str],
                rows: dict,
                table: str,
                statuses: tuple[str, ...],
            ):
                if rows.get("result_status") in statuses and table not in target:
                    target.append(table)

            for table, rows in {"daily_quotes": quotes_rows, "daily_indicators": basic_rows}.items():
                _record_not_ready(
                    sync_result.failed_critical_tables,
                    rows,
                    table,
                    _CRITICAL_NOT_READY_STATUSES,
                )
            for table, rows in {
                "limit_list": limit_result,
                "suspend_d": suspend_result,
                "margin_daily": margin_result,
                "moneyflow_daily": mf_result,
                "northbound_holding": north_result,
                "moneyflow_hsgt": hsgt_result,
                "top_list": lhb_result,
                "top_inst": lhb_inst_result,
                "block_trade": block_result,
                "index_daily": index_result,
                "index_dailybasic": index_basic_result,
                "stk_limit": stk_limit_result,
            }.items():
                _record_not_ready(
                    sync_result.failed_optional_tables,
                    rows,
                    table,
                    _OPTIONAL_FAILED_STATUSES,
                )

            # D1-4: 累加实际落库行数（各表 saved>0）。saved 为 None 表示 fetch/save 失败，跳过不计。
            # 空提交（sparse 表合法无数据 / 权限跳过）saved==0，不污染计数。
            for _result in (
                quotes_rows,
                basic_rows,
                limit_result,
                suspend_result,
                margin_result,
                lhb_result,
                lhb_inst_result,
                stk_limit_result,
                block_result,
                mf_result,
                hsgt_result,
                index_result,
                index_basic_result,
                north_result,
            ):
                _saved = _result.get("saved") if isinstance(_result, dict) else None
                if _saved:
                    sync_result.rows_written += _saved

        # S8: 仅当所有 critical 表（quotes + basic）都失败时才 raise，触发 circuit breaker；
        # 单个 critical 表失败不阻断其他表同步（错误隔离）。
        # D03-04：错误隔离不等于伪装成功——关键表取数/落库失败时返回 False，令调用方把
        # 该日计入 failed_dates（触发 Smart Retry 与熔断计数）并降级批终态（R21）。
        # 仅 FETCH_FAILED/SAVE_FAILED 触发；合法空 EMPTY / 权限不可用等未就绪态不在此
        # 熔断（避免把合法空日当失败），由 _run_historical_sync 依据 failed_critical_tables
        # 兜底降级为 partial。
        critical_failure_statuses = (SYNC_RESULT_FETCH_FAILED, SYNC_RESULT_SAVE_FAILED)
        quotes_failed = quotes_rows.get("result_status") in critical_failure_statuses
        basic_failed = basic_rows.get("result_status") in critical_failure_statuses
        if quotes_failed and basic_failed:
            raise RuntimeError(
                f"All critical tables (quotes, basic) failed for {trade_date}, triggering circuit breaker"
            )

        # D1-1：记录稀疏表"已尝试水位"——仅记录当日 fetch 成功（含合法空）的表。
        # MAJOR-03 后水位仅作 SYNC-04 遥测（水位缺失告警），不再参与质量豁免；
        # 豁免改由下方"已核实合法为空"登记（sync_empty_days）精确驱动。
        # SYNC-02：批处理驱动方传入 watermark_sink 时仅做内存聚合（取 max），
        # 由调用方在批次边界统一 flush；独立单日调用回退为直接单调写库。
        _ok_statuses = (SYNC_RESULT_HAS_DATA, SYNC_RESULT_EMPTY)

        async def _record(table: str, date: datetime.date) -> None:
            if watermark_sink is not None:
                cur = watermark_sink.get(table)
                if cur is None or date > cur:
                    watermark_sink[table] = date
            else:
                await self._record_attempted_upto(table, date)

        # MAJOR-03：登记"已核实合法为空"的 (表, 日)——仅 result_status **恰为 EMPTY**
        # （成功 fetch 且结果为空），排除 FETCH_FAILED / SAVE_FAILED / SKIPPED_PERMISSION，
        # 避免把抓取失败或无权限误登记为"合法为空"而豁免真实缺口（R21 精神）。
        async def _record_empty(table: str, date: datetime.date) -> None:
            if empty_day_sink is not None:
                empty_day_sink.setdefault(table, set()).add(date)
            else:
                await self.context.cache.sync_dao.mark_empty_days(table, [date])

        for _res, _tbl in (
            (mf_result, "moneyflow_daily"),
            (hsgt_result, "moneyflow_hsgt"),
            (margin_result, "margin_daily"),
            (suspend_result, "suspend_d"),
            (limit_result, "limit_list"),
            (lhb_result, "top_list"),
            (lhb_inst_result, "top_inst"),
            (block_result, "block_trade"),
            (index_result, "index_daily"),
            (index_basic_result, "index_dailybasic"),
            (stk_limit_result, "stk_limit"),
            # D03-05：north_result 已携带 result_status，并入统一判定；仅 EMPTY 登记合法空，
            # HAS_DATA 的 0 行落库（短写）不冒充合法空，真实失败（FETCH_FAILED/SAVE_FAILED）
            # 由上方 _record_not_ready 统一计入 failed_optional_tables。
            (north_result, "northbound_holding"),
        ):
            if not isinstance(_res, dict):
                continue
            _status = _res.get("result_status")
            if _status in _ok_statuses:
                await _record(_tbl, trade_date)
            if _status == SYNC_RESULT_EMPTY:
                await _record_empty(_tbl, trade_date)

        # D03-04：关键表（quotes/basic）任一取数/落库失败即本日不可就绪，返回 False。
        # 本地统计、错误隔离落库与稀疏表水位登记均已在上面完成，不影响其他表同步。
        return not (quotes_failed or basic_failed)

    async def _record_attempted_upto(self, table: str, trade_date: datetime.date | None) -> None:
        """为稀疏表写入"已尝试水位"（D1-1）。

        单调写入（set_app_state_max）：仅当日期更新时才更新，避免批次反向推进把高水位写回旧日期。
        写失败由 set_app_state_max 内部吞掉，不阻断同步；engine 未就绪时为 no-op。
        """
        if trade_date is None:
            return
        engine = getattr(self.context.cache, "engine", None)
        if engine is None:
            return
        await set_app_state_max(engine, f"{_WATERMARK_KEY_PREFIX}:{table}", trade_date.strftime("%Y%m%d"))

    @log_async_operation(threshold_ms=PerfThreshold.EXTERNAL_NETWORK)
    async def sync_moneyflow(self, trade_date: datetime.date | None = None):
        """Sync money flow for a specific date (Standalone)."""
        if trade_date is None:
            trade_date = await self._get_effective_trade_date()

        try:
            df = await self.context.api.get_moneyflow(trade_date=trade_date)
            if df is not None and not df.empty:
                count = await self.context.cache.quote_dao.save_moneyflow(df)
                if count is not None and count > 0:
                    await self.context.cache.sync_dao.update_sync_status(
                        "moneyflow_daily",
                        trade_date,
                        count,
                    )
                return count
        except (ConnectionError, TimeoutError) as e:
            logger.error("[HistoricalSync] MoneyFlow | ❌ Network error: %s", safe_error(e), exc_info=True)
            raise
        except EngineDisposedError:
            raise
        except Exception as e:
            severity = classify_severity(e, context="general")
            log_classified(
                logger,
                e,
                "general",
                "[HistoricalSync] MoneyFlow | ⚠️ Standalone sync failed (%s): %s",
                exc_info=True,
            )
            if severity == "system":
                raise
        return 0

    @log_async_operation(threshold_ms=PerfThreshold.EXTERNAL_NETWORK)
    async def sync_northbound(self, trade_date: datetime.date | None = None):
        """Sync northbound holding for a specific date (Standalone)."""
        if trade_date is None:
            trade_date = await self._get_effective_trade_date()

        try:
            df = await self.context.api.get_hk_hold(trade_date=trade_date)
            if df is not None and not df.empty:
                df = df[df["ts_code"].astype(str).str.endswith((".SH", ".SZ"))]
                if not df.empty:
                    count = await self.context.cache.quote_dao.save_northbound(df)
                    if count is not None and count > 0:
                        await self.context.cache.sync_dao.update_sync_status(
                            "northbound_holding",
                            trade_date,
                            count,
                        )
                    return count
        except (ConnectionError, TimeoutError) as e:
            logger.error("[HistoricalSync] Northbound | ❌ Network error: %s", safe_error(e), exc_info=True)
            raise
        except EngineDisposedError:
            raise
        except Exception as e:
            severity = classify_severity(e, context="general")
            log_classified(
                logger,
                e,
                "general",
                "[HistoricalSync] Northbound | ⚠️ Standalone sync failed (%s): %s",
                exc_info=True,
            )
            if severity == "system":
                raise
        return 0
