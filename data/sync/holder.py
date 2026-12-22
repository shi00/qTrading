import asyncio
import datetime
import logging
import time
import typing

import pandas as pd

from utils.log_decorators import PerfThreshold, log_async_operation
from utils.error_classifier import classify_severity, log_classified
from utils.loop_local import get_loop_local
from utils.time_utils import get_now

from .base import ISyncStrategy, SyncResult, SyncStatus, safe_error
from data.persistence.daos.base_dao import EngineDisposedError
from data.external.tushare_client import TushareAPIPermissionError
from data.constants import SYNC_RESULT_SKIPPED_PERMISSION

logger = logging.getLogger(__name__)

_MAX_ERRORS = 5

_PROGRESS_LOG_INTERVAL = 200

_CHECKPOINT_INTERVAL = 5000

# M7.7: 循环体取消检查的时间间隔（秒），参考 data/sync/sw_industry.py 模式。
_CANCEL_CHECK_INTERVAL_SECONDS = 2.0

# 子同步返回码约定（子方法 → _run_impl）：
#   >=0 : 成功写入行数
#   -1  : 失败（取数/落库失败、分页截断）；取消由 _cancelled / _shutdown_event 标志识别，
#         不占用返回码（data-sync.md C18：协作取消不得伪造 CancelledError）。
#   -2  : Tushare 权限不可用（已登记 sync_status.skipped_permission）——不计入
#         _MAX_ERRORS 熔断、不混入 IO/DB 失败，由 _run_impl 聚合为可见 warnings。
_SUB_SYNC_SKIPPED_PERMISSION = -2


class HolderSyncStrategy(ISyncStrategy):
    """
    Strategy for syncing Shareholder & Pledge data using O(Quarter) approach.

    These tables (stk_holdernumber, top10_holders, pledge_stat) contain
    quarterly-disclosure data.

    API call patterns:
      - stk_holdernumber: full-market by enddate, ~2 paginated calls
      - top10_holders: per-stock iteration (ts_code required), ~5000 calls
      - pledge_stat: full-market by end_date, ~2 paginated calls

    Rate Limiting:
      top10_holders uses a dedicated slow-API rate limiter in TushareClient
      (configured via _SLOW_API_OVERRIDES). This ensures it runs at a
      sustainable pace without triggering server-side 429 errors.
    """

    def __init__(self, context: typing.Any):
        super().__init__(context)
        # D03-06：最近一次 _sync_top10_holders 是否存在单股失败。_run_impl 据此以
        # status="partial" 写 sync_status，避免部分失败被默认 success 推成水位（R21/R22）。
        self._top10_partial = False

    @property
    def _shutdown_event(self):
        """Get or create shutdown event dynamically per event loop.

        Mirrors FinancialSyncStrategy/HistoricalSyncStrategy pattern (R11):
        asyncio.Event must bind to the running loop, so we cache it via
        ``get_loop_local`` keyed by ``holder_shutdown_evt``.
        """

        def _factory():
            return asyncio.Event()

        return get_loop_local("holder_shutdown_evt", _factory)

    def cancel(self):
        """Signal cancellation.

        Sets both the legacy ``_cancelled`` flag (polled in short loops) and
        the loop-local ``_shutdown_event`` (polled in long per-stock iteration
        such as ``_sync_top10_holders``).
        """
        super().cancel()
        try:
            self._shutdown_event.set()
        except RuntimeError:
            logger.debug("[HolderSync] Shutdown event unavailable (no event loop).")

    @log_async_operation(threshold_ms=PerfThreshold.DB_SINGLE_QUERY)
    async def _get_effective_trade_date(self) -> datetime.date:
        """Prefer the latest closed trade date for default snapshot anchoring.

        review03-C14: 委托共享回退链（交易日历服务 → 已同步行情最大日期 → 显式抛错），
        不再回退到本地日历日。
        """
        from data.domain_services.trade_calendar_service import get_effective_trade_date

        return await get_effective_trade_date(getattr(self.context, "processor", None))

    @staticmethod
    def _record_permission_skip(result: SyncResult, target: str) -> None:
        """登记权限跳过：进 warnings（可见降级），不计入 errors / _MAX_ERRORS 熔断。

        R21：缺失表不得伪装为数据已完备——status 置 partial 并保留 warning；
        同步层 sync_status 另记 skipped_permission（UI capability 指示器据此反映）。
        """
        result.warnings.append(f"{target}: skipped (Tushare permission denied)")
        if result.status not in (SyncStatus.FAILED.value, SyncStatus.CANCELLED.value):
            result.status = SyncStatus.PARTIAL.value

    @log_async_operation(
        operation_name="HolderSyncStrategy.run",
        threshold_ms=PerfThreshold.DB_BULK_IO,
    )
    async def _run_impl(self, **kwargs: typing.Any) -> SyncResult:
        result = SyncResult()
        # D2-08：宿主注入的轮次 cancel_event 已置位（上一阶段/本轮已取消）时直接以
        # cancelled 终态返回，不得先复位 _cancelled/_shutdown_event 再继续发请求。
        if self._host_cancelled():
            result.status = SyncStatus.CANCELLED.value
            logger.info("[HolderSync] Run | ⏹️ 轮次取消信号已置位，跳过本轮同步。")
            return result
        self._cancelled = False
        self._shutdown_event.clear()
        errors = 0

        try:
            quarter_ends = self._get_recent_quarter_ends(count=2)
            logger.info(
                "[HolderSync] Run | Syncing quarterly snapshots: %s",
                quarter_ends,
            )

            for qe in quarter_ends:
                if self._check_cancelled(result):
                    break

                count = await self._sync_stk_holdernumber(qe)
                if count == _SUB_SYNC_SKIPPED_PERMISSION:
                    self._record_permission_skip(result, f"stk_holdernumber period={qe}")
                elif count < 0:
                    errors += 1
                    result.errors.append(f"stk_holdernumber period={qe}")
                elif count > 0:
                    result.added += count
                    if not self._cancelled:
                        qe_date = datetime.datetime.strptime(qe, "%Y%m%d").date()  # noqa: DTZ007  YYYYMMDD 业务日期字符串无时区语义
                        await self.context.cache.sync_dao.update_sync_status(
                            "stk_holdernumber",
                            qe_date,
                            count,
                        )
                else:
                    # D03-06（R21/R22）：0 行（如最新季报尚未披露）不得以 success 写水位。
                    # 否则 last_data_date 被推到该季度且 record_count 清成 0，随后旧季度的
                    # 真实行数被 SyncDao 的 GREATEST 单调守卫拦下，sync_status 长期锁死 0/EMPTY。
                    logger.debug(
                        "[HolderSync] Run | stk_holdernumber period=%s: no rows, watermark unchanged.",
                        qe,
                    )

                if errors >= _MAX_ERRORS or self._check_cancelled(result):
                    break

                count = await self._sync_top10_holders(qe, result)
                if count == _SUB_SYNC_SKIPPED_PERMISSION:
                    self._record_permission_skip(result, f"top10_holders period={qe}")
                elif count < 0:
                    errors += 1
                    result.errors.append(f"top10_holders period={qe}")
                elif count > 0:
                    result.added += count
                    if not self._cancelled:
                        qe_date = datetime.datetime.strptime(qe, "%Y%m%d").date()  # noqa: DTZ007  YYYYMMDD 业务日期字符串无时区语义
                        # D03-06：单股失败时以 partial 落状态——水位只由 success 推进
                        # （SyncStatusDao 契约），partial 保留旧水位待重跑收敛（R21/R22）。
                        await self.context.cache.sync_dao.update_sync_status(
                            "top10_holders",
                            qe_date,
                            count,
                            status="partial" if self._top10_partial else "success",
                        )
                else:
                    # D03-06（R21/R22）：同 stk_holdernumber，0 行不得以 success 推水位。
                    logger.debug(
                        "[HolderSync] Run | top10_holders period=%s: no rows, watermark unchanged.",
                        qe,
                    )

                if errors >= _MAX_ERRORS or self._check_cancelled(result):
                    break

            if errors < _MAX_ERRORS and not self._cancelled:
                count, actual_date = await self._sync_pledge_stat()
                if count == _SUB_SYNC_SKIPPED_PERMISSION:
                    self._record_permission_skip(result, "pledge_stat")
                elif count < 0:
                    errors += 1
                    result.errors.append("pledge_stat")
                elif count > 0:
                    result.added += count
                    await self.context.cache.sync_dao.update_sync_status(
                        "pledge_stat",
                        actual_date or await self._get_effective_trade_date(),
                        count,
                    )

            if errors < _MAX_ERRORS and not self._cancelled:
                count, actual_date = await self._sync_share_float()
                if count == _SUB_SYNC_SKIPPED_PERMISSION:
                    self._record_permission_skip(result, "share_float")
                elif count < 0:
                    errors += 1
                    result.errors.append("share_float")
                elif count > 0:
                    result.added += count
                    await self.context.cache.sync_dao.update_sync_status(
                        "share_float",
                        actual_date or await self._get_effective_trade_date(),
                        count,
                    )

            if errors < _MAX_ERRORS and not self._cancelled:
                count, actual_date = await self._sync_pledge_detail()
                if count == _SUB_SYNC_SKIPPED_PERMISSION:
                    self._record_permission_skip(result, "pledge_detail")
                elif count < 0:
                    errors += 1
                    result.errors.append("pledge_detail")
                elif count > 0:
                    result.added += count
                    await self.context.cache.sync_dao.update_sync_status(
                        "pledge_detail",
                        actual_date or await self._get_effective_trade_date(),
                        count,
                    )

            if errors < _MAX_ERRORS and not self._cancelled:
                count, actual_date = await self._sync_stk_holdertrade()
                if count == _SUB_SYNC_SKIPPED_PERMISSION:
                    self._record_permission_skip(result, "stk_holdertrade")
                elif count < 0:
                    errors += 1
                    result.errors.append("stk_holdertrade")
                elif count > 0:
                    result.added += count
                    await self.context.cache.sync_dao.update_sync_status(
                        "stk_holdertrade",
                        actual_date or await self._get_effective_trade_date(),
                        count,
                    )

            # D05-F05：中止阈值与最终判据分离。errors >= _MAX_ERRORS 仍提前中止，
            # 但任一 -1（含分页截断）都已登记失败目标；只要 errors>0 且无更严重终态，
            # 就必须如实上报 partial，不得回落默认 success。
            # D2-03：权限跳过（-2）不进 errors，不触发 _MAX_ERRORS 熔断，只聚合 warnings；
            # 其 partial 语义已在 _record_permission_skip 中登记。
            # 优先级：failed/cancelled 不得被覆盖（取消优先于 error 累积）。
            if result.status != "failed":
                if self._cancelled or result.status == "cancelled":
                    result.status = "cancelled"
                elif errors >= _MAX_ERRORS:
                    result.status = "partial"
                    result.errors.append(f"Aborted after {errors} errors")
                elif errors > 0 or result.status == "partial":
                    result.status = "partial"

            if result.status == "cancelled":
                logger.info(
                    "[HolderSync] Run | ⚠️ Cancelled. Synced=%s, Errors=%s",
                    result.added,
                    errors,
                )
            elif result.status == "partial":
                logger.warning(
                    "[HolderSync] Run | ⚠️ Partial. Synced=%s, Errors=%s, failed=%s",
                    result.added,
                    errors,
                    result.errors,
                )
            else:
                logger.info(
                    "[HolderSync] Run | ✅ Complete. Synced=%s, Errors=%s",
                    result.added,
                    errors,
                )

        except asyncio.CancelledError:
            result.status = "cancelled"
            raise
        except EngineDisposedError:
            logger.warning("[HolderSync] Run | Engine disposed, stopping sync.")
            result.status = "failed"
            result.errors.append("Engine disposed during sync")
            raise
        except Exception as e:
            severity = classify_severity(e, context="general")
            error_info = log_classified(
                logger,
                e,
                "general",
                "[HolderSync] Run | failed (%s): %s",
                exc_info=True,
            )
            if severity == "system":
                raise
            result.status = "failed"
            result.errors.append(error_info["message_key"])

        return result

    @log_async_operation(threshold_ms=PerfThreshold.DB_BULK_IO)
    async def _sync_stk_holdernumber(self, enddate: str):
        """
        Fetch full-market stk_holdernumber snapshot by enddate.
        Returns row count on success, -1 on error, -2 when Tushare permission is unavailable.
        """
        try:
            df = await self.context.api.get_stk_holdernumber(enddate=enddate)
            if df is not None and not df.empty:
                await self.context.cache.holder_dao.save_holder_number(df)
                logger.debug(
                    "[HolderSync] Table | stk_holdernumber enddate=%s: %s records",
                    enddate,
                    len(df),
                )
                if df.attrs.get("truncated") is True:
                    # MAJOR-07：分页中途失败仅返回部分数据。已保存部分（UPSERT 幂等，
                    # 重跑收敛），但返回 -1 使 _run_impl 记失败、不推进水位，等待下次重跑。
                    logger.warning(
                        "[HolderSync] stk_holdernumber enddate=%s: 分页中途失败仅得 %s 行（不完整），"
                        "不推进水位，等待下次重跑。",
                        enddate,
                        len(df),
                    )
                    return -1
                return len(df)
            logger.debug("[HolderSync] Table | stk_holdernumber enddate=%s: no data", enddate)
            return 0
        except EngineDisposedError:
            raise
        except TushareAPIPermissionError:
            logger.warning(
                "[HolderSync] ⛔ Permission denied for stk_holdernumber",
            )
            qe_date = datetime.datetime.strptime(enddate, "%Y%m%d").date()  # noqa: DTZ007  YYYYMMDD 业务日期字符串无时区语义
            await self.context.cache.sync_dao.update_sync_status(
                "stk_holdernumber",
                qe_date,
                0,
                status="skipped_permission",
                last_result_status=SYNC_RESULT_SKIPPED_PERMISSION,
            )
            return _SUB_SYNC_SKIPPED_PERMISSION
        except Exception as e:
            self._log_sync_error("stk_holdernumber", enddate, e)
            return -1

    @log_async_operation(threshold_ms=PerfThreshold.DB_BULK_IO)
    async def _sync_top10_holders(self, period: str, result: SyncResult | None = None):
        """
        Fetch top10_holders for all stocks by iterating per-stock.
        Tushare requires ts_code as a mandatory parameter for this API.

        This is the most API-intensive operation (~5500 calls per quarter).
        The dedicated slow-API rate limiter in TushareClient handles pacing.

        Incremental sync: queries existing ts_codes for this period from DB
        and skips them, avoiding redundant API calls.

        Checkpoint resume: periodically saves progress so that an interrupted
        sync can resume from the last checkpoint instead of starting over.

        Args:
            period: Quarter-end date string (YYYYMMDD).
            result: Optional SyncResult. When provided, partial per-stock
                failures are surfaced via ``result.status = PARTIAL`` and
                ``result.errors`` records the failing ts_code, so callers
                aggregating results can distinguish full success from partial.

        Returns total row count on success, -1 on error, -2 when Tushare permission is unavailable.
        """
        try:
            self._top10_partial = False
            stock_df = await self.context.cache.stock_dao.get_stock_basic()
            if stock_df is None or stock_df.empty:
                logger.warning("[HolderSync] No stock list available for top10_holders sync")
                return -1

            all_ts_codes = stock_df["ts_code"].tolist()
            total = len(all_ts_codes)

            existing_ts_codes = await self._get_existing_top10_ts_codes(period)
            if existing_ts_codes:
                ts_codes = [c for c in all_ts_codes if c not in existing_ts_codes]
                skipped = total - len(ts_codes)
                logger.info(
                    "[HolderSync] top10_holders | Incremental: %s/%s stocks already synced for period=%s, %s remaining",
                    skipped,
                    total,
                    period,
                    len(ts_codes),
                )
            else:
                ts_codes = all_ts_codes

            if not ts_codes:
                logger.info(
                    "[HolderSync] top10_holders | All stocks already synced for period=%s, skipping",
                    period,
                )
                return 0

            remaining = len(ts_codes)
            all_dfs = []
            stock_errors = 0
            consecutive_errors = 0
            rate_limit_hits = 0
            total_rows = 0
            checkpoint_rows = 0

            logger.info(
                "[HolderSync] top10_holders | Starting per-stock sync: %s stocks, period=%s",
                remaining,
                period,
            )

            # M7.7: 转时间维度取消检查（每 2s），参考 sw_industry.py 模式。
            last_cancel_check = time.monotonic()
            for i, ts_code in enumerate(ts_codes):
                now = time.monotonic()
                if now - last_cancel_check >= _CANCEL_CHECK_INTERVAL_SECONDS:
                    last_cancel_check = now
                    if self._cancelled or self._shutdown_event.is_set():
                        logger.debug("[HolderSync] Stop | Cancelled during top10_holders iteration.")
                        break

                try:
                    df = await self.context.api.get_top10_holders(
                        ts_code=ts_code,
                        period=period,
                    )
                    if df is not None and not df.empty:
                        all_dfs.append(df)
                        total_rows += len(df)
                    consecutive_errors = 0
                except (asyncio.CancelledError, EngineDisposedError, TushareAPIPermissionError):
                    # 取消/引擎释放/权限拒绝必须立即向上传播：
                    # 权限拒绝若被下方宽泛 except 吞没，会对全部数千只股票重复无效请求。
                    raise
                except Exception as e:
                    stock_errors += 1
                    consecutive_errors += 1
                    severity = classify_severity(e, context="general")
                    if severity == "system":
                        log_classified(
                            logger,
                            e,
                            "general",
                            "[HolderSync] top10_holders | SYSTEM-LEVEL failure for %s period=%s (%s): %s",
                            ts_code,
                            period,
                            exc_info=True,
                        )
                        raise
                    err_str = str(e).lower()
                    is_rate_limit = (
                        "每分钟最多访问" in err_str or "抱歉" in err_str or "频次超限" in err_str or "429" in err_str
                    )
                    if is_rate_limit:
                        rate_limit_hits += 1

                    # S17: surface failing ts_code to caller's SyncResult so partial
                    # failures are visible at the _run_impl aggregation layer.
                    if result is not None:
                        result.errors.append(f"top10_holders ts_code={ts_code} period={period}: {safe_error(e)}")

                    if stock_errors <= 3 or is_rate_limit:
                        log_classified(
                            logger,
                            e,
                            "general",
                            "[HolderSync] top10_holders | Skip %s period=%s (%s): %s",
                            ts_code,
                            period,
                            exc_info=True,
                        )
                    if consecutive_errors >= _MAX_ERRORS:
                        logger.warning(
                            "[HolderSync] top10_holders | %s consecutive errors, aborting",
                            consecutive_errors,
                        )
                        break

                if (i + 1) % _PROGRESS_LOG_INTERVAL == 0:
                    elapsed_info = ""
                    api_client = getattr(self.context, "api", None)
                    if api_client:
                        api_limiter = getattr(api_client, "_api_limiters", {}).get("top10_holders")
                        if api_limiter:
                            elapsed_info = f", rate={api_limiter.current_rate_per_min:.0f}/min"

                    logger.info(
                        "[HolderSync] top10_holders | Progress: %s/%s (%s%%), errors=%s, rate_limits=%s%s",
                        i + 1,
                        remaining,
                        (i + 1) * 100 // remaining,
                        stock_errors,
                        rate_limit_hits,
                        elapsed_info,
                    )

                if total_rows - checkpoint_rows >= _CHECKPOINT_INTERVAL and all_dfs:
                    if await self._save_top10_checkpoint(all_dfs, period):
                        checkpoint_rows = total_rows
                        all_dfs = []

            if all_dfs:
                combined = pd.concat(all_dfs, ignore_index=True)
                await self.context.cache.holder_dao.save_top10_holders(combined)
                logger.info(
                    "[HolderSync] Table | top10_holders period=%s: saved final batch of %s records",
                    period,
                    len(combined),
                )

            total_coverage = len(existing_ts_codes) + (remaining - stock_errors)
            logger.info(
                "[HolderSync] Table | top10_holders period=%s: "
                "%s records, "
                "coverage: %s/%s stocks, "
                "errors=%s, rate_limits=%s",
                period,
                total_rows,
                total_coverage,
                total,
                stock_errors,
                rate_limit_hits,
            )

            if consecutive_errors >= _MAX_ERRORS:
                return -1

            if self._cancelled or self._shutdown_event.is_set():
                return -1

            # S17: partial per-stock failures (non-abort, non-cancel) must surface
            # as PARTIAL so the aggregation layer can distinguish full success
            # from partial. Only set when result is provided; do not overwrite
            # an existing "failed"/"cancelled" status set by upstream logic.
            # D03-06：同时置 _top10_partial，供 _run_impl 以 status="partial" 写
            # sync_status（不得以默认 success 推水位）。
            if stock_errors > 0:
                self._top10_partial = True
                if result is not None and result.status not in (
                    SyncStatus.FAILED.value,
                    SyncStatus.CANCELLED.value,
                ):
                    result.status = SyncStatus.PARTIAL.value

            return total_rows
        except EngineDisposedError:
            raise
        except TushareAPIPermissionError:
            logger.warning(
                "[HolderSync] ⛔ Permission denied for top10_holders (period=%s)",
                period,
            )
            try:
                qe_date = datetime.datetime.strptime(period, "%Y%m%d").date()  # noqa: DTZ007  YYYYMMDD 业务日期字符串无时区语义
                await self.context.cache.sync_dao.update_sync_status(
                    "top10_holders",
                    qe_date,
                    0,
                    status="skipped_permission",
                    last_result_status=SYNC_RESULT_SKIPPED_PERMISSION,
                )
            except EngineDisposedError:
                raise
            except Exception as e:
                severity = classify_severity(e, context="general")
                log_classified(
                    logger,
                    e,
                    "general",
                    "[HolderSync] top10_holders | Failed to record skipped_permission status (%s): %s",
                    exc_info=True,
                )
                if severity == "system":
                    raise
            return _SUB_SYNC_SKIPPED_PERMISSION
        except Exception as e:
            self._log_sync_error("top10_holders", period, e)
            return -1

    @log_async_operation(threshold_ms=PerfThreshold.DB_SINGLE_QUERY)
    async def _get_existing_top10_ts_codes(self, period: str) -> set[str]:
        """
        Query the database for ts_codes that already have top10_holders
        data for the given period. Returns empty set on error (falls back
        to full sync).
        """
        try:
            return await self.context.cache.get_existing_top10_ts_codes(period)
        except EngineDisposedError:
            raise
        except Exception as e:
            severity = classify_severity(e, context="general")
            log_classified(
                logger,
                e,
                "general",
                "[HolderSync] top10_holders | Failed to query existing ts_codes "
                "for period=%s, falling back to full sync (%s): %s",
                period,
                exc_info=True,
            )
            if severity == "system":
                raise
            return set()

    @log_async_operation(threshold_ms=PerfThreshold.DB_BULK_IO)
    async def _save_top10_checkpoint(self, all_dfs: list[pd.DataFrame], period: str) -> bool:
        """
        Save accumulated top10_holders data as a checkpoint.
        This ensures that if the sync is interrupted, already-fetched data
        is persisted and won't need to be re-fetched on the next run.

        Returns True if checkpoint was saved successfully, False otherwise.
        Caller MUST NOT clear all_dfs unless this returns True, otherwise
        data will be lost.
        """
        try:
            combined = pd.concat(all_dfs, ignore_index=True)
            await self.context.cache.holder_dao.save_top10_holders(combined)
            logger.info(
                "[HolderSync] top10_holders | Checkpoint saved: %s records for period=%s",
                len(combined),
                period,
            )
            return True
        except EngineDisposedError:
            raise
        except Exception as e:
            severity = classify_severity(e, context="general")
            log_classified(
                logger,
                e,
                "general",
                "[HolderSync] top10_holders | Checkpoint save failed for period=%s (%s): %s",
                period,
                exc_info=True,
            )
            if severity == "system":
                raise
            return False

    def _log_sync_error(self, table_name: str, date_str: str, e: Exception):
        severity = classify_severity(e, context="general")
        log_classified(
            logger,
            e,
            "general",
            "[HolderSync] Table | Error syncing %s date=%s (%s): %s",
            table_name,
            date_str,
            exc_info=True,
        )
        if severity == "system":
            raise

    @log_async_operation(threshold_ms=PerfThreshold.DB_BULK_IO)
    async def _sync_one_table(
        self,
        api_func: typing.Any,
        save_func: typing.Any,
        table_name: str,
        end_date: str | None,
    ):
        """
        Fetch a full-market snapshot for one table by end_date.
        Returns row count on success, -1 on error.
        """
        try:
            df = await api_func(end_date=end_date)
            if df is not None and not df.empty:
                await save_func(df)
                logger.debug(
                    "[HolderSync] Table | %s end_date=%s: %s records",
                    table_name,
                    end_date,
                    len(df),
                )
                return len(df)
            logger.debug(
                "[HolderSync] Table | %s end_date=%s: no data",
                table_name,
                end_date,
            )
            return 0
        except EngineDisposedError:
            raise
        except TushareAPIPermissionError:
            logger.warning(
                "[HolderSync] ⛔ Permission denied for %s",
                table_name,
            )
            if end_date:
                qe_date = datetime.datetime.strptime(end_date, "%Y%m%d").date()  # noqa: DTZ007  YYYYMMDD 业务日期字符串无时区语义
                await self.context.cache.sync_dao.update_sync_status(
                    table_name,
                    qe_date,
                    0,
                    status="skipped_permission",
                    last_result_status=SYNC_RESULT_SKIPPED_PERMISSION,
                )
            return _SUB_SYNC_SKIPPED_PERMISSION
        except Exception as e:
            severity = classify_severity(e, context="general")
            log_classified(
                logger,
                e,
                "general",
                "[HolderSync] Table | Error syncing %s end_date=%s (%s): %s",
                table_name,
                end_date,
                exc_info=True,
            )
            if severity == "system":
                raise
            return -1

    @log_async_operation(threshold_ms=PerfThreshold.DB_BULK_IO)
    async def _sync_pledge_stat(self):
        """
        Fetch the latest full-market pledge_stat snapshot.
        pledge_stat snapshots are keyed by end_date (typically weekly Fridays).

        Strategy: Try the most recent 4 Fridays as end_date to find a valid snapshot.
        Returns (row_count, actual_end_date) on success, (-1, None) on error,
        (-2, None) when Tushare permission is unavailable.
        """
        try:
            today = await self._get_effective_trade_date()
            days_since_friday = (today.weekday() - 4) % 7
            last_friday = today - datetime.timedelta(days=days_since_friday)

            df = None
            actual_end_date = None
            all_api_failed = True
            truncated = False
            for attempt in range(4):
                if self._cancelled:
                    logger.debug("[HolderSync] pledge_stat | Cancelled during retry loop.")
                    return -1, None

                candidate = last_friday - datetime.timedelta(weeks=attempt)
                end_date = candidate.strftime("%Y%m%d")
                try:
                    df = await self.context.api.get_pledge_stat(end_date=end_date)
                    all_api_failed = False
                except (asyncio.CancelledError, EngineDisposedError, TushareAPIPermissionError):
                    # 取消/引擎释放/权限拒绝立即传播，不得被重试循环吞没（避免 4 次无效重试）。
                    raise
                except Exception as api_err:
                    severity = classify_severity(api_err, context="general")
                    log_classified(
                        logger,
                        api_err,
                        "general",
                        "[HolderSync] pledge_stat | API error for end_date=%s (%s): %s",
                        end_date,
                        exc_info=True,
                    )
                    if severity == "system":
                        raise
                    continue

                if df is not None and not df.empty:
                    actual_end_date = candidate
                    if df.attrs.get("truncated") is True:
                        # MAJOR-07：分页中途失败仅返回部分快照。保存部分数据但不推进水位
                        # （count<0 → _run_impl 记失败），下次同步重跑收敛。
                        truncated = True
                        logger.warning(
                            "[HolderSync] pledge_stat | end_date=%s: 分页中途失败仅得 %s 行（不完整），"
                            "保存部分数据但不推进水位。",
                            end_date,
                            len(df),
                        )
                    else:
                        logger.debug("[HolderSync] pledge_stat | Got data for end_date=%s", end_date)
                    break
                logger.debug("[HolderSync] pledge_stat | No data for end_date=%s", end_date)

            if df is not None and not df.empty:
                # pledge_stat API does not return ann_date; do NOT synthesize it
                # to avoid lookahead bias in as_of queries (see MD-001).
                await self.context.cache.financial_dao.save_pledge_stat(df)
                logger.debug("[HolderSync] Table | pledge_stat: %s records", len(df))
                if truncated:
                    return -1, actual_end_date
                return len(df), actual_end_date

            if all_api_failed:
                logger.warning("[HolderSync] Table | ⚠️ pledge_stat: all API calls failed")
                return -1, None

            logger.debug(
                "[HolderSync] Table | pledge_stat: no data",
            )
            return 0, None
        except TushareAPIPermissionError:
            logger.warning(
                "[HolderSync] ⛔ Permission denied for pledge_stat",
            )
            try:
                today = await self._get_effective_trade_date()
                await self.context.cache.sync_dao.update_sync_status(
                    "pledge_stat",
                    today,
                    0,
                    status="skipped_permission",
                    last_result_status=SYNC_RESULT_SKIPPED_PERMISSION,
                )
            except EngineDisposedError:  # pragma: no cover - 防御性守卫，EngineDisposedError 从 API 层抛出概率极低
                raise
            except Exception as e:
                severity = classify_severity(e, context="general")
                log_classified(
                    logger,
                    e,
                    "general",
                    "[HolderSync] pledge_stat | Failed to record skipped_permission status (%s): %s",
                    exc_info=True,
                )
                if severity == "system":
                    raise
            return _SUB_SYNC_SKIPPED_PERMISSION, None
        except Exception as e:
            severity = classify_severity(e, context="general")
            log_classified(
                logger,
                e,
                "general",
                "[HolderSync] Table | Error syncing pledge_stat (%s): %s",
                exc_info=True,
            )
            if severity == "system":
                raise
            return -1, None

    @log_async_operation(threshold_ms=PerfThreshold.DB_BULK_IO)
    async def _sync_share_float(self):
        """
        Fetch recent + upcoming share_float (限售解禁) by ann_date range.

        share_float is event-driven: announcements are published ahead of the
        actual float_date. Sync a window of [today - 90 days, today + 30 days]
        to capture both recent and upcoming 解禁 events.

        Returns (row_count, actual_date) on success, (-1, None) on error,
        (-2, None) when Tushare permission is unavailable.
        """
        try:
            today = await self._get_effective_trade_date()
            start_date = (today - datetime.timedelta(days=90)).strftime("%Y%m%d")
            end_date = (today + datetime.timedelta(days=30)).strftime("%Y%m%d")

            if self._cancelled:
                logger.debug("[HolderSync] share_float | Cancelled before API call.")
                return -1, None

            df = await self.context.api.get_share_float(start_date=start_date, end_date=end_date)

            if df is not None and not df.empty:
                await self.context.cache.save_share_float(df)
                logger.debug(
                    "[HolderSync] Table | share_float ann_date %s~%s: %s records",
                    start_date,
                    end_date,
                    len(df),
                )
                if df.attrs.get("truncated") is True:
                    # D03-01：分页中途失败 / max_pages 截断（同 MAJOR-07 模式）。已抓部分
                    # UPSERT 幂等落库，但返回 -1 让 _run_impl 记失败、不推进 success 水位，
                    # 下轮重拉整个窗口补齐（R21/R24）。
                    logger.warning(
                        "[HolderSync] share_float ann_date %s~%s: 分页结果被截断仅得 %s 行（不完整），"
                        "已落库部分数据但不推进水位。",
                        start_date,
                        end_date,
                        len(df),
                    )
                    return -1, today
                return len(df), today

            logger.debug(
                "[HolderSync] Table | share_float ann_date %s~%s: no data",
                start_date,
                end_date,
            )
            return 0, today
        except EngineDisposedError:
            raise
        except TushareAPIPermissionError:
            logger.warning(
                "[HolderSync] ⛔ Permission denied for share_float",
            )
            try:
                today = await self._get_effective_trade_date()
                await self.context.cache.sync_dao.update_sync_status(
                    "share_float",
                    today,
                    0,
                    status="skipped_permission",
                    last_result_status=SYNC_RESULT_SKIPPED_PERMISSION,
                )
            except EngineDisposedError:
                raise
            except Exception as e:
                severity = classify_severity(e, context="general")
                log_classified(
                    logger,
                    e,
                    "general",
                    "[HolderSync] share_float | Failed to record skipped_permission status (%s): %s",
                    exc_info=True,
                )
                if severity == "system":
                    raise
            return _SUB_SYNC_SKIPPED_PERMISSION, None
        except Exception as e:
            severity = classify_severity(e, context="general")
            log_classified(
                logger,
                e,
                "general",
                "[HolderSync] Table | Error syncing share_float (%s): %s",
                exc_info=True,
            )
            if severity == "system":
                raise
            return -1, None

    @log_async_operation(threshold_ms=PerfThreshold.DB_BULK_IO)
    async def _sync_pledge_detail(self):
        """
        Fetch recent pledge_detail (股权质押明细) by ann_date range.

        pledge_detail is event-driven. Sync a window of
        [today - 90 days, today] to capture recent pledge announcements.

        DAT-09：pledge_detail 此前无任何同步入口（SYNCED_TABLES 与历史同步均未覆盖），
        重建表后若不同步则为空表；本方法复刻 _sync_share_float/_sync_stk_holdertrade 模式
        接入调用链。

        M1(review 730)：pledge_detail 单次最大 1000 行（官方限量 doc_id=111），
        90 天全市场单次调用会被截断且首日缺口永久缺失；改为按交易日逐日拉取
        （单日全市场质押公告远小于 1000 行）。交易日历不可用时回退自然日
        （周末/节假日 API 返回空，不报错）。
        D03-06：单日仍需分页兜底（get_pledge_detail 已走分页封装）；分页未完成时
        ``df.attrs["truncated"] is True``，该日记失败日，不推进水位。

        Returns (row_count, actual_date) on success, (-1, None) on error,
        (-2, None) when Tushare permission is unavailable.
        """
        try:
            today = await self._get_effective_trade_date()
            start_date = today - datetime.timedelta(days=90)

            if self._cancelled or self._host_cancelled():
                logger.debug("[HolderSync] pledge_detail | Cancelled before API call.")
                return -1, None

            trade_calendar = getattr(getattr(self.context, "processor", None), "trade_calendar", None)
            if trade_calendar is not None:
                trade_dates = await trade_calendar.get_trade_dates(start_date, today)
            else:
                day_count = (today - start_date).days + 1
                trade_dates = [start_date + datetime.timedelta(days=n) for n in range(day_count)]

            frames: list[pd.DataFrame] = []
            # 对齐 _sync_pledge_stat 的 all_api_failed 模式：单日 API 失败不再让整批
            # 直接 (-1, None)（与 _sync_top10_holders/_sync_members 的逐条错误隔离一致）。
            all_api_failed = True
            # D03-08：统计失败天数与中途取消。90 天窗口内任一日失败/取消都意味着存在
            # 缺口；已抓分片仍落库（UPSERT 幂等、重跑收敛），但不得返回成功水位，否则
            # _run_impl 会以 success 推进 pledge_detail 水位并永久漏掉该缺口
            # （R21 缺失值伪装 / R22 水位不得跨洞推进）。
            failed_days = 0
            cancelled_mid_batch = False
            for day in trade_dates:
                if self._cancelled or self._host_cancelled():
                    cancelled_mid_batch = True
                    break
                try:
                    df = await self.context.api.get_pledge_detail(ann_date=day.strftime("%Y%m%d"))
                except (asyncio.CancelledError, EngineDisposedError, TushareAPIPermissionError):
                    # 取消/引擎释放/权限拒绝立即传播，不得被逐日循环吞没（避免数十次无效请求）。
                    raise
                except Exception as e:
                    severity = classify_severity(e, context="general")
                    log_classified(
                        logger,
                        e,
                        "general",
                        "[HolderSync] pledge_detail | API error for ann_date=%s (%s): %s",
                        day.strftime("%Y%m%d"),
                        exc_info=True,
                    )
                    if severity == "system":
                        raise
                    failed_days += 1
                    continue
                all_api_failed = False
                if df is not None and not df.empty:
                    if df.attrs.get("truncated") is True:
                        # D03-06（R21/R22）：分页未完成（中途失败或触及 max_pages）
                        # 即该日明细不完整。已抓分片仍落库（UPSERT 幂等、重跑收敛），
                        # 但按失败日处理：不得静默丢弃截断明细并推进水位。
                        logger.warning(
                            "[HolderSync] pledge_detail | %s 分页未完成，仅得 %s 行（不完整），"
                            "记失败日且不推进水位，等待下次重跑。",
                            day,
                            len(df),
                        )
                        failed_days += 1
                    frames.append(df)

            # 先落库已抓分片（UPSERT 幂等），再决定是否推进水位。
            if frames:
                combined = pd.concat(frames, ignore_index=True)
                await self.context.cache.save_pledge_detail(combined)
                logger.debug(
                    "[HolderSync] Table | pledge_detail ann_date %s~%s: %s records（%s 天失败，取消=%s）",
                    start_date.strftime("%Y%m%d"),
                    today.strftime("%Y%m%d"),
                    len(combined),
                    failed_days,
                    cancelled_mid_batch,
                )

            if cancelled_mid_batch:
                logger.warning(
                    "[HolderSync] pledge_detail | 中途取消：已保存 %s 天分片，不推进水位等待重跑。",
                    len(frames),
                )
                return -1, None

            if failed_days > 0:
                logger.warning(
                    "[HolderSync] pledge_detail | %s 天取数失败：已保存 %s 天分片，不推进水位等待重跑。",
                    failed_days,
                    len(frames),
                )
                return -1, None

            if frames:
                return len(combined), today

            if all_api_failed:
                logger.warning("[HolderSync] Table | ⚠️ pledge_detail: all API calls failed")
                return -1, None

            logger.debug(
                "[HolderSync] Table | pledge_detail ann_date %s~%s: no data",
                start_date.strftime("%Y%m%d"),
                today.strftime("%Y%m%d"),
            )
            return 0, today
        except EngineDisposedError:
            raise
        except TushareAPIPermissionError:
            logger.warning(
                "[HolderSync] ⛔ Permission denied for pledge_detail",
            )
            try:
                today = await self._get_effective_trade_date()
                await self.context.cache.sync_dao.update_sync_status(
                    "pledge_detail",
                    today,
                    0,
                    status="skipped_permission",
                    last_result_status=SYNC_RESULT_SKIPPED_PERMISSION,
                )
            except EngineDisposedError:
                raise
            except Exception as e:
                severity = classify_severity(e, context="general")
                log_classified(
                    logger,
                    e,
                    "general",
                    "[HolderSync] pledge_detail | Failed to record skipped_permission status (%s): %s",
                    exc_info=True,
                )
                if severity == "system":
                    raise
            return _SUB_SYNC_SKIPPED_PERMISSION, None
        except Exception as e:
            severity = classify_severity(e, context="general")
            log_classified(
                logger,
                e,
                "general",
                "[HolderSync] Table | Error syncing pledge_detail (%s): %s",
                exc_info=True,
            )
            if severity == "system":
                raise
            return -1, None

    @log_async_operation(threshold_ms=PerfThreshold.DB_BULK_IO)
    async def _sync_stk_holdertrade(self):
        """
        Fetch recent stk_holdertrade (股东增减持) by ann_date range.

        stk_holdertrade is event-driven. Sync a window of
        [today - 90 days, today] to capture recent 增减持 events.

        Returns (row_count, actual_date) on success, (-1, None) on error,
        (-2, None) when Tushare permission is unavailable.
        """
        try:
            today = await self._get_effective_trade_date()
            start_date = (today - datetime.timedelta(days=90)).strftime("%Y%m%d")
            end_date = today.strftime("%Y%m%d")

            if self._cancelled:
                logger.debug("[HolderSync] stk_holdertrade | Cancelled before API call.")
                return -1, None

            df = await self.context.api.get_stk_holdertrade(start_date=start_date, end_date=end_date)

            if df is not None and not df.empty:
                await self.context.cache.save_stk_holdertrade(df)
                logger.debug(
                    "[HolderSync] Table | stk_holdertrade ann_date %s~%s: %s records",
                    start_date,
                    end_date,
                    len(df),
                )
                if df.attrs.get("truncated") is True:
                    # D03-01：分页中途失败 / max_pages 截断（同 MAJOR-07 模式）。已抓部分
                    # UPSERT 幂等落库，但返回 -1 让 _run_impl 记失败、不推进 success 水位，
                    # 下轮重拉整个窗口补齐（R21/R24）。
                    logger.warning(
                        "[HolderSync] stk_holdertrade ann_date %s~%s: 分页结果被截断仅得 %s 行（不完整），"
                        "已落库部分数据但不推进水位。",
                        start_date,
                        end_date,
                        len(df),
                    )
                    return -1, today
                return len(df), today

            logger.debug(
                "[HolderSync] Table | stk_holdertrade ann_date %s~%s: no data",
                start_date,
                end_date,
            )
            return 0, today
        except EngineDisposedError:
            raise
        except TushareAPIPermissionError:
            logger.warning(
                "[HolderSync] ⛔ Permission denied for stk_holdertrade",
            )
            try:
                today = await self._get_effective_trade_date()
                await self.context.cache.sync_dao.update_sync_status(
                    "stk_holdertrade",
                    today,
                    0,
                    status="skipped_permission",
                    last_result_status=SYNC_RESULT_SKIPPED_PERMISSION,
                )
            except EngineDisposedError:
                raise
            except Exception as e:
                severity = classify_severity(e, context="general")
                log_classified(
                    logger,
                    e,
                    "general",
                    "[HolderSync] stk_holdertrade | Failed to record skipped_permission status (%s): %s",
                    exc_info=True,
                )
                if severity == "system":
                    raise
            return _SUB_SYNC_SKIPPED_PERMISSION, None
        except Exception as e:
            severity = classify_severity(e, context="general")
            log_classified(
                logger,
                e,
                "general",
                "[HolderSync] Table | Error syncing stk_holdertrade (%s): %s",
                exc_info=True,
            )
            if severity == "system":
                raise
            return -1, None

    @staticmethod
    def _get_recent_quarter_ends(count: typing.Any = 2):
        """
        Return the most recent `count` quarter-end dates (YYYYMMDD strings)
        that have already passed, ordered oldest first (ascending).

        D03-06：必须升序。_run_impl 按顺序为每个季度写 sync_status，而
        ``last_data_date`` 只由 success 写入且经 GREATEST 单调推进；若先写最新季
        （季报尚未披露 → 0 行），旧季的真实行数会被单调守卫拦下，导致
        ``sync_status`` 长期锁死「最新季 + 0 行」（R21 缺失值伪装 / R22 单调性）。
        Example (today=2026-03-02): ['20250930', '20251231']
        """
        today = get_now().date()
        quarter_ends = []
        for year in range(today.year, today.year - 2, -1):
            for month, day in [(12, 31), (9, 30), (6, 30), (3, 31)]:
                qe = datetime.date(year, month, day)
                if qe < today:
                    quarter_ends.append(qe.strftime("%Y%m%d"))
                    if len(quarter_ends) >= count:
                        return sorted(quarter_ends)
        return sorted(quarter_ends)
