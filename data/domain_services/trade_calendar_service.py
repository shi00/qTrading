"""
TradeCalendarService — 统一交易日历服务。

提供单一入口的交易日历操作，整合 Database、Tushare API 和 Offline Calendar 三种数据源。

设计原则:
1. 单一入口: 所有交易日历相关操作统一通过此类
2. 优雅降级: 数据库不可用时自动切换到离线模式
3. 智能缓存: 热点数据内存缓存，减少数据库压力
4. 自动补齐: 数据缺失时自动从 Tushare 拉取并入库
"""

from __future__ import annotations

import asyncio
import datetime
import logging
from collections.abc import Iterator
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from cachetools import TTLCache
import pandas as pd

from data.constants import MARKET_CLOSE_HOUR
from data.domain_services.offline_calendar import OfflineCalendar

# R5：DAO 在引擎已释放时抛 EngineDisposedError，本服务所有降级分支必须让它传播
# （已释放引擎上的「降级结果」等于伪成功，见 docs/governance/redlines.yml R5）。
from data.persistence.daos.base_dao import EngineDisposedError
from utils.app_env import is_e2e_mode
from utils.error_classifier import classify_severity, log_classified
from utils.log_decorators import PerfThreshold, log_async_operation
from utils.loop_local import get_loop_local
from utils.time_utils import get_now, parse_date

if TYPE_CHECKING:
    from data.cache.cache_manager import CacheManager
    from data.external.tushare_client import TushareClient

logger = logging.getLogger(__name__)

# 最近交易日缓存的 key = 截断日期（见 _latest_trade_date_cutoff）：跨 16:00 后 key 自然改变，
# 收盘前写入的「昨日」结果不会被 16:00 日更复用。TTL 窗口内最多并存两个截断日期
# （跨 16:00 的前后各一个），跨午夜时截断日期不变，故容量取 2 即足够。

# 前后交易日搜索窗口（自然日）。A 股最长休市出现在 2020 年春节（延长至 2 月 2 日，
# 前一交易日 1/23 与后一交易日 2/3 相距 11 个自然日）；10 天窗口会在长假边缘
# 查不到相邻交易日而返回 None。30 天为安全余量，DB/离线日历按 30 天查询成本可忽略。
_TRADE_DATE_SEARCH_WINDOW_DAYS = 30

# 缺失自然日补数的连续段上限（D10-002）：段数超过该值时合并为单段补拉，
# 避免碎片化缺口（如仅缺周末行）把一次请求放大为数十次 API 调用。
_MAX_BACKFILL_SEGMENTS = 8


def _latest_trade_date_cutoff(now: datetime.datetime) -> datetime.date:
    """「最近交易日」口径的截断日期：16:00 (MARKET_CLOSE_HOUR) 前取昨日，否则取当日。

    该日期同时是 ``get_latest_trade_date`` 的缓存键：15:55-15:59 写入的「昨日」结果挂在
    昨日键下，16:00 起日更按当日键查询必然未命中，不会把收盘前的旧值当成当日结果。
    """
    if now.hour < MARKET_CLOSE_HOUR:
        return (now - datetime.timedelta(days=1)).date()
    return now.date()


def _iter_natural_days(start: datetime.date, end: datetime.date) -> Iterator[datetime.date]:
    """按自然日逐个产出 ``[start, end]``（含端点），不跳过周末/节假日。"""
    day = start
    while day <= end:
        yield day
        day += datetime.timedelta(days=1)


def _contiguous_segments(days: set[datetime.date]) -> list[tuple[datetime.date, datetime.date]]:
    """把自然日集合合并为连续区间段（升序）。"""
    segments: list[tuple[datetime.date, datetime.date]] = []
    for day in sorted(days):
        if segments and day == segments[-1][1] + datetime.timedelta(days=1):
            segments[-1] = (segments[-1][0], day)
        else:
            segments.append((day, day))
    return segments


@dataclass
class CalendarCoverage:
    """交易日历区间的覆盖结果（D10-002）。

    ``complete=True`` 表示区间内**每个自然日**都已获得确定判定（交易日或休市），
    ``dates`` 即该区间完整的交易日集合。``complete=False`` 时 ``dates`` 仅包含已确定
    部分，``unresolved_days`` 为无法判定的自然日（R21 未知态）；调用方（如回测区间
    缺口评估）必须显式标注覆盖未知，不得把未知当作「无缺口」。
    """

    dates: list[datetime.date]
    complete: bool
    unresolved_days: tuple[datetime.date, ...] = ()


class TradeDateUnavailableError(RuntimeError):
    """无法从任何可用数据源确定有效交易日（review03-C14）。

    同步流程收到该异常后应显式失败（可重试），而非猜测本地日历日。
    """


async def get_effective_trade_date(processor: Any) -> datetime.date:
    """确定性交易日锚点（review03-C14 回退链，替代"回退到本地日历日"）。

    优先级：
      1. ``processor.trade_calendar.get_latest_trade_date()``
         （内部已按 DB trade_cal → Tushare API → 离线日历 依次兜底）；
      2. 已同步数据最大交易日：``processor.cache.quote_dao.get_latest_trade_date()``
         （daily_quotes.MAX(trade_date)，一定是真实交易日）；
      3. 全部不可得 → 抛 ``TradeDateUnavailableError``（可操作提示），
         绝不回退到 ``get_now().date()``（避免时区/非交易日导致的错误同步窗口）。

    异常契约：``asyncio.CancelledError``（R2）与 ``EngineDisposedError``（R5）
    直接传播；其余数据源异常按严重度记录后进入下一级回退。
    """
    trade_calendar = getattr(processor, "trade_calendar", None)
    if trade_calendar is not None:
        try:
            trade_date = await trade_calendar.get_latest_trade_date()
            if trade_date is not None:
                if isinstance(trade_date, datetime.datetime):
                    return trade_date.date()
                if isinstance(trade_date, datetime.date):
                    return trade_date
                return parse_date(str(trade_date))
        except asyncio.CancelledError:
            raise
        except EngineDisposedError:
            raise
        except Exception as e:
            severity = classify_severity(e, context="general")
            log_classified(
                logger,
                e,
                "general",
                "[TradeCalendar] Effective trade date fallback (%s): %s",
                exc_info=True,
            )
            if severity == "system":
                raise

    cache = getattr(processor, "cache", None)
    if cache is not None:
        try:
            latest = await cache.quote_dao.get_latest_trade_date()  # quote_dao: daily_quotes.MAX(trade_date)
            if latest is not None:
                # M13-F4: datetime 是 date 的子类，须先判 datetime 归一为 date，
                # 与第 1 级日历分支的归一化对称（避免带时间成分泄漏给调用方）。
                if isinstance(latest, datetime.datetime):
                    return latest.date()
                if isinstance(latest, datetime.date):
                    return latest
                return parse_date(str(latest))
        except asyncio.CancelledError:
            raise
        except EngineDisposedError:
            raise
        except Exception as e:
            log_classified(
                logger,
                e,
                "general",
                "[TradeCalendar] Synced trade date fallback failed (%s): %s",
            )

    raise TradeDateUnavailableError("无法确定有效交易日：交易日历与已同步行情均无可用数据，请检查网络后重试同步")


class TradeCalendarService:
    """
    统一交易日历服务。

    数据源优先级: Database > Tushare API > Offline Calendar

    使用示例:
        >>> from data.cache.cache_manager import CacheManager
        >>> from data.external.tushare_client import TushareClient
        >>> cache = CacheManager()
        >>> api = TushareClient()
        >>> calendar = TradeCalendarService(cache, api)
        >>>
        >>> # 判断交易日
        >>> is_trade = await calendar.is_trading_day("2024-03-21")
        >>>
        >>> # 获取最近交易日
        >>> latest = await calendar.get_latest_trade_date()
        >>>
        >>> # 根据交易日计算起始日期
        >>> start = await calendar.get_start_date_by_trade_days(latest, 120)
    """

    def __init__(self, cache_manager: CacheManager, tushare_client: TushareClient | None = None):
        """
        初始化交易日历服务。

        Args:
            cache_manager: 缓存管理器 (提供数据库访问)
            tushare_client: Tushare 客户端 (提供 API 访问)；缺省为 None，
                此时仅使用 Database 与 Offline Calendar 两级（离线/仅 DB 模式），
                API 补齐被跳过（D4-8：回测等确定性场景无需 live API 降级）。

        Note:
            初始化仅进行依赖注入，不执行任何 I/O 操作。
            符合 Python 同步 __init__ 的约束。
        """
        self._cache = cache_manager
        self._api = tushare_client
        self._offline = OfflineCalendar

        # 最近交易日内存缓存（TTL 300s，惰性过期；键为截断日期，容量取 2 的理由见模块顶部注释）
        self._latest_trade_date_cache: TTLCache = TTLCache(maxsize=2, ttl=300)

    def _to_date(self, d) -> datetime.date | None:
        """
        统一日期类型转换。

        服务入口统一转换，内部流转全部使用 datetime.date。

        Args:
            d: 日期 (date/datetime/str/None)

        Returns:
            date 或 None
        """
        if d is None:
            return None
        if isinstance(d, datetime.date) and not isinstance(d, datetime.datetime):
            return d
        if isinstance(d, datetime.datetime):
            return d.date()
        if isinstance(d, str):
            return parse_date(d.replace("-", "")).date()
        raise ValueError(f"无法将 {type(d)} 转换为 date")

    def _to_str(self, d) -> str | None:
        """将日期转换为 YYYYMMDD 字符串格式。"""
        date_obj = self._to_date(d)
        if date_obj is None:
            return None
        return date_obj.strftime("%Y%m%d")

    @log_async_operation(threshold_ms=PerfThreshold.DB_BULK_IO)
    async def _ensure_data_persisted(self, df: pd.DataFrame) -> bool:
        """
        确保数据持久化到数据库。

        Args:
            df: 从 API 获取的交易日历数据

        Returns:
            是否成功持久化
        """
        if df is None or df.empty:
            return False

        try:
            await self._cache.stock_dao.save_trade_cal(df)
            logger.debug("[TradeCalendarService] Persisted %s calendar records to DB", len(df))
            return True
        except asyncio.CancelledError:
            raise
        except EngineDisposedError:
            raise
        except Exception as e:
            log_classified(
                logger,
                e,
                "general",
                "[TradeCalendarService] Failed to persist calendar data (%s): %s",
                exc_info=True,
            )
            return False

    @log_async_operation(threshold_ms=PerfThreshold.EXTERNAL_NETWORK)
    async def _fetch_from_api_and_persist(self, start_date, end_date) -> pd.DataFrame | None:
        """
        从 Tushare API 获取数据并持久化。

        Args:
            start_date: 开始日期
            end_date: 结束日期

        Returns:
            DataFrame 或 None
        """

        if is_e2e_mode():
            logger.debug(
                "[TradeCalendarService] E2E mode: skipping Tushare API fetch for %s - %s",
                start_date,
                end_date,
            )
            return None

        if self._api is None:
            # D4-8：离线/仅 DB 模式，跳过 API 补齐，交由调用方走离线兜底。
            logger.debug(
                "[TradeCalendarService] No Tushare client (offline/DB-only mode), skipping API fetch for %s - %s",
                start_date,
                end_date,
            )
            return None

        try:
            # M13-F1: TushareClient.get_trade_cal 签名为 str | None，调用点显式归一化
            # （YYYYMMDD），不依赖 TushareApiWrapper 内部的 date 归一化兜底。
            df = await self._api.get_trade_cal(start_date=self._to_str(start_date), end_date=self._to_str(end_date))
            if df is not None and not df.empty:
                await self._ensure_data_persisted(df)
            return df
        except asyncio.CancelledError:
            raise
        except EngineDisposedError:
            raise
        except Exception as e:
            log_classified(
                logger,
                e,
                "general",
                "[TradeCalendarService] API fetch failed for %s - %s (%s): %s",
                start_date,
                end_date,
                exc_info=True,
            )
            return None

    @log_async_operation(threshold_ms=PerfThreshold.DB_BULK_IO)
    async def ensure_calendar_range(self, start_date, end_date) -> bool:
        """
        确保 trade_cal 表覆盖 [start_date, end_date] 的完整日历。

        此方法用于初始化阶段的批量同步，不同于按需懒加载。
        - 判据为「区间内每个自然日都有日历行」（含 is_open=0 的休市行），
          不再以 min/max 边界或「API 返回非空」判定完整（D10-002）
        - 只对缺失自然日所在的连续段调 API 补拉，不重复拉取已覆盖历史
        - 幂等设计：重复调用不会重复写入（upsert）

        Args:
            start_date: 需要覆盖的起始日期
            end_date: 需要覆盖的截止日期

        Returns:
            bool: 是否成功确保覆盖（每个自然日均由 DB 行或本次补拉确定）
        """
        start_obj = self._to_date(start_date)
        end_obj = self._to_date(end_date)
        if start_obj is None or end_obj is None:
            return False

        try:
            # 1. 精确核对自然日覆盖：缺行即缺口，不按 weekday 猜测休市
            existing_df = await self._cache.stock_dao.get_trade_cal(start_date=start_obj, end_date=end_obj)
            existing_days = self._calendar_day_sets(existing_df)[1]
            missing = set(_iter_natural_days(start_obj, end_obj)) - existing_days

            if not missing:
                logger.debug(
                    "[TradeCalendarService] Calendar range fully covered by DB: %s to %s",
                    start_obj,
                    end_obj,
                )
                return True

            if self._api is None:
                # D4-8：离线/仅 DB 模式，无法通过 API 补齐，认定未覆盖。
                logger.debug(
                    "[TradeCalendarService] ensure_calendar_range: no Tushare client (offline/DB-only mode), "
                    "cannot backfill %s uncovered day(s) in %s to %s via API",
                    len(missing),
                    start_obj,
                    end_obj,
                )
                return False

            # 2. 只对缺失自然日的连续段调 API 批量拉取（不带 is_open 过滤）
            segments = _contiguous_segments(missing)
            api_ranges = segments if len(segments) <= _MAX_BACKFILL_SEGMENTS else [(segments[0][0], segments[-1][1])]
            resolved: set[datetime.date] = set()
            fetched_rows = 0
            for seg_start, seg_end in api_ranges:
                df = await self._api.get_trade_cal(start_date=self._to_str(seg_start), end_date=self._to_str(seg_end))
                if df is None or df.empty:
                    logger.warning(
                        "[TradeCalendarService] API returned empty for %s to %s",
                        seg_start,
                        seg_end,
                    )
                    continue
                if not await self._ensure_data_persisted(df):
                    # RS-F02: 拉取成功但落库失败时不得宣称批量同步完成。失败原因已由
                    # _ensure_data_persisted 经 log_classified 分类记录，此处记录未覆盖的后果。
                    logger.error(
                        "[TradeCalendarService] Bulk calendar fetched but persistence failed "
                        "(%s to %s); calendar range not guaranteed",
                        seg_start,
                        seg_end,
                    )
                    return False
                resolved.update(d for d in self._calendar_day_sets(df)[1] if seg_start <= d <= seg_end)
                fetched_rows += len(df)

            remaining = missing - resolved
            if remaining:
                logger.warning(
                    "[TradeCalendarService] ensure_calendar_range incomplete: %s natural day(s) still uncovered "
                    "in %s to %s after API backfill",
                    len(remaining),
                    start_obj,
                    end_obj,
                )
                return False

            logger.info(
                "[TradeCalendarService] Bulk synced %s calendar records (%s to %s)",
                fetched_rows,
                start_obj,
                end_obj,
            )
            return True

        except asyncio.CancelledError:
            raise
        except EngineDisposedError:
            raise
        except Exception as e:
            log_classified(
                logger,
                e,
                "general",
                "[TradeCalendarService] ensure_calendar_range failed (%s): %s",
                exc_info=True,
            )
            return False

    @log_async_operation(threshold_ms=PerfThreshold.DB_SINGLE_QUERY)
    async def is_trading_day(self, date) -> bool | None:
        """
        判断是否为交易日。

        Args:
            date: 日期 (date/datetime/str)

        Returns:
            bool | None: True 交易日 / False 非交易日 / None 无法确定（离线降级且日期超出可信区间，D2-7）

        示例:
            >>> await service.is_trading_day("2024-03-21")
            True
            >>> await service.is_trading_day("2024-03-23")  # 周六
            False
        """
        date_obj = self._to_date(date)
        if date_obj is None:
            return False

        try:
            df = await self._cache.stock_dao.get_trade_cal(start_date=date_obj, end_date=date_obj, is_open="1")
            if df is not None and not df.empty:
                return True

            if df is not None and len(df) == 0:
                df = await self._cache.stock_dao.get_trade_cal(start_date=date_obj, end_date=date_obj)
                if df is not None and not df.empty:
                    # 归一化为 Python bool：df["is_open"] 为 int64 列，`numpy.int64(0) == 1`
                    # 产出 numpy.bool_，与调用方身份比较（`is False`）不匹配，须显式转换。
                    return bool(df["is_open"].iloc[0] == 1)

            df = await self._fetch_from_api_and_persist(date_obj, date_obj)
            if df is not None and not df.empty:
                row = df[df["cal_date"] == self._to_str(date_obj)]
                if not row.empty:
                    return bool(row["is_open"].iloc[0] == 1)  # type: ignore[index]

            result = self._offline.is_trading_day(date_obj)
            if result is None:
                logger.warning(
                    "[TradeCalendarService] Offline calendar cannot determine %s (beyond trusted interval), propagating None (D2-7)",
                    date_obj,
                )
            return result

        except asyncio.CancelledError:
            raise
        except EngineDisposedError:
            raise
        except Exception as e:
            log_classified(
                logger,
                e,
                "general",
                "[TradeCalendarService] is_trading_day check failed, using offline (%s): %s",
                exc_info=True,
            )
            result = self._offline.is_trading_day(date_obj)
            if result is None:
                logger.warning(
                    "[TradeCalendarService] Offline calendar cannot determine %s after DB/API failure (beyond trusted interval), propagating None (D2-7)",
                    date_obj,
                )
            return result

    def _calendar_day_sets(self, df: pd.DataFrame | None) -> tuple[list[datetime.date], set[datetime.date]]:
        """从 trade_cal DataFrame 提取（开市日升序, 全部自然日集合）。

        DB 与 API 返回的 DF 共用此判据（D10-002）：完整日历对区间内**每个自然日**
        都有 ``is_open`` 为 0/1 的行，缺行表示数据缺口，既不得按 weekday 推断，
        也不得把缺行当作休市。
        """
        if df is None or df.empty:
            return [], set()

        cal_dates = pd.to_datetime(df["cal_date"]).dt.date
        if "is_open" in df.columns:
            open_dates = sorted(cal_dates[df["is_open"].astype(int) == 1].tolist())
        else:
            open_dates = sorted(cal_dates.tolist())
        return open_dates, set(cal_dates.tolist())

    def _offline_open_days(self, seg_start: datetime.date, seg_end: datetime.date) -> set[datetime.date]:
        """取离线日历在 ``[seg_start, seg_end]`` 内的开市日（受可信区间截断）。"""
        raw = self._offline.get_trade_dates(seg_start, seg_end) or []
        open_days: set[datetime.date] = set()
        for item in raw:
            day = parse_date(item).date() if isinstance(item, str) else self._to_date(item)
            if day is not None and seg_start <= day <= seg_end:
                open_days.add(day)
        return open_days

    async def _backfill_missing_days(
        self, missing: set[datetime.date]
    ) -> tuple[set[datetime.date], set[datetime.date]]:
        """只对缺失自然日补数（D10-002）。

        Returns:
            (补出的交易日, 仍无法判定的自然日)。判定来源为 API 行（is_open 明确）
            或离线日历可信区间；离线超出可信区间时保持未知，不按 weekday 猜测。
        """
        if not missing:
            return set(), set()

        open_dates: set[datetime.date] = set()
        resolved: set[datetime.date] = set()
        # 离线日历不可用时 is_trading_day 会保守返回 False，不能据此把缺行当休市；
        # 此时未判定自然日保持未知（D10-002 / R21）。
        offline_available = self._offline.get_instance() is not None
        segments = _contiguous_segments(missing)
        # 碎片化缺口合并为单段，避免逐缺口放大 API 请求；仍不重拉已覆盖历史。
        api_ranges = segments if len(segments) <= _MAX_BACKFILL_SEGMENTS else [(segments[0][0], segments[-1][1])]

        for seg_start, seg_end in api_ranges:
            api_df = await self._fetch_from_api_and_persist(seg_start, seg_end)
            if api_df is None or api_df.empty:
                continue
            api_open, api_days = self._calendar_day_sets(api_df)
            open_dates.update(d for d in api_open if seg_start <= d <= seg_end)
            resolved.update(d for d in api_days if seg_start <= d <= seg_end)

        for seg_start, seg_end in segments:
            pending = {d for d in missing if seg_start <= d <= seg_end and d not in resolved}
            if not pending or not offline_available:
                continue

            if self._offline.is_trading_day(seg_end) is not None:
                # 整段在离线可信区间内：开市日由离线日历给出，其余自然日即明确休市。
                open_dates.update(d for d in self._offline_open_days(seg_start, seg_end) if d in pending)
                resolved.update(pending)
                continue
            # 段尾超出可信区间：逐日取三态，None 保持未知（不猜测）。
            for day in sorted(pending):
                verdict = self._offline.is_trading_day(day)
                if verdict is None:
                    continue
                resolved.add(day)
                if verdict:
                    open_dates.add(day)

        unresolved = missing - resolved
        if unresolved and not offline_available:
            logger.warning(
                "[TradeCalendarService] Offline calendar unavailable; %s natural day(s) remain undetermined",
                len(unresolved),
            )
        return open_dates, unresolved

    def _offline_fallback_coverage(self, start_obj: datetime.date, end_obj: datetime.date) -> CalendarCoverage:
        """DB 不可用时以离线日历兜底，只有「可信区间覆盖到 end」才算完整（D10-002 / R21）。

        ``OfflineCalendar.is_trading_day`` 在日历实例不可用时**保守返回 False**（不是 None），
        所以「返回值非 None」单独不足以证明覆盖：必须先确认实例存在，否则「日历不可用」
        会被伪装成「区间内全部休市且覆盖完整」（R21 未知不得当作已知）。
        超出离线可信区间的尾部自然日写入 ``unresolved_days``，不按休市处理。
        """
        if self._offline.get_instance() is None:
            logger.warning(
                "[TradeCalendarService] Offline calendar unavailable; %s to %s cannot be determined "
                "(returning incomplete coverage)",
                start_obj,
                end_obj,
            )
            return CalendarCoverage(
                dates=[],
                complete=False,
                unresolved_days=tuple(_iter_natural_days(start_obj, end_obj)),
            )

        offline_dates = self._offline.get_trade_dates(start_obj, end_obj)
        dates = sorted({parse_date(d).date() for d in offline_dates}) if offline_dates else []
        if self._offline.is_trading_day(end_obj) is not None:
            return CalendarCoverage(dates=dates, complete=True)

        # end 超出离线可信区间：回溯到最后一个可判定自然日，其后（含 end）均未知。
        unresolved_start = end_obj
        while (
            unresolved_start > start_obj
            and self._offline.is_trading_day(unresolved_start - datetime.timedelta(days=1)) is None
        ):
            unresolved_start -= datetime.timedelta(days=1)
        unresolved = tuple(_iter_natural_days(unresolved_start, end_obj))
        logger.warning(
            "[TradeCalendarService] Offline calendar trusted interval does not reach %s; "
            "%s natural day(s) undetermined from %s",
            end_obj,
            len(unresolved),
            unresolved_start,
        )
        return CalendarCoverage(dates=dates, complete=False, unresolved_days=unresolved)

    async def get_trade_dates_with_coverage(self, start_date, end_date) -> CalendarCoverage:
        """获取日期范围内的交易日并返回覆盖证据（D10-002）。

        数据源优先级: Database -> Tushare API -> Offline。

        覆盖语义：先按**自然日**核对 DB 原始日历（含 ``is_open=0`` 休市行）是否覆盖
        整个区间；仅对缺失自然日（连续段）调 API / 离线可信区间补数，已覆盖历史不重拉。
        中间缺日与尾端缺日同等待：不得因「总条数达标」或「尾端已覆盖」而把内部缺口
        当作完整真值。

        Returns:
            :class:`CalendarCoverage`：``complete=False`` 时 ``dates`` 只是已确定部分，
            调用方必须显式标注覆盖未知（R21），不得当作「无缺口」。
        """
        start_obj = self._to_date(start_date)
        end_obj = self._to_date(end_date)

        if start_obj is None or end_obj is None or start_obj > end_obj:
            return CalendarCoverage(dates=[], complete=False)

        try:
            df = await self._cache.stock_dao.get_trade_cal(start_date=start_obj, end_date=end_obj)
            db_open, db_days = self._calendar_day_sets(df)
            missing = set(_iter_natural_days(start_obj, end_obj)) - db_days

            if not missing:
                return CalendarCoverage(dates=db_open, complete=True)

            backfilled, unresolved = await self._backfill_missing_days(missing)
            dates = sorted(set(db_open) | backfilled)
            if unresolved:
                logger.warning(
                    "[TradeCalendarService] Calendar coverage incomplete for %s to %s: "
                    "%s natural day(s) undetermined after API/offline (returning %s known trade date(s))",
                    start_obj,
                    end_obj,
                    len(unresolved),
                    len(dates),
                )
            return CalendarCoverage(
                dates=dates,
                complete=not unresolved,
                unresolved_days=tuple(sorted(unresolved)),
            )

        except asyncio.CancelledError:
            raise
        except EngineDisposedError:
            raise
        except Exception as e:
            log_classified(
                logger,
                e,
                "general",
                "[TradeCalendarService] get_trade_dates failed (%s): %s",
                exc_info=True,
            )
            return self._offline_fallback_coverage(start_obj, end_obj)

    @log_async_operation(
        operation_name="get_trade_dates",
        log_exceptions=True,
        threshold_ms=PerfThreshold.DB_SINGLE_QUERY,
    )
    async def get_trade_dates(self, start_date, end_date) -> list[datetime.date]:
        """
        获取日期范围内的所有交易日。

        数据源优先级: Database -> Tushare API -> Offline

        覆盖语义（D10-002）：按自然日核对原始日历（含非交易日行）的覆盖，仅对缺失
        自然日连续段补数；内部缺日、尾段缺日同等待，补齐仍不可得时返回已确定部分并
        记 warning。需要区分「完整」与「覆盖未知」的调用方（如回测缺口评估）应使用
        :meth:`get_trade_dates_with_coverage` 获取 :class:`CalendarCoverage` 证据。

        Args:
            start_date: 开始日期
            end_date: 结束日期

        Returns:
            List[date]: 交易日列表 (升序)

        示例:
            >>> await service.get_trade_dates("2024-03-18", "2024-03-22")
            [date(2024, 3, 18), date(2024, 3, 19), date(2024, 3, 20),
             date(2024, 3, 21), date(2024, 3, 22)]
        """
        coverage = await self.get_trade_dates_with_coverage(start_date, end_date)
        return coverage.dates

    @log_async_operation(threshold_ms=PerfThreshold.DB_SINGLE_QUERY)
    async def count_trade_days(self, start_date, end_date) -> int:
        """
        计算日期范围内的交易日数量。

        覆盖语义（D10-002 / R21）：与 :meth:`get_trade_dates` 同源，DB 缺行时先补齐再计数。
        不得直接以 DB 的 ``COUNT(*)`` 作答——那会把未补齐的缺口当作「交易日确实这么少」，
        让调用方把「日历不全」误读成真实交易日数。

        Args:
            start_date: 开始日期
            end_date: 结束日期

        Returns:
            int: 交易日数量（DB + API + 离线可信区间已确定部分）

        示例:
            >>> await service.count_trade_days("2024-03-18", "2024-03-22")
            5
        """
        start_obj = self._to_date(start_date)
        end_obj = self._to_date(end_date)

        if start_obj is None or end_obj is None:
            return 0

        coverage = await self.get_trade_dates_with_coverage(start_obj, end_obj)
        return len(coverage.dates)

    @log_async_operation(threshold_ms=PerfThreshold.DB_SINGLE_QUERY)
    async def get_start_date_by_trade_days(self, end_date, trade_days: int) -> datetime.date | None:
        """
        根据交易日数量计算起始日期（确定性，绝不返回自然日估算）。

        当日历数据不足以确定 ``trade_days`` 个真实交易日（DB 覆盖不足 / API 失败 / 离线不足）
        时**返回 None**，由调用方以其为数据充分性判据决定降级，规范上禁止在此伪造自然日起点，
        否则调用方的 ``None`` 检查会被静默绕过（D2-1）。需要"宁可用估算也要继续"的业务
        请显式调用 :meth:`estimate_start_date_by_calendar_days`。

        Args:
            end_date: 结束日期
            trade_days: 交易日数量

        Returns:
            date: 起始日期 (N 个交易日前的日期)；数据不足时返回 None

        示例:
            >>> await service.get_start_date_by_trade_days("2024-03-21", 120)
            date(2023, 9, 15)  # 120个交易日前
        """
        end_obj = self._to_date(end_date)
        if end_obj is None or trade_days <= 0:
            return None

        try:
            result = await self._cache.stock_dao.get_start_date_by_trade_days(end_obj, trade_days)
            if result is not None:
                return result

            logger.warning(
                "[TradeCalendarService] get_start_date_by_trade_days: DB has insufficient calendar "
                "data for %s trade days before %s, returning None (D2-1)",
                trade_days,
                end_obj,
            )
            return None

        except asyncio.CancelledError:
            raise
        except EngineDisposedError:
            raise
        except Exception as e:
            log_classified(
                logger,
                e,
                "general",
                "[TradeCalendarService] get_start_date_by_trade_days failed (%s): %s",
                exc_info=True,
            )
            return None

    @log_async_operation(threshold_ms=PerfThreshold.DB_SINGLE_QUERY)
    async def estimate_start_date_by_calendar_days(self, end_date, trade_days: int) -> datetime.date | None:
        """
        按自然日外推估算起始日期（显式降级 API，D2-1）。

        语义与 :meth:`get_start_date_by_trade_days` 不同：后者要求确定性返回真实交易日（不足则
        None），本方法在日历数据不足时**显式**用自然日密度外推约 ``end_date`` 前 ``trade_days``。
        仅供"宁可用估算也要继续"的业务场景显式调用，调用方须清楚估算不是严格交易日语义、
        并在依赖严格窗口的计算链路中避免使用。

        估算规则：真实 ``get_start_date_by_trade_days`` 优先；失败/不足时按 ``trade_days * 1.5 + 30``
        自然日外推（保守覆盖周末/节假日），并在忽略 ``None`` 后尝试用已可得交易日列表取近似位置；
        仍不足则返回外推起点。以 ``end_obj`` 为基准，end_obj/trade_days 非法时返回 None。

        Args:
            end_date: 结束日期
            trade_days: 交易日数量

        Returns:
            date: 估算起始日期；end_date/trade_days 非法时返回 None
        """
        end_obj = self._to_date(end_date)
        if end_obj is None or trade_days <= 0:
            return None

        try:
            result = await self._cache.stock_dao.get_start_date_by_trade_days(end_obj, trade_days)
            if result is not None:
                return result
        except asyncio.CancelledError:
            raise
        except EngineDisposedError:
            raise
        except Exception as e:
            log_classified(
                logger,
                e,
                "general",
                "[TradeCalendarService] estimate_start_date_by_calendar_days DAO query failed (%s): %s",
                exc_info=True,
            )

        rough_start = end_obj - datetime.timedelta(days=int(trade_days * 1.5) + 30)
        try:
            dates = await self.get_trade_dates(rough_start, end_obj)
            if dates:
                return dates[max(0, len(dates) - trade_days)]
        except asyncio.CancelledError:
            raise
        except EngineDisposedError:
            raise
        except Exception as e:
            log_classified(
                logger,
                e,
                "general",
                "[TradeCalendarService] estimate_start_date_by_calendar_days list query failed (%s): %s",
                exc_info=True,
            )

        logger.warning(
            "[TradeCalendarService] estimate_start_date_by_calendar_days: calendar insufficient, "
            "falling back to calendar-day estimate %s for %s trade days before %s (explicit API)",
            rough_start,
            trade_days,
            end_obj,
        )
        return rough_start

    @log_async_operation(threshold_ms=PerfThreshold.DB_SINGLE_QUERY)
    async def get_prev_trade_date(self, date) -> datetime.date | None:
        """
        获取指定日期的上一个交易日。

        Args:
            date: 参考日期

        Returns:
            date: 上一个交易日

        示例:
            >>> await service.get_prev_trade_date("2024-03-21")
            date(2024, 3, 20)
            >>> await service.get_prev_trade_date("2024-03-18")  # 周一
            date(2024, 3, 15)  # 上周五
        """
        date_obj = self._to_date(date)
        if date_obj is None:
            return None

        lookback_start = date_obj - datetime.timedelta(days=_TRADE_DATE_SEARCH_WINDOW_DAYS)
        dates = await self.get_trade_dates(lookback_start, date_obj)

        if not dates:
            return None

        dates_before = [d for d in dates if d < date_obj]
        if dates_before:
            return dates_before[-1]

        offline_dates = self._offline.get_trade_dates(lookback_start, date_obj)
        if offline_dates:
            offline_before = [parse_date(d).date() for d in offline_dates if parse_date(d).date() < date_obj]
            if offline_before:
                return offline_before[-1]

        return None

    @log_async_operation(threshold_ms=PerfThreshold.DB_SINGLE_QUERY)
    async def get_next_trade_date(self, date) -> datetime.date | None:
        """
        获取指定日期的下一个交易日。

        Args:
            date: 参考日期

        Returns:
            date: 下一个交易日

        示例:
            >>> await service.get_next_trade_date("2024-03-21")
            date(2024, 3, 22)
            >>> await service.get_next_trade_date("2024-03-22")  # 周五
            date(2024, 3, 25)  # 下周一
        """
        date_obj = self._to_date(date)
        if date_obj is None:
            return None

        lookforward_end = date_obj + datetime.timedelta(days=_TRADE_DATE_SEARCH_WINDOW_DAYS)
        dates = await self.get_trade_dates(date_obj, lookforward_end)

        if not dates:
            return None

        dates_after = [d for d in dates if d > date_obj]
        if dates_after:
            return dates_after[0]

        offline_dates = self._offline.get_trade_dates(date_obj, lookforward_end)
        if offline_dates:
            offline_after = [parse_date(d).date() for d in offline_dates if parse_date(d).date() > date_obj]
            if offline_after:
                return offline_after[0]

        return None

    @log_async_operation(
        operation_name="get_latest_trade_date",
        log_exceptions=True,
        threshold_ms=PerfThreshold.DB_SINGLE_QUERY,
    )
    async def get_latest_trade_date(self, *, allow_fallback: bool = False) -> datetime.date | None:
        """
        获取最近的交易日。

        规则:
        - 当前时间 < 16:00 (MARKET_CLOSE_HOUR) → 返回上一个交易日
        - 当前时间 >= 16:00 (MARKET_CLOSE_HOUR) → 返回今天 (如果是交易日) 或上一个交易日

        Args:
            allow_fallback: If True, falls back to weekday heuristic when
                calendar data is unavailable (may be incorrect on Chinese holidays).
                If False (default), returns None instead of guessing,
                which prevents incorrect dates on Chinese holidays.

        Returns:
            date: 最近交易日, or None if allow_fallback=False and no calendar data

        Note:
            结果按「截断日期」（16:00 分界的那个日期）缓存 300s：跨 16:00 后键改变，
            收盘前缓存的「昨日」结果不会被 16:00 日更命中（R003-D03-04）。

        示例:
            # 假设今天是 2024-03-21 (周四) 14:00
            >>> await service.get_latest_trade_date()
            date(2024, 3, 20)  # 昨天的数据已完整

            # 假设今天是 2024-03-21 (周四) 16:00
            >>> await service.get_latest_trade_date()
            date(2024, 3, 21)  # 今天的数据已完整
        """
        # 缓存键在取缓存之前先按 16:00 分界算出，保证「键」与「实际查询窗口」始终一致：
        # 跨 16:00 后键改变，收盘前写入的「昨日」结果不会被日更复用（R003-D03-04）。
        cutoff = _latest_trade_date_cutoff(get_now())
        cached = self._latest_trade_date_cache.get(cutoff)
        if cached is not None:
            return cached

        # Use loop-local Lock to avoid cross-loop reuse issues
        def _lock_factory():
            return asyncio.Lock()

        async with get_loop_local("trade_calendar_cache_lock", _lock_factory):
            # 锁内复检（double-checked）：持锁期间其他协程可能已写入
            cached = self._latest_trade_date_cache.get(cutoff)
            if cached is not None:
                return cached

            start_dt = cutoff - datetime.timedelta(days=20)

            try:
                dates = await self.get_trade_dates(start_dt, cutoff)
                if dates:
                    result = dates[-1]
                    self._latest_trade_date_cache[cutoff] = result
                    return result
            except asyncio.CancelledError:
                raise
            except EngineDisposedError:
                raise
            except Exception as e:
                log_classified(
                    logger,
                    e,
                    "general",
                    "[TradeCalendarService] get_latest_trade_date failed (%s): %s",
                    exc_info=True,
                )

            logger.error(
                "[TradeCalendarService] get_latest_trade_date: no trade calendar data available.%s",
                " Trying OfflineCalendar as last resort."
                if allow_fallback
                else " allow_fallback=False, returning None.",
            )
            if not allow_fallback:
                return None

            dt = cutoff
            for _ in range(20):
                # None 视为未知（超出可信区间，D2-7）：不把未知自然日当候选交易日，继续向历史回溯
                if self._offline.is_trading_day(dt):
                    return dt
                dt -= datetime.timedelta(days=1)

            logger.error(
                "[TradeCalendarService] get_latest_trade_date: OfflineCalendar found no trading day in 20-day window. Returning None.",
            )
            return None

    @log_async_operation(threshold_ms=PerfThreshold.DB_SINGLE_QUERY)
    async def get_trade_dates_batch(self, ranges: list[tuple[datetime.date, datetime.date]]) -> dict:
        """
        批量获取多个日期范围的交易日。

        优化: 合并为单次数据库查询，减少 IO 次数。

        Args:
            ranges: 日期范围列表 [(start1, end1), (start2, end2), ...]；
                元素支持 date 或 YYYYMMDD/YYYY-MM-DD 字符串（与 get_trade_dates 同口径，
                M13-F3：入口统一 _to_date 归一化，非法/逆序范围安全返回 [] 不抛 TypeError）。

        Returns:
            Dict: {原始范围元组: 交易日列表}（键保持调用方原始输入）

        示例:
            >>> ranges = [(date(2024, 3, 1), date(2024, 3, 5)),
            ...           (date(2024, 3, 10), date(2024, 3, 15))]
            >>> await service.get_trade_dates_batch(ranges)
            {(date(2024, 3, 1), date(2024, 3, 5)): [...],
             (date(2024, 3, 10), date(2024, 3, 15)): [...]}
        """
        result: dict = {}

        if not ranges:
            return result

        normalized: list[tuple[tuple[Any, Any], datetime.date, datetime.date]] = []
        for raw_start, raw_end in ranges:
            raw_key = (raw_start, raw_end)
            start_obj = self._to_date(raw_start)
            end_obj = self._to_date(raw_end)
            if start_obj is None or end_obj is None or start_obj > end_obj:
                result[raw_key] = []
                continue
            normalized.append((raw_key, start_obj, end_obj))

        if not normalized:
            return result

        min_date = min(start for _, start, _ in normalized)
        max_date = max(end for _, _, end in normalized)

        all_trade_dates = await self.get_trade_dates(min_date, max_date)

        for raw_key, start_obj, end_obj in normalized:
            result[raw_key] = [d for d in all_trade_dates if start_obj <= d <= end_obj]

        return result

    def clear_cache(self):
        """清除内存缓存。"""
        self._latest_trade_date_cache.clear()
        logger.debug("[TradeCalendarService] Memory cache cleared")

    @log_async_operation(threshold_ms=PerfThreshold.DB_SINGLE_QUERY)
    async def get_trade_cal_df(self, start_date=None, end_date=None, is_open=None) -> pd.DataFrame:
        """
        获取原始交易日历 DataFrame。

        用于数据连续性检查等需要原始数据的场景。

        Args:
            start_date: 开始日期
            end_date: 结束日期
            is_open: 是否交易日 (1/0/None)

        Returns:
            DataFrame: 包含 cal_date, is_open, exchange 列

        示例:
            >>> df = await service.get_trade_cal_df(
            ...     datetime.date(2024, 3, 1), datetime.date(2024, 3, 31), is_open="1"
            ... )
        """
        start_obj = self._to_date(start_date)
        end_obj = self._to_date(end_date)

        try:
            df = await self._cache.stock_dao.get_trade_cal(start_date=start_obj, end_date=end_obj, is_open=is_open)
            if df is not None and not df.empty:
                return df

            df = await self._fetch_from_api_and_persist(start_obj, end_obj)
            if df is not None and not df.empty:
                if is_open is not None and "is_open" in df.columns:
                    df = df[df["is_open"] == int(is_open)]
                return df  # type: ignore[return-value]

            return pd.DataFrame()

        except asyncio.CancelledError:
            raise
        except EngineDisposedError:
            raise
        except Exception as e:
            log_classified(
                logger,
                e,
                "general",
                "[TradeCalendarService] get_trade_cal_df failed (%s): %s",
                exc_info=True,
            )
            return pd.DataFrame()
