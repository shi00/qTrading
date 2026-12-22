# pyright: reportArgumentType=false, reportAttributeAccessIssue=false
# 本文件含测试替身/mock/monkey-patch 模式，触发 参数类型不兼容（替身类/Optional/dict 替代）, 动态属性访问（mock/stub/monkey-patch）。
# pyright 无法验证替身类与生产类型的兼容性，统一在此文件局部禁用相关告警，
# 测试行为由测试用例本身验证。

import asyncio
import datetime
import logging

import pytest
from unittest.mock import patch, MagicMock, AsyncMock

from cachetools import TTLCache
import pandas as pd

from data.domain_services.trade_calendar_service import TradeCalendarService, _latest_trade_date_cutoff
from data.persistence.daos.base_dao import EngineDisposedError

pytestmark = pytest.mark.unit


def _full_calendar_df(start: datetime.date, end: datetime.date, *, closed: tuple = ()) -> pd.DataFrame:
    """构造完整的自然日日历（每个自然日一行，含 is_open=0 休市行）。

    D10-002：完整日历的判据是「每个自然日都有行」，缺行即数据缺口；测试夹具按
    周末/显式休市日置 is_open=0，生产代码只读行内 is_open，不按 weekday 推断。
    """
    closed_set = set(closed)
    days = [start + datetime.timedelta(days=i) for i in range((end - start).days + 1)]
    return pd.DataFrame(
        {
            "cal_date": days,
            "is_open": [0 if (day.weekday() >= 5 or day in closed_set) else 1 for day in days],
        }
    )


def _make_service(cache_return=None, api_return=None, offline_return=None, cache_return_no_filter=None):
    mock_cache = MagicMock()
    mock_cache.stock_dao = MagicMock()

    async def _get_trade_cal(**kwargs):
        if kwargs.get("is_open") in (1, "1"):
            return cache_return
        if cache_return_no_filter is not None:
            return cache_return_no_filter
        return cache_return

    mock_cache.stock_dao.get_trade_cal = AsyncMock(side_effect=_get_trade_cal)
    mock_cache.stock_dao.save_trade_cal = AsyncMock()
    mock_cache.get_trade_cal_range = AsyncMock(return_value=(None, None))
    mock_cache.stock_dao.get_start_date_by_trade_days = AsyncMock(return_value=None)
    mock_cache.stock_dao.count_trade_days = AsyncMock(return_value=5)

    mock_api = MagicMock()
    mock_api.get_trade_cal = AsyncMock(return_value=api_return)

    svc = TradeCalendarService(mock_cache, mock_api)

    if offline_return is not None:
        mock_offline = MagicMock()
        mock_offline.is_trading_day = MagicMock(return_value=offline_return)
        mock_offline.get_trade_dates = MagicMock(return_value=offline_return)
        svc._offline = mock_offline

    return svc


class TestToDate:
    def test_none(self):
        svc = _make_service()
        assert svc._to_date(None) is None

    def test_date(self):
        svc = _make_service()
        d = datetime.date(2024, 6, 14)
        assert svc._to_date(d) == d

    def test_datetime(self):
        svc = _make_service()
        dt = datetime.datetime(2024, 6, 14, 15, 30)
        assert svc._to_date(dt) == datetime.date(2024, 6, 14)

    def test_string(self):
        svc = _make_service()
        assert svc._to_date("20240614") == datetime.date(2024, 6, 14)

    def test_string_with_dashes(self):
        svc = _make_service()
        assert svc._to_date("2024-06-14") == datetime.date(2024, 6, 14)

    def test_invalid_type(self):
        svc = _make_service()
        with pytest.raises(ValueError):
            svc._to_date(12345)


class TestToStr:
    def test_none(self):
        svc = _make_service()
        assert svc._to_str(None) is None

    def test_date(self):
        svc = _make_service()
        assert svc._to_str(datetime.date(2024, 6, 14)) == "20240614"


class TestEnsureDataPersisted:
    @pytest.mark.asyncio
    async def test_none_df(self):
        svc = _make_service()
        assert await svc._ensure_data_persisted(None) is False

    @pytest.mark.asyncio
    async def test_empty_df(self):
        svc = _make_service()
        assert await svc._ensure_data_persisted(pd.DataFrame()) is False

    @pytest.mark.asyncio
    async def test_success(self):
        svc = _make_service()
        df = pd.DataFrame({"cal_date": ["20240614"], "is_open": [1]})
        result = await svc._ensure_data_persisted(df)
        assert result is True
        svc._cache.stock_dao.save_trade_cal.assert_called_once_with(df)

    @pytest.mark.asyncio
    async def test_persist_failure(self):
        svc = _make_service()
        svc._cache.stock_dao.save_trade_cal = AsyncMock(side_effect=Exception("DB error"))
        df = pd.DataFrame({"cal_date": ["20240614"], "is_open": [1]})
        result = await svc._ensure_data_persisted(df)
        assert result is False


class TestFetchFromApiAndPersist:
    @pytest.mark.asyncio
    async def test_success(self):
        df = pd.DataFrame({"cal_date": ["20240614"], "is_open": [1]})
        svc = _make_service(api_return=df)
        result = await svc._fetch_from_api_and_persist(datetime.date(2024, 6, 14), datetime.date(2024, 6, 14))
        assert result is not None
        assert len(result) == 1

    @pytest.mark.asyncio
    async def test_api_returns_none(self):
        svc = _make_service(api_return=None)
        result = await svc._fetch_from_api_and_persist(datetime.date(2024, 6, 14), datetime.date(2024, 6, 14))
        assert result is None

    @pytest.mark.asyncio
    async def test_api_exception(self):
        svc = _make_service()
        svc._api.get_trade_cal = AsyncMock(side_effect=Exception("API error"))
        result = await svc._fetch_from_api_and_persist(datetime.date(2024, 6, 14), datetime.date(2024, 6, 14))
        assert result is None

    @pytest.mark.asyncio
    async def test_api_receives_yyyymmdd_string(self):
        """M13-F1: API 补齐调用点显式归一化 date → YYYYMMDD 字符串（不依赖 wrapper 内部兜底）。"""
        df = pd.DataFrame({"cal_date": ["20240614"], "is_open": [1]})
        svc = _make_service(api_return=df)
        await svc._fetch_from_api_and_persist(datetime.date(2024, 6, 14), datetime.date(2024, 6, 14))
        svc._api.get_trade_cal.assert_called_once_with(start_date="20240614", end_date="20240614")


class TestEnsureCalendarRange:
    @pytest.mark.asyncio
    async def test_invalid_start(self):
        svc = _make_service()
        with pytest.raises(ValueError):
            await svc.ensure_calendar_range("invalid", "20240614")

    @pytest.mark.asyncio
    async def test_invalid_end(self):
        svc = _make_service()
        result = await svc.ensure_calendar_range("20240614", None)
        assert result is False

    @pytest.mark.asyncio
    async def test_already_covered_by_full_natural_days(self):
        """D10-002: 每个自然日都有日历行（含休市行）才算覆盖，且不触发 API。"""
        svc = _make_service(cache_return=_full_calendar_df(datetime.date(2024, 6, 1), datetime.date(2024, 6, 30)))
        result = await svc.ensure_calendar_range("20240601", "20240630")
        assert result is True
        svc._api.get_trade_cal.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_internal_gap_only_backfills_missing_segment(self):
        """D10-002: 区间中间缺行时只补缺失段，不整段重拉。"""
        full = _full_calendar_df(datetime.date(2024, 6, 1), datetime.date(2024, 6, 30))
        gap_days = {datetime.date(2024, 6, 12), datetime.date(2024, 6, 13)}
        db_df = full[~full["cal_date"].isin(gap_days)]
        gap_df = _full_calendar_df(datetime.date(2024, 6, 12), datetime.date(2024, 6, 13))
        svc = _make_service(cache_return=db_df, api_return=gap_df)

        result = await svc.ensure_calendar_range("20240601", "20240630")

        assert result is True
        svc._api.get_trade_cal.assert_awaited_once_with(start_date="20240612", end_date="20240613")

    @pytest.mark.asyncio
    async def test_partial_api_df_returns_false(self):
        """D10-002: API 返回非空但未覆盖全部自然日 → 不得宣称批量同步完成。"""
        df = pd.DataFrame({"cal_date": ["20240614"], "is_open": [1]})
        svc = _make_service(api_return=df)
        result = await svc.ensure_calendar_range("20240601", "20240630")
        assert result is False

    @pytest.mark.asyncio
    async def test_api_fills_range(self):
        df = _full_calendar_df(datetime.date(2024, 6, 1), datetime.date(2024, 6, 30))
        svc = _make_service(api_return=df)
        result = await svc.ensure_calendar_range("20240601", "20240630")
        assert result is True

    @pytest.mark.asyncio
    async def test_persist_success_returns_true_and_logs_bulk_synced(self, caplog):
        """保存成功后返回 True，且只在真正落库后打印 Bulk synced。"""
        df = _full_calendar_df(datetime.date(2024, 6, 1), datetime.date(2024, 6, 30))
        svc = _make_service(api_return=df)
        with caplog.at_level(logging.INFO, logger="data.domain_services.trade_calendar_service"):
            result = await svc.ensure_calendar_range("20240601", "20240630")
        assert result is True
        svc._cache.stock_dao.save_trade_cal.assert_awaited_once_with(df)
        assert any("Bulk synced" in record.getMessage() for record in caplog.records)

    @pytest.mark.asyncio
    async def test_persist_failure_returns_false_without_bulk_synced_log(self, caplog):
        """RS-F02: 保存失败时必须返回 False，且不得打印 Bulk synced（避免初始化中止分支被绕过）。"""
        df = _full_calendar_df(datetime.date(2024, 6, 1), datetime.date(2024, 6, 30))
        svc = _make_service(api_return=df)
        svc._cache.stock_dao.save_trade_cal = AsyncMock(side_effect=RuntimeError("DB write failed"))
        with caplog.at_level(logging.INFO, logger="data.domain_services.trade_calendar_service"):
            result = await svc.ensure_calendar_range("20240601", "20240630")
        assert result is False
        assert not any("Bulk synced" in record.getMessage() for record in caplog.records)
        assert any(
            record.levelno >= logging.ERROR and "persistence failed" in record.getMessage() for record in caplog.records
        )

    @pytest.mark.asyncio
    async def test_persist_cancelled_error_propagates(self, caplog):
        """R2: 持久化过程中的 CancelledError 必须向上传播，不得被 bool 处理吞没。"""
        df = _full_calendar_df(datetime.date(2024, 6, 1), datetime.date(2024, 6, 30))
        svc = _make_service(api_return=df)
        svc._cache.stock_dao.save_trade_cal = AsyncMock(side_effect=asyncio.CancelledError)
        with caplog.at_level(logging.INFO, logger="data.domain_services.trade_calendar_service"):
            with pytest.raises(asyncio.CancelledError) as exc_info:
                await svc.ensure_calendar_range("20240601", "20240630")
        assert isinstance(exc_info.value, asyncio.CancelledError)
        # 取消在持久化边界即传播：未落入 BOOL 分支，故未打印 Bulk synced、也未返回 True。
        svc._cache.stock_dao.save_trade_cal.assert_awaited_once()
        assert not any("Bulk synced" in record.getMessage() for record in caplog.records)

    @pytest.mark.asyncio
    async def test_api_returns_empty(self):
        svc = _make_service(api_return=pd.DataFrame())
        result = await svc.ensure_calendar_range("20240601", "20240630")
        assert result is False

    @pytest.mark.asyncio
    async def test_api_exception(self):
        svc = _make_service()
        svc._api.get_trade_cal = AsyncMock(side_effect=Exception("API error"))
        result = await svc.ensure_calendar_range("20240601", "20240630")
        assert result is False

    @pytest.mark.asyncio
    async def test_api_receives_yyyymmdd_string(self):
        """M13-F1: 批量补齐调用点显式归一化 date → YYYYMMDD 字符串。"""
        df = _full_calendar_df(datetime.date(2024, 6, 1), datetime.date(2024, 6, 30))
        svc = _make_service(api_return=df)
        result = await svc.ensure_calendar_range(datetime.date(2024, 6, 1), datetime.date(2024, 6, 30))
        assert result is True
        svc._api.get_trade_cal.assert_called_once_with(start_date="20240601", end_date="20240630")


class TestIsTradingDay:
    @pytest.mark.asyncio
    async def test_none_date(self):
        svc = _make_service()
        result = await svc.is_trading_day(None)
        assert result is False

    @pytest.mark.asyncio
    async def test_db_has_trading_day(self):
        df = pd.DataFrame({"cal_date": [datetime.date(2024, 6, 14)], "is_open": [1]})
        svc = _make_service(cache_return=df)
        result = await svc.is_trading_day("20240614")
        assert result is True

    @pytest.mark.asyncio
    async def test_db_has_non_trading_day(self):
        df_no_filter = pd.DataFrame({"cal_date": [datetime.date(2024, 6, 15)], "is_open": [0]})
        svc = _make_service(cache_return=pd.DataFrame(), cache_return_no_filter=df_no_filter)
        result = await svc.is_trading_day("20240615")
        assert not result

    @pytest.mark.asyncio
    async def test_db_non_trading_day_returns_python_bool_false(self):
        """DB 常规路径判定非交易日必须返回 Python bool False（而非 numpy.bool_）。

        回归：调用方以身份比较 `is False` 判非交易日（scheduler_service._run_daily_update /
        nightly_prediction._run_nightly_prediction）。is_open 为 int64 列时 `numpy.int64(0) == 1`
        产出 numpy.bool_，命中不了 `is False`，导致节假日照常发起日更/夜间预测。
        """
        df_no_filter = pd.DataFrame({"cal_date": [datetime.date(2024, 6, 15)], "is_open": [0]})
        svc = _make_service(cache_return=pd.DataFrame(), cache_return_no_filter=df_no_filter)
        result = await svc.is_trading_day("20240615")
        assert type(result) is bool
        assert result is False

    @pytest.mark.asyncio
    async def test_db_trading_day_returns_python_bool_true(self):
        """DB 常规路径判定交易日必须返回 Python bool True（非 numpy.bool_）。"""
        df_no_filter = pd.DataFrame({"cal_date": [datetime.date(2024, 6, 14)], "is_open": [1]})
        svc = _make_service(cache_return=pd.DataFrame(), cache_return_no_filter=df_no_filter)
        result = await svc.is_trading_day("20240614")
        assert type(result) is bool
        assert result is True

    @pytest.mark.asyncio
    async def test_api_non_trading_day_returns_python_bool_false(self):
        """API 补齐路径判定非交易日必须返回 Python bool False（而非 numpy.bool_）。"""
        api_df = pd.DataFrame({"cal_date": ["20240615"], "is_open": [0]})
        svc = _make_service(cache_return=None, api_return=api_df)
        result = await svc.is_trading_day("20240615")
        assert type(result) is bool
        assert result is False

    @pytest.mark.asyncio
    async def test_api_trading_day_returns_python_bool_true(self):
        """API 补齐路径判定交易日必须返回 Python bool True（而非 numpy.bool_）。"""
        api_df = pd.DataFrame({"cal_date": ["20240614"], "is_open": [1]})
        svc = _make_service(cache_return=None, api_return=api_df)
        result = await svc.is_trading_day("20240614")
        assert type(result) is bool
        assert result is True

    @pytest.mark.asyncio
    async def test_db_empty_then_api(self):
        api_df = pd.DataFrame({"cal_date": ["20240614"], "is_open": [1]})
        svc = _make_service(cache_return=pd.DataFrame(), api_return=api_df)
        result = await svc.is_trading_day("20240614")
        assert result

    @pytest.mark.asyncio
    async def test_fallback_to_offline(self):
        svc = _make_service(cache_return=None, api_return=None, offline_return=True)
        result = await svc.is_trading_day("20240614")
        assert result is True

    @pytest.mark.asyncio
    async def test_db_exception_fallback(self):
        svc = _make_service()
        svc._cache.stock_dao.get_trade_cal = AsyncMock(side_effect=Exception("DB error"))
        svc._offline = MagicMock()
        svc._offline.is_trading_day = MagicMock(return_value=True)
        result = await svc.is_trading_day("20240614")
        assert result is True

    @pytest.mark.asyncio
    async def test_offline_unknown_propagates_none(self):
        """DB/API 均无数据且离线日历返回 None 时，透传 None（不猜测，D2-7）。"""
        svc = _make_service(cache_return=None, api_return=None)
        svc._offline = MagicMock()
        svc._offline.is_trading_day = MagicMock(return_value=None)
        result = await svc.is_trading_day("20240614")
        assert result is None

    @pytest.mark.asyncio
    async def test_db_exception_offline_unknown_propagates_none(self):
        """DB 异常后离线日历返回 None 时，透传 None（不猜测，D2-7）。"""
        svc = _make_service()
        svc._cache.stock_dao.get_trade_cal = AsyncMock(side_effect=Exception("DB error"))
        svc._offline = MagicMock()
        svc._offline.is_trading_day = MagicMock(return_value=None)
        result = await svc.is_trading_day("20240614")
        assert result is None


class TestGetTradeDates:
    @pytest.mark.asyncio
    async def test_none_start(self):
        svc = _make_service()
        result = await svc.get_trade_dates(None, "20240614")
        assert result == []

    @pytest.mark.asyncio
    async def test_start_after_end(self):
        svc = _make_service()
        result = await svc.get_trade_dates("20240620", "20240614")
        assert result == []

    @pytest.mark.asyncio
    async def test_from_db(self):
        df = pd.DataFrame({"cal_date": ["20240614", "20240615"], "is_open": [1, 1]})
        svc = _make_service(cache_return=df)
        result = await svc.get_trade_dates("20240614", "20240615")
        assert len(result) == 2

    @pytest.mark.asyncio
    async def test_from_api_when_db_empty(self):
        api_df = pd.DataFrame({"cal_date": ["20240614"], "is_open": [1]})
        svc = _make_service(cache_return=pd.DataFrame(), api_return=api_df)
        result = await svc.get_trade_dates("20240614", "20240614")
        assert len(result) == 1

    @pytest.mark.asyncio
    async def test_from_offline_when_all_fail(self):
        svc = _make_service(cache_return=None, api_return=None)
        svc._offline = MagicMock()
        svc._offline.get_trade_dates = MagicMock(return_value=["20240614"])
        result = await svc.get_trade_dates("20240614", "20240614")
        assert len(result) == 1

    @pytest.mark.asyncio
    async def test_internal_gap_filled_from_api(self):
        """D10-002: 内部缺日（B）必须补出，不得因 DB 命中首尾而返回残缺集合。"""
        df = pd.DataFrame({"cal_date": ["20240612", "20240614"], "is_open": [1, 1]})
        svc = _make_service(cache_return=df)
        api_df = pd.DataFrame({"cal_date": ["20240613"], "is_open": [1]})
        svc._api.get_trade_cal = AsyncMock(return_value=api_df)

        result = await svc.get_trade_dates("20240612", "20240614")

        assert result == [datetime.date(2024, 6, 12), datetime.date(2024, 6, 13), datetime.date(2024, 6, 14)]
        # 只补缺失自然日 06-13，不重拉已覆盖首尾
        svc._api.get_trade_cal.assert_awaited_once_with(start_date="20240613", end_date="20240613")

    @pytest.mark.asyncio
    async def test_db_data_incomplete_fallback(self):
        df = pd.DataFrame({"cal_date": ["20240614"], "is_open": [1]})
        svc = _make_service(cache_return=df)
        api_df = pd.DataFrame({"cal_date": ["20240614", "20240617"], "is_open": [1, 1]})
        svc._api.get_trade_cal = AsyncMock(return_value=api_df)
        result = await svc.get_trade_dates("20240614", "20240617")
        assert result == [datetime.date(2024, 6, 14), datetime.date(2024, 6, 17)]

    @pytest.mark.asyncio
    async def test_exception_falls_to_offline(self):
        svc = _make_service()
        svc._cache.stock_dao.get_trade_cal = AsyncMock(side_effect=Exception("DB error"))
        svc._offline = MagicMock()
        svc._offline.get_trade_dates = MagicMock(return_value=["20240614"])
        result = await svc.get_trade_dates("20240614", "20240614")
        assert len(result) == 1


_AS_OF_HISTORY = [
    datetime.date(2026, 10, 8),
    datetime.date(2026, 10, 9),
    datetime.date(2026, 10, 12),
    datetime.date(2026, 10, 13),
    datetime.date(2026, 10, 14),
    datetime.date(2026, 10, 15),
    datetime.date(2026, 10, 16),
    datetime.date(2026, 10, 19),
    datetime.date(2026, 10, 20),
    datetime.date(2026, 10, 21),
    datetime.date(2026, 10, 22),
    datetime.date(2026, 10, 23),
    datetime.date(2026, 10, 26),
    datetime.date(2026, 10, 27),
    datetime.date(2026, 10, 28),
    datetime.date(2026, 10, 29),
    datetime.date(2026, 10, 30),
    datetime.date(2026, 11, 2),
]

_HISTORY_START = datetime.date(2026, 10, 8)
_HISTORY_END = datetime.date(2026, 11, 2)


def _history_full_df() -> pd.DataFrame:
    """完整自然日历史（含周末 is_open=0 行），DB 覆盖 10-08 至 11-02 的每一天。"""
    return _full_calendar_df(_HISTORY_START, _HISTORY_END)


def _history_df() -> pd.DataFrame:
    """离散交易日历史（18 条，缺周末行）——模拟历史遗留的缺行日历。"""
    return pd.DataFrame({"cal_date": _AS_OF_HISTORY, "is_open": [1] * len(_AS_OF_HISTORY)})


class TestGetTradeDatesCoverage:
    """D10-002 / RS-F03：内部缺日与尾段缺日都必须补数，未知必须显式可见。"""

    @pytest.mark.asyncio
    async def test_missing_tail_filled_from_offline(self):
        """DB 每个自然日都有行但只到 as_of → 只补尾段，不得早返丢未来交易日。"""
        svc = _make_service(cache_return=_history_full_df())
        svc._api.get_trade_cal = AsyncMock(return_value=None)
        svc._offline = MagicMock()
        svc._offline.get_trade_dates = MagicMock(
            return_value=["20261103", "20261104", "20261105", "20261106", "20261109"]
        )
        svc._offline.is_trading_day = MagicMock(return_value=True)

        coverage = await svc.get_trade_dates_with_coverage("20261008", "20261112")

        expected = sorted([*_AS_OF_HISTORY, *(datetime.date(2026, 11, d) for d in (3, 4, 5, 6, 9))])
        assert coverage.dates == expected
        assert coverage.complete is True
        # 仅补缺失尾段，不重复拉取已覆盖历史（请求放大成本）
        svc._api.get_trade_cal.assert_awaited_once_with(start_date="20261103", end_date="20261112")
        svc._offline.get_trade_dates.assert_called_once_with(datetime.date(2026, 11, 3), datetime.date(2026, 11, 12))

    @pytest.mark.asyncio
    async def test_internal_missing_trading_day_is_filled(self):
        """A/B/C 全开市而 DB 仅 A/C：缺 B 行时补出 B，返回完整交易日集合。"""
        full = _history_full_df()
        gap_day = datetime.date(2026, 10, 21)
        db_df = full[full["cal_date"] != gap_day]
        svc = _make_service(cache_return=db_df)
        svc._api.get_trade_cal = AsyncMock(return_value=pd.DataFrame({"cal_date": [gap_day], "is_open": [1]}))
        svc._offline = MagicMock()

        coverage = await svc.get_trade_dates_with_coverage("20261008", "20261102")

        assert gap_day in coverage.dates
        assert coverage.complete is True
        svc._api.get_trade_cal.assert_awaited_once_with(start_date="20261021", end_date="20261021")

    @pytest.mark.asyncio
    async def test_long_holiday_gap_resolved_by_closed_rows(self):
        """长假缺行由 API 的 is_open=0 行补齐：确定休市，不算缺口、不进入交易日。"""
        start = datetime.date(2026, 9, 28)
        end = datetime.date(2026, 10, 9)
        holiday = tuple(datetime.date(2026, 10, d) for d in range(1, 8))
        full = _full_calendar_df(start, end, closed=holiday)
        db_df = full[~full["cal_date"].isin(holiday)]
        holiday_df = _full_calendar_df(holiday[0], holiday[-1], closed=holiday)
        svc = _make_service(cache_return=db_df, api_return=holiday_df)
        svc._offline = MagicMock()

        coverage = await svc.get_trade_dates_with_coverage(start, end)

        assert coverage.complete is True
        assert not set(holiday) & set(coverage.dates)
        assert coverage.dates == sorted(day for day in full[full["is_open"] == 1]["cal_date"])
        svc._api.get_trade_cal.assert_awaited_once_with(start_date="20261001", end_date="20261007")

    @pytest.mark.asyncio
    async def test_full_natural_day_coverage_skips_backfill_including_holiday_end(self):
        """原始日历每个自然日都有行（end 本身可为休市日）→ 不触发补齐。"""
        holiday_end = datetime.date(2026, 11, 7)  # 周六休市
        db_df = _full_calendar_df(_HISTORY_START, holiday_end)
        svc = _make_service(cache_return=db_df)
        svc._offline = MagicMock()

        coverage = await svc.get_trade_dates_with_coverage("20261008", "20261107")

        assert coverage.dates == sorted([*_AS_OF_HISTORY, *(datetime.date(2026, 11, d) for d in (3, 4, 5, 6))])
        assert coverage.complete is True
        svc._api.get_trade_cal.assert_not_awaited()
        svc._offline.get_trade_dates.assert_not_called()

    @pytest.mark.asyncio
    async def test_unresolvable_tail_returns_partial_and_marks_unknown(self):
        """离线超出可信区间且 API 不可得 → 返回已确定部分，并显式标记覆盖未知。"""
        svc = _make_service(cache_return=_history_full_df())
        svc._api.get_trade_cal = AsyncMock(return_value=None)
        svc._offline = MagicMock()
        svc._offline.get_trade_dates = MagicMock(return_value=[])
        svc._offline.is_trading_day = MagicMock(return_value=None)

        coverage = await svc.get_trade_dates_with_coverage("20261008", "20261112")

        assert coverage.dates == _AS_OF_HISTORY
        assert coverage.complete is False
        assert datetime.date(2026, 11, 3) in coverage.unresolved_days
        assert datetime.date(2026, 11, 3) not in coverage.dates

    @pytest.mark.asyncio
    async def test_leading_gap_is_also_checked(self):
        """区间首端缺行同样是缺口（不得只看尾端/密度）：主动补出。"""
        start = datetime.date(2026, 10, 1)
        end = datetime.date(2026, 10, 9)
        db_df = _full_calendar_df(_HISTORY_START, _HISTORY_END)
        national_day = tuple(datetime.date(2026, 10, d) for d in range(1, 8))
        leading = _full_calendar_df(start, datetime.date(2026, 10, 7), closed=national_day)
        svc = _make_service(cache_return=db_df, api_return=leading)
        svc._offline = MagicMock()

        coverage = await svc.get_trade_dates_with_coverage(start, end)

        assert coverage.complete is True
        assert datetime.date(2026, 10, 1) not in coverage.dates  # 国庆休市
        assert datetime.date(2026, 10, 8) in coverage.dates
        svc._api.get_trade_cal.assert_awaited_once_with(start_date="20261001", end_date="20261007")


class TestOfflineFallbackCoverage:
    """DB 不可用时的离线兜底：只有可信区间覆盖到 end 才算 complete（R21 未知不得伪装完整）。"""

    @pytest.mark.asyncio
    async def test_offline_calendar_unavailable_marks_incomplete(self):
        """离线日历实例不可用（is_trading_day 保守返回 False）→ complete=False，全部自然日未知。"""
        svc = _make_service()
        svc._cache.stock_dao.get_trade_cal = AsyncMock(side_effect=Exception("DB error"))
        svc._offline = MagicMock()
        svc._offline.get_instance = MagicMock(return_value=None)
        svc._offline.get_trade_dates = MagicMock(return_value=[])
        svc._offline.is_trading_day = MagicMock(return_value=False)

        coverage = await svc.get_trade_dates_with_coverage("20240614", "20240616")

        assert coverage.complete is False
        assert coverage.dates == []
        assert coverage.unresolved_days == (
            datetime.date(2024, 6, 14),
            datetime.date(2024, 6, 15),
            datetime.date(2024, 6, 16),
        )

    @pytest.mark.asyncio
    async def test_offline_beyond_trusted_interval_marks_tail_unknown(self):
        """离线可用但 end 超出可信区间 → 已确定部分照常返回，尾部自然日进 unresolved_days。"""
        trusted_until = datetime.date(2024, 6, 14)
        svc = _make_service()
        svc._cache.stock_dao.get_trade_cal = AsyncMock(side_effect=Exception("DB error"))
        svc._offline = MagicMock()
        svc._offline.get_instance = MagicMock(return_value=object())
        svc._offline.get_trade_dates = MagicMock(return_value=["20240614"])
        svc._offline.is_trading_day = MagicMock(side_effect=lambda d: None if d > trusted_until else True)

        coverage = await svc.get_trade_dates_with_coverage("20240614", "20240617")

        assert coverage.complete is False
        assert coverage.dates == [datetime.date(2024, 6, 14)]
        assert coverage.unresolved_days == (
            datetime.date(2024, 6, 15),
            datetime.date(2024, 6, 16),
            datetime.date(2024, 6, 17),
        )

    @pytest.mark.asyncio
    async def test_offline_within_trusted_interval_is_complete(self):
        """离线可用且 end 在可信区间内 → complete=True（回归：不得因加固而误报不完整）。"""
        svc = _make_service()
        svc._cache.stock_dao.get_trade_cal = AsyncMock(side_effect=Exception("DB error"))
        svc._offline = MagicMock()
        svc._offline.get_instance = MagicMock(return_value=object())
        svc._offline.get_trade_dates = MagicMock(return_value=["20240614", "20240617"])
        svc._offline.is_trading_day = MagicMock(return_value=True)

        coverage = await svc.get_trade_dates_with_coverage("20240614", "20240617")

        assert coverage.complete is True
        assert coverage.dates == [datetime.date(2024, 6, 14), datetime.date(2024, 6, 17)]
        assert coverage.unresolved_days == ()


class TestCountTradeDays:
    @pytest.mark.asyncio
    async def test_none_dates(self):
        svc = _make_service()
        result = await svc.count_trade_days(None, "20240614")
        assert result == 0

    @pytest.mark.asyncio
    async def test_full_db_coverage_counts_open_days(self):
        """DB 每个自然日都有行 → 按 is_open 计数（不再走 DB COUNT(*) 快捷路径）。"""
        svc = _make_service(cache_return=_full_calendar_df(datetime.date(2024, 6, 10), datetime.date(2024, 6, 16)))
        svc._offline = MagicMock()
        result = await svc.count_trade_days("20240610", "20240616")
        assert result == 5

    @pytest.mark.asyncio
    async def test_gap_is_backfilled_before_counting(self):
        """P1/D10-002：DB 缺行时先补齐再计数，不得把「日历缺口」算成「交易日更少」。"""
        full = _full_calendar_df(datetime.date(2024, 6, 10), datetime.date(2024, 6, 16))
        gap_day = datetime.date(2024, 6, 12)
        db_df = full[full["cal_date"] != gap_day]
        svc = _make_service(cache_return=db_df)
        svc._api.get_trade_cal = AsyncMock(return_value=pd.DataFrame({"cal_date": [gap_day], "is_open": [1]}))

        result = await svc.count_trade_days("20240610", "20240616")

        assert result == 5
        svc._api.get_trade_cal.assert_awaited_once_with(start_date="20240612", end_date="20240612")

    @pytest.mark.asyncio
    async def test_db_error_falls_back_to_offline_trusted_range(self):
        """DB 不可用时按离线可信区间计数，结果与 get_trade_dates 同源。"""
        svc = _make_service()
        svc._cache.stock_dao.get_trade_cal = AsyncMock(side_effect=Exception("DB error"))
        svc._offline = MagicMock()
        svc._offline.get_instance = MagicMock(return_value=object())
        svc._offline.get_trade_dates = MagicMock(return_value=["20240614", "20240617"])
        svc._offline.is_trading_day = MagicMock(return_value=True)
        result = await svc.count_trade_days("20240614", "20240617")
        assert result == 2


_READ_PATH_CALLS = [
    ("ensure_calendar_range", ("20240601", "20240630")),
    ("is_trading_day", ("20240614",)),
    ("get_trade_dates", ("20240601", "20240630")),
    ("get_trade_dates_with_coverage", ("20240601", "20240630")),
    ("count_trade_days", ("20240601", "20240630")),
    ("get_trade_cal_df", ()),
    ("get_latest_trade_date", ()),
    ("get_prev_trade_date", (datetime.date(2024, 6, 14),)),
    ("get_next_trade_date", (datetime.date(2024, 6, 14),)),
]


class TestEngineDisposedPropagation:
    """R5：引擎已释放时所有降级分支必须传播 EngineDisposedError，不得伪成功/伪无数据。"""

    @pytest.mark.parametrize(("method_name", "args"), _READ_PATH_CALLS)
    @pytest.mark.asyncio
    async def test_read_paths_propagate(self, method_name, args):
        svc = _make_service()
        svc._cache.stock_dao.get_trade_cal = AsyncMock(side_effect=EngineDisposedError("engine disposed"))
        with pytest.raises(EngineDisposedError, match="engine disposed"):
            await getattr(svc, method_name)(*args)

    @pytest.mark.parametrize("method_name", ["get_start_date_by_trade_days", "estimate_start_date_by_calendar_days"])
    @pytest.mark.asyncio
    async def test_start_date_paths_propagate(self, method_name):
        """不得把「引擎已释放」降级成「日历数据不足 → None / 自然日估算」。"""
        svc = _make_service()
        svc._cache.stock_dao.get_start_date_by_trade_days = AsyncMock(
            side_effect=EngineDisposedError("engine disposed")
        )
        with pytest.raises(EngineDisposedError, match="engine disposed"):
            await getattr(svc, method_name)("20240614", 120)

    @pytest.mark.asyncio
    async def test_persist_path_propagates(self):
        """持久化边界不得把 EngineDisposedError 吞成 False（否则上层会宣称已覆盖）。"""
        df = pd.DataFrame({"cal_date": ["20240614"], "is_open": [1]})
        svc = _make_service(api_return=df)
        svc._cache.stock_dao.save_trade_cal = AsyncMock(side_effect=EngineDisposedError("engine disposed"))

        with pytest.raises(EngineDisposedError, match="engine disposed"):
            await svc._ensure_data_persisted(df)

        with pytest.raises(EngineDisposedError, match="engine disposed"):
            await svc._fetch_from_api_and_persist(datetime.date(2024, 6, 14), datetime.date(2024, 6, 14))

    @pytest.mark.asyncio
    async def test_ensure_calendar_range_does_not_claim_coverage(self):
        """补拉落库时引擎已释放 → 整条链传播，不得返回「已覆盖」。"""
        df = _full_calendar_df(datetime.date(2024, 6, 1), datetime.date(2024, 6, 30))
        svc = _make_service(api_return=df)
        svc._cache.stock_dao.save_trade_cal = AsyncMock(side_effect=EngineDisposedError("engine disposed"))

        with pytest.raises(EngineDisposedError, match="engine disposed"):
            await svc.ensure_calendar_range("20240601", "20240630")


class TestCancelledErrorPropagation:
    """R2：取消必须向上传播，不得被降级分支吞成 None/False/离线结果。"""

    @pytest.mark.asyncio
    async def test_fetch_from_api_propagates_cancelled(self):
        df = pd.DataFrame({"cal_date": ["20240614"], "is_open": [1]})
        svc = _make_service(api_return=df)
        svc._cache.stock_dao.save_trade_cal = AsyncMock(side_effect=asyncio.CancelledError)

        with pytest.raises(asyncio.CancelledError) as fetch_exc:
            await svc._fetch_from_api_and_persist(datetime.date(2024, 6, 14), datetime.date(2024, 6, 14))
        assert isinstance(fetch_exc.value, asyncio.CancelledError)

    @pytest.mark.asyncio
    async def test_is_trading_day_propagates_cancelled(self):
        svc = _make_service()
        svc._cache.stock_dao.get_trade_cal = AsyncMock(side_effect=asyncio.CancelledError)
        svc._offline = MagicMock()
        svc._offline.is_trading_day = MagicMock(return_value=True)

        with pytest.raises(asyncio.CancelledError) as day_exc:
            await svc.is_trading_day("20240614")
        assert isinstance(day_exc.value, asyncio.CancelledError)


class TestGetStartDateByTradeDays:
    @pytest.mark.asyncio
    async def test_none_end_date(self):
        svc = _make_service()
        result = await svc.get_start_date_by_trade_days(None, 120)
        assert result is None

    @pytest.mark.asyncio
    async def test_zero_trade_days(self):
        svc = _make_service()
        result = await svc.get_start_date_by_trade_days("20240614", 0)
        assert result is None

    @pytest.mark.asyncio
    async def test_from_cache(self):
        svc = _make_service()
        svc._cache.stock_dao.get_start_date_by_trade_days = AsyncMock(return_value=datetime.date(2024, 1, 15))
        result = await svc.get_start_date_by_trade_days("20240614", 120)
        assert result == datetime.date(2024, 1, 15)

    @pytest.mark.asyncio
    async def test_insufficient_calendar_returns_none(self):
        # D2-1: DB 无足够日历（DAO 返回 None）时返回 None，绝不回退自然日估算
        svc = _make_service()
        result = await svc.get_start_date_by_trade_days("20240614", 120)
        assert result is None

    @pytest.mark.asyncio
    async def test_exception_returns_none(self):
        # D2-1: DAO 异常时返回 None，不伪造成功
        svc = _make_service()
        svc._cache.stock_dao.get_start_date_by_trade_days = AsyncMock(side_effect=Exception("error"))
        svc._cache.stock_dao.get_trade_cal = AsyncMock(side_effect=Exception("error"))
        result = await svc.get_start_date_by_trade_days("20240614", 120)
        assert result is None


class TestEstimateStartDateByCalendarDays:
    @pytest.mark.asyncio
    async def test_none_end_date(self):
        svc = _make_service()
        result = await svc.estimate_start_date_by_calendar_days(None, 120)
        assert result is None

    @pytest.mark.asyncio
    async def test_invalid_trade_days(self):
        svc = _make_service()
        result = await svc.estimate_start_date_by_calendar_days("20240614", 0)
        assert result is None

    @pytest.mark.asyncio
    async def test_from_dao(self):
        svc = _make_service()
        svc._cache.stock_dao.get_start_date_by_trade_days = AsyncMock(return_value=datetime.date(2024, 1, 15))
        result = await svc.estimate_start_date_by_calendar_days("20240614", 120)
        assert result == datetime.date(2024, 1, 15)

    @pytest.mark.asyncio
    async def test_fallback_to_list_position(self):
        # 显式估算 API：DAO 不足时用已可得交易日列表取近似位置
        df = pd.DataFrame({"cal_date": [f"202406{i:02d}" for i in range(1, 15)], "is_open": [1] * 14})
        svc = _make_service(cache_return=df)
        result = await svc.estimate_start_date_by_calendar_days("20240614", 5)
        assert result is not None

    @pytest.mark.asyncio
    async def test_fallback_to_rough_start(self):
        # 无可得交易日时返回自然日外推起点（显式估算 API 的兜底语义）
        svc = _make_service(cache_return=None, api_return=None)
        svc._offline = MagicMock()
        svc._offline.get_trade_dates = MagicMock(return_value=[])
        result = await svc.estimate_start_date_by_calendar_days("20240614", 120)
        assert result == datetime.date(2024, 6, 14) - datetime.timedelta(days=210)

    @pytest.mark.asyncio
    async def test_dao_exception_still_estimates(self):
        svc = _make_service(cache_return=None, api_return=None)
        svc._cache.stock_dao.get_start_date_by_trade_days = AsyncMock(side_effect=Exception("error"))
        svc._offline = MagicMock()
        svc._offline.get_trade_dates = MagicMock(return_value=[])
        result = await svc.estimate_start_date_by_calendar_days("20240614", 120)
        assert result == datetime.date(2024, 6, 14) - datetime.timedelta(days=210)


class TestGetPrevTradeDate:
    @pytest.mark.asyncio
    async def test_none_date(self):
        svc = _make_service()
        result = await svc.get_prev_trade_date(None)
        assert result is None

    @pytest.mark.asyncio
    async def test_with_dates_before(self):
        df = pd.DataFrame(
            {
                "cal_date": [datetime.date(2024, 6, 13), datetime.date(2024, 6, 14)],
                "is_open": [1, 1],
            }
        )
        svc = _make_service(cache_return=df)
        result = await svc.get_prev_trade_date(datetime.date(2024, 6, 14))
        assert result == datetime.date(2024, 6, 13)

    @pytest.mark.asyncio
    async def test_no_dates_before(self):
        df = pd.DataFrame({"cal_date": [datetime.date(2024, 6, 14)], "is_open": [1]})
        svc = _make_service(cache_return=df)
        svc._offline = MagicMock()
        svc._offline.get_trade_dates = MagicMock(return_value=["20240613"])
        result = await svc.get_prev_trade_date(datetime.date(2024, 6, 14))
        assert result == datetime.date(2024, 6, 13)

    @pytest.mark.asyncio
    async def test_no_dates_at_all(self):
        svc = _make_service(cache_return=None, api_return=None)
        svc._offline = MagicMock()
        svc._offline.get_trade_dates = MagicMock(return_value=[])
        result = await svc.get_prev_trade_date(datetime.date(2024, 6, 14))
        assert result is None


class TestGetNextTradeDate:
    @pytest.mark.asyncio
    async def test_none_date(self):
        svc = _make_service()
        result = await svc.get_next_trade_date(None)
        assert result is None

    @pytest.mark.asyncio
    async def test_with_dates_after(self):
        df = pd.DataFrame(
            {
                "cal_date": [datetime.date(2024, 6, 14), datetime.date(2024, 6, 15)],
                "is_open": [1, 1],
            }
        )
        svc = _make_service(cache_return=df)
        result = await svc.get_next_trade_date(datetime.date(2024, 6, 14))
        assert result == datetime.date(2024, 6, 15)

    @pytest.mark.asyncio
    async def test_no_dates_after_offline(self):
        df = pd.DataFrame({"cal_date": [datetime.date(2024, 6, 14)], "is_open": [1]})
        svc = _make_service(cache_return=df)
        svc._offline = MagicMock()
        svc._offline.get_trade_dates = MagicMock(return_value=["20240615"])
        result = await svc.get_next_trade_date(datetime.date(2024, 6, 14))
        assert result == datetime.date(2024, 6, 15)

    @pytest.mark.asyncio
    async def test_no_dates_at_all(self):
        svc = _make_service(cache_return=None, api_return=None)
        svc._offline = MagicMock()
        svc._offline.get_trade_dates = MagicMock(return_value=[])
        result = await svc.get_next_trade_date(datetime.date(2024, 6, 14))
        assert result is None


class TestGetLatestTradeDate:
    @pytest.mark.asyncio
    async def test_from_cache_ttl(self):
        svc = _make_service()
        fixed_now = datetime.datetime(2024, 6, 14, 16, 0)
        # R003-D03-04：缓存键为 16:00 分界后的截断日期，不再是固定常量
        svc._latest_trade_date_cache[_latest_trade_date_cutoff(fixed_now)] = datetime.date(2024, 6, 14)
        with patch("data.domain_services.trade_calendar_service.get_now") as mock_now:
            mock_now.return_value = fixed_now
            result = await svc.get_latest_trade_date()
        assert result == datetime.date(2024, 6, 14)

    @pytest.mark.asyncio
    async def test_cache_ttl_expires(self):
        """TTL 过期后缓存条目失效，get_latest_trade_date 重新走数据源并回填（OSS-06 子项2）。"""
        df = pd.DataFrame(
            {
                "cal_date": [datetime.date(2024, 6, 13), datetime.date(2024, 6, 14)],
                "is_open": [1, 1],
            }
        )
        svc = _make_service(cache_return=df)
        # 注入小 ttl 实例（ttl=0.05s）；sleep 取 4 倍余量避免贴边 flaky
        svc._latest_trade_date_cache = TTLCache(maxsize=2, ttl=0.05)
        fixed_now = datetime.datetime(2024, 6, 14, 16, 0)
        key = _latest_trade_date_cutoff(fixed_now)
        with patch("data.domain_services.trade_calendar_service.get_now") as mock_now:
            mock_now.return_value = fixed_now
            first = await svc.get_latest_trade_date()
            assert first == datetime.date(2024, 6, 14)
            assert svc._latest_trade_date_cache.get(key) == datetime.date(2024, 6, 14)
            await asyncio.sleep(0.2)
            # 惰性过期：get 触发过期判定，条目失效
            assert svc._latest_trade_date_cache.get(key) is None
            # 过期后重新计算并回填
            second = await svc.get_latest_trade_date()
            assert second == datetime.date(2024, 6, 14)
            assert svc._latest_trade_date_cache.get(key) == datetime.date(2024, 6, 14)

    @pytest.mark.asyncio
    async def test_from_db(self):
        df = pd.DataFrame(
            {
                "cal_date": [datetime.date(2024, 6, 13), datetime.date(2024, 6, 14)],
                "is_open": [1, 1],
            }
        )
        svc = _make_service(cache_return=df)
        with patch("data.domain_services.trade_calendar_service.get_now") as mock_now:
            mock_now.return_value = datetime.datetime(2024, 6, 14, 16, 0)
            result = await svc.get_latest_trade_date()
            assert result is not None

    @pytest.mark.asyncio
    async def test_offline_fallback(self):
        svc = _make_service(cache_return=None, api_return=None)
        svc._offline = MagicMock()
        svc._offline.get_trade_dates = MagicMock(return_value=[])
        svc._offline.is_trading_day = MagicMock(side_effect=lambda d: d.weekday() < 5)
        with patch("data.domain_services.trade_calendar_service.get_now") as mock_now:
            mock_now.return_value = datetime.datetime(2024, 6, 14, 16, 0)
            result = await svc.get_latest_trade_date(allow_fallback=True)
            assert result is not None

    @pytest.mark.asyncio
    async def test_default_no_fallback_returns_none(self):
        svc = _make_service(cache_return=None, api_return=None)
        svc._offline = MagicMock()
        svc._offline.get_trade_dates = MagicMock(return_value=[])
        with patch("data.domain_services.trade_calendar_service.get_now") as mock_now:
            mock_now.return_value = datetime.datetime(2024, 6, 14, 16, 0)
            result = await svc.get_latest_trade_date()
            assert result is None

    @pytest.mark.asyncio
    async def test_offline_fallback_logs_error(self, caplog):
        import logging

        svc = _make_service(cache_return=None, api_return=None)
        svc._offline = MagicMock()
        svc._offline.get_trade_dates = MagicMock(return_value=[])
        svc._offline.is_trading_day = MagicMock(side_effect=lambda d: d.weekday() < 5)
        with (
            patch("data.domain_services.trade_calendar_service.get_now") as mock_now,
            caplog.at_level(logging.ERROR, logger="data.domain_services.trade_calendar_service"),
        ):
            mock_now.return_value = datetime.datetime(2024, 6, 14, 16, 0)
            await svc.get_latest_trade_date(allow_fallback=True)
            assert any("Trying OfflineCalendar" in r.message for r in caplog.records)

    @pytest.mark.asyncio
    async def test_no_fallback_when_db_has_data(self, caplog):
        import logging

        df = pd.DataFrame(
            {
                "cal_date": [datetime.date(2024, 6, 13), datetime.date(2024, 6, 14)],
                "is_open": [1, 1],
            }
        )
        svc = _make_service(cache_return=df)
        with (
            patch("data.domain_services.trade_calendar_service.get_now") as mock_now,
            caplog.at_level(logging.ERROR, logger="data.domain_services.trade_calendar_service"),
        ):
            mock_now.return_value = datetime.datetime(2024, 6, 14, 16, 0)
            await svc.get_latest_trade_date()
            assert not any("OfflineCalendar" in r.message for r in caplog.records)


class TestGetLatestTradeDateAllowFallback:
    @pytest.mark.asyncio
    async def test_allow_fallback_false_returns_none(self):
        svc = _make_service(cache_return=None, api_return=None)
        svc._offline = MagicMock()
        svc._offline.get_trade_dates = MagicMock(return_value=[])
        with patch("data.domain_services.trade_calendar_service.get_now") as mock_now:
            mock_now.return_value = datetime.datetime(2024, 6, 14, 16, 0)
            result = await svc.get_latest_trade_date(allow_fallback=False)
            assert result is None

    @pytest.mark.asyncio
    async def test_allow_fallback_true_returns_via_offline(self):
        svc = _make_service(cache_return=None, api_return=None)
        svc._offline = MagicMock()
        svc._offline.get_trade_dates = MagicMock(return_value=[])
        svc._offline.is_trading_day = MagicMock(side_effect=lambda d: d.weekday() < 5)
        with patch("data.domain_services.trade_calendar_service.get_now") as mock_now:
            mock_now.return_value = datetime.datetime(2024, 6, 14, 16, 0)
            result = await svc.get_latest_trade_date(allow_fallback=True)
            assert result is not None

    @pytest.mark.asyncio
    async def test_allow_fallback_false_with_db_data_succeeds(self):
        df = pd.DataFrame(
            {
                "cal_date": [datetime.date(2024, 6, 13), datetime.date(2024, 6, 14)],
                "is_open": [1, 1],
            }
        )
        svc = _make_service(cache_return=df)
        with patch("data.domain_services.trade_calendar_service.get_now") as mock_now:
            mock_now.return_value = datetime.datetime(2024, 6, 14, 16, 0)
            result = await svc.get_latest_trade_date(allow_fallback=False)
            assert result == datetime.date(2024, 6, 14)

    @pytest.mark.asyncio
    async def test_allow_fallback_false_logs_no_fallback_msg(self, caplog):
        import logging

        svc = _make_service(cache_return=None, api_return=None)
        svc._offline = MagicMock()
        svc._offline.get_trade_dates = MagicMock(return_value=[])
        with (
            patch("data.domain_services.trade_calendar_service.get_now") as mock_now,
            caplog.at_level(logging.ERROR, logger="data.domain_services.trade_calendar_service"),
        ):
            mock_now.return_value = datetime.datetime(2024, 6, 14, 16, 0)
            await svc.get_latest_trade_date(allow_fallback=False)
            assert any("allow_fallback=False" in r.message for r in caplog.records)


class TestGetTradeDatesBatch:
    @pytest.mark.asyncio
    async def test_empty_ranges(self):
        svc = _make_service()
        result = await svc.get_trade_dates_batch([])
        assert result == {}

    @pytest.mark.asyncio
    async def test_with_ranges(self):
        df = pd.DataFrame(
            {
                "cal_date": [
                    datetime.date(2024, 6, 10),
                    datetime.date(2024, 6, 11),
                    datetime.date(2024, 6, 14),
                    datetime.date(2024, 6, 15),
                ],
                "is_open": [1, 1, 1, 1],
            }
        )
        svc = _make_service(cache_return=df)
        ranges = [
            (datetime.date(2024, 6, 10), datetime.date(2024, 6, 11)),
            (datetime.date(2024, 6, 14), datetime.date(2024, 6, 15)),
        ]
        result = await svc.get_trade_dates_batch(ranges)
        assert len(result) == 2

    @pytest.mark.asyncio
    async def test_str_ranges_normalized(self):
        """M13-F3: ranges 元素为 str 时归一化处理（与 get_trade_dates 同口径），键保持原始输入。"""
        df = pd.DataFrame({"cal_date": ["20240614"], "is_open": [1]})
        svc = _make_service(cache_return=df)
        # 本用例只验证批量范围归一化，固定离线不可用以隔离 RS-F03 尾段补齐。
        svc._offline = MagicMock()
        svc._offline.get_trade_dates = MagicMock(return_value=[])
        svc._offline.is_trading_day = MagicMock(return_value=None)
        result = await svc.get_trade_dates_batch([("20240610", "20240620")])
        assert result == {("20240610", "20240620"): [datetime.date(2024, 6, 14)]}

    @pytest.mark.asyncio
    async def test_invalid_range_returns_empty_list(self):
        """M13-F3: 非法/逆序范围安全跳过（值为 []），不抛 TypeError。"""
        svc = _make_service(cache_return=None)
        result = await svc.get_trade_dates_batch([(None, "20240614"), ("20240620", "20240610")])
        assert result == {(None, "20240614"): [], ("20240620", "20240610"): []}

    @pytest.mark.asyncio
    async def test_mixed_valid_and_invalid_ranges(self):
        """M13-F3: 合法与非法范围混用时，仅合法范围查询，非法范围独立返回 []。"""
        df = pd.DataFrame({"cal_date": ["20240614"], "is_open": [1]})
        svc = _make_service(cache_return=df)
        # 同上：隔离 RS-F03 尾段补齐，专注非法范围处理。
        svc._offline = MagicMock()
        svc._offline.get_trade_dates = MagicMock(return_value=[])
        svc._offline.is_trading_day = MagicMock(return_value=None)
        result = await svc.get_trade_dates_batch([("20240610", "20240620"), (None, "20240630")])
        assert result[("20240610", "20240620")] == [datetime.date(2024, 6, 14)]
        assert result[(None, "20240630")] == []


class TestClearCache:
    def test_clear(self):
        svc = _make_service()
        svc._latest_trade_date_cache[datetime.date(2024, 6, 14)] = datetime.date(2024, 6, 14)
        svc.clear_cache()
        assert len(svc._latest_trade_date_cache) == 0
        assert svc._latest_trade_date_cache.get(datetime.date(2024, 6, 14)) is None


class TestLatestTradeDateCacheKeyMarketCloseBoundary:
    """R003-D03-04：最近交易日缓存键须含 16:00 分界，跨分界后不得复用收盘前写入的「昨日」结果。"""

    def test_cutoff_before_market_close_is_yesterday(self):
        assert _latest_trade_date_cutoff(datetime.datetime(2024, 6, 14, 15, 59, 59)) == datetime.date(2024, 6, 13)

    def test_cutoff_at_market_close_is_today(self):
        assert _latest_trade_date_cutoff(datetime.datetime(2024, 6, 14, 16, 0, 0)) == datetime.date(2024, 6, 14)

    def test_cutoff_after_midnight_keeps_previous_day(self):
        """跨午夜不产生第三个键：00:00 仍属 16:00 之前，截断日期仍是前一日。"""
        assert _latest_trade_date_cutoff(datetime.datetime(2024, 6, 15, 0, 0, 1)) == datetime.date(2024, 6, 14)

    @pytest.mark.asyncio
    async def test_cache_written_before_close_not_reused_after_close(self):
        """冻结 15:59:00 调一次得昨日；推进到 16:00:01（距上次 <300s）再调必须得当日。"""
        calendar = _full_calendar_df(datetime.date(2024, 5, 1), datetime.date(2024, 6, 30))
        svc = _make_service()

        async def _get_trade_cal(**kwargs):
            start, end = kwargs["start_date"], kwargs["end_date"]
            window = calendar[(calendar["cal_date"] >= start) & (calendar["cal_date"] <= end)]
            return window.reset_index(drop=True)

        svc._cache.stock_dao.get_trade_cal = AsyncMock(side_effect=_get_trade_cal)
        with patch("data.domain_services.trade_calendar_service.get_now") as mock_now:
            mock_now.return_value = datetime.datetime(2024, 6, 14, 15, 59, 0)
            before_close = await svc.get_latest_trade_date()
            mock_now.return_value = datetime.datetime(2024, 6, 14, 16, 0, 1)
            after_close = await svc.get_latest_trade_date()

        assert before_close == datetime.date(2024, 6, 13)
        assert after_close == datetime.date(2024, 6, 14)
        # 两次调用落在不同截断日期键上：跨 16:00 后必然未命中并重新查询
        assert svc._cache.stock_dao.get_trade_cal.await_count == 2
        assert len(svc._latest_trade_date_cache) == 2


class TestGetEffectiveTradeDate:
    """review03-C14: 共享回退链（日历服务 → 已同步行情最大日期 → 显式抛错，不依赖本地时区）。"""

    def _proc(self, calendar_date=None, calendar_error=None, synced_date=None, synced_error=None):
        trade_calendar = MagicMock()
        if calendar_error is not None:
            trade_calendar.get_latest_trade_date = AsyncMock(side_effect=calendar_error)
        else:
            trade_calendar.get_latest_trade_date = AsyncMock(return_value=calendar_date)
        cache = MagicMock()
        if synced_error is not None:
            cache.quote_dao.get_latest_trade_date = AsyncMock(side_effect=synced_error)
        else:
            cache.quote_dao.get_latest_trade_date = AsyncMock(return_value=synced_date)
        return MagicMock(trade_calendar=trade_calendar, cache=cache)

    @pytest.mark.asyncio
    async def test_l1_calendar_success(self):
        from data.domain_services.trade_calendar_service import get_effective_trade_date

        proc = self._proc(calendar_date=datetime.date(2024, 6, 14))
        assert await get_effective_trade_date(proc) == datetime.date(2024, 6, 14)

    @pytest.mark.asyncio
    async def test_l1_datetime_normalized(self):
        from data.domain_services.trade_calendar_service import get_effective_trade_date

        proc = self._proc(calendar_date=datetime.datetime(2024, 6, 14, 15, 0))
        assert await get_effective_trade_date(proc) == datetime.date(2024, 6, 14)

    @pytest.mark.asyncio
    async def test_l2_datetime_normalized(self):
        """M13-F4: L2 quote_dao 返回 datetime 时归一为 date（与 L1 分支对称，datetime 是 date 子类）。"""
        from data.domain_services.trade_calendar_service import get_effective_trade_date

        proc = self._proc(calendar_date=None, synced_date=datetime.datetime(2024, 6, 14, 15, 0))
        result = await get_effective_trade_date(proc)
        assert result == datetime.date(2024, 6, 14)
        assert type(result) is datetime.date

    @pytest.mark.asyncio
    async def test_l1_none_falls_back_to_synced(self):
        from data.domain_services.trade_calendar_service import get_effective_trade_date

        proc = self._proc(calendar_date=None, synced_date=datetime.date(2024, 6, 14))
        assert await get_effective_trade_date(proc) == datetime.date(2024, 6, 14)

    @pytest.mark.asyncio
    async def test_l1_exception_falls_back_to_synced(self):
        from data.domain_services.trade_calendar_service import get_effective_trade_date

        proc = self._proc(calendar_error=OSError("network"), synced_date=datetime.date(2024, 6, 14))
        assert await get_effective_trade_date(proc) == datetime.date(2024, 6, 14)

    @pytest.mark.asyncio
    async def test_l1_system_error_propagates(self):
        """system 级异常（PermissionError）经 log_classified 记录后直接传播，不回退到 synced（L83-85 raise）。"""
        from data.domain_services.trade_calendar_service import get_effective_trade_date

        proc = self._proc(calendar_error=PermissionError("permission denied"), synced_date=datetime.date(2024, 6, 14))
        with pytest.raises(PermissionError, match="permission denied"):
            await get_effective_trade_date(proc)

    @pytest.mark.asyncio
    async def test_all_sources_unavailable_raises(self):
        from data.domain_services.trade_calendar_service import TradeDateUnavailableError, get_effective_trade_date

        proc = self._proc(calendar_date=None, synced_date=None)
        with pytest.raises(TradeDateUnavailableError, match="无法确定有效交易日"):
            await get_effective_trade_date(proc)

    @pytest.mark.asyncio
    async def test_no_processor_raises(self):
        from data.domain_services.trade_calendar_service import TradeDateUnavailableError, get_effective_trade_date

        with pytest.raises(TradeDateUnavailableError, match="无法确定有效交易日"):
            await get_effective_trade_date(None)

    @pytest.mark.asyncio
    async def test_result_independent_of_local_timezone(self):
        """UTC 时区下回退结果仍为注入的交易日（不依赖 get_now().date()）。"""
        import os

        from data.domain_services.trade_calendar_service import get_effective_trade_date

        os.environ["TZ"] = "UTC"
        try:
            proc = self._proc(calendar_date=None, synced_date=datetime.date(2024, 6, 14))
            result = await get_effective_trade_date(proc)
            assert result == datetime.date(2024, 6, 14)
        finally:
            os.environ.pop("TZ", None)


class TestGetTradeCalDf:
    @pytest.mark.asyncio
    async def test_from_cache(self):
        df = pd.DataFrame({"cal_date": ["20240614"], "is_open": [1]})
        svc = _make_service(cache_return=df)
        result = await svc.get_trade_cal_df(start_date="20240614", end_date="20240614")
        assert len(result) == 1

    @pytest.mark.asyncio
    async def test_from_api(self):
        api_df = pd.DataFrame({"cal_date": ["20240614"], "is_open": [1]})
        svc = _make_service(cache_return=pd.DataFrame(), api_return=api_df)
        result = await svc.get_trade_cal_df(start_date="20240614", end_date="20240614")
        assert len(result) == 1

    @pytest.mark.asyncio
    async def test_with_is_open_filter(self):
        api_df = pd.DataFrame({"cal_date": ["20240614", "20240615"], "is_open": [1, 0]})
        svc = _make_service(cache_return=pd.DataFrame(), api_return=api_df)
        result = await svc.get_trade_cal_df(start_date="20240614", end_date="20240615", is_open="1")
        assert len(result) == 1

    @pytest.mark.asyncio
    async def test_exception_returns_empty(self):
        svc = _make_service()
        svc._cache.stock_dao.get_trade_cal = AsyncMock(side_effect=Exception("error"))
        svc._api.get_trade_cal = AsyncMock(side_effect=Exception("error"))
        result = await svc.get_trade_cal_df(start_date="20240614", end_date="20240614")
        assert isinstance(result, pd.DataFrame)
        assert result.empty


class TestGetLatestTradeDateOfflineFallback:
    @pytest.mark.asyncio
    async def test_offline_fallback_finds_trading_day(self):
        svc = _make_service(cache_return=None, api_return=None)
        svc._offline = MagicMock()
        svc._offline.get_trade_dates = MagicMock(return_value=[])
        svc._offline.is_trading_day = MagicMock(side_effect=lambda d: d.weekday() < 5)
        with patch("data.domain_services.trade_calendar_service.get_now") as mock_now:
            mock_now.return_value = datetime.datetime(2025, 6, 13, 16, 0)
            result = await svc.get_latest_trade_date(allow_fallback=True)
            assert result == datetime.date(2025, 6, 13)

    @pytest.mark.asyncio
    async def test_offline_fallback_skips_holiday(self):
        svc = _make_service(cache_return=None, api_return=None)
        svc._offline = MagicMock()
        svc._offline.get_trade_dates = MagicMock(return_value=[])
        svc._offline.is_trading_day = MagicMock(
            side_effect=lambda d: d != datetime.date(2025, 10, 1) and d.weekday() < 5
        )
        with patch("data.domain_services.trade_calendar_service.get_now") as mock_now:
            mock_now.return_value = datetime.datetime(2025, 10, 1, 16, 0)
            result = await svc.get_latest_trade_date(allow_fallback=True)
            assert result == datetime.date(2025, 9, 30)

    @pytest.mark.asyncio
    async def test_offline_fallback_skips_weekend(self):
        svc = _make_service(cache_return=None, api_return=None)
        svc._offline = MagicMock()
        svc._offline.get_trade_dates = MagicMock(return_value=[])
        svc._offline.is_trading_day = MagicMock(side_effect=lambda d: d.weekday() < 5)
        with patch("data.domain_services.trade_calendar_service.get_now") as mock_now:
            mock_now.return_value = datetime.datetime(2025, 6, 14, 16, 0)
            result = await svc.get_latest_trade_date(allow_fallback=True)
            assert result == datetime.date(2025, 6, 13)

    @pytest.mark.asyncio
    async def test_offline_fallback_returns_none_when_no_trading_day(self):
        svc = _make_service(cache_return=None, api_return=None)
        svc._offline = MagicMock()
        svc._offline.get_trade_dates = MagicMock(return_value=[])
        svc._offline.is_trading_day = MagicMock(return_value=False)
        with patch("data.domain_services.trade_calendar_service.get_now") as mock_now:
            mock_now.return_value = datetime.datetime(2025, 6, 13, 16, 0)
            result = await svc.get_latest_trade_date(allow_fallback=True)
            assert result is None

    @pytest.mark.asyncio
    async def test_offline_fallback_logs_no_trading_day(self, caplog):
        import logging

        svc = _make_service(cache_return=None, api_return=None)
        svc._offline = MagicMock()
        svc._offline.get_trade_dates = MagicMock(return_value=[])
        svc._offline.is_trading_day = MagicMock(return_value=False)
        with (
            patch("data.domain_services.trade_calendar_service.get_now") as mock_now,
            caplog.at_level(logging.ERROR, logger="data.domain_services.trade_calendar_service"),
        ):
            mock_now.return_value = datetime.datetime(2025, 6, 13, 16, 0)
            await svc.get_latest_trade_date(allow_fallback=True)
            assert any("OfflineCalendar found no trading day" in r.message for r in caplog.records)

    @pytest.mark.asyncio
    async def test_no_fallback_returns_none(self):
        svc = _make_service(cache_return=None, api_return=None)
        svc._offline = MagicMock()
        svc._offline.get_trade_dates = MagicMock(return_value=[])
        svc._offline.is_trading_day = MagicMock(return_value=True)
        with patch("data.domain_services.trade_calendar_service.get_now") as mock_now:
            mock_now.return_value = datetime.datetime(2025, 6, 13, 16, 0)
            result = await svc.get_latest_trade_date(allow_fallback=False)
            assert result is None
