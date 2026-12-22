"""
Financial Sync Strategy.
Handles comprehensive fundamentals, incremental updates, and data repair.
"""

import asyncio
import datetime
import json
import logging
import threading
import time

import pandas as pd

from data.constants import FINANCIAL_BATCH_TABLES, FINANCIAL_REPORT_SCHEMA_COLS, SYNC_RESULT_SKIPPED_PERMISSION
from data.sync.base import (
    ISyncStrategy,
    SyncResult,
    SyncStatus,
    _get_seasonal_adjustments,
    _is_peak_disclosure_season,
    safe_error,
)
from data.persistence.app_state_service import get_app_state, set_app_state, set_app_state_max
from data.persistence.daos.base_dao import EngineDisposedError
from data.external.tushare_client import TushareAPIPermissionError
from core.i18n import Message
from utils.async_utils import gather_return_exceptions_propagating_cancel
from utils.error_classifier import classify_severity, log_classified
from utils.loop_local import get_loop_local
from utils.config_handler import ConfigHandler
from utils.log_decorators import PerfThreshold, log_async_operation
from utils.time_utils import get_now, parse_date

logger = logging.getLogger(__name__)

# M7.3/M7.4: 循环体取消检查的时间间隔（秒）。
# 项目硬约束："long-running 操作必须每 2 秒检查 cancel_event"。旧实现完全无检查，
# 嵌套循环可运行数小时不响应取消信号，违反 2s 红线。改用 time.monotonic()
# 时间维度测量，参考 data/sync/sw_industry.py 模式。
_CANCEL_CHECK_INTERVAL_SECONDS = 2.0

# UIR-F14-004: 增量披露同步检查点。
# - 检查点为「连续成功披露日」（YYYYMMDD），只在早于该日的全部披露目标均已解决
#   （成功或合法空）后单调推进，经 set_app_state_max 保证 R22 水位单调；
# - pending 为「未解决披露目标」集合（按披露日分组），失败/取消未处理的目标持久化后
#   在后续轮次优先重试，避免被后续成功日跨过；
# - last_sync_date 仅作遥测（最近尝试时间），不再作为增量窗口完成水位。
_FINANCIAL_DISCLOSURE_CHECKPOINT_KEY = "financial_disclosure_checkpoint"
_FINANCIAL_DISCLOSURE_PENDING_KEY = "financial_disclosure_pending"
# D03-03: 披露清单拉取失败（`disclosure_failed`）的日期集合。
# 这类日子当次 `day_targets` 可能为空，无法经 pending（(ts_code, period) 目标）持久化；
# 若只留在内存 blocking_days，重启后会被后续成功日的 last_data_date 永久越过。这里以
# 独立 app_state 键持久化，启动时并入待处理窗口，成功拉取清单后清除。该集合是重试
# 工作列表（非水位），故用覆盖写而非 `set_app_state_max`；水位单调性由检查点保证。
_FINANCIAL_DISCLOSURE_FAILED_DAYS_KEY = "financial_disclosure_failed_days"
# 无检查点（升级/新建）时选定的历史补抓窗口，避免沿用「最近尝试时间」直接跳过旧失败日。
_LEGACY_DISCLOSURE_BACKFILL_DAYS = 30

# R003-D03-02: 披露日「可封闭上界」相对抓取上界（今日）的回退天数。
# 定期报告、业绩预告/快报、分红、回购多在 15:30–23:59 盘后披露并夜间入库，16:00/16:30
# 日更时查询当日清单往往只返回早盘部分。若把当日空返回当作「已完成」封闭检查点，次日
# 从 checkpoint + 1 起跳就永久漏采当日盘后披露。故当日及前一日只抓取落库、不封闭水位。
_SAFE_CLOSE_LAG_DAYS = 1
# 凌晨（hour < 6）运行时前一日的夜间入库可能尚未完成，可封闭上界再回退一天。
_SAFE_CLOSE_EARLY_HOUR = 6


def _safe_close_date(now: datetime.datetime) -> datetime.date:
    """返回「可封闭上界」：只有早于等于该日的披露日才可认为已收齐。

    R003-D03-02/R22: 抓取上界（``now.date()``）与可封闭上界必须分离，二者混用会让
    当日盘后披露被检查点永久越过。时间源统一取调用方传入的 ``get_now()``，便于测试
    冻结时钟，不引入新的隐式全局时间源。

    NOTE(lazy): 未封闭日下一轮整日重扫，不持久化「该日已解决的 target 集合」。
    ceiling: 每次日更约多一天披露目标的 API 调用量（已落库目标经 UPSERT 幂等重写）。
    upgrade: 峰值披露季 Tushare 配额不足或日更时长超阈值时，改为持久化未封闭日的已解决集合。
    """
    lag = _SAFE_CLOSE_LAG_DAYS + (1 if now.hour < _SAFE_CLOSE_EARLY_HOUR else 0)
    return now.date() - datetime.timedelta(days=lag)


# D05-F01: 全量轮次的「未完成股票目标」持久状态。
# 全量按股票处理并以 step4 marker 断点续传；失败股票不写 marker，但批次尾部仍写
# financial_reports 的 last_sync_date（partial 亦作为「最近尝试时间」推进），导致下一轮
# 普通 run 因 last_sync_date 存在转增量，失败股票的历史不再补齐。
# 语义：全量开始处理前登记本轮目标集合；失败/取消/异常时保留；仅全量轮次完全成功
# （无失败股票且未取消）后清空。`_run_impl` 在转增量前优先恢复该轮，复用 step4 marker
# 只重抓未完成股票，不清空成功 marker，也不触碰增量 pending 集合。
_FINANCIAL_FULL_SYNC_PENDING_KEY = "financial_full_sync_pending"

# D05-F02: 增量企业行动（fina_forecast / express / dividend / repurchase）的未解决目标。
# 与披露检查点解耦：检查点只表示「披露日已解决」，不能被改写为「全部数据已完成」。
# 持久化为 {YYYYMMDD: [表名, ...]}；普通失败/保存失败/取消未处理目标保留，成功、
# 契约认可的合法空或明确无权限（skipped_permission）才解除，避免无限重试无权限接口。
_FINANCIAL_CORPORATE_ACTION_PENDING_KEY = "financial_corporate_action_pending"


def _load_pending_corporate_targets(raw) -> dict[str, set[str]]:
    """Load unresolved corporate-action targets: {YYYYMMDD: {table_name, ...}}.

    Invalid/legacy payloads degrade to an empty set (fail-open: the next window
    re-attempts the date, so a failed table is not silently considered complete).
    """
    if not isinstance(raw, str) or not raw:
        return {}
    try:
        payload = json.loads(raw)
    except (TypeError, ValueError):
        logger.warning("[FinancialSync] CorporateAction | Invalid pending payload, resetting to empty.")
        return {}
    if not isinstance(payload, dict):
        return {}
    pending: dict[str, set[str]] = {}
    for day, entries in payload.items():
        if not isinstance(day, str) or not isinstance(entries, list) or _parse_disclosure_day(day) is None:
            continue
        tables = {entry for entry in entries if isinstance(entry, str) and entry in FINANCIAL_BATCH_TABLES}
        if tables:
            pending[day] = tables
    return pending


def _dump_pending_corporate_targets(pending: dict[str, set[str]]) -> str:
    return json.dumps({day: sorted(tables) for day, tables in sorted(pending.items())}, ensure_ascii=False)


def _load_full_sync_pending_stocks(raw) -> set[str]:
    """Load the persisted full-sync unfinished stock targets.

    Invalid/legacy payloads degrade to an empty set: without targets a stale marker
    is indistinguishable from a never-started full round, so the ordinary sync keeps
    its incremental behavior (fail-open; no completed disclosure day is skipped).
    """
    if not isinstance(raw, str) or not raw.strip():
        return set()
    try:
        payload = json.loads(raw)
    except (TypeError, ValueError):
        logger.warning("[FinancialSync] FullSync | Invalid pending target payload, ignoring.")
        return set()
    if not isinstance(payload, list):
        return set()
    return {code for code in payload if isinstance(code, str) and code}


def _dump_full_sync_pending_stocks(stocks: set[str]) -> str:
    return json.dumps(sorted(stocks), ensure_ascii=False)


def _parse_disclosure_checkpoint(raw) -> datetime.date | None:
    """Parse the persisted contiguous-complete disclosure checkpoint (YYYYMMDD)."""
    if not isinstance(raw, str) or not raw.strip():
        return None
    try:
        return datetime.datetime.strptime(raw.strip(), "%Y%m%d").date()  # noqa: DTZ007  YYYYMMDD 业务日期字符串无时区语义
    except ValueError:
        logger.warning("[FinancialSync] Checkpoint | Invalid disclosure checkpoint %r, ignoring.", raw)
        return None


def _parse_disclosure_day(day: str) -> datetime.date | None:
    try:
        return datetime.datetime.strptime(day, "%Y%m%d").date()  # noqa: DTZ007  YYYYMMDD 业务日期字符串无时区语义
    except (TypeError, ValueError):
        return None


def _load_pending_disclosure_targets(raw) -> dict[str, set[tuple[str, str]]]:
    """Load unresolved disclosure targets: {YYYYMMDD: {(ts_code, period), ...}}.

    Invalid/legacy payloads degrade to an empty set (fail-open: the day is re-fetched
    from the checkpoint, so no completed day is skipped).
    """
    if not isinstance(raw, str) or not raw:
        return {}
    try:
        payload = json.loads(raw)
    except (TypeError, ValueError):
        logger.warning("[FinancialSync] Checkpoint | Invalid pending disclosure payload, resetting to empty.")
        return {}
    if not isinstance(payload, dict):
        return {}
    pending: dict[str, set[tuple[str, str]]] = {}
    for day, entries in payload.items():
        if not isinstance(day, str) or not isinstance(entries, list) or _parse_disclosure_day(day) is None:
            continue
        targets = {
            (entry["ts_code"], entry["period"])
            for entry in entries
            if isinstance(entry, dict)
            and isinstance(entry.get("ts_code"), str)
            and isinstance(entry.get("period"), str)
        }
        if targets:
            pending[day] = targets
    return pending


def _dump_pending_disclosure_targets(pending: dict[str, set[tuple[str, str]]]) -> str:
    return json.dumps(
        {
            day: [{"ts_code": code, "period": period} for code, period in sorted(targets)]
            for day, targets in sorted(pending.items())
        },
        ensure_ascii=False,
    )


def _load_disclosure_failed_days(raw) -> set[datetime.date]:
    """Load persisted days whose disclosure-list fetch failed and must be re-fetched.

    Invalid/legacy payloads degrade to an empty set (fail-open: the disclosure
    checkpoint is not advanced past an unresolved day, so the next round re-attempts
    it from the checkpoint window).
    """
    if not isinstance(raw, str) or not raw:
        return set()
    try:
        payload = json.loads(raw)
    except (TypeError, ValueError):
        logger.warning("[FinancialSync] Checkpoint | Invalid disclosure failed-days payload, resetting to empty.")
        return set()
    if not isinstance(payload, list):
        return set()
    return {d for d in (_parse_disclosure_day(day) for day in payload if isinstance(day, str)) if d is not None}


def _dump_disclosure_failed_days(days: set[datetime.date]) -> str:
    return json.dumps(sorted(day.strftime("%Y%m%d") for day in days), ensure_ascii=False)


def _status_data_date(status: dict | None) -> datetime.date | None:
    """已确认数据水位：只读 ``last_data_date``（由成功完成态写入）。

    失败 / 取消 / 权限跳过 / 部分完成 / 未确认空返回等非成功状态只推进
    ``last_sync_date``（最近尝试日），其 ``last_data_date`` 可能为 NULL（非成功首插），
    禁止回退 ``last_sync_date`` 把尝试日当作水位（D2-02）。仅存量记录（无状态判定
    字段）或成功态保留回退，以维持增量窗口兼容。
    """
    if not status:
        return None
    raw = status.get("last_data_date")
    if raw is None or pd.isna(raw):
        status_value = status.get("status")
        # 白名单式回退：只允许「无状态字段的存量记录」与「成功态」，其余一律拒绝。
        if isinstance(status_value, str) and status_value and status_value != "success":
            return None
        raw = status.get("last_sync_date")
    if raw is None or pd.isna(raw):
        return None
    try:
        return parse_date(raw).date()
    except (TypeError, ValueError):
        logger.warning("[FinancialSync] Checkpoint | Failed to parse sync status date %r, using backfill window.", raw)
        return None


def _dedup_financial_df(df: pd.DataFrame) -> pd.DataFrame:
    """
    Deduplicate financial DataFrame by full version key (end_date + ann_date).

    DATA-05: 保留同一报告期（end_date）的全部公告版本（ann_date），不再按 end_date
    去重，使财报更正/追溯调整能被持久化而非 UPSERT 覆盖。主键已扩展为
    (ts_code, end_date, ann_date)，同一 (end_date, ann_date) 只保留一行即可。

    D03-02: Tushare 财报对同一 (ts_code, end_date, ann_date) 会返回合并（1）/
    单季（2/4）/母公司（6）等多口径行，更正版本另以 update_flag=1 标记。
    ``financial_reports`` 主键不含 report_type，因此：
    1. 存在 report_type 列且含合并口径时，先过滤为 "1"（防御上游混合口径数据）；
    2. 存在 update_flag 列时将其加入排序键，升序 keep="last" 确定性保留更正后的
       合并报表，消除对上游行序的依赖（R24 数据正确性）。

    For DataFrames with 'ann_date' column, sorts by [end_date, ann_date, ...] ascending
    and keeps the last row per (end_date, ann_date). This preserves every disclosed
    version; identical duplicated rows (same end_date + ann_date) collapse to one.

    For DataFrames without 'ann_date', falls back to simple end_date dedup (no
    version dimension available on the payload).
    """
    if df is None or df.empty:
        return df

    if "report_type" in df.columns:
        # Tushare 以字符串返回；兼容上游/测试可能出现的数值类型（1 / 1.0 / "1"）。
        is_merged = pd.to_numeric(df["report_type"], errors="coerce") == 1
        if bool(is_merged.any()):
            df = df.loc[is_merged.to_numpy()]

    if "ann_date" in df.columns:
        sort_cols = ["end_date", "ann_date"]
        ordered = df
        temp_cols: list[str] = []
        if "report_type" in ordered.columns:
            # 过滤后仅在无合并口径的兜底数据中仍可能多值；数值化后排序避免混合类型比较异常。
            ordered = ordered.assign(__d03_02_report_type_sort=pd.to_numeric(ordered["report_type"], errors="coerce"))
            sort_cols.append("__d03_02_report_type_sort")
            temp_cols.append("__d03_02_report_type_sort")
        if "update_flag" in ordered.columns:
            # 统一转字符串排序，避免混合类型比较异常；na_position="first" 使缺失
            # 标志排在前，keep="last" 优先保留非空/更正（"1"）版本。
            ordered = ordered.assign(__d03_02_update_flag_sort=ordered["update_flag"].astype("string"))
            sort_cols.append("__d03_02_update_flag_sort")
            temp_cols.append("__d03_02_update_flag_sort")
        result = ordered.sort_values(by=sort_cols, ascending=True, na_position="first").drop_duplicates(
            subset=["end_date", "ann_date"], keep="last"
        )
        if temp_cols:
            result = result.drop(columns=temp_cols)
        return result
    return df.sort_values("end_date").drop_duplicates(subset=["end_date"], keep="last")


class FinancialSyncStrategy(ISyncStrategy):
    """
    Strategy for syncing financial reports and fundamental data.
    """

    def __init__(self, context):
        super().__init__(context)
        self._lazy_event = None  # ST-01: Lazy init
        self._tasks_lock = threading.Lock()
        self._active_tasks = set()

    def _get_request_delay(self, is_heavy: bool) -> float:
        """Read request delay from injected provider or fall back to ConfigHandler."""
        provider = self.context.request_delay_provider
        if provider is not None:
            return provider(is_heavy)
        return ConfigHandler.get_sync_request_delay(is_heavy=is_heavy)

    def _cancel_requested(self) -> bool:
        """协作取消信号（本地 shutdown 事件 + 宿主轮次 cancel_event）。

        只读 ``_shutdown_event``：它在 ``_run_impl`` 开头 clear，并按事件循环隔离。
        不参与判定基类 ``_cancelled``——该标志在 cancel() 后不会复位（策略对象随
        DataProcessor 复用），纳入判定会让后续普通 run 永久 cancelled。

        D03-08：宿主 ``initialize_system`` / ``stop()`` 仅向 ``context.cancel_event``
        注入取消信号（不调用 ``cancel()``），故必须同时读取 ``_host_cancelled()``，
        否则本策略完全无法响应宿主轮次取消。
        """
        return self._shutdown_event.is_set() or self._host_cancelled()

    def _mark_cancelled(self, result: SyncResult, stage: str) -> None:
        """把协作退出统一映射为 ``SyncResult(cancelled)``（ADR-0018 C14）。

        真正的 ``asyncio.CancelledError`` 仍由 ``_run_impl`` 记录状态后向上抛出（R2）。
        """
        result.status = SyncStatus.CANCELLED.value
        logger.debug("[FinancialSync] %s | Cooperative cancellation mapped to cancelled.", stage)

    async def _record_cancelled_watermark(self, result: SyncResult, stage: str) -> None:
        """协作退出时提交 cancelled 状态，且不推进成功水位。

        ``update_sync_status`` 只对 ``status='success'`` 推进 ``last_data_date``（R22），
        因此这里显式写 cancelled 只记录本次尝试被取消，不会把未完成范围伪装成已完成
        的成功水位。
        """
        self._mark_cancelled(result, stage)
        await self.context.cache.sync_dao.update_sync_status(
            "financial_reports",
            get_now().date(),
            result.added,
            status=SyncStatus.CANCELLED.value,
        )

    @property
    def _shutdown_event(self):
        """Get or create shutdown event dynamically per event loop."""

        def _factory():
            return asyncio.Event()

        return get_loop_local("fina_shutdown_evt", _factory)

    def cancel(self):
        """Signal cancellation."""
        super().cancel()
        try:
            self._shutdown_event.set()
        except RuntimeError:
            logger.debug("[FinancialSync] Shutdown event unavailable (no event loop).")
        logger.debug("[FinancialSync] Stop | Cancellation signal received.")
        with self._tasks_lock:
            for task in self._active_tasks:
                if not task.done():
                    task.cancel()

    @log_async_operation(threshold_ms=PerfThreshold.DB_SINGLE_QUERY)
    async def _get_effective_trade_date(self) -> datetime.date:
        """Prefer the latest closed trade date for default sync windows.

        review03-C14: 委托共享回退链（交易日历服务 → 已同步行情最大日期 → 显式抛错），
        不再回退到本地日历日。
        """
        from data.domain_services.trade_calendar_service import get_effective_trade_date

        return await get_effective_trade_date(getattr(self.context, "processor", None))

    @log_async_operation(
        operation_name="FinancialSyncStrategy.run",
        threshold_ms=PerfThreshold.DB_BULK_IO,
    )
    async def _run_impl(
        self,
        periods: list[str] | None = None,
        force: bool = False,
        progress_callback=None,
        **kwargs,
    ) -> SyncResult:
        """
        Main entry point. Decides between Full vs Incremental sync.
        Note: Cancellation is handled via cancel() method called by DataProcessor.request_cancel()
        """
        # D2-08 / D03-08：宿主轮次 cancel_event 已置位时直接以 cancelled 终态返回，
        # 不得先 clear() 本地事件再继续（会抹掉已生效的取消，继续发起请求）。
        if self._host_cancelled():
            result = SyncResult()
            result.status = SyncStatus.CANCELLED.value
            logger.info("[FinancialSync] Run | ⏹️ 轮次取消信号已置位，跳过本轮同步。")
            return result
        self._shutdown_event.clear()
        result = SyncResult()

        try:
            should_full_sync = False
            if periods is not None:
                should_full_sync = True
                logger.debug("[FinancialSync] Strategy | Full Sync (manual periods)")
            elif force:
                should_full_sync = True
                logger.debug("[FinancialSync] Strategy | Full Sync (force=True)")
            else:
                status = await self.context.cache.sync_dao.get_sync_status("financial_reports")
                if not status or not status.get("last_sync_date"):
                    should_full_sync = True
                    logger.debug("[FinancialSync] Strategy | Full Sync (first run)")
                else:
                    # D05-F01: 上一轮全量未完成（失败/取消/中断）时优先恢复全量。
                    # 已有 last_sync_date 只说明「尝试过」，不代表全部股票已完成；
                    # 继续走增量会让失败股票永远不再补齐。
                    full_pending = _load_full_sync_pending_stocks(
                        await get_app_state(
                            getattr(self.context.cache, "engine", None),
                            _FINANCIAL_FULL_SYNC_PENDING_KEY,
                        )
                    )
                    if full_pending:
                        should_full_sync = True
                        logger.info(
                            "[FinancialSync] Strategy | Full Sync (resuming unfinished full sync, %s stock(s))",
                            len(full_pending),
                        )

            if should_full_sync:
                await self._run_full_sync(
                    periods,
                    progress_callback,
                    force=force,
                    result_accumulator=result,
                )
            else:
                await self._run_incremental_sync(
                    progress_callback,
                    result_accumulator=result,
                )

        except asyncio.CancelledError:
            result.status = "cancelled"
            raise
        except EngineDisposedError:
            logger.warning("[FinancialSync] Run | Engine disposed, stopping sync.")
            result.status = "failed"
            result.errors.append("Engine disposed during sync")
            raise
        except Exception as e:
            severity = classify_severity(e, context="general")
            error_info = log_classified(
                logger,
                e,
                "general",
                "[FinancialSync] Run | failed (%s): %s",
                exc_info=True,
            )
            if severity == "system":
                raise
            result.status = "failed"
            result.errors.append(error_info["message_key"])

        return result

    @log_async_operation(threshold_ms=PerfThreshold.DB_BULK_IO)
    async def _run_full_sync(
        self,
        periods,
        progress_callback,
        force,
        result_accumulator: SyncResult,
    ):
        """
        Redirects to sync_comprehensive_fundamentals.
        Note: 'periods' argument was historically used but the new comprehensive sync
        fetching usually covers a wide range or latest.
        If specific periods are requested, we might need to adjust logic,
        but existing DataProcessor.sync_comprehensive_fundamentals fetches by stock, not by period.

        The 'periods' arg in original valid for 'sync_financial_reports' but 'sync_comprehensive_fundamentals'
        ignores it and fetches EVERYTHING for active stocks.
        We will stick to the robust 'sync_comprehensive_fundamentals' logic.
        """
        if self._cancel_requested():
            await self._record_cancelled_watermark(result_accumulator, "FullSync")
            return

        logger.debug(
            "[FinancialSync] FullSync | Starting comprehensive fundamentals (force=%s)...",
            force,
        )

        # Local accumulators for aux tables (NOT self variables to avoid AttributeError)
        total_mainbz_rows = 0
        total_audit_rows = 0
        # M-DATA-11/D1: 可恢复失败股票计数，批次结束后反映到 SyncResult（S17 同模式）
        failed_stock_count = 0
        _counter_lock = get_loop_local("financial_counter_lock", asyncio.Lock)

        # Force Logic: Reset sync status for resume
        if force:
            logger.debug(
                "[FinancialSync] FullSync | Force mode: Clearing previous sync status...",
            )
            await self.context.cache.sync_dao.clear_step4_sync_status()

        # 1. Get Stock List
        df_basic = await self.context.cache.stock_dao.get_stock_basic()
        if df_basic.empty:
            logger.error(
                "[FinancialSync] FullSync | ❌ No stocks found. Run Stock Basic sync first.",
            )
            result_accumulator.errors.append("No stocks found in cache")
            result_accumulator.status = "failed"
            return

        # DAT-04: 财务同步股票池覆盖「曾经在市」股票（list_status IN ('L','D')），
        # 消除基本面生存者偏差。stock_basic 已由 data_processor.sync_stock_basic
        # 通过 get_stock_basic_all() 同步 L/D 双状态，此处直接按状态过滤。
        df_pool = df_basic[df_basic["list_status"].isin(["L", "D"])]
        all_stocks = set(df_pool["ts_code"].tolist())
        total_stocks = len(all_stocks)

        # 2. Concurrency Control
        concurrency_factor, _ = _get_seasonal_adjustments()
        concurrency = max(1, ConfigHandler.get_sync_max_concurrent_heavy() // concurrency_factor)
        semaphore = asyncio.Semaphore(concurrency)

        # 3. Data-as-State Resume Logic
        synced_stocks = await self.context.cache.sync_dao.get_completed_step4_stocks(
            sync_version=1,
        )

        # === [断点续传逻辑增强验证] ===
        # 找出虽然标记为完成，但实际期数不够的残缺股票
        MIN_PERIODS = ConfigHandler.get_sync_integrity_config().get("financial_min_periods", 4)
        incomplete_stocks = await self.context.cache.get_incomplete_financial_stocks(MIN_PERIODS)

        if incomplete_stocks:
            logger.info(
                "[FinancialSync] IntegrityCheck | Found %s "
                "conceptually complete but actually incomplete stocks. Forcing re-sync.",
                len(incomplete_stocks),
            )
            synced_stocks = set(synced_stocks) - incomplete_stocks
        # ===================================

        pending_stocks = sorted([s for s in all_stocks if s not in synced_stocks])
        skipped_count = total_stocks - len(pending_stocks)
        engine = getattr(self.context.cache, "engine", None)

        # Update result stats
        result_accumulator.updated += skipped_count  # Technically skipped, but "done"

        if skipped_count > 0:
            logger.debug(
                "[FinancialSync] FullSync | Resume: %s done, %s pending",
                skipped_count,
                len(pending_stocks),
            )

        if not pending_stocks:
            logger.debug("[FinancialSync] FullSync | All stocks already synced.")
            # D05-F01: 没有待处理股票即本轮全量无未完成目标，清理可能残留的未完成态。
            # D05-002：关键断点清理须确认落库，写失败不推进完成。
            await set_app_state(engine, _FINANCIAL_FULL_SYNC_PENDING_KEY, "[]", strict=True)
            if progress_callback:
                progress_callback(
                    total_stocks,
                    total_stocks,
                    Message(
                        "progress_sync_fundamentals",
                        {"current": total_stocks, "total": total_stocks, "stock_key": "status_ready"},
                    ),
                )
            return

        # D05-F01: 开始处理前登记本轮全量目标。失败/取消/进程中断时该状态保留，
        # 下一轮普通 run 据此回到全量断点续传（step4 marker 负责排除已完成股票）。
        await set_app_state(
            engine,
            _FINANCIAL_FULL_SYNC_PENDING_KEY,
            _dump_full_sync_pending_stocks(set(pending_stocks)),
            strict=True,
        )

        completed_count = skipped_count

        end_date = await self._get_effective_trade_date()
        years = ConfigHandler.get_init_history_years()
        rough_start_date = end_date - datetime.timedelta(days=int(250 * years * 2.0))
        all_dates = await self.context.processor.trade_calendar.get_trade_dates(  # type: ignore[union-attr]
            start_date=rough_start_date,
            end_date=end_date,
        )
        start_date = (
            all_dates[-(250 * years)]
            if len(all_dates) >= (250 * years)
            else (all_dates[0] if all_dates else (end_date - datetime.timedelta(days=365 * years)))
        )

        all_dates = []
        curr_dt = parse_date(start_date)
        end_dt_obj = parse_date(end_date)
        while curr_dt <= end_dt_obj:
            all_dates.append(curr_dt.strftime("%Y%m%d"))
            curr_dt += datetime.timedelta(days=1)

        # Inner processing function
        async def process_one_stock(ts_code):
            nonlocal completed_count, total_mainbz_rows, total_audit_rows, failed_stock_count
            if self._cancel_requested():
                return

            processed = False
            try:
                async with semaphore:
                    if self._cancel_requested():
                        return

                    processed = True
                    has_error = False

                    try:
                        df_merged, aux_counts = await self._fetch_comprehensive_financial_data(
                            ts_code,
                            start_date=start_date,
                            end_date=end_date,
                        )

                        async with _counter_lock:
                            total_mainbz_rows += aux_counts["mainbz"]
                            total_audit_rows += aux_counts["audit"]

                        # M-DATA-11/D1: fetch 内部对 recoverable 失败降级返回
                        # (None/部分df, core_failed=True)，此非合法空数据。计入失败
                        # 并按「incomplete, pending retry」处理：不保存残缺数据、
                        # 不标记完成，允许下次重试补全。
                        if aux_counts.get("core_failed"):
                            has_error = True
                            failed_stock_count += 1

                        if df_merged is not None and not df_merged.empty:
                            for col in FINANCIAL_REPORT_SCHEMA_COLS:
                                if col not in df_merged.columns:
                                    df_merged[col] = None

                    except (AttributeError, NameError, TypeError, ImportError):
                        raise
                    except EngineDisposedError:
                        raise
                    except Exception as e:
                        has_error = True
                        severity = classify_severity(e, context="general")
                        log_classified(
                            logger,
                            e,
                            "general",
                            "[FinancialSync] StockSync | Failed (%s): %s for %s",
                            ts_code,
                            exc_info=True,
                        )
                        if severity == "system":
                            raise
                        # M-DATA-11/D1: recoverable/operational 失败计入 failed_stock_count，
                        # 由批次结束后统一反映到 SyncResult（S17 增量同模式），避免
                        # 「有失败但 status=success」假终态。
                        failed_stock_count += 1

                    if self._cancel_requested():
                        return

                    if not has_error:
                        has_actual_data = df_merged is not None and not df_merged.empty
                        if has_actual_data:
                            async with self.context.cache.financial_transaction() as tx_conn:
                                await self.context.cache.financial_dao.save_financial_reports(
                                    df_merged[FINANCIAL_REPORT_SCHEMA_COLS],  # type: ignore[optional-subscript]
                                    conn=tx_conn,
                                )
                                await self.context.cache.sync_dao.mark_stock_step4_completed(
                                    ts_code,
                                    sync_version=1,
                                    conn=tx_conn,
                                )
                            result_accumulator.added += 1
                        else:
                            logger.info(
                                "[FinancialSync] StockSync | %s returned empty data (suspended/delisted/no report yet). "
                                "NOT marking complete to allow future retry.",
                                ts_code,
                            )
                    else:
                        logger.debug("[FinancialSync] StockSync | %s incomplete, pending retry.", ts_code)

            except EngineDisposedError:
                raise
            except Exception as e:
                severity = classify_severity(e, context="general")
                log_classified(
                    logger,
                    e,
                    "general",
                    "[FinancialSync] StockSync | Failed (%s): %s for %s",
                    ts_code,
                    exc_info=True,
                )
                if severity == "system":
                    raise
                # M-DATA-11/D1: 内层 try 之外的 save/进度阶段 recoverable 失败
                # 同样计入 failed_stock_count，避免「save 失败仅记日志无痕」。
                failed_stock_count += 1

            # Per-stock progress update (advance progress bar for processed stocks)
            if processed:
                async with _counter_lock:
                    completed_count += 1
                if progress_callback and completed_count % 5 == 0:
                    # Stock phase occupies 0→80% of Step 4 progress
                    pct = int(completed_count / total_stocks * 80)
                    progress_callback(
                        pct,
                        100,
                        Message(
                            "progress_sync_fundamentals",
                            {"current": completed_count, "total": total_stocks, "stock": ts_code},
                        ),
                    )

        # Batch execution
        batch_size = ConfigHandler.get_sync_full_batch_size()
        cancelled_during_stocks = False
        for i in range(0, len(pending_stocks), batch_size):
            if self._cancel_requested():
                cancelled_during_stocks = True
                logger.debug("[FinancialSync] FullSync | Cancelled before batch offset=%s.", i)
                break

            batch = pending_stocks[i : i + batch_size]
            tasks = [asyncio.create_task(process_one_stock(code)) for code in batch]

            with self._tasks_lock:
                self._active_tasks.update(tasks)

            try:
                stock_results = await gather_return_exceptions_propagating_cancel(*tasks)
                # R5: 显式传播 EngineDisposedError，避免被静默吞没。
                # M-DATA-11/D1: process_one_stock 对系统级异常（severity==system 与
                # AttributeError/NameError/TypeError/ImportError 编程错误）会 re-raise，
                # 经 gather 封装转为返回值；旧实现仅回检 EngineDisposedError，其余系统级
                # 异常被静默丢弃（失败无痕、result_accumulator 保持 success 假终态）。
                # 对齐 historical.sync_daily_market_snapshot 的统一回检：BaseException 一律重抛。
                for sr in stock_results:
                    if isinstance(sr, BaseException):
                        raise sr
            finally:
                with self._tasks_lock:
                    self._active_tasks.difference_update(tasks)

        # 协作取消：股票范围未完整处理，不得进入企业行动阶段，也不得写成功水位。
        # 已提交批次的 step4 marker 保留（不回退），全量未完成态保留供下轮恢复。
        if cancelled_during_stocks:
            await self._record_cancelled_watermark(result_accumulator, "FullSync stocks")
            return

        # M-DATA-11/D1: 批次结束后把可恢复失败反映到 SyncResult（S17 增量同模式），
        # 避免「失败股票仅记日志但 result_accumulator 恒 success」。不覆盖更严重终态。
        if failed_stock_count > 0 and result_accumulator.status not in (
            SyncStatus.FAILED.value,
            SyncStatus.CANCELLED.value,
        ):
            result_accumulator.status = SyncStatus.PARTIAL.value
            result_accumulator.errors.append(
                f"FinancialSync: {failed_stock_count}/{total_stocks} stock(s) failed during full sync"
            )

        # Batch phase: corporate actions sync (serial, AFTER stock loop to avoid API contention)
        logger.debug(
            "[FinancialSync] BatchSync | Starting corporate actions batch phase...",
        )

        # Update sync status for aux tables (after all stocks processed)
        today = get_now().date()
        if total_mainbz_rows > 0:
            await self.context.cache.sync_dao.update_sync_status(
                "fina_mainbz",
                today,
                total_mainbz_rows,
            )
            logger.debug("[FinancialSync] fina_mainbz total: %s", total_mainbz_rows)

        if total_audit_rows > 0:
            await self.context.cache.sync_dao.update_sync_status(
                "fina_audit",
                today,
                total_audit_rows,
            )
            logger.debug("[FinancialSync] fina_audit total: %s", total_audit_rows)

        def batch_progress(current, total, msg):
            if progress_callback:
                # Batch phase occupies 80→100% of Step 4 progress
                pct = 80 + int(current / max(total, 1) * 20)
                progress_callback(pct, 100, msg)

        corporate_completed = await self._sync_corporate_actions_by_date(
            all_dates, batch_progress, result_accumulator=result_accumulator
        )
        if not corporate_completed:
            # 企业行动阶段协作退出：必要范围（股票 + 企业行动）未完整完成，
            # 同样不得推进成功水位；全量未完成态保留供下轮恢复。
            await self._record_cancelled_watermark(result_accumulator, "FullSync corporate actions")
            return

        # M-DATA-11/D4: 全量完成后写 financial_reports 同步状态。旧实现从不写该表
        # sync_status：a) _run_impl 增量分支（依赖 last_sync_date 存在）对新装用户永不可达，
        # 每次都退化为全量遍历；b) should_sync_financials 的 30 天/财报季节流判定失效。
        # record_count 记完成股票数（全量以股票为处理单元，非行数口径）；有失败记 partial
        # （partial 不推进 last_data_date，下次增量窗口将覆盖当日重试，UPSERT 幂等）。
        _full_status = (
            SyncStatus.PARTIAL.value
            if failed_stock_count > 0 or result_accumulator.status == SyncStatus.PARTIAL.value
            else "success"
        )
        await self.context.cache.sync_dao.update_sync_status(
            "financial_reports",
            today,
            result_accumulator.added,
            status=_full_status,
        )

        # D05-F01: 未完成目标态只描述「股票层面未完成」：无失败股票才清理。
        # 取消/异常已在上面提前返回并保留未完成态，供后续普通 run 优先恢复。
        if failed_stock_count == 0:
            await set_app_state(engine, _FINANCIAL_FULL_SYNC_PENDING_KEY, "[]", strict=True)

    @log_async_operation(threshold_ms=PerfThreshold.DB_BULK_IO)
    async def _run_incremental_sync(
        self,
        progress_callback,
        result_accumulator: SyncResult,
    ):
        """
        Incremental Sync: Query disclosure date.

        UIR-F14-004/R21/R22: 增量窗口起点为「连续成功披露日」检查点（app_state），
        而非最近尝试时间（last_sync_date 仅作遥测）。逐 target 显式返回
        success/empty/failed；失败或取消未处理的目标写入 pending 集合并在后续轮次
        优先重试。检查点仅当早于候选日的全部披露目标均已解决后才单调推进，因此
        任一失败日不会被后续成功日跨过。

        R003-D03-02：抓取上界（今日）与可封闭上界（``_safe_close_date``）分离。当日
        与前一日的披露清单在 16:00/16:30 日更时尚未收齐（盘后 15:30–23:59 披露、夜间
        入库），这些日子照常抓取并幂等 UPSERT，但不写 success 水位、不推进检查点，
        避免次日从 checkpoint + 1 起跳永久漏采盘后披露。
        """
        if self._cancel_requested():
            await self._record_cancelled_watermark(result_accumulator, "Incremental")
            return

        # Local accumulators for aux tables (NOT self variables to avoid AttributeError)
        total_mainbz_rows = 0
        total_audit_rows = 0

        engine = getattr(self.context.cache, "engine", None)
        status = await self.context.cache.sync_dao.get_sync_status("financial_reports")
        checkpoint = _parse_disclosure_checkpoint(await get_app_state(engine, _FINANCIAL_DISCLOSURE_CHECKPOINT_KEY))
        pending = _load_pending_disclosure_targets(await get_app_state(engine, _FINANCIAL_DISCLOSURE_PENDING_KEY))
        # D03-03: 上次披露清单拉取失败的日期必须持久恢复，否则无检查点冷启动时会被
        # 后续成功日推进的 last_data_date 永久越过（全市场披露财报漏同步）。
        disclosure_failed_days = _load_disclosure_failed_days(
            await get_app_state(engine, _FINANCIAL_DISCLOSURE_FAILED_DAYS_KEY)
        )
        # D05-F02: 企业行动 pending 与披露检查点独立；即使窗口为空也必须先恢复，
        # 否则检查点越过失败日后旧失败表永远不再补抓。
        corporate_pending = _load_pending_corporate_targets(
            await get_app_state(engine, _FINANCIAL_CORPORATE_ACTION_PENDING_KEY)
        )

        run_started_at = get_now()
        # R003-D03-02/R22: 抓取上界（today_date）与可封闭上界（safe_close_date）分离——
        # 窗口照常抓到 today_date，但只有 day <= safe_close_date 才允许封闭检查点与成功水位。
        today_date = run_started_at.date()
        safe_close_date = _safe_close_date(run_started_at)
        if checkpoint is not None:
            window_start = checkpoint + datetime.timedelta(days=1)
        else:
            # 无检查点（升级/新建）：以 sync_status 的业务水位选窗口，但至少回看固定
            # 历史窗口，避免沿用「最近尝试时间」语义直接跳过旧失败披露日。
            backfill_floor = today_date - datetime.timedelta(days=_LEGACY_DISCLOSURE_BACKFILL_DAYS)
            legacy_date = _status_data_date(status)
            if legacy_date is not None and legacy_date + datetime.timedelta(days=1) > backfill_floor:
                window_start = legacy_date + datetime.timedelta(days=1)
            else:
                if legacy_date is not None:
                    logger.warning(
                        "[FinancialSync] Checkpoint | No disclosure checkpoint and legacy data date %s is stale; "
                        "backfilling last %s days.",
                        legacy_date,
                        _LEGACY_DISCLOSURE_BACKFILL_DAYS,
                    )
                window_start = backfill_floor

        window_days: list[datetime.date] = []
        curr_date = window_start
        while curr_date <= today_date:
            window_days.append(curr_date)
            curr_date += datetime.timedelta(days=1)

        pending_days = {d for d in (_parse_disclosure_day(day) for day in pending) if d is not None}
        days_to_process = sorted(set(window_days) | pending_days | disclosure_failed_days)
        if not days_to_process and not corporate_pending:
            logger.debug("[FinancialSync] Incremental | Data already up-to-date")
            return

        dates_to_sync = [day.strftime("%Y%m%d") for day in days_to_process]
        total_saved = 0

        concurrency_factor, delay_multiplier = _get_seasonal_adjustments()
        base_concurrency = ConfigHandler.get_sync_max_concurrent_heavy()
        adjusted_concurrency = max(1, base_concurrency // concurrency_factor)
        base_delay = self._get_request_delay(is_heavy=False)
        adjusted_delay = base_delay * delay_multiplier

        if _is_peak_disclosure_season():
            logger.info(
                "[FinancialSync] Peak disclosure season detected. Adjusting concurrency: %s → %s, delay: %ss → %ss",
                base_concurrency,
                adjusted_concurrency,
                base_delay,
                adjusted_delay,
            )

        semaphore = asyncio.Semaphore(adjusted_concurrency)
        # Incremental 半批：使用 sync_batch_size // 2 降低 429 风险（高峰期披露密集，单日 target 量大）。
        _BATCH_SIZE = max(5, ConfigHandler.get_sync_batch_size() // 2)

        async def sync_one_target(ts_code: str, period: str) -> dict:
            """Fetch/save one disclosure target; returns explicit success/empty/failed."""
            result = {"status": "failed", "saved": 0, "mainbz": 0, "audit": 0}

            async with semaphore:
                try:
                    await asyncio.sleep(adjusted_delay)
                    df, aux_counts = await self._fetch_comprehensive_financial_data(
                        ts_code,
                        period=period,
                    )

                    result["mainbz"] = aux_counts["mainbz"]
                    result["audit"] = aux_counts["audit"]

                    if aux_counts.get("core_failed"):
                        # 部分 core 表失败不得当全字段完整：不落库残缺数据，保留待重试。
                        logger.warning(
                            "[FinancialSync] Incremental | Core tables incomplete for %s period=%s; pending retry.",
                            ts_code,
                            period,
                        )
                        return result

                    if df is not None and not df.empty:
                        for col in FINANCIAL_REPORT_SCHEMA_COLS:
                            if col not in df.columns:
                                df[col] = None

                        count = await self.context.cache.financial_dao.save_financial_reports(
                            df[FINANCIAL_REPORT_SCHEMA_COLS],
                        )
                        # 事务/保存成功后才算解决；保存异常由下方 except 归为 failed。
                        # 非空载荷却零落库（如表未注册/主键缺失返回 0）视为未解决，不宣称完整。
                        if isinstance(count, int) and count > 0:
                            result["saved"] = count
                            result["status"] = "success"
                        else:
                            logger.warning(
                                "[FinancialSync] Incremental | Save persisted no rows for %s period=%s; pending retry.",
                                ts_code,
                                period,
                            )
                    else:
                        # 取数成功且无数据：合法空（未披露/无报告），与失败严格区分。
                        result["status"] = "empty"
                except EngineDisposedError:
                    raise
                except Exception as e:
                    severity = classify_severity(e, context="general")
                    log_classified(
                        logger,
                        e,
                        "general",
                        "[FinancialSync] Incremental | Failed (%s): %s for %s period=%s",
                        ts_code,
                        period,
                        exc_info=True,
                    )
                    if severity == "system":
                        raise

            return result

        # M7.6: day 循环转时间维度取消检查（每 2s），参考 sw_industry.py 模式。
        # 旧实现每迭代检查，快速迭代时冗余开销；慢迭代（单日 5-30s）时不影响响应。
        last_cancel_check = time.monotonic()
        # 本轮已处理但未解决的披露日，用于阻止检查点跨过失败日。
        blocking_days: set[datetime.date] = set()
        pending_dirty = False
        failed_days_dirty = False
        cancelled = False

        try:
            for day in days_to_process:
                now = time.monotonic()
                if now - last_cancel_check >= _CANCEL_CHECK_INTERVAL_SECONDS:
                    last_cancel_check = now
                    if self._cancel_requested():
                        logger.debug("[FinancialSync] Incremental | Cancelled during day loop.")
                        cancelled = True
                        break

                day_str = day.strftime("%Y%m%d")
                day_targets: list[tuple[str, str]] = []
                seen_targets: set[tuple[str, str]] = set()
                # pending 目标优先重试，不受当日披露清单变化影响。
                for ts_code, period in sorted(pending.get(day_str, set())):
                    if (ts_code, period) not in seen_targets:
                        seen_targets.add((ts_code, period))
                        day_targets.append((ts_code, period))

                disclosure_failed = False
                try:
                    df_disclosure = await self.context.api.get_disclosure_date(date=day_str)
                except EngineDisposedError:
                    raise
                except Exception as e:
                    severity = classify_severity(e, context="general")
                    log_classified(
                        logger,
                        e,
                        "general",
                        "[FinancialSync] Incremental | Disclosure fetch failed (%s): %s for %s",
                        day_str,
                        exc_info=True,
                    )
                    if severity == "system":
                        raise
                    disclosure_failed = True
                    df_disclosure = None

                # D03-03: 披露清单拉取失败必须持久化，供下次启动重拉；成功拉到清单后
                # 该日不再需要重拉（当日具体未解决 target 由 pending 独立追踪）。
                if disclosure_failed:
                    if day not in disclosure_failed_days:
                        disclosure_failed_days.add(day)
                        failed_days_dirty = True
                elif day in disclosure_failed_days:
                    disclosure_failed_days.discard(day)
                    failed_days_dirty = True

                if df_disclosure is not None and not df_disclosure.empty:
                    for item in df_disclosure[["ts_code", "end_date"]].drop_duplicates().to_dict("records"):
                        pair = (item["ts_code"], item["end_date"])
                        if not all(isinstance(v, str) for v in pair):
                            # 残缺披露行无法构成可解析的待补目标，跳过以免污染 pending。
                            logger.warning("[FinancialSync] Incremental | Skip malformed disclosure row: %s", item)
                            continue
                        if pair not in seen_targets:
                            seen_targets.add(pair)
                            day_targets.append(pair)

                day_saved = 0
                attempted: set[tuple[str, str]] = set()
                failed_targets: set[tuple[str, str]] = set()
                cancelled_mid_day = False

                for batch_start in range(0, len(day_targets), _BATCH_SIZE):
                    # M7.4: 内层 batch 循环补取消检查。
                    if self._cancel_requested():
                        logger.debug(
                            "[FinancialSync] Incremental | Cancelled during batch loop at batch_start=%s",
                            batch_start,
                        )
                        cancelled_mid_day = True
                        break

                    batch_targets = day_targets[batch_start : batch_start + _BATCH_SIZE]
                    batch = [sync_one_target(ts_code, period) for ts_code, period in batch_targets]
                    batch_results = await gather_return_exceptions_propagating_cancel(*batch)
                    for (ts_code, period), r in zip(batch_targets, batch_results, strict=False):
                        attempted.add((ts_code, period))
                        # R5: EngineDisposedError 必须优先传播，不作为普通 batch 失败
                        if isinstance(r, EngineDisposedError):
                            raise r
                        if isinstance(r, Exception):
                            logger.warning("[FinancialSync] Batch task failed: %s", r)
                            failed_targets.add((ts_code, period))
                            continue
                        if r["status"] == "failed":
                            failed_targets.add((ts_code, period))
                            continue
                        day_saved += r["saved"]  # type: ignore[index]
                        total_saved += r["saved"]  # type: ignore[index]
                        total_mainbz_rows += r["mainbz"]  # type: ignore[index]
                        total_audit_rows += r["audit"]  # type: ignore[index]

                # 取消导致未处理的目标同样保留为 pending，避免下次被检查点跨过。
                unresolved = failed_targets | (set(day_targets) - attempted)
                if unresolved:
                    pending[day_str] = unresolved
                    pending_dirty = True
                elif day_str in pending:
                    pending.pop(day_str, None)
                    pending_dirty = True

                pending_days = {d for d in (_parse_disclosure_day(key) for key in pending) if d is not None}
                # D03-03/R22：是否存在更早的未解决披露日（本轮失败或跨轮 pending/failed）。
                # 存在时即便当日全部成功，也不得以 success 推进 last_data_date——否则
                # 冷启动回落到该水位会永久跳过更早的失败日。
                has_earlier_blocker = any(d <= day for d in blocking_days) or any(d <= day for d in pending_days)

                day_has_error = disclosure_failed or bool(unresolved)
                # R003-D03-02/R22：day > safe_close_date 属「未封闭日」（盘后披露仍在陆续
                # 入库）。真实失败/取消如实记录（均不推进水位），但全部成功时一律不写状态：
                # 写 success 会越过未完成日的水位，写 failed/partial/empty 则把「数据尚未
                # 收齐」伪装成失败或合法空（R21）。该日下一轮仍在窗口内，由幂等 UPSERT 重放。
                day_closable = day <= safe_close_date
                if cancelled_mid_day:
                    # 协作取消导致当日未处理完：写 cancelled（非 failed），不推进
                    # last_data_date；未解决目标已进入 pending，下轮恢复。
                    await self.context.cache.sync_dao.update_sync_status(
                        "financial_reports",
                        day,
                        day_saved,
                        status=SyncStatus.CANCELLED.value,
                    )
                elif day_has_error and day_saved == 0:
                    # 全部失败/未完成：标记 failed；检查点不推进，下次重试
                    await self.context.cache.sync_dao.update_sync_status(
                        "financial_reports",
                        day,
                        0,
                        status="failed",
                    )
                elif day_has_error:
                    # 部分失败：标记 partial；检查点不推进，pending 目标下次重试
                    await self.context.cache.sync_dao.update_sync_status(
                        "financial_reports",
                        day,
                        day_saved,
                        status="partial",
                    )
                elif day_closable:
                    # D03-03: 存在更早的未解决日时以 partial 写入（不推进 last_data_date），
                    # 保持「已确认数据水位」不被跨越；无更早缺口时才写成功。
                    if has_earlier_blocker:
                        await self.context.cache.sync_dao.update_sync_status(
                            "financial_reports",
                            day,
                            day_saved,
                            status="partial",
                        )
                    else:
                        await self.context.cache.sync_dao.update_sync_status(
                            "financial_reports",
                            day,
                            day_saved,
                        )

                # 检查点仅在「当日可封闭 且 早于该日的所有披露目标均已解决」时推进（R22 单调写）。
                if day_has_error:
                    blocking_days.add(day)
                else:
                    blocking_days.discard(day)
                    if (
                        day_closable
                        and not any(d <= day for d in blocking_days)
                        and not any(d <= day for d in pending_days)
                    ):
                        await set_app_state_max(
                            engine,
                            _FINANCIAL_DISCLOSURE_CHECKPOINT_KEY,
                            day_str,
                            strict=True,
                        )

                if pending_dirty:
                    await set_app_state(
                        engine,
                        _FINANCIAL_DISCLOSURE_PENDING_KEY,
                        _dump_pending_disclosure_targets(pending),
                        strict=True,
                    )
                    pending_dirty = False

                if failed_days_dirty:
                    await set_app_state(
                        engine,
                        _FINANCIAL_DISCLOSURE_FAILED_DAYS_KEY,
                        _dump_disclosure_failed_days(disclosure_failed_days),
                        strict=True,
                    )
                    failed_days_dirty = False

                # S17 同模式：当日 fetch/save 失败必须反映到 SyncResult，
                # 避免「sync_status 表已记 failed/partial 但 SyncResult 仍 success」
                # 导致调用方与调度器误判本次同步完全成功。不覆盖更严重的终态。
                if day_has_error and result_accumulator.status not in (
                    SyncStatus.FAILED.value,
                    SyncStatus.CANCELLED.value,
                ):
                    result_accumulator.status = SyncStatus.PARTIAL.value

                if progress_callback:
                    progress_callback(0, 0, Message("progress_sync_done", {"day": day_str}))

                if cancelled_mid_day or self._cancel_requested():
                    # 当日已处理完也停止后续 day：协作退出须尽快收敛，
                    # 已完整处理日的检查点/水位保留（不回退）。
                    cancelled = True
                    break
        finally:
            # 取消/异常时也持久化已知未解决目标（检查点未推进，下次从该日重试）。
            # D05-002：此时主异常（含 CancelledError，R2）在途，生命周期错误不得掩盖它；
            # 检查点未推进，pending 丢失由下次从旧检查点重扫自愈。
            if pending_dirty:
                try:
                    await set_app_state(
                        engine,
                        _FINANCIAL_DISCLOSURE_PENDING_KEY,
                        _dump_pending_disclosure_targets(pending),
                    )
                except EngineDisposedError:
                    logger.warning(
                        "[FinancialSync] Incremental | Engine disposed while persisting pending targets; "
                        "checkpoint not advanced, retry from previous checkpoint."
                    )
            # D03-03：披露清单拉取失败的日期同样必须在取消/异常时持久化，
            # 否则重启后该日无法从 pending 恢复（pending 只承载具体 target）。
            if failed_days_dirty:
                try:
                    await set_app_state(
                        engine,
                        _FINANCIAL_DISCLOSURE_FAILED_DAYS_KEY,
                        _dump_disclosure_failed_days(disclosure_failed_days),
                    )
                except EngineDisposedError:
                    logger.warning(
                        "[FinancialSync] Incremental | Engine disposed while persisting disclosure failed days; "
                        "checkpoint not advanced, retry from previous checkpoint."
                    )

        # --- Step 2: Batch Sync Corporate Actions (O(Time) Optimization) ---
        # Sync Forecasts, Dividends, etc. by date. 即使 day 循环已取消也要调用：
        # record_remaining_on_cancel 会在方法入口登记本轮窗口的全部 (日期, 表) 目标，
        # 保证取消后企业行动 pending 不丢失；入口取消检查会让它立即返回 False。
        corporate_completed = await self._sync_corporate_actions_by_date(
            dates_to_sync,
            result_accumulator=result_accumulator,
            pending_targets=corporate_pending,
            record_remaining_on_cancel=True,
        )
        if not corporate_completed:
            cancelled = True

        # Update sync status for aux tables (after all stocks processed).
        # 协作取消时 aux 行数只覆盖已提交部分，不得当作成功水位推进。
        # R003-D03-02/R22：成功水位以可封闭上界为准，不得写到尚未收齐的当日。
        if not cancelled and total_mainbz_rows > 0:
            await self.context.cache.sync_dao.update_sync_status(
                "fina_mainbz",
                safe_close_date,
                total_mainbz_rows,
            )
            logger.debug("[FinancialSync] fina_mainbz total: %s", total_mainbz_rows)

        if not cancelled and total_audit_rows > 0:
            await self.context.cache.sync_dao.update_sync_status(
                "fina_audit",
                safe_close_date,
                total_audit_rows,
            )
            logger.debug("[FinancialSync] fina_audit total: %s", total_audit_rows)

        result_accumulator.added = total_saved

        if cancelled:
            # 增量必要范围（披露日窗口 + 企业行动）未完整完成：统一收敛为 cancelled，
            # 不推进 financial_reports 成功水位；检查点/pending 保持已提交状态，下轮恢复。
            await self._record_cancelled_watermark(result_accumulator, "Incremental")

    @log_async_operation(threshold_ms=PerfThreshold.DB_BULK_IO)
    async def _sync_corporate_actions_by_date(
        self,
        dates: list[str],
        progress_callback=None,
        result_accumulator: SyncResult | None = None,
        pending_targets: dict[str, set[str]] | None = None,
        record_remaining_on_cancel: bool = False,
    ):
        """
        Batch sync corporate actions (Forecast, Dividend, etc.) by date.
        Uses O(Time) strategy instead of O(Stock).
        Iterates per-date to avoid creating thousands of tasks at once.

        D05-F02: 每个 (日期, 表) 显式返回 success/empty/failed/save_failed/
        skipped_permission；普通失败与保存失败不再被隐式 None 吞没，而是写入独立
        (日期, 表) pending 集合并反映到 SyncResult。该集合与披露检查点解耦，检查点
        只表示「披露日已解决」，不得被改写为「全部数据已完成」。

        R003-D03-02/R22：日期 > ``_safe_close_date`` 的未封闭日照常抓取落库，但不写
        该日 success 水位（盘后公告当晚仍在发布，写水位会让次日窗口跳过该日）。

        Returns:
            True: 全部目标日期已处理完（无协作取消）。
            False: 循环前/循环中检测到协作取消，剩余目标已保留在 pending 中；
            调用方必须据此把本轮标记为 cancelled，不得推进成功水位。
        """
        engine = getattr(self.context.cache, "engine", None)
        pending = (
            pending_targets
            if pending_targets is not None
            else _load_pending_corporate_targets(await get_app_state(engine, _FINANCIAL_CORPORATE_ACTION_PENDING_KEY))
        )
        pending_map: dict[str, set[str]] = {day: set(tables) for day, tables in pending.items()}
        dates_set = set(dates)
        all_dates = sorted(dates_set | set(pending_map))
        if not all_dates:
            return True

        # R003-D03-02/R22：企业行动同样区分抓取上界与可封闭上界——盘后公告当晚仍在
        # 陆续发布，未封闭日（今日/前一日/凌晨运行时的前两日）只落库、不写成功水位。
        safe_close_date = _safe_close_date(get_now())
        pending_dirty = False
        if record_remaining_on_cancel:
            # 增量窗口先登记本轮全部 (日期, 表) 目标：取消/异常中断后剩余目标仍在
            # pending 中，下一轮可从「无日期提前 return」之前恢复。
            for day in dates_set:
                if pending_map.get(day) != set(FINANCIAL_BATCH_TABLES):
                    pending_map[day] = set(FINANCIAL_BATCH_TABLES)
                    pending_dirty = True
            if pending_dirty:
                await set_app_state(
                    engine,
                    _FINANCIAL_CORPORATE_ACTION_PENDING_KEY,
                    _dump_pending_corporate_targets(pending_map),
                    strict=True,
                )
                pending_dirty = False

        total = len(all_dates)
        if self._cancel_requested():
            # 取消已发生：pending 刚登记完毕，直接返回让调用方标记 cancelled，
            # 不启动新的网络阶段，也不发“全部完成”进度。
            logger.debug("[FinancialSync] BatchSync | Cancelled before corporate actions loop.")
            return False
        logger.debug(
            "[FinancialSync] BatchSync | Syncing corporate actions across %s days...",
            total,
        )

        concurrency_factor, _ = _get_seasonal_adjustments()
        concurrency = max(1, ConfigHandler.get_sync_max_concurrent_heavy() // concurrency_factor)
        semaphore = asyncio.Semaphore(concurrency)

        save_map = {
            "fina_forecast": self.context.cache.financial_dao.save_fina_forecast,
            # Phase 3G §4.3.4：业绩快报（参考 forecast 模式）
            "express": self.context.cache.express_dao.save_express,
            "dividend": self.context.cache.financial_dao.save_dividend,
            "repurchase": self.context.cache.financial_dao.save_repurchase,
        }

        def mark_partial(message: str) -> None:
            if result_accumulator is None or result_accumulator.status in (
                SyncStatus.FAILED.value,
                SyncStatus.CANCELLED.value,
            ):
                return
            result_accumulator.status = SyncStatus.PARTIAL.value
            result_accumulator.errors.append(message)

        async def sync_one_date_table(date_str, table_name, table_cfg) -> dict:
            """Fetch/save one (date, table); returns an explicit outcome."""
            outcome = {"date": date_str, "table": table_name, "status": "failed", "saved": 0}
            stage = "fetch"
            date_obj = datetime.datetime.strptime(date_str, "%Y%m%d").date()  # noqa: DTZ007  YYYYMMDD 业务日期字符串无时区语义
            async with semaphore:
                try:
                    api_method = getattr(self.context.api, table_cfg["api"])
                    df = await api_method(ann_date=date_str)

                    row_count = 0
                    if df is not None and not df.empty:
                        save_func = save_map.get(table_name)
                        if save_func:
                            stage = "save"
                            row_count = await save_func(df)
                            row_count = row_count if row_count is not None else len(df)
                            logger.debug(
                                "[FinancialSync] BatchSync | Synced %s for %s: %s records",
                                table_name,
                                date_str,
                                len(df),
                            )

                    # R003-D03-02/R22：未封闭日照常落库，但不写 success 水位（否则把
                    # 仍在陆续发布的当日公告伪装成已收齐）；下一轮窗口仍含该日，UPSERT 幂等。
                    if date_obj <= safe_close_date:
                        await self.context.cache.sync_dao.update_sync_status(
                            table_name,
                            date_obj,
                            row_count,
                        )
                    outcome["saved"] = row_count
                    # 取数成功且无数据 = 合法空（与失败严格区分）。
                    outcome["status"] = "success" if df is not None and not df.empty else "empty"

                except EngineDisposedError:
                    raise
                except TushareAPIPermissionError:
                    logger.warning(
                        "[FinancialSync] BatchSync | ⛔ Permission Denied for %s",
                        table_name,
                    )
                    await self.context.cache.sync_dao.update_sync_status(
                        table_name,
                        date_obj,
                        0,
                        status="skipped_permission",
                        last_result_status=SYNC_RESULT_SKIPPED_PERMISSION,
                    )
                    # 明确无权限接口不进入 pending，避免无限重试。
                    outcome["status"] = "skipped_permission"
                except Exception as e:
                    severity = classify_severity(e, context="general")
                    log_classified(
                        logger,
                        e,
                        "general",
                        "[FinancialSync] BatchSync | Failed (%s): %s for %s on %s",
                        table_name,
                        date_str,
                        exc_info=True,
                    )
                    if severity == "system":
                        raise
                    outcome["status"] = "save_failed" if stage == "save" else "failed"
                    await self.context.cache.sync_dao.update_sync_status(
                        table_name,
                        date_obj,
                        0,
                        status=outcome["status"],
                    )
            return outcome

        # Iterate per-date (not all-at-once) to avoid task explosion
        # M7.6: corporate actions 循环转时间维度取消检查（每 2s），参考 sw_industry.py 模式。
        last_cancel_check = time.monotonic()
        cancelled = False
        for i, d in enumerate(all_dates):
            now = time.monotonic()
            if now - last_cancel_check >= _CANCEL_CHECK_INTERVAL_SECONDS:
                last_cancel_check = now
                if self._cancel_requested():
                    logger.debug(
                        "[FinancialSync] BatchSync | Cancelled during corporate actions.",
                    )
                    cancelled = True
                    break

            if d in dates_set:
                tables = sorted(FINANCIAL_BATCH_TABLES)
            else:
                # pending-only 日期仅重试未解决表，已成功表不重复抓取。
                tables = sorted(pending_map.get(d, set()))
            if not tables:
                pending_map.pop(d, None)
                continue

            coros = [sync_one_date_table(d, tbl, FINANCIAL_BATCH_TABLES[tbl]) for tbl in tables]
            gather_results = await gather_return_exceptions_propagating_cancel(*coros)
            unresolved: set[str] = set()
            for tbl, gr in zip(tables, gather_results, strict=False):
                # R5: EngineDisposedError 必须优先传播，不作为普通 batch table 失败
                if isinstance(gr, EngineDisposedError):
                    raise gr
                if isinstance(gr, Exception):
                    logger.warning("[FinancialSync] Batch table sync failed for date %s: %s", d, gr, exc_info=True)
                    unresolved.add(tbl)
                    # M-DATA-11/D1: 批次表失败必须反映到 SyncResult（增量 day_has_error
                    # 同模式），否则 corporate actions 失败后调用方仍看到 success 假终态。
                    mark_partial(f"FinancialSync corporate actions failed on {d}/{tbl}: {safe_error(gr)}")
                    continue
                if gr["status"] in ("failed", "save_failed"):
                    unresolved.add(tbl)
                    mark_partial(f"FinancialSync corporate actions {gr['status']} on {d}/{tbl}")

            if unresolved:
                pending_map[d] = unresolved
                pending_dirty = True
            elif d in pending_map:
                pending_map.pop(d, None)
                pending_dirty = True

            if pending_dirty:
                await set_app_state(
                    engine,
                    _FINANCIAL_CORPORATE_ACTION_PENDING_KEY,
                    _dump_pending_corporate_targets(pending_map),
                    strict=True,
                )
                pending_dirty = False

            # Report progress every 10 days
            if progress_callback and (i + 1) % 10 == 0:
                progress_callback(
                    i + 1,
                    total,
                    Message(
                        "progress_sync_fundamentals",
                        {"current": i + 1, "total": total, "stock": f"batch:{d}"},
                    ),
                )

        if cancelled:
            # 剩余目标已保留在 pending（增量）或由全量未完成态覆盖（全量）；
            # 不得发送“全部完成”进度，交由调用方标记 cancelled。
            return False

        # Final completion report
        if progress_callback:
            progress_callback(total, total, Message("status_ready"))
        return True

    @log_async_operation(threshold_ms=PerfThreshold.EXTERNAL_NETWORK)
    async def _fetch_comprehensive_financial_data(
        self,
        ts_code,
        start_date=None,
        end_date=None,
        period=None,
    ) -> tuple:
        """
        Helper: Fetch and merge Income, Balance Sheet, Cashflow, and Financial Indicators.
        Returns: (merged_df, aux_counts) where aux_counts = {"mainbz": 0, "audit": 0,
        "core_failed": bool}；core_failed=True 表示 core 表 recoverable 失败（非合法空数据）。
        """
        api = self.context.api

        # P0-4: directly await async API methods
        async def fetch_income():
            return await api.get_income(
                ts_code=ts_code,
                start_date=start_date,
                end_date=end_date,
                period=period,
            )

        async def fetch_balance():
            return await api.get_balancesheet(
                ts_code=ts_code,
                start_date=start_date,
                end_date=end_date,
                period=period,
            )

        async def fetch_indicator():
            return await api.get_fina_indicator(
                ts_code=ts_code,
                start_date=start_date,
                end_date=end_date,
                period=period,
            )

        async def fetch_cashflow():
            return await api.get_cashflow(
                ts_code=ts_code,
                start_date=start_date,
                end_date=end_date,
                period=period,
            )

        # Note: Auxiliary tables (mainbz, audit) are written best-effort (尽力而为)
        # during the fetch phase and are not atomic with the main financial tables transaction.
        # However, they are fully idempotent when re-run.
        async def fetch_aux(api_func, save_func, **kwargs) -> int:
            try:
                df = await api_func(**kwargs)
                if isinstance(df, pd.DataFrame) and not df.empty:
                    row_count = await save_func(df)
                    return row_count if row_count is not None else len(df)
                return 0
            except EngineDisposedError:
                raise
            except TushareAPIPermissionError:
                logger.debug(
                    "[FinancialSync] Fetch | Permission denied for aux table on %s",
                    ts_code,
                )
                return 0
            except Exception as e:
                severity = classify_severity(e, context="general")
                log_classified(
                    logger,
                    e,
                    "general",
                    "[FinancialSync] Fetch | Failed to fetch aux table (%s): %s for %s",
                    ts_code,
                    exc_info=True,
                )
                if severity == "system":
                    raise
                return 0

        # data-P1-6: 预初始化 aux_counts，确保 except 块能返回已保存的 aux 行数
        # 而非硬编码 0。aux 表通过 fetch_aux 内部 save_func 已写入 DB，
        # 即使 core 表合并失败也不应丢弃已保存的行数。
        aux_counts = {"mainbz": 0, "audit": 0}

        try:
            aux_tasks = [
                fetch_aux(
                    api.get_fina_mainbz,
                    self.context.cache.financial_dao.save_fina_mainbz,
                    ts_code=ts_code,
                    period=period,
                    start_date=start_date,
                    end_date=end_date,
                ),
                fetch_aux(
                    api.get_fina_audit,
                    self.context.cache.financial_dao.save_fina_audit,
                    ts_code=ts_code,
                    start_date=start_date,
                    end_date=end_date,
                ),
            ]

            # Parallel fetch core + aux
            results = await gather_return_exceptions_propagating_cancel(
                fetch_income(),
                fetch_balance(),
                fetch_indicator(),
                fetch_cashflow(),
                *aux_tasks,
            )

            # R5: gather_return_exceptions_propagating_cancel 仅传播 CancelledError，
            # EngineDisposedError 作为普通异常保留在 results 中。若不显式 re-raise，
            # 后续 isinstance(r, int) 检查会静默吞没为 aux_counts=0 / core 降级跳过，
            # 违反 R5 僵尸引擎操作红线。
            # M-DATA-11/D1: system 级异常（如 MemoryError）与非 Exception 的
            # BaseException 同样必须传播，不得吞成 core 降级 warning / aux_counts=0，
            # 否则调用方无法区分「合法空数据」与「系统级失败」，失败计数与批次
            # 边界回检均失效。
            for r in results:
                if not isinstance(r, BaseException):
                    continue
                if isinstance(r, EngineDisposedError):
                    raise r
                if not isinstance(r, Exception):
                    raise r
                if classify_severity(r, context="general") == "system":
                    raise r

            # Unpack Core Results
            # results[0-3] are core, results[4-5] are aux (row_counts)
            df_inc, df_bal, df_fina, df_cf = results[0], results[1], results[2], results[3]

            core_names = ["income", "balance", "indicator", "cashflow"]
            # M-DATA-11/D1: recoverable 失败降级保留（其余 core 表数据仍可合并），
            # 但必须以 core_failed 标记传给调用方——返回 (None/部分df, core_failed=True)
            # 区别于「合法空数据」，由 process_one_stock 计入失败（pending retry）。
            # system 级已在上方回检中传播，不会到达此处。
            core_failed = False
            for name, result in zip(core_names, results[:4], strict=False):
                if isinstance(result, Exception):
                    logger.warning(
                        "[FinancialSync] Fetch | Core table '%s' failed for %s: %s",
                        name,
                        ts_code,
                        result,
                    )
                    core_failed = True

            # Return aux counts as dict (for caller to accumulate)
            aux_counts = {
                "mainbz": results[4] if isinstance(results[4], int) else 0,
                "audit": results[5] if isinstance(results[5], int) else 0,
                "core_failed": core_failed,
            }
            for aux_name, aux_idx in [("mainbz", 4), ("audit", 5)]:
                if isinstance(results[aux_idx], Exception):
                    logger.debug(
                        "[FinancialSync] Fetch | Aux table '%s' failed for %s: %s",
                        aux_name,
                        ts_code,
                        results[aux_idx],
                    )

            # 2. Proceed with Core Financial Merging (Income/Balance/Indicator)
            dfs = []
            if isinstance(df_inc, pd.DataFrame) and not df_inc.empty:
                dfs.append(_dedup_financial_df(df_inc))
            if isinstance(df_bal, pd.DataFrame) and not df_bal.empty:
                dfs.append(_dedup_financial_df(df_bal))
            if isinstance(df_fina, pd.DataFrame) and not df_fina.empty:
                dfs.append(_dedup_financial_df(df_fina))
            if isinstance(df_cf, pd.DataFrame) and not df_cf.empty:
                dfs.append(_dedup_financial_df(df_cf))

            if not dfs:
                return None, aux_counts

            # DATA-05: 仅当全部 core 表都携带 ann_date 版本维度时按 (ts_code, end_date,
            # ann_date) 对齐，避免同一报告期多版本合并产生笛卡尔积；否则回退到
            # (ts_code, end_date) 合并，兼容无版本维度的 payload（测试 mock / 特殊 API）。
            has_ann_dimension = all("ann_date" in df.columns for df in dfs)
            version_keys = ["ts_code", "end_date", "ann_date"]
            merge_on = version_keys if has_ann_dimension else ["ts_code", "end_date"]

            df_merged = dfs[0]
            for i in range(1, len(dfs)):
                df_merged = pd.merge(
                    df_merged,
                    dfs[i],
                    on=merge_on,
                    how="outer",
                    suffixes=("", "_drop"),
                )
                # R003-D03-05: 外连接后同名非键列（report_type / update_flag 等口径与版本
                # 维度列）只保留左侧值，右侧落入 *_drop。首表缺该版本行时（如仅资产
                # 负债表修订）直接丢弃 _drop 列会把维度值丢成 NULL，故先「左优先、右侧
                # 补空位」合并两值，再移除 _drop 列（同时避免后续 merge 重复加后缀）。
                drop_cols = [c for c in df_merged.columns if c.endswith("_drop")]
                for drop_col in drop_cols:
                    base_col = drop_col[: -len("_drop")]
                    if base_col in df_merged.columns:
                        df_merged[base_col] = df_merged[base_col].combine_first(df_merged[drop_col])
                if drop_cols:
                    df_merged = df_merged.drop(columns=drop_cols)

            # DATA-05: 主键含 ann_date 且 NOT NULL。缺失公告日的行无法落库
            # （与 0022 迁移/DAT-06 语义一致），在返回前过滤，避免约束冲突。
            if "ann_date" in df_merged.columns:
                df_merged = df_merged[df_merged["ann_date"].notna()]

            # R003-D03-05 / R24: 单表修订会让同一报告期出现「只有该表字段」的半空版本行，
            # 下游按 (end_date, ann_date DESC) 取最新版本时恰会取到这行。同一
            # (ts_code, end_date) 内按 ann_date 升序只做**前向**继承（ffill）：较新版本
            # 继承上一版本已披露、本次未修订的字段，语义等价于「截至该 ann_date 的最新
            # 已知值」，不引入未来信息。严禁 bfill —— 那会把较新版本的修订值回填进较早
            # 版本行，构成前视偏差（R24）。update_flag 是版本元数据而非数据列，不参与
            # 继承，避免给未修订版本伪造「已更正」标记（R21）。
            if has_ann_dimension and not df_merged.empty:
                df_merged = df_merged.sort_values(version_keys, ascending=True, kind="stable")
                carry_cols = [c for c in df_merged.columns if c not in {*version_keys, "update_flag"}]
                if carry_cols:
                    df_merged[carry_cols] = df_merged.groupby(["ts_code", "end_date"], sort=False)[carry_cols].ffill()
                df_merged = df_merged.reset_index(drop=True)

            return df_merged, aux_counts

        except EngineDisposedError:
            raise
        except Exception as e:
            severity = classify_severity(e, context="general")
            log_classified(
                logger,
                e,
                "general",
                "[FinancialSync] Fetch | Comprehensive data failed (%s): %s for %s",
                ts_code,
                exc_info=True,
            )
            if severity == "system":
                raise
            # M-DATA-11/D1: merge 阶段 recoverable 失败同样以 core_failed 标记返回，
            # 避免「合并失败」被调用方当作合法空数据。
            return None, {**aux_counts, "core_failed": True}

    @log_async_operation(threshold_ms=PerfThreshold.DB_BULK_IO)
    async def repair_financial_data(self, ts_codes, progress_callback=None) -> int:
        """
        Targeted repair for specific stocks.
        Fixes ALL tables defined in constants.
        """
        if not ts_codes:
            return 0

        now = get_now()
        current_year = now.year
        p_cands = []
        for y in range(current_year, current_year - 4, -1):
            p_cands.extend([f"{y}0331", f"{y}0630", f"{y}0930", f"{y}1231"])
        periods = sorted(
            [p for p in p_cands if p < now.strftime("%Y%m%d")],
            reverse=True,
        )[:12]

        logger.debug("[FinancialSync] Repair | Repairing %s stocks...", len(ts_codes))

        total_saved = 0

        # M7.3: 嵌套循环按时间维度（每 2 秒）检查取消信号（本地 shutdown + 宿主轮次
        # cancel_event）。旧实现完全无取消检查，可运行数小时不响应取消信号，违反 2s
        # 红线。参考 data/sync/sw_industry.py 模式，使用 time.monotonic() 时间维度测量。
        last_cancel_check = time.monotonic()

        for period_idx, period in enumerate(periods):
            for i, ts_code in enumerate(ts_codes):
                now = time.monotonic()
                if now - last_cancel_check >= _CANCEL_CHECK_INTERVAL_SECONDS:
                    last_cancel_check = now
                    # R003-D03-05: 与项目既有取消语义一致，同时响应本地 shutdown 与宿主
                    # 轮次 cancel_event（只读 ``_shutdown_event`` 会漏掉宿主取消，可能
                    # 在多小时修复循环里持续发请求）。
                    if self._cancel_requested():
                        logger.debug(
                            "[FinancialSync] Repair | Cancelled at period_idx=%s (%s) i=%s/%s",
                            period_idx,
                            period,
                            i,
                            len(ts_codes),
                        )
                        return total_saved

                try:
                    await asyncio.sleep(
                        self._get_request_delay(is_heavy=True),
                    )
                    merged_df, aux_counts = await self._fetch_comprehensive_financial_data(
                        ts_code,
                        period=period,
                    )
                    if aux_counts.get("core_failed"):
                        # R003-D03-05 / R21: 部分 core 表失败时合并结果字段残缺，
                        # 不得当成功写入（否则半空版本行落库并被当作完整财报）。
                        # 与 Incremental 分支同语义：不落库、保留待下次修复。
                        logger.warning(
                            "[FinancialSync] Repair | Core tables incomplete for %s period=%s; pending retry.",
                            ts_code,
                            period,
                        )
                        continue
                    saved = 0
                    if merged_df is not None and not merged_df.empty:
                        for col in FINANCIAL_REPORT_SCHEMA_COLS:
                            if col not in merged_df.columns:
                                merged_df[col] = None
                        saved = (
                            await self.context.cache.financial_dao.save_financial_reports(
                                merged_df[FINANCIAL_REPORT_SCHEMA_COLS],
                            )
                            or 0
                        )
                    delta = saved + aux_counts.get("mainbz", 0) + aux_counts.get("audit", 0)
                    total_saved += delta

                    if progress_callback and i % 10 == 0:
                        progress_callback(
                            period_idx * len(ts_codes) + i,
                            len(periods) * len(ts_codes),
                            Message("status_repairing", {"period": period, "code": ts_code}),
                        )
                except EngineDisposedError:
                    raise
                except Exception as e:
                    severity = classify_severity(e, context="general")
                    log_classified(
                        logger,
                        e,
                        "general",
                        "[FinancialSync] Repair | Failed (%s): %s for %s period=%s",
                        ts_code,
                        period,
                        exc_info=True,
                    )
                    if severity == "system":
                        raise

        return total_saved
