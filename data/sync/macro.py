import asyncio
import datetime
import logging
import time
import typing

import pandas as pd

from data.constants import MAJOR_INDICES
from utils.log_decorators import PerfThreshold, log_async_operation
from utils.error_classifier import classify_severity, log_classified
from utils.time_utils import get_now, parse_date

from .base import ISyncStrategy, SyncResult, SyncStatus, safe_error
from data.persistence.daos.base_dao import EngineDisposedError
from data.external.tushare_client import TushareAPIPermissionError
from data.constants import SYNC_RESULT_SKIPPED_PERMISSION

logger = logging.getLogger(__name__)

# Default lookback removed in favor of dynamic config.
# Shibor skip threshold: start from next day after latest
_SHIBOR_RESUME_OFFSET_DAYS = 1
# Fallback lookback when date parsing fails
_SHIBOR_FALLBACK_LOOKBACK_DAYS = 365

# M7.8: 循环体取消检查的时间间隔（秒），参考 data/sync/sw_industry.py 模式。
_CANCEL_CHECK_INTERVAL_SECONDS = 2.0

# D05-F04: 指数权重月度刷新阈值（天）。每个指数按自身最新落库日期独立计算，
# 不再以全表 MAX(trade_date) 判定「全部目标已完成」。
_INDEX_WEIGHT_REFRESH_INTERVAL_DAYS = 30


def _parse_period(p: typing.Any):
    """Parse Tushare macro period format (YYYYMM) to standard date string.

    Tushare macro APIs (cn_m, cn_cpi, cn_ppi) return period as 'YYYYMM' string.
    This function converts it to 'YYYY-MM-01' format for proper date parsing.

    Args:
        p: Period value (string, None, or NaN)

    Returns:
        str: 'YYYY-MM-01' format string, or original value if not YYYYMM format
        None: If input is NaN/None
    """
    if pd.isna(p):
        return None
    p_str = str(p).strip()
    if len(p_str) == 6 and p_str.isdigit():
        return f"{p_str[:4]}-{p_str[4:]}-01"
    return p_str


def _period_to_yyyymm(period: typing.Any) -> str | None:
    """将 period (date/Timestamp/str) 转为 Tushare 宏观接口的 YYYYMM 格式。

    Tushare 宏观接口 (cn_m, cn_cpi, cn_ppi) 的 start_m/end_m 参数
    要求 YYYYMM 格式，而非通用 API 的 YYYYMMDD 格式。
    """
    if period is None:
        return None
    if isinstance(period, str):
        # Already YYYYMM format (e.g. "202403")
        if len(period) == 6 and period.isdigit():
            return period
        # ISO date string (e.g. "2024-03-01") or YYYYMMDD — parse then format
        try:
            dt = parse_date(period)
            if hasattr(dt, "year") and hasattr(dt, "month"):
                return f"{dt.year}{dt.month:02d}"
        except (ValueError, TypeError):
            pass
        # Last resort: take first 6 digits
        return period[:6]
    if hasattr(period, "year") and hasattr(period, "month"):
        return f"{period.year}{period.month:02d}"
    return None


def _compute_publish_date(period_date: datetime.date) -> datetime.date:
    """保守估算宏观指标发布日期：报告期次月16日。

    中国宏观经济数据发布窗口：
    - CPI/PPI：次月 9-12 日发布
    - M2/M1/M0：次月 10-15 日发布
    统一使用次月 16 日作为保守估算，确保所有指标均已发布。
    """
    if period_date.month == 12:
        return datetime.date(period_date.year + 1, 1, 16)
    return datetime.date(period_date.year, period_date.month + 1, 16)


def _quarter_to_period_end(quarter: str) -> datetime.date | None:
    """将 Tushare cn_gdp 的 quarter 字符串（如 "2024Q4"）转为季度末日期。

    - Q1 → 03-31
    - Q2 → 06-30
    - Q3 → 09-30
    - Q4 → 12-31

    Returns:
        datetime.date 或 None（解析失败时）
    """
    if not isinstance(quarter, str) or len(quarter) != 6 or quarter[4] not in ("Q", "q"):
        return None
    try:
        year = int(quarter[:4])
        q = int(quarter[5])
    except ValueError:
        return None
    last_day = {1: 31, 2: 30, 3: 30, 4: 31}
    month = {1: 3, 2: 6, 3: 9, 4: 12}
    if q not in month:
        return None
    return datetime.date(year, month[q], last_day[q])


def _compute_gdp_publish_date(period_date: datetime.date) -> datetime.date:
    """保守估算 GDP 发布日期：季度结束后次月 20 日。

    中国 GDP 数据发布窗口（国家统计局）：
    - 一季度 GDP：4 月 16-20 日发布
    - 二季度 GDP：7 月 15-20 日发布
    - 三季度 GDP：10 月 18-20 日发布
    - 四季度 GDP：次年 1 月 18-20 日发布
    统一使用季度结束后次月 20 日作为保守估算，避免回测前视偏差。
    """
    if period_date.month == 12:
        return datetime.date(period_date.year + 1, 1, 20)
    next_month = period_date.month + 1
    # 季度末月份：3, 6, 9, 12 → 次月 4, 7, 10, 1
    return datetime.date(period_date.year, next_month, 20)


def _quarter_index(quarter: str) -> int:
    """将 "YYYYQN" 转为连续季度序号（year*4 + q-1），便于跨年比较与区间计算。"""
    if not isinstance(quarter, str) or len(quarter) != 6 or quarter[4] not in ("Q", "q") or not quarter[5].isdigit():
        raise ValueError(f"invalid quarter: {quarter!r}")
    return int(quarter[:4]) * 4 + int(quarter[5]) - 1


def _quarter_from_index(index: int) -> str:
    """将连续季度序号转回 "YYYYQN"。"""
    year, rem = divmod(index, 4)
    return f"{year}Q{rem + 1}"


def _iter_quarters(start_q: str, end_q: str) -> list[str]:
    """生成 [start_q, end_q] 闭区间内的全部季度（升序）。"""
    return [_quarter_from_index(i) for i in range(_quarter_index(start_q), _quarter_index(end_q) + 1)]


def _contiguous_quarter_runs(quarters: list[str]) -> list[tuple[str, str]]:
    """将季度列表按连续区间分组，供 cn_gdp 的 start_q/end_q 区间取数使用。

    把离散缺口合并为最少的区间，既补齐全部缺失季度又避免逐季调用导致限流压力。
    """
    if not quarters:
        return []
    ordered = sorted({_quarter_index(q) for q in quarters})
    runs: list[tuple[str, str]] = []
    run_start = prev = ordered[0]
    for idx in ordered[1:]:
        if idx == prev + 1:
            prev = idx
            continue
        runs.append((_quarter_from_index(run_start), _quarter_from_index(prev)))
        run_start = prev = idx
    runs.append((_quarter_from_index(run_start), _quarter_from_index(prev)))
    return runs


def _latest_quarter_before(period: datetime.date) -> str:
    """返回 period 当天（含）已结束的最近季度。

    D2-06：季末日必须返回当季（旧实现 month<=6 时把 2024-06-30 算成 Q1，少算一季）：
    - 2024-03-31 → "2024Q1"，2024-06-30 → "2024Q2"
    - 2024-09-30 → "2024Q3"，2024-12-31 → "2024Q4"
    - 非季末日取已结束的上一季：2024-06-29 → "2024Q1"，2025-01-05 → "2024Q4"

    Returns:
        "YYYYQN" 字符串
    """
    quarter_idx = period.year * 4 + (period.month - 1) // 3
    quarter_end = _quarter_to_period_end(_quarter_from_index(quarter_idx))
    if quarter_end is None or quarter_end > period:
        quarter_idx -= 1
    return _quarter_from_index(quarter_idx)


class MacroSyncStrategy(ISyncStrategy):
    """
    Strategy for syncing Macroeconomic data (M2, CPI, PPI, GDP, Shibor).
    Runs efficiently by checking the latest available data date.
    """

    _M2_COLUMNS: typing.ClassVar[list] = ["period", "m2", "m2_yoy", "m1", "m1_yoy", "m0", "m0_yoy"]
    # Phase 2D §3.2.6：cn_gdp 返回字段（quarter 已被 _COLUMN_RENAMES 重命名为 period）
    _GDP_COLUMNS: typing.ClassVar[list] = ["period", "gdp", "gdp_yoy", "pi", "pi_yoy", "si", "si_yoy", "ti", "ti_yoy"]

    def __init__(self, context: typing.Any):
        super().__init__(context)
        # M-DATA-11/D3: 复用 CacheManager 注册的 macro_dao（R13），不再自建实例。
        # 自建 DAO 持有创建时的 engine 引用且不在 DaoRegistry.sync_engines 同步清单内，
        # 引擎重建（onboarding 后建引擎/DB 重配置）后将永久指向过期引擎。
        self.dao = context.cache.macro_dao

    @staticmethod
    def _record_permission_skip(result: SyncResult, target: str) -> None:
        """登记权限跳过：进 warnings（可见降级），不计入 errors / 阻断初始化。

        D03-12：与 HolderSyncStrategy._record_permission_skip（holder D2-03）同语义——
        R21：缺失数据不得伪装为已完备，status 置 partial 并保留 warning；同步层
        sync_status 另记 skipped_permission（UI capability 指示器据此反映）。权限不足
        属账户档位限制而非 IO/DB 故障，不得计入 errors（否则初始化会把它当真实失败）。
        """
        result.warnings.append(f"{target}: skipped (Tushare permission denied)")
        if result.status not in (SyncStatus.FAILED.value, SyncStatus.CANCELLED.value):
            result.status = SyncStatus.PARTIAL.value

    @log_async_operation(threshold_ms=PerfThreshold.DB_SINGLE_QUERY)
    async def _get_effective_trade_date(self) -> datetime.date:
        """Prefer the latest closed trade date for default sync windows.

        review03-C14: 委托共享回退链（交易日历服务 → 已同步行情最大日期 → 显式抛错），
        不再回退到本地日历日。
        """
        from data.domain_services.trade_calendar_service import get_effective_trade_date

        return await get_effective_trade_date(getattr(self.context, "processor", None))

    @log_async_operation(
        operation_name="MacroSyncStrategy.run",
        threshold_ms=PerfThreshold.DB_BULK_IO,
    )
    async def _run_impl(self, **kwargs: typing.Any) -> SyncResult:
        result = SyncResult()
        # D2-08：宿主注入的轮次 cancel_event 已置位时不得复位 _cancelled 后继续发请求。
        if self._host_cancelled():
            result.status = SyncStatus.CANCELLED.value
            logger.info("[MacroSync] Run | ⏹️ 轮次取消信号已置位，跳过本轮同步。")
            return result
        self._cancelled = False

        try:
            await self._sync_macro_monthly(result)
            if self._check_cancelled(result):
                return result
            await self._sync_shibor_daily(result)
            if self._check_cancelled(result):
                return result
            await self._sync_index_weights(result)
        except asyncio.CancelledError:
            result.status = "cancelled"
            raise
        except EngineDisposedError:
            logger.warning("[MacroSync] Run | Engine disposed, stopping sync.")
            result.status = "failed"
            result.errors.append("Engine disposed during sync")
            raise
        except Exception as e:
            severity = classify_severity(e, context="general")
            error_info = log_classified(
                logger,
                e,
                "general",
                "[MacroSync] Run | failed (%s): %s",
                exc_info=True,
            )
            if severity == "system":
                raise
            result.status = "failed"
            result.errors.append(error_info["message_key"])
        if self._cancelled and result.status not in ("failed", "cancelled"):
            result.status = "cancelled"
        if result.status == "cancelled":
            logger.info(
                "[MacroSync] Run | ⚠️ Cancelled. Added=%s, Errors=%s",
                result.added,
                len(result.errors),
            )
        elif result.status != "failed":
            logger.info(
                "[MacroSync] Run | ✅ Complete. Added=%s, Errors=%s",
                result.added,
                len(result.errors),
            )
        return result

    @log_async_operation(threshold_ms=PerfThreshold.DB_BULK_IO)
    async def _sync_macro_monthly(self, result: typing.Any):
        """
        Fetch M2, CPI, PPI, GDP and merge into a single DataFrame before save.
        Merging in-memory avoids INSERT OR REPLACE wiping other columns.
        """
        try:
            # D03-09：月度指标按自身列非空水位续传（R22）。全表 MAX(period) 会被
            # 季度 GDP 行或领先发布的单一指标（如 M2 先于 CPI/PPI）推进，导致滞后
            # 指标窗口被永久跳过；此处 m2/cpi/ppi 各自使用独立起点。
            # R003-D03-01：起点取「水位月」（含）而非次月——水位所在月本身可能仍缺
            # 部分指标列（CPI/PPI 已到 2026-09、M2 停在 2026-08），回拉该月才能补齐；
            # 改为次月会永久跳过该月缺口（R22 单调水位不得越过缺口）。回拉产生的
            # 缺口 NaN 不会抹空既有列：MacroEconomy 指标列声明 null_protected，
            # UPSERT 更新分支走 coalesce(EXCLUDED, table)。
            monthly_latest = await self.dao.get_macro_monthly_latest_dates()
            start_m_by_api = {
                "cn_m": _period_to_yyyymm(monthly_latest.get("m2")),
                "cn_cpi": _period_to_yyyymm(monthly_latest.get("cpi")),
                "cn_ppi": _period_to_yyyymm(monthly_latest.get("ppi")),
            }

            df_m2 = await self.context.api.get_macro_data("cn_m", start_m=start_m_by_api["cn_m"])
            if self._check_cancelled(result):
                return
            df_cpi = await self.context.api.get_macro_data("cn_cpi", start_m=start_m_by_api["cn_cpi"])
            if self._check_cancelled(result):
                return
            df_ppi = await self.context.api.get_macro_data("cn_ppi", start_m=start_m_by_api["cn_ppi"])
            if self._check_cancelled(result):
                return

            # Phase 2D §3.2.6：cn_gdp 同步分支（D2-06 独立水位 + 历史缺口补齐）
            # v1.10.0 P0-1：cn_gdp 官方入参为 q/start_q/end_q（非 quarter），与
            # cn_m/cn_cpi/cn_ppi 的 start_m（YYYYMM）不兼容，使用专用 get_cn_gdp wrapper。
            # 不得用月度 MAX(period) 单点推算单季（如 M2 已到 2026-10 时只拉一个季），
            # 也不能只从最新季度往后拉：须以历史窗口 - 库内 gdp 非空季度 = 缺口 补齐。
            df_gdp = None
            try:
                df_gdp = await self._sync_gdp_backfill(result)
            except EngineDisposedError:  # pragma: no cover - 防御性守卫，EngineDisposedError 从 API 层抛出概率极低
                raise
            except TushareAPIPermissionError:
                logger.warning("[MacroSync] Monthly | ⛔ Permission denied for cn_gdp, skipping GDP")
                # GDP 权限不足不阻断 m2/cpi/ppi 同步，df_gdp 保持 None
            except Exception as e:
                severity = classify_severity(e, context="general")
                log_classified(
                    logger,
                    e,
                    "general",
                    "[MacroSync] Monthly | cn_gdp fetch failed, skipping GDP (%s): %s",
                    exc_info=True,
                )
                if severity == "system":
                    raise
                # GDP 失败不阻断 m2/cpi/ppi 同步，df_gdp 保持 None

            if self._check_cancelled(result):
                return

            merged = self._merge_macro_data(df_m2, df_cpi, df_ppi, df_gdp)

            if merged is not None and not merged.empty:
                count = await self.dao.save_macro_economy(merged)
                result.added += count if count else 0
                logger.debug("[MacroSync] Monthly | Saved %s macro records", count)
                latest_period = merged["period"].max() if "period" in merged.columns else get_now().date()
                if isinstance(latest_period, str):
                    if len(latest_period) == 6:
                        latest_period = parse_date(latest_period, "%Y%m").date()
                    else:
                        latest_period = parse_date(latest_period).date()
                await self.context.cache.sync_dao.update_sync_status(
                    "macro_economy",
                    latest_period,
                    count or 0,
                )

        except EngineDisposedError:
            raise
        except TushareAPIPermissionError:
            logger.warning("[MacroSync] Monthly | ⛔ Permission denied for macro APIs")
            # D03-12：权限不足记 warnings+partial（非 errors），与 holder D2-03 一致。
            self._record_permission_skip(result, "Macro Monthly")
            try:
                latest = await self.dao.get_macro_latest_date()
                if latest:
                    latest_period = parse_date(str(latest)).date() if isinstance(latest, str) else latest
                else:
                    latest_period = get_now().date()
                await self.context.cache.sync_dao.update_sync_status(
                    "macro_economy",
                    latest_period,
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
                    "[MacroSync] Monthly | Failed to record skipped_permission status (%s): %s",
                    exc_info=True,
                )
                if severity == "system":
                    raise
        except Exception as e:
            severity = classify_severity(e, context="general")
            log_classified(
                logger,
                e,
                "general",
                "[MacroSync] Monthly | failed (%s): %s",
                exc_info=True,
            )
            if severity == "system":
                raise
            result.errors.append(f"Macro Monthly: {safe_error(e)}")
            # S18 同模式：recoverable/operational 失败必须标记 partial，
            # 避免「有错误但 status=success」误导消费方（对齐 _sync_index_weights 循环分支）。
            if result.status not in ("failed", "cancelled"):
                result.status = SyncStatus.PARTIAL.value

    async def _sync_gdp_backfill(self, result: typing.Any):
        """按目标历史窗口补齐全部缺失季度（D2-06）。

        GDP 与月度 CPI/M2 共用 macro_economy 表，月度 MAX(period) 不能代表 GDP
        水位。此处以配置的历史窗口（``get_init_history_years``）生成应有季度集合，
        与库内 ``gdp IS NOT NULL`` 的季度集合做差，按连续缺失区间用
        ``start_q``/``end_q`` 批量补齐——既不受月度水位影响，也能回填历史缺口。

        PIT 说明：GDP 行 ``publish_date`` 为保守估算（季度末次月 20 日），**不是**
        官方精确披露时点；仅请求估算发布日已到的季度，避免拉取未公布数据。
        该估算晚于/接近实际发布窗口，不产生前视偏差，但不得当作严格 PIT 时间戳。

        Returns:
            合并后的 GDP DataFrame（含 period/gdp/... 列），无缺口或取数失败返回 None。
        """
        from utils.config_handler import ConfigHandler

        today = get_now().date()
        end_quarter = _latest_quarter_before(today)
        end_date = _quarter_to_period_end(end_quarter)
        # 若最近已结束季度的保守发布日未到（如 1 月 5 日时上年 Q4 尚未发布），回退一季。
        while end_date is not None and _compute_gdp_publish_date(end_date) > today:
            end_quarter = _quarter_from_index(_quarter_index(end_quarter) - 1)
            end_date = _quarter_to_period_end(end_quarter)
        if end_date is None:  # pragma: no cover - 防御性守卫，合法季度恒可解析
            return None

        years = max(1, int(ConfigHandler.get_init_history_years()))
        start_quarter = f"{today.year - years}Q1"
        start_date = _quarter_to_period_end(start_quarter)
        if start_date is None:  # pragma: no cover - 防御性守卫，合法季度恒可解析
            return None

        existing = await self.dao.get_gdp_periods(start_date, end_date)
        existing_set = set(existing)
        missing = [
            q for q in _iter_quarters(start_quarter, end_quarter) if _quarter_to_period_end(q) not in existing_set
        ]
        if not missing:
            return None

        runs = _contiguous_quarter_runs(missing)
        logger.debug(
            "[MacroSync] GDP | backfill %s quarter(s) in %s run(s) (%s..%s); publish_date is estimated, not official",
            len(missing),
            len(runs),
            start_quarter,
            end_quarter,
        )

        frames: list[pd.DataFrame] = []
        for run_start, run_end in runs:
            if self._check_cancelled(result):
                return None
            df = await self.context.api.get_cn_gdp(start_q=run_start, end_q=run_end)
            if df is not None and not df.empty:
                frames.append(df)

        if not frames:
            return None
        return pd.concat(frames, ignore_index=True)

    @classmethod
    def _merge_macro_data(
        cls,
        df_m2: typing.Any,
        df_cpi: typing.Any,
        df_ppi: typing.Any,
        df_gdp: typing.Any = None,
    ):
        """
        Merge M2/CPI/PPI/GDP DataFrames on period column.

        - M2/CPI/PPI: monthly period (YYYYMM), merged on period (月初)
        - GDP: quarterly period ("YYYYQN" → quarter-end date), independent rows

        Note: Column renaming is handled by TushareClient._COLUMN_RENAMES:
        - cn_m: month -> period
        - cn_cpi: month -> period, nt_val -> cpi
        - cn_ppi: month -> period, ppi_yoy -> ppi
        - cn_gdp: quarter -> period
        """
        merged = None

        if df_m2 is not None and not df_m2.empty:
            available = [c for c in cls._M2_COLUMNS if c in df_m2.columns]
            merged = df_m2[available].copy()

        merged = cls._merge_indicator(merged, df_cpi, "cpi")
        merged = cls._merge_indicator(merged, df_ppi, "ppi")

        # Phase 2D §3.2.6：追加 GDP 数据（季度粒度，period 为季度末日）
        # GDP 行与月度行 period 不同（2024-12-31 vs 2024-12-01），作为独立行 concat
        if df_gdp is not None and not df_gdp.empty:
            gdp_available = [c for c in cls._GDP_COLUMNS if c in df_gdp.columns]
            gdp_df = df_gdp[gdp_available].copy()
            if "period" in gdp_df.columns:
                # quarter 字符串（如 "2024Q4"）转季度末日期（如 2024-12-31）
                gdp_df["period"] = gdp_df["period"].apply(_quarter_to_period_end)
                gdp_df = gdp_df.dropna(subset=["period"])
                if not gdp_df.empty:
                    # 保守 publish_date：季度结束后次月 20 日
                    gdp_df["publish_date"] = gdp_df["period"].apply(_compute_gdp_publish_date)
                    if merged is not None and not merged.empty:
                        merged = pd.concat([merged, gdp_df], ignore_index=True)
                    else:
                        merged = gdp_df

        if merged is not None and not merged.empty:
            if "period" not in merged.columns:
                logger.warning("[MacroSync] _merge_macro_data | 'period' column missing after merge, returning None")
                return None

            # Tushare macro APIs (cn_m, cn_cpi, cn_ppi) return period as 'YYYYMM' string.
            # base_dao.py's pd.to_datetime(format='mixed') parses 'YYYYMM' as NaT.
            # Here we ensure it's either cleanly parsed or dropped if completely invalid.
            # GDP rows already have period as datetime.date, _parse_period passes through.
            merged["period"] = merged["period"].apply(_parse_period)
            merged["period"] = pd.to_datetime(merged["period"], format="mixed", errors="coerce").dt.date
            merged = merged.dropna(subset=["period"])

            # Compute publish_date
            # - GDP rows already have publish_date set (from _compute_gdp_publish_date)
            # - Monthly rows need publish_date computed (from _compute_publish_date)
            if "publish_date" not in merged.columns:
                merged["publish_date"] = merged["period"].apply(
                    lambda p: _compute_publish_date(p) if isinstance(p, datetime.date) else None
                )
            else:
                # Fill missing publish_date (monthly rows where GDP concat left NaN)
                mask = merged["publish_date"].isna()
                if bool(mask.any()):
                    merged.loc[mask, "publish_date"] = merged.loc[mask, "period"].apply(
                        lambda p: _compute_publish_date(p) if isinstance(p, datetime.date) else None
                    )

        return merged

    @staticmethod
    def _merge_indicator(merged: typing.Any, df: pd.DataFrame, target_col: typing.Any):
        """
        Merge a single indicator DataFrame into the merged result.

        Args:
            merged: Existing merged DataFrame or None
            df: Indicator DataFrame (columns already renamed by TushareClient._COLUMN_RENAMES)
            target_col: Target column name (e.g., 'cpi', 'ppi')
        """
        if df is None or df.empty:
            return merged

        if target_col not in df.columns:
            logger.warning("[MacroSync] _merge_indicator | '%s' column not found in data, skipping merge", target_col)
            return merged
        if "period" not in df.columns:
            logger.warning(
                "[MacroSync] _merge_indicator | 'period' column not found in %s data, skipping merge",
                target_col,
            )
            return merged

        indicator = df[["period", target_col]].drop_duplicates(subset=["period"])  # type: ignore[untyped]
        if merged is not None:
            return merged.merge(indicator, on="period", how="outer")
        return indicator

    @log_async_operation(threshold_ms=PerfThreshold.DB_BULK_IO)
    async def _sync_shibor_daily(self, result: typing.Any):
        try:
            # D03-09：Shibor 与 LPR 使用独立水位（R22）。LPR 同存于 shibor_daily，
            # 但 Shibor 落库会把全表 MAX(record_date) 推至最新交易日；若 LPR 复用
            # 该水位，瞬时失败会造成 LPR 永久漏数。LPR 仅以 lpr_1y 非空行计数。
            latest = await self.dao.get_shibor_latest_date()
            lpr_latest = await self.dao.get_lpr_latest_date()
            today = await self._get_effective_trade_date()

            initial_start: datetime.date | None = None
            if not latest or not lpr_latest:
                initial_start = await self._initial_sync_start(today)

            if not latest:
                start_date = initial_start or (today - datetime.timedelta(days=_SHIBOR_FALLBACK_LOOKBACK_DAYS))
            else:
                try:
                    last_dt = parse_date(latest)
                    start_date = last_dt.date() + datetime.timedelta(days=_SHIBOR_RESUME_OFFSET_DAYS)
                except ValueError:
                    logger.warning(
                        "[MacroSync] Invalid latest date '%s', fallback to 1 year.",
                        latest,
                    )
                    start_date = today - datetime.timedelta(days=_SHIBOR_FALLBACK_LOOKBACK_DAYS)

            if not lpr_latest:
                lpr_start_date = initial_start or (today - datetime.timedelta(days=_SHIBOR_FALLBACK_LOOKBACK_DAYS))
            else:
                try:
                    lpr_last_dt = parse_date(lpr_latest)
                    lpr_start_date = lpr_last_dt.date() + datetime.timedelta(days=_SHIBOR_RESUME_OFFSET_DAYS)
                except ValueError:
                    logger.warning(
                        "[MacroSync] Invalid LPR latest date '%s', fallback to 1 year.",
                        lpr_latest,
                    )
                    lpr_start_date = today - datetime.timedelta(days=_SHIBOR_FALLBACK_LOOKBACK_DAYS)

            # 任一数据集仍有缺口即继续；Shibor 已补齐但 LPR 落后时不得提前返回，
            # 否则独立 LPR 水位无法补拉。
            if start_date > today and lpr_start_date > today:
                logger.debug("[MacroSync] Shibor and LPR already up to date.")
                return

            end_str = today.strftime("%Y%m%d") if hasattr(today, "strftime") else str(today)

            df = None
            if start_date <= today:
                start_str = start_date.strftime("%Y%m%d") if hasattr(start_date, "strftime") else str(start_date)
                df = await self.context.api.get_shibor(
                    start_date=start_str,
                    end_date=end_str,
                )
                if self._check_cancelled(result):
                    return

            # Phase 3G §4.3.4：LPR 按自身水位独立拉取后独立入库。
            # 权限不足时降级为仅同步 shibor（与 shibor 同档位 points_120，通常一并可用）。
            lpr_df: pd.DataFrame | None = None
            if lpr_start_date <= today:
                lpr_start_str = (
                    lpr_start_date.strftime("%Y%m%d") if hasattr(lpr_start_date, "strftime") else str(lpr_start_date)
                )
                try:
                    lpr_df = await self.context.api.get_shibor_lpr(
                        start_date=lpr_start_str,
                        end_date=end_str,
                    )
                except TushareAPIPermissionError:
                    # 权限不足属既有降级语义，不计入错误、不标记 partial
                    logger.warning("[MacroSync] Shibor | ⛔ Permission denied for shibor_lpr API")
                except Exception as lpr_err:
                    severity = classify_severity(lpr_err, context="general")
                    log_classified(
                        logger,
                        lpr_err,
                        "general",
                        "[MacroSync] Shibor | LPR fetch failed (%s): %s",
                        exc_info=True,
                    )
                    if severity == "system":
                        raise
                    # D03-09：LPR 漏数必须如实标记 partial；独立水位未推进，下轮仍会补拉。
                    result.errors.append(f"Shibor LPR: {safe_error(lpr_err)}")
                    if result.status not in ("failed", "cancelled"):
                        result.status = SyncStatus.PARTIAL.value

            if self._check_cancelled(result):
                return

            if df is not None and not df.empty:
                count = await self.dao.save_shibor_daily(df)
                result.added += count if count else 0
                logger.debug("[MacroSync] Shibor | Saved %s records", count)
                await self.context.cache.sync_dao.update_sync_status(
                    "shibor_daily",
                    today,
                    count or 0,
                )

            # S15 fix: LPR 独立 upsert 到 shibor_daily 表的 lpr_1y/lpr_5y 列，
            # 避免 LPR 发布日为周末时因 shibor 主表无该日行导致数据丢失。
            if lpr_df is not None and not lpr_df.empty:
                lpr_count = await self.dao.save_lpr_daily(lpr_df)
                if lpr_count:
                    result.added += lpr_count
                    logger.debug("[MacroSync] Shibor | Saved %s LPR records", lpr_count)

        except EngineDisposedError:
            raise
        except TushareAPIPermissionError:
            logger.warning("[MacroSync] Shibor | ⛔ Permission denied for shibor API")
            # D03-12：同 Monthly，权限不足为可见降级而非错误。
            self._record_permission_skip(result, "Shibor")
            try:
                today = await self._get_effective_trade_date()
                await self.context.cache.sync_dao.update_sync_status(
                    "shibor_daily",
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
                    "[MacroSync] Shibor | Failed to record skipped_permission status (%s): %s",
                    exc_info=True,
                )
                if severity == "system":
                    raise
        except Exception as e:
            severity = classify_severity(e, context="general")
            log_classified(
                logger,
                e,
                "general",
                "[MacroSync] Shibor | failed (%s): %s",
                exc_info=True,
            )
            if severity == "system":
                raise
            result.errors.append(f"Shibor: {safe_error(e)}")
            # S18 同模式：recoverable/operational 失败必须标记 partial，
            # 避免「有错误但 status=success」误导消费方（对齐 _sync_index_weights 循环分支）。
            if result.status not in ("failed", "cancelled"):
                result.status = SyncStatus.PARTIAL.value

    async def _initial_sync_start(self, today: datetime.date) -> datetime.date:
        """无水位时（Shibor 或 LPR 首跑）的历史窗口起点，沿用原 Shibor 建仓逻辑。"""
        from utils.config_handler import ConfigHandler

        years = ConfigHandler.get_init_history_years()
        rough_start_date = today - datetime.timedelta(days=int(250 * years * 2.0))
        all_dates = await self.context.processor.trade_calendar.get_trade_dates(  # type: ignore[union-attr]
            start_date=rough_start_date,
            end_date=today,
        )
        return (
            all_dates[-(250 * years)]
            if len(all_dates) >= (250 * years)
            else (all_dates[0] if all_dates else (today - datetime.timedelta(days=365 * years)))
        )

    @log_async_operation(threshold_ms=PerfThreshold.DB_BULK_IO)
    async def _sync_index_weights(self, result: typing.Any):
        try:
            market_dao = self.context.cache.market_dao
            latest_by_index = await market_dao.get_latest_index_weight_dates(MAJOR_INDICES)

            today_date = await self._get_effective_trade_date()

            # D05-F04: 为每个 MAJOR_INDICES 目标独立计算续传窗口。
            # 水位来自该指数自身已落库的最新 trade_date，故某指数失败时其窗口
            # 不会被其他成功指数推进的全表 MAX 越过；重跑仍从失败窗口继续。
            initial_start: datetime.date | None = None
            pending: list[tuple[str, datetime.date]] = []
            for idx_code in MAJOR_INDICES:
                latest = latest_by_index.get(idx_code)
                if not latest:
                    if initial_start is None:
                        initial_start = await self._index_weight_initial_start(today_date)
                    pending.append((idx_code, initial_start))
                    continue
                last_dt = parse_date(latest)
                last_date = last_dt.date() if hasattr(last_dt, "date") else last_dt
                if (today_date - last_date).days <= _INDEX_WEIGHT_REFRESH_INTERVAL_DAYS:
                    # 该指数未到月度刷新窗口（独立节流，不受其他指数影响）
                    continue
                pending.append((idx_code, last_date + datetime.timedelta(days=1)))

            if not pending:
                logger.debug("[MacroSync] Index weights up to date (monthly).")
                return

            end_str = today_date.strftime("%Y%m%d")
            logger.debug(
                "[MacroSync] IndexWeight | Syncing %s/%s indices...",
                len(pending),
                len(MAJOR_INDICES),
            )

            if self._check_cancelled(result):
                return

            iw_saved = 0
            failed_indices: list[str] = []
            permission_denied_indices: list[str] = []
            # M7.8: 转时间维度取消检查（每 2s），参考 sw_industry.py 模式。
            last_cancel_check = time.monotonic()
            for idx_code, start_date in pending:
                now = time.monotonic()
                if now - last_cancel_check >= _CANCEL_CHECK_INTERVAL_SECONDS:
                    last_cancel_check = now
                    if self._check_cancelled(result):
                        # 取消时直接 return，跳过 update_sync_status，避免部分成功被标记为 success。
                        # 与 sibling 方法形式一致（都跳过 update_sync_status），但语义略不同：
                        # 此处 save 已在循环内发生，sync_status.last_data_date 会暂时落后于
                        # index_weight 表实际最新日期，由 save_index_weights 的 upsert 幂等性保证可重入。
                        return

                start_str = start_date.strftime("%Y%m%d") if hasattr(start_date, "strftime") else str(start_date)
                try:
                    df = await self.context.api.get_index_weight(
                        index_code=idx_code,
                        start_date=start_str,
                        end_date=end_str,
                    )

                    if df is not None and not df.empty:
                        if df.attrs.get("truncated") is True:
                            # D03-01：index_weight 的续传水位取自该指数已落库的
                            # MAX(trade_date)（get_latest_index_weight_dates）。截断结果只含
                            # 最新若干页（接口倒序），落库会把水位推进到截断点，使更早历史
                            # 永久无法补齐（R24）。故截断时不落库、记失败，per-index MAX 停在
                            # 上一完整区间，下轮从缺口起点重拉。
                            logger.warning(
                                "[MacroSync] IndexWeight | %s 分页结果被截断（窗口 %s~%s），"
                                "为免水位越过缺口本轮放弃落库，记失败待下轮重拉。",
                                idx_code,
                                start_str,
                                end_str,
                            )
                            failed_indices.append(idx_code)
                            result.status = SyncStatus.PARTIAL.value
                            result.errors.append(f"index_code={idx_code}: paginated result truncated")
                        else:
                            count = await self.context.cache.market_dao.save_index_weights(df)
                            if count:
                                iw_saved += count
                                result.added += count
                except EngineDisposedError:
                    raise
                except TushareAPIPermissionError:
                    permission_denied_indices.append(idx_code)
                    logger.warning(
                        "[MacroSync] IndexWeight | ⛔ Permission denied for %s",
                        idx_code,
                    )
                except Exception as e:
                    severity = classify_severity(e, context="general")
                    log_classified(
                        logger,
                        e,
                        "general",
                        "[MacroSync] IndexWeight | Failed (%s): %s (index=%s)",
                        idx_code,
                        exc_info=True,
                    )
                    if severity == "system":
                        raise
                    # S18 fix: 部分 index fetch 失败时标记 partial 并记录错误，
                    # 避免状态保持 success 误导监控。system 级别已 raise 不会到此。
                    failed_indices.append(idx_code)
                    result.status = SyncStatus.PARTIAL.value
                    result.errors.append(f"index_code={idx_code}: {safe_error(e)}")

            # D05-F04: 尾部总体状态如实反映本轮是否存在未完成目标；
            # 失败指数的窗口未推进（无新行落库），下轮仍会重试。
            # 权限拒绝与合法空分开：无任何数据落库且全部跳过源于权限时记 skipped_permission。
            if failed_indices:
                status = "partial"
            elif len(permission_denied_indices) == len(pending):
                # 全部目标均因权限跳过（且无失败）→ 如实记 skipped_permission
                status = "skipped_permission"
            else:
                status = "success"
            await self.context.cache.sync_dao.update_sync_status(
                "index_weight",
                today_date,
                iw_saved,
                status=status,
            )
            logger.debug("[MacroSync] IndexWeight | Total: %s records", iw_saved)

        except EngineDisposedError:
            raise
        except TushareAPIPermissionError:
            logger.warning(
                "[MacroSync] IndexWeight | ⛔ Permission denied",
            )
            try:
                today_date = await self._get_effective_trade_date()
                await self.context.cache.sync_dao.update_sync_status(
                    "index_weight",
                    today_date,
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
                    "[MacroSync] IndexWeight | Failed to record skipped_permission status (%s): %s",
                    exc_info=True,
                )
                if severity == "system":
                    raise
        except Exception as e:
            severity = classify_severity(e, context="general")
            log_classified(
                logger,
                e,
                "general",
                "[MacroSync] IndexWeight | failed (%s): %s",
                exc_info=True,
            )
            if severity == "system":
                raise
            result.errors.append(f"IndexWeight: {safe_error(e)}")
            # S18 同模式：recoverable/operational 失败必须标记 partial，
            # 避免「有错误但 status=success」误导消费方（对齐循环内单指数失败分支）。
            if result.status not in ("failed", "cancelled"):
                result.status = SyncStatus.PARTIAL.value

    async def _index_weight_initial_start(self, today_date: datetime.date) -> datetime.date:
        """无历史数据的指数从初始历史窗口建仓（D05-F04，沿用原全表逻辑）。"""
        from utils.config_handler import ConfigHandler

        years = ConfigHandler.get_init_history_years()
        rough_start_date = today_date - datetime.timedelta(days=int(250 * years * 2.0))
        all_dates = await self.context.processor.trade_calendar.get_trade_dates(  # type: ignore[union-attr]
            start_date=rough_start_date,
            end_date=today_date,
        )
        return (
            all_dates[-(250 * years)]
            if len(all_dates) >= (250 * years)
            else (all_dates[0] if all_dates else (today_date - datetime.timedelta(days=365 * years)))
        )
