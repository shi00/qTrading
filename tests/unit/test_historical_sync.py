import asyncio

import pytest
import datetime
from typing import cast
from unittest.mock import MagicMock, AsyncMock, PropertyMock, patch
import pandas as pd

from core.i18n import Message
from data.constants import (
    SYNC_RESULT_EMPTY,
    SYNC_RESULT_FETCH_FAILED,
    SYNC_RESULT_SAVE_FAILED,
    SYNC_RESULT_SKIPPED_PERMISSION,
)
from data.persistence.daos.base_dao import EngineDisposedError
from data.sync.historical import HistoricalSyncStrategy
from data.sync.base import SyncResult, SyncStatus
from utils.time_utils import to_date

pytestmark = pytest.mark.unit


def _timeout_without_wait(coro, *args, **kwargs):
    """跳过真实退避：关闭待等待协程并立即抛 TimeoutError（等价于退避超时且不产生未 await 警告）。"""
    coro.close()
    raise TimeoutError


def make_ctx():
    ctx = MagicMock()
    ctx.api = AsyncMock()
    ctx.cache = MagicMock()
    ctx.processor = MagicMock()
    ctx.processor.trade_calendar = MagicMock()
    ctx.processor.trade_calendar.get_latest_trade_date = AsyncMock(return_value=datetime.date(2024, 6, 14))
    ctx.processor.trade_calendar.get_trade_dates = AsyncMock(return_value=["20240614", "20240613"])
    ctx.cache.quote_dao.check_data_exists = AsyncMock(return_value=False)
    ctx.cache.get_cached_dates_for_table = AsyncMock(return_value=set())
    ctx.cache.get_bulk_sync_quality_scores = AsyncMock(return_value={})
    ctx.cache.get_bulk_expected_stock_counts = AsyncMock(return_value={})
    ctx.cache.quote_dao.save_daily_quotes = AsyncMock(return_value=10)
    ctx.cache.market_dao.save_daily_indicators = AsyncMock(return_value=10)
    ctx.cache.quote_dao.save_limit_list = AsyncMock(return_value=5)
    ctx.cache.quote_dao.save_suspend_d = AsyncMock(return_value=2)
    ctx.cache.quote_dao.save_margin_daily = AsyncMock(return_value=3)
    ctx.cache.quote_dao.save_moneyflow = AsyncMock(return_value=4)
    ctx.cache.quote_dao.save_northbound = AsyncMock(return_value=5)
    ctx.cache.market_dao.save_moneyflow_hsgt = AsyncMock(return_value=2)
    ctx.cache.quote_dao.save_top_list = AsyncMock(return_value=1)
    ctx.cache.save_top_inst = AsyncMock(return_value=0)
    ctx.cache.save_stk_limit = AsyncMock(return_value=0)
    ctx.cache.quote_dao.save_block_trade = AsyncMock(return_value=1)
    ctx.cache.quote_dao.save_index_daily = AsyncMock(return_value=3)
    ctx.cache.quote_dao.save_index_dailybasic = AsyncMock(return_value=3)
    ctx.cache.sync_dao.update_sync_status = AsyncMock()
    # MAJOR-03：无 sink（独立单日调用）时 sync_daily_market_snapshot 会直接调 mark_empty_days
    ctx.cache.sync_dao.mark_empty_days = AsyncMock(return_value=0)
    ctx.api.get_daily_quotes = AsyncMock(
        return_value=pd.DataFrame(
            {
                "ts_code": ["000001.SZ"],
                "trade_date": ["20240614"],
                "close": [10.0],
                "pct_chg": [1.0],
                "vol": [1000],
                # D03-03：写入侧恒返回该列，健康响应必须带真实因子——否则本日按未就绪处理。
                "adj_factor": [1.0],
            }
        )
    )
    ctx.api.get_daily_basic = AsyncMock(
        return_value=pd.DataFrame(
            {
                "ts_code": ["000001.SZ"],
                "trade_date": ["20240614"],
                "pe": [10.0],
                "pb": [1.0],
            }
        )
    )
    ctx.api.get_limit_list = AsyncMock(return_value=pd.DataFrame())
    ctx.api.get_suspend_d = AsyncMock(return_value=pd.DataFrame())
    ctx.api.get_margin_detail = AsyncMock(return_value=pd.DataFrame())
    ctx.api.get_moneyflow = AsyncMock(return_value=pd.DataFrame())
    ctx.api.get_hk_hold = AsyncMock(return_value=pd.DataFrame())
    ctx.api.get_moneyflow_hsgt = AsyncMock(return_value=pd.DataFrame())
    ctx.api.get_top_list = AsyncMock(return_value=pd.DataFrame())
    ctx.api.get_top_inst = AsyncMock(return_value=pd.DataFrame())
    ctx.api.get_stk_limit = AsyncMock(return_value=pd.DataFrame())
    ctx.api.get_block_trade = AsyncMock(return_value=pd.DataFrame())
    ctx.api.get_index_dailybasic = AsyncMock(return_value=pd.DataFrame())
    ctx.api.get_index_daily = AsyncMock(return_value=pd.DataFrame())
    return ctx


class TestHistoricalSyncRun:
    @pytest.mark.asyncio
    async def test_basic_run(self):
        ctx = make_ctx()
        strategy = HistoricalSyncStrategy(ctx)
        result = await strategy.run(days=5)
        assert result is not None
        assert isinstance(result, SyncResult)

    @pytest.mark.asyncio
    async def test_run_with_no_trade_dates(self):
        ctx = make_ctx()
        ctx.processor.trade_calendar.get_trade_dates = AsyncMock(return_value=[])
        strategy = HistoricalSyncStrategy(ctx)
        result = await strategy.run(days=5)
        assert result.status == "failed"

    @pytest.mark.asyncio
    async def test_run_with_progress_callback_and_str_dates(self):
        ctx = make_ctx()
        ctx.processor.trade_calendar.get_trade_dates = AsyncMock(return_value=["20240614", "20240613"])
        strategy = HistoricalSyncStrategy(ctx)

        callback_called = []

        def progress_callback(current, total, msg):
            callback_called.append(msg)

        result = await strategy.run(days=5, progress_callback=progress_callback)
        assert result.status == "success"
        assert len(callback_called) > 0
        # D7: progress_callback 透传 Message(key, params) 而非已翻译字符串, 断言 Message 对象
        assert any(
            isinstance(msg, Message) and msg.key == "progress_sync_market" and msg.params.get("date") == "20240614"
            for msg in callback_called
        )


class TestHistoricalSyncDailySnapshot:
    @pytest.mark.asyncio
    async def test_cache_hit_skip(self):
        ctx = make_ctx()
        ctx.cache.quote_dao.check_data_exists = AsyncMock(return_value=True)
        strategy = HistoricalSyncStrategy(ctx)
        result = await strategy.sync_daily_market_snapshot(datetime.date(2024, 6, 14))
        assert result is True

    @pytest.mark.asyncio
    async def test_force_sync(self):
        ctx = make_ctx()
        strategy = HistoricalSyncStrategy(ctx)
        result = await strategy.sync_daily_market_snapshot(datetime.date(2024, 6, 14), force=True)
        assert result is True

    @pytest.mark.asyncio
    async def test_quotes_failure_does_not_raise(self):
        """S8/D03-04: 单个 quotes 失败不 raise（错误隔离），但须返回 False 令调用方降级。"""
        ctx = make_ctx()
        ctx.api.get_daily_quotes = AsyncMock(side_effect=Exception("API error"))
        strategy = HistoricalSyncStrategy(ctx)
        result = await strategy.sync_daily_market_snapshot(datetime.date(2024, 6, 14), force=True)
        assert result is False

    @pytest.mark.asyncio
    async def test_basic_failure_does_not_raise(self):
        """S8/D03-04: 单个 basic 失败不 raise（错误隔离），但须返回 False 令调用方降级。"""
        ctx = make_ctx()
        ctx.api.get_daily_basic = AsyncMock(side_effect=Exception("API error"))
        strategy = HistoricalSyncStrategy(ctx)
        result = await strategy.sync_daily_market_snapshot(datetime.date(2024, 6, 14), force=True)
        assert result is False

    @pytest.mark.asyncio
    async def test_northbound_filter(self):
        ctx = make_ctx()
        ctx.api.get_hk_hold = AsyncMock(
            return_value=pd.DataFrame(
                {
                    "ts_code": ["000001.SZ", "00700.HK"],
                    "trade_date": ["20240614", "20240614"],
                }
            )
        )
        strategy = HistoricalSyncStrategy(ctx)
        result = await strategy.sync_daily_market_snapshot(datetime.date(2024, 6, 14), force=True)
        assert result is True


class TestHistoricalSyncMoneyflow:
    @pytest.mark.asyncio
    async def test_sync_moneyflow_with_data(self):
        ctx = make_ctx()
        ctx.api.get_moneyflow = AsyncMock(return_value=pd.DataFrame({"ts_code": ["000001.SZ"]}))
        strategy = HistoricalSyncStrategy(ctx)
        result = await strategy.sync_moneyflow(datetime.date(2024, 6, 14))
        assert result is not None

    @pytest.mark.asyncio
    async def test_sync_moneyflow_empty(self):
        ctx = make_ctx()
        ctx.api.get_moneyflow = AsyncMock(return_value=None)
        strategy = HistoricalSyncStrategy(ctx)
        result = await strategy.sync_moneyflow(datetime.date(2024, 6, 14))
        assert result == 0

    @pytest.mark.asyncio
    async def test_sync_moneyflow_error(self):
        ctx = make_ctx()
        ctx.api.get_moneyflow = AsyncMock(side_effect=Exception("API error"))
        strategy = HistoricalSyncStrategy(ctx)
        result = await strategy.sync_moneyflow(datetime.date(2024, 6, 14))
        assert result == 0

    @pytest.mark.asyncio
    async def test_moneyflow_none_trade_date(self):
        ctx = make_ctx()
        ctx.api.get_moneyflow = AsyncMock(return_value=pd.DataFrame({"ts_code": ["000001.SZ"]}))
        strategy = HistoricalSyncStrategy(ctx)
        result = await strategy.sync_moneyflow()
        assert result is not None

    @pytest.mark.asyncio
    async def test_moneyflow_save_count_zero(self):
        ctx = make_ctx()
        ctx.api.get_moneyflow = AsyncMock(return_value=pd.DataFrame({"ts_code": ["000001.SZ"]}))
        ctx.cache.quote_dao.save_moneyflow = AsyncMock(return_value=0)
        strategy = HistoricalSyncStrategy(ctx)
        result = await strategy.sync_moneyflow(datetime.date(2024, 6, 14))
        assert result == 0

    @pytest.mark.asyncio
    async def test_moneyflow_save_count_none(self):
        ctx = make_ctx()
        ctx.api.get_moneyflow = AsyncMock(return_value=pd.DataFrame({"ts_code": ["000001.SZ"]}))
        ctx.cache.quote_dao.save_moneyflow = AsyncMock(return_value=None)
        strategy = HistoricalSyncStrategy(ctx)
        result = await strategy.sync_moneyflow(datetime.date(2024, 6, 14))
        assert result is None

    @pytest.mark.asyncio
    async def test_moneyflow_connection_error_raises(self):
        ctx = make_ctx()
        ctx.api.get_moneyflow = AsyncMock(side_effect=ConnectionError("net err"))
        strategy = HistoricalSyncStrategy(ctx)
        with pytest.raises(ConnectionError):
            await strategy.sync_moneyflow(datetime.date(2024, 6, 14))

    @pytest.mark.asyncio
    async def test_moneyflow_timeout_error_raises(self):
        ctx = make_ctx()
        ctx.api.get_moneyflow = AsyncMock(side_effect=TimeoutError("timeout"))
        strategy = HistoricalSyncStrategy(ctx)
        with pytest.raises(TimeoutError):
            await strategy.sync_moneyflow(datetime.date(2024, 6, 14))


class TestHistoricalSyncNorthbound:
    @pytest.mark.asyncio
    async def test_sync_northbound_with_data(self):
        ctx = make_ctx()
        ctx.api.get_hk_hold = AsyncMock(
            return_value=pd.DataFrame(
                {
                    "ts_code": ["000001.SZ"],
                    "trade_date": ["20240614"],
                }
            )
        )
        strategy = HistoricalSyncStrategy(ctx)
        result = await strategy.sync_northbound(datetime.date(2024, 6, 14))
        assert result is not None

    @pytest.mark.asyncio
    async def test_sync_northbound_empty(self):
        ctx = make_ctx()
        ctx.api.get_hk_hold = AsyncMock(return_value=None)
        strategy = HistoricalSyncStrategy(ctx)
        result = await strategy.sync_northbound(datetime.date(2024, 6, 14))
        assert result == 0

    @pytest.mark.asyncio
    async def test_sync_northbound_all_hk(self):
        ctx = make_ctx()
        ctx.api.get_hk_hold = AsyncMock(
            return_value=pd.DataFrame(
                {
                    "ts_code": ["00700.HK"],
                    "trade_date": ["20240614"],
                }
            )
        )
        strategy = HistoricalSyncStrategy(ctx)
        result = await strategy.sync_northbound(datetime.date(2024, 6, 14))
        assert result == 0

    @pytest.mark.asyncio
    async def test_sync_northbound_network_error(self):
        ctx = make_ctx()
        ctx.api.get_hk_hold = AsyncMock(side_effect=ConnectionError("timeout"))
        strategy = HistoricalSyncStrategy(ctx)
        with pytest.raises(ConnectionError):
            await strategy.sync_northbound(datetime.date(2024, 6, 14))

    @pytest.mark.asyncio
    async def test_northbound_none_trade_date(self):
        ctx = make_ctx()
        ctx.api.get_hk_hold = AsyncMock(
            return_value=pd.DataFrame({"ts_code": ["000001.SZ"], "trade_date": ["20240614"]})
        )
        strategy = HistoricalSyncStrategy(ctx)
        result = await strategy.sync_northbound()
        assert result is not None

    @pytest.mark.asyncio
    async def test_northbound_save_count_zero(self):
        ctx = make_ctx()
        ctx.api.get_hk_hold = AsyncMock(
            return_value=pd.DataFrame({"ts_code": ["000001.SZ"], "trade_date": ["20240614"]})
        )
        ctx.cache.quote_dao.save_northbound = AsyncMock(return_value=0)
        strategy = HistoricalSyncStrategy(ctx)
        result = await strategy.sync_northbound(datetime.date(2024, 6, 14))
        assert result == 0

    @pytest.mark.asyncio
    async def test_northbound_save_count_none(self):
        ctx = make_ctx()
        ctx.api.get_hk_hold = AsyncMock(
            return_value=pd.DataFrame({"ts_code": ["000001.SZ"], "trade_date": ["20240614"]})
        )
        ctx.cache.quote_dao.save_northbound = AsyncMock(return_value=None)
        strategy = HistoricalSyncStrategy(ctx)
        result = await strategy.sync_northbound(datetime.date(2024, 6, 14))
        assert result is None

    @pytest.mark.asyncio
    async def test_northbound_exception_returns_zero(self):
        ctx = make_ctx()
        ctx.api.get_hk_hold = AsyncMock(side_effect=Exception("err"))
        strategy = HistoricalSyncStrategy(ctx)
        result = await strategy.sync_northbound(datetime.date(2024, 6, 14))
        assert result == 0

    @pytest.mark.asyncio
    async def test_northbound_empty_df_returns_zero(self):
        ctx = make_ctx()
        ctx.api.get_hk_hold = AsyncMock(return_value=pd.DataFrame())
        strategy = HistoricalSyncStrategy(ctx)
        result = await strategy.sync_northbound(datetime.date(2024, 6, 14))
        assert result == 0

    @pytest.mark.asyncio
    async def test_northbound_timeout_error_raises(self):
        ctx = make_ctx()
        ctx.api.get_hk_hold = AsyncMock(side_effect=TimeoutError("timeout"))
        strategy = HistoricalSyncStrategy(ctx)
        with pytest.raises(TimeoutError):
            await strategy.sync_northbound(datetime.date(2024, 6, 14))


class TestHistoricalSyncNorthboundResultStatus:
    """D03-05：north_result 必须携带 result_status，权限拒绝/失败不得伪装成功（R21）。"""

    @staticmethod
    def _north_status_call(ctx):
        calls = [c for c in ctx.cache.sync_dao.update_sync_status.await_args_list if c.args[0] == "northbound_holding"]
        assert calls, "应更新 northbound_holding 的 sync_status"
        return calls[-1]

    @pytest.mark.asyncio
    async def test_permission_denied_marks_skipped_permission(self):
        """权限拒绝（data_map=None 且不进 error_map）→ skipped_permission，不登记失败表。"""
        from data.external.tushare_client import TushareAPIPermissionError

        ctx = make_ctx()
        ctx.api.get_hk_hold = AsyncMock(side_effect=TushareAPIPermissionError("hk_hold", "no permission"))
        strategy = HistoricalSyncStrategy(ctx)
        sr = SyncResult()
        result = await strategy.sync_daily_market_snapshot(datetime.date(2024, 6, 14), force=True, sync_result=sr)
        assert result is True
        call = self._north_status_call(ctx)
        assert call.kwargs["status"] == "skipped_permission"
        assert call.kwargs["last_result_status"] == SYNC_RESULT_SKIPPED_PERMISSION
        # 权限不可用仅降级，不计入可选表失败清单，也不得登记为合法空。
        assert "northbound_holding" not in sr.failed_optional_tables
        assert "northbound_holding" not in [c.args[0] for c in ctx.cache.sync_dao.mark_empty_days.await_args_list]

    @pytest.mark.asyncio
    async def test_fetch_failed_marks_fetch_failed_and_registers_optional(self):
        """取数异常 → fetch_failed，且登记到 failed_optional_tables（不伪装成功空）。"""
        ctx = make_ctx()
        ctx.api.get_hk_hold = AsyncMock(side_effect=RuntimeError("north fetch failed"))
        strategy = HistoricalSyncStrategy(ctx)
        sr = SyncResult()
        result = await strategy.sync_daily_market_snapshot(datetime.date(2024, 6, 14), force=True, sync_result=sr)
        assert result is True
        call = self._north_status_call(ctx)
        assert call.kwargs["status"] == "fetch_failed"
        assert call.kwargs["last_result_status"] == SYNC_RESULT_FETCH_FAILED
        assert "northbound_holding" in sr.failed_optional_tables
        assert "northbound_holding" not in [c.args[0] for c in ctx.cache.sync_dao.mark_empty_days.await_args_list]

    @pytest.mark.asyncio
    async def test_save_exception_marks_save_failed_and_registers_optional(self):
        """落库异常 → save_failed（而非 fetch_failed），且登记到 failed_optional_tables。"""
        ctx = make_ctx()
        ctx.api.get_hk_hold = AsyncMock(
            return_value=pd.DataFrame({"ts_code": ["000001.SZ"], "trade_date": ["20240614"]})
        )
        ctx.cache.quote_dao.save_northbound = AsyncMock(side_effect=RuntimeError("north save failed"))
        strategy = HistoricalSyncStrategy(ctx)
        sr = SyncResult()
        result = await strategy.sync_daily_market_snapshot(datetime.date(2024, 6, 14), force=True, sync_result=sr)
        assert result is True
        call = self._north_status_call(ctx)
        assert call.kwargs["status"] == "save_failed"
        assert call.kwargs["last_result_status"] == SYNC_RESULT_SAVE_FAILED
        assert "northbound_holding" in sr.failed_optional_tables

    @pytest.mark.asyncio
    async def test_save_none_does_not_fall_back_to_fetched(self):
        """CRITICAL-02：save_northbound 返回 None（未知）时不回退为 len(df) 计入落库行数。"""
        ctx = make_ctx()
        ctx.api.get_hk_hold = AsyncMock(
            return_value=pd.DataFrame({"ts_code": ["000001.SZ"], "trade_date": ["20240614"]})
        )
        ctx.cache.quote_dao.save_northbound = AsyncMock(return_value=None)
        strategy = HistoricalSyncStrategy(ctx)
        sr = SyncResult()
        result = await strategy.sync_daily_market_snapshot(datetime.date(2024, 6, 14), force=True, sync_result=sr)
        assert result is True
        # saved 未知不计入 rows_written；回退为 len(df)=1 会让计数变为 21。
        assert sr.rows_written == 20


class TestHistoricalSyncCancel:
    @pytest.mark.asyncio
    async def test_cancel(self):
        ctx = make_ctx()
        strategy = HistoricalSyncStrategy(ctx)
        strategy.cancel()
        assert strategy._shutdown_event.is_set()

    def test_cancel_no_event_loop_no_raise(self):
        ctx = make_ctx()
        strategy = HistoricalSyncStrategy(ctx)
        with patch.object(type(strategy), "_shutdown_event", new_callable=PropertyMock) as mock_evt:
            mock_evt.side_effect = RuntimeError("no event loop")
            strategy.cancel()

    def test_cancel_with_active_tasks(self):
        ctx = make_ctx()
        strategy = HistoricalSyncStrategy(ctx)
        mock_task = MagicMock()
        mock_task.done.return_value = False
        strategy._active_tasks = {mock_task}
        strategy.cancel()
        mock_task.cancel.assert_called_once()

    def test_cancel_with_done_tasks(self):
        ctx = make_ctx()
        strategy = HistoricalSyncStrategy(ctx)
        mock_task = MagicMock()
        mock_task.done.return_value = True
        strategy._active_tasks = {mock_task}
        strategy.cancel()
        mock_task.cancel.assert_not_called()


class TestHistoricalSyncGetEffectiveTradeDate:
    @pytest.mark.asyncio
    async def test_with_date(self):
        ctx = make_ctx()
        strategy = HistoricalSyncStrategy(ctx)
        result = await strategy._get_effective_trade_date()
        assert isinstance(result, datetime.date)

    @pytest.mark.asyncio
    async def test_exception_fallback_to_synced_data(self):
        """review03-C14: L1 日历服务异常 → 回退到已同步行情最大日期。"""
        ctx = make_ctx()
        ctx.processor.trade_calendar.get_latest_trade_date = AsyncMock(side_effect=Exception("error"))
        ctx.processor.cache.quote_dao.get_latest_trade_date = AsyncMock(return_value=datetime.date(2024, 6, 14))
        strategy = HistoricalSyncStrategy(ctx)
        result = await strategy._get_effective_trade_date()
        assert result == datetime.date(2024, 6, 14)

    @pytest.mark.asyncio
    async def test_all_sources_unavailable_raises(self):
        """review03-C14: 日历与已同步行情均不可用 → 抛 TradeDateUnavailableError（不猜本地日期）。"""
        from data.domain_services.trade_calendar_service import TradeDateUnavailableError

        ctx = make_ctx()
        ctx.processor.trade_calendar.get_latest_trade_date = AsyncMock(return_value=None)
        ctx.processor.cache.quote_dao.get_latest_trade_date = AsyncMock(return_value=None)
        strategy = HistoricalSyncStrategy(ctx)
        with pytest.raises(TradeDateUnavailableError, match="无法确定有效交易日"):
            await strategy._get_effective_trade_date()


class TestHistoricalSyncRunExtended:
    @pytest.mark.asyncio
    async def test_run_with_quality_scores(self):
        ctx = make_ctx()
        ctx.cache.get_bulk_sync_quality_scores = AsyncMock(
            return_value={
                datetime.date(2024, 6, 14): {
                    "score": 90,
                    "expected_base": 5000,
                    "issues": [],
                    "tables": {"daily_quotes": {"count": 5000}},
                }
            }
        )
        strategy = HistoricalSyncStrategy(ctx)
        result = await strategy.run(days=5)
        assert result is not None

    @pytest.mark.asyncio
    async def test_run_quality_check_exception(self):
        ctx = make_ctx()
        ctx.cache.get_bulk_sync_quality_scores = AsyncMock(side_effect=Exception("quality error"))
        strategy = HistoricalSyncStrategy(ctx)
        result = await strategy.run(days=5)
        assert result is not None

    @pytest.mark.asyncio
    async def test_run_cancelled(self):
        ctx = make_ctx()
        strategy = HistoricalSyncStrategy(ctx)
        strategy._shutdown_event.set()
        result = await strategy.run(days=5)
        assert result.status in ("cancelled", "success")

    @pytest.mark.asyncio
    async def test_cancelled_error_reraises(self):
        ctx = make_ctx()
        ctx.processor.trade_calendar.get_latest_trade_date = AsyncMock(side_effect=asyncio.CancelledError())
        strategy = HistoricalSyncStrategy(ctx)
        with pytest.raises(asyncio.CancelledError):
            await strategy.run(days=5)

    @pytest.mark.asyncio
    async def test_run_with_cached_dates(self):
        ctx = make_ctx()
        ctx.cache.get_cached_dates_for_table = AsyncMock(return_value={"20240614", "20240613"})
        ctx.cache.quote_dao.check_data_exists = AsyncMock(return_value=True)
        strategy = HistoricalSyncStrategy(ctx)
        result = await strategy.run(days=5)
        assert result is not None

    @pytest.mark.asyncio
    async def test_resume_queries_only_dense_tables(self):
        """MINOR-01：断点续传只对 DENSE 表查询缓存日期，非 dense 表不发起查询。"""
        from data.sync.historical import _DENSE_TABLES

        ctx = make_ctx()
        ctx.cache.quote_dao.check_data_exists = AsyncMock(return_value=True)
        queried: list[str] = []

        async def _spy(table):
            queried.append(table)
            return {"20240614", "20240613"}

        ctx.cache.get_cached_dates_for_table = AsyncMock(side_effect=_spy)
        strategy = HistoricalSyncStrategy(ctx)
        with patch(
            "data.sync.historical.TushareClient.get_effective_synced_tables",
            return_value=["daily_quotes", "daily_indicators", "moneyflow_daily", "top_list"],
        ):
            await strategy.run(days=5)

        # 非 dense 结果从不被 _completed_dates 消费，查询它们纯属浪费：现仅 dense 表被查询。
        assert set(queried) <= set(_DENSE_TABLES), f"仅应查询 dense 表，实际 {queried}"
        assert sorted(queried) == ["daily_indicators", "daily_quotes"]

    @pytest.mark.asyncio
    async def test_run_with_low_quality_dates(self):
        ctx = make_ctx()
        ctx.cache.get_cached_dates_for_table = AsyncMock(return_value={"20240614", "20240613"})
        ctx.cache.get_bulk_sync_quality_scores = AsyncMock(
            return_value={
                datetime.date(2024, 6, 14): {
                    "score": 50,
                    "expected_base": 5000,
                    "issues": ["low count"],
                },
                datetime.date(2024, 6, 13): {
                    "score": 90,
                    "expected_base": 5000,
                    "issues": [],
                },
            }
        )
        strategy = HistoricalSyncStrategy(ctx)
        result = await strategy.run(days=5)
        assert result is not None

    @pytest.mark.asyncio
    async def test_run_top_level_exception(self):
        ctx = make_ctx()
        strategy = HistoricalSyncStrategy(ctx)
        with patch.object(strategy, "_run_historical_sync", side_effect=RuntimeError("boom")):
            result = await strategy.run(days=5)
            assert result.status == "failed"
            assert len(result.errors) > 0

    @pytest.mark.asyncio
    async def test_run_cancelled_flag_after_success(self):
        """轮内收到取消（UIR-F14-006：新一轮入口会复位上一轮遗留标志，故须在轮内设置），
        即使同步体已跑完，轮末仍须把终态降级为 cancelled。"""
        ctx = make_ctx()
        strategy = HistoricalSyncStrategy(ctx)

        async def _flag_cancelled_mid_round(*args, **kwargs):
            strategy._cancelled = True

        with patch.object(strategy, "_run_historical_sync", side_effect=_flag_cancelled_mid_round):
            result = await strategy.run(days=5)
        assert result.status == "cancelled"

    @pytest.mark.asyncio
    async def test_run_quality_scores_with_issues(self):
        ctx = make_ctx()
        ctx.cache.get_bulk_sync_quality_scores = AsyncMock(
            return_value={
                datetime.date(2024, 6, 14): {
                    "score": 90,
                    "expected_base": 5000,
                    "issues": ["low count", "stale"],
                    "tables": {
                        "daily_quotes": {"count": 5000},
                        "daily_indicators": {"count": 4000},
                    },
                }
            }
        )
        strategy = HistoricalSyncStrategy(ctx)
        result = await strategy.run(days=5)
        assert result is not None


class TestHistoricalSyncRunD1:
    @pytest.mark.asyncio
    async def test_run_report_uses_touched_range(self):
        """D1-6：report 段用本次触及日期范围（候选 min/max）而非按 days 推算的全区间聚合。"""
        ctx = make_ctx()
        ctx.cache.get_bulk_sync_quality_scores = AsyncMock(
            return_value={
                datetime.date(2024, 6, 14): {
                    "score": 90,
                    "expected_base": 5000,
                    "issues": [],
                    "tables": {"daily_quotes": {"count": 5000}},
                }
            }
        )
        strategy = HistoricalSyncStrategy(ctx)
        result = await strategy.run(days=5)
        assert result.status == "success"
        # 候选日期为 ["20240614", "20240613"]（make_ctx 的 trade_dates 均为 str）
        assert result.touched_start == "20240613"
        assert result.touched_end == "20240614"
        # report 段调用用触及区间；quality check 段因无缓存候选 dates_to_verify 为空不调用
        call = ctx.cache.get_bulk_sync_quality_scores.await_args
        assert call is not None
        assert call.kwargs["start_date"] == "20240613"
        assert call.kwargs["end_date"] == "20240614"

    @pytest.mark.asyncio
    async def test_run_skips_report_when_all_dates_skipped(self):
        """D1-6：本次无候选（全部被断点续传跳过）时，report 段跳过聚合。"""
        ctx = make_ctx()
        ctx.cache.get_cached_dates_for_table = AsyncMock(return_value={"20240614", "20240613"})
        # quality check 段返回高分，避免已缓存日期被判低质而重新拉回候选
        ctx.cache.get_bulk_sync_quality_scores = AsyncMock(
            return_value={
                datetime.date(2024, 6, 14): {"score": 95, "expected_base": 5000, "issues": [], "tables": {}},
                datetime.date(2024, 6, 13): {"score": 95, "expected_base": 5000, "issues": [], "tables": {}},
            }
        )
        strategy = HistoricalSyncStrategy(ctx)
        result = await strategy.run(days=5)
        assert result.status == "success"
        assert result.touched_start is None
        assert result.touched_end is None
        # report 段因无候选跳过，质量分/表统计不填充（quality check 段调用不产生 report 数据）
        assert result.quality_scores == {}
        assert result.table_stats == {}


class TestHistoricalSyncDailySnapshotExtended:
    @pytest.mark.asyncio
    async def test_empty_quotes(self):
        """D03-04: df=None 属 FETCH_FAILED（非合法空），关键表不可就绪须返回 False。"""
        ctx = make_ctx()
        ctx.api.get_daily_quotes = AsyncMock(return_value=None)
        strategy = HistoricalSyncStrategy(ctx)
        result = await strategy.sync_daily_market_snapshot(datetime.date(2024, 6, 14), force=True)
        assert result is False

    @pytest.mark.asyncio
    async def test_empty_basic(self):
        """D03-04: df=None 属 FETCH_FAILED（非合法空），关键表不可就绪须返回 False。"""
        ctx = make_ctx()
        ctx.api.get_daily_basic = AsyncMock(return_value=None)
        strategy = HistoricalSyncStrategy(ctx)
        result = await strategy.sync_daily_market_snapshot(datetime.date(2024, 6, 14), force=True)
        assert result is False

    @pytest.mark.asyncio
    async def test_with_limit_list_data(self):
        ctx = make_ctx()
        ctx.api.get_limit_list = AsyncMock(
            return_value=pd.DataFrame({"ts_code": ["000001.SZ"], "trade_date": ["20240614"]})
        )
        strategy = HistoricalSyncStrategy(ctx)
        result = await strategy.sync_daily_market_snapshot(datetime.date(2024, 6, 14), force=True)
        assert result is True

    @pytest.mark.asyncio
    async def test_with_top_list_data(self):
        ctx = make_ctx()
        ctx.api.get_top_list = AsyncMock(
            return_value=pd.DataFrame({"ts_code": ["000001.SZ"], "trade_date": ["20240614"]})
        )
        strategy = HistoricalSyncStrategy(ctx)
        result = await strategy.sync_daily_market_snapshot(datetime.date(2024, 6, 14), force=True)
        assert result is True

    @pytest.mark.asyncio
    async def test_with_block_trade_data(self):
        ctx = make_ctx()
        ctx.api.get_block_trade = AsyncMock(
            return_value=pd.DataFrame({"ts_code": ["000001.SZ"], "trade_date": ["20240614"]})
        )
        strategy = HistoricalSyncStrategy(ctx)
        result = await strategy.sync_daily_market_snapshot(datetime.date(2024, 6, 14), force=True)
        assert result is True

    @pytest.mark.asyncio
    async def test_with_margin_data(self):
        ctx = make_ctx()
        ctx.api.get_margin_detail = AsyncMock(
            return_value=pd.DataFrame({"ts_code": ["000001.SZ"], "trade_date": ["20240614"]})
        )
        strategy = HistoricalSyncStrategy(ctx)
        result = await strategy.sync_daily_market_snapshot(datetime.date(2024, 6, 14), force=True)
        assert result is True

    @pytest.mark.asyncio
    async def test_with_suspend_data(self):
        ctx = make_ctx()
        ctx.api.get_suspend_d = AsyncMock(
            return_value=pd.DataFrame({"ts_code": ["000001.SZ"], "trade_date": ["20240614"]})
        )
        strategy = HistoricalSyncStrategy(ctx)
        result = await strategy.sync_daily_market_snapshot(datetime.date(2024, 6, 14), force=True)
        assert result is True

    @pytest.mark.asyncio
    async def test_with_moneyflow_hsgt_data(self):
        ctx = make_ctx()
        ctx.api.get_moneyflow_hsgt = AsyncMock(return_value=pd.DataFrame({"ggt_ss": [100], "north_money": [50]}))
        strategy = HistoricalSyncStrategy(ctx)
        result = await strategy.sync_daily_market_snapshot(datetime.date(2024, 6, 14), force=True)
        assert result is True

    @pytest.mark.asyncio
    async def test_with_index_data(self):
        ctx = make_ctx()
        ctx.api.get_index_daily = AsyncMock(
            return_value=pd.DataFrame({"ts_code": ["000001.SH"], "trade_date": ["20240614"]})
        )
        ctx.api.get_index_dailybasic = AsyncMock(
            return_value=pd.DataFrame({"ts_code": ["000001.SH"], "trade_date": ["20240614"]})
        )
        strategy = HistoricalSyncStrategy(ctx)
        result = await strategy.sync_daily_market_snapshot(datetime.date(2024, 6, 14), force=True)
        assert result is True

    @pytest.mark.asyncio
    async def test_save_if_ok_fetch_failed_in_error_map(self):
        ctx = make_ctx()
        ctx.api.get_limit_list = AsyncMock(side_effect=Exception("fetch err"))
        strategy = HistoricalSyncStrategy(ctx)
        result = await strategy.sync_daily_market_snapshot(datetime.date(2024, 6, 14), force=True)
        assert result is True

    @pytest.mark.asyncio
    async def test_save_if_ok_non_critical_save_exception(self):
        ctx = make_ctx()
        ctx.cache.quote_dao.save_limit_list = AsyncMock(side_effect=Exception("save err"))
        strategy = HistoricalSyncStrategy(ctx)
        result = await strategy.sync_daily_market_snapshot(datetime.date(2024, 6, 14), force=True)
        assert result is True

    @pytest.mark.asyncio
    async def test_save_if_ok_critical_save_exception_does_not_raise(self):
        """S8/D03-04: 单个 critical 表 save 失败不 raise（错误隔离），但须返回 False。"""
        ctx = make_ctx()
        ctx.cache.quote_dao.save_daily_quotes = AsyncMock(side_effect=Exception("critical save err"))
        strategy = HistoricalSyncStrategy(ctx)
        result = await strategy.sync_daily_market_snapshot(datetime.date(2024, 6, 14), force=True)
        assert result is False

    @pytest.mark.asyncio
    async def test_northbound_all_filtered_sample_codes(self):
        ctx = make_ctx()
        ctx.api.get_hk_hold = AsyncMock(
            return_value=pd.DataFrame(
                {
                    "ts_code": ["00700.HK", "00001.HK"],
                    "trade_date": ["20240614", "20240614"],
                }
            )
        )
        strategy = HistoricalSyncStrategy(ctx)
        result = await strategy.sync_daily_market_snapshot(datetime.date(2024, 6, 14), force=True)
        assert result is True

    @pytest.mark.asyncio
    async def test_northbound_none_with_error(self):
        ctx = make_ctx()
        ctx.api.get_hk_hold = AsyncMock(side_effect=Exception("north err"))
        strategy = HistoricalSyncStrategy(ctx)
        result = await strategy.sync_daily_market_snapshot(datetime.date(2024, 6, 14), force=True)
        assert result is True

    @pytest.mark.asyncio
    async def test_northbound_none_no_error(self):
        ctx = make_ctx()
        ctx.api.get_hk_hold = AsyncMock(return_value=None)
        strategy = HistoricalSyncStrategy(ctx)
        result = await strategy.sync_daily_market_snapshot(datetime.date(2024, 6, 14), force=True)
        assert result is True

    @pytest.mark.asyncio
    async def test_northbound_save_exception(self):
        ctx = make_ctx()
        ctx.api.get_hk_hold = AsyncMock(
            return_value=pd.DataFrame({"ts_code": ["000001.SZ"], "trade_date": ["20240614"]})
        )
        ctx.cache.quote_dao.save_northbound = AsyncMock(side_effect=Exception("save north err"))
        strategy = HistoricalSyncStrategy(ctx)
        result = await strategy.sync_daily_market_snapshot(datetime.date(2024, 6, 14), force=True)
        assert result is True

    @pytest.mark.asyncio
    async def test_safe_update_status_critical_empty(self):
        ctx = make_ctx()
        ctx.api.get_daily_quotes = AsyncMock(return_value=pd.DataFrame())
        strategy = HistoricalSyncStrategy(ctx)
        result = await strategy.sync_daily_market_snapshot(datetime.date(2024, 6, 14), force=True)
        assert result is True

    @pytest.mark.asyncio
    async def test_safe_update_status_save_failed(self):
        ctx = make_ctx()
        ctx.cache.quote_dao.save_limit_list = AsyncMock(side_effect=Exception("save fail"))
        strategy = HistoricalSyncStrategy(ctx)
        result = await strategy.sync_daily_market_snapshot(datetime.date(2024, 6, 14), force=True)
        assert result is True

    @pytest.mark.asyncio
    async def test_verify_data_integrity_mismatch(self):
        ctx = make_ctx()
        ctx.cache.quote_dao.save_daily_quotes = AsyncMock(return_value=5)
        strategy = HistoricalSyncStrategy(ctx)
        result = await strategy.sync_daily_market_snapshot(
            datetime.date(2024, 6, 14), force=True, sync_result=SyncResult()
        )
        assert result is True

    @pytest.mark.asyncio
    async def test_verify_data_integrity_strict_loss_above_threshold_marks_partial(
        self,
    ):
        """Given 关键表抓 20 行只落 18 行（丢行 10% > 5%），When 单日快照完成，
        Then 状态为 PARTIAL、daily_quotes 进入 failed_critical_tables 且 is_complete=False
        （UIR-F14-001：严格短写不得被判为当日完整成功）。"""
        ctx = make_ctx()
        # fetched=20 rows, saved=18 rows → 10% loss (> 5%) → PARTIAL
        ctx.api.get_daily_quotes = AsyncMock(
            return_value=pd.DataFrame(
                {
                    "ts_code": [f"{i:06d}.SZ" for i in range(20)],
                    "trade_date": ["20240614"] * 20,
                    "close": [10.0] * 20,
                    "pct_chg": [1.0] * 20,
                    "vol": [1000] * 20,
                    "adj_factor": [1.0] * 20,
                }
            )
        )
        ctx.cache.quote_dao.save_daily_quotes = AsyncMock(return_value=18)
        strategy = HistoricalSyncStrategy(ctx)
        sr = SyncResult()
        await strategy.sync_daily_market_snapshot(datetime.date(2024, 6, 14), force=True, sync_result=sr)
        assert sr.status == SyncStatus.PARTIAL.value
        assert sr.failed_critical_tables == ["daily_quotes"]
        assert sr.is_complete is False

    @pytest.mark.asyncio
    async def test_verify_data_integrity_strict_loss_below_threshold_stays_success(
        self,
    ):
        """strict=True with data loss < 5% must keep status as SUCCESS."""
        ctx = make_ctx()
        # fetched=100 rows, saved=96 rows → 4% loss (< 5%) → SUCCESS
        ctx.api.get_daily_quotes = AsyncMock(
            return_value=pd.DataFrame(
                {
                    "ts_code": [f"{i:06d}.SZ" for i in range(100)],
                    "trade_date": ["20240614"] * 100,
                    "close": [10.0] * 100,
                    "pct_chg": [1.0] * 100,
                    "vol": [1000] * 100,
                    "adj_factor": [1.0] * 100,
                }
            )
        )
        ctx.cache.quote_dao.save_daily_quotes = AsyncMock(return_value=96)
        strategy = HistoricalSyncStrategy(ctx)
        sr = SyncResult()
        await strategy.sync_daily_market_snapshot(datetime.date(2024, 6, 14), force=True, sync_result=sr)
        assert sr.status == SyncStatus.SUCCESS.value

    @pytest.mark.asyncio
    async def test_verify_data_integrity_strict_boundary_exactly_five_percent_stays_success(
        self,
    ):
        """Boundary case: exactly 5% loss (saved = fetched * 0.95) must stay SUCCESS.

        Uses fetched=20, saved=19 so that 20 * 0.95 == 19.0 exactly (no
        floating-point drift), verifying the strict-less-than comparison.
        """
        ctx = make_ctx()
        ctx.api.get_daily_quotes = AsyncMock(
            return_value=pd.DataFrame(
                {
                    "ts_code": [f"{i:06d}.SZ" for i in range(20)],
                    "trade_date": ["20240614"] * 20,
                    "close": [10.0] * 20,
                    "pct_chg": [1.0] * 20,
                    "vol": [1000] * 20,
                    "adj_factor": [1.0] * 20,
                }
            )
        )
        ctx.cache.quote_dao.save_daily_quotes = AsyncMock(return_value=19)
        strategy = HistoricalSyncStrategy(ctx)
        sr = SyncResult()
        await strategy.sync_daily_market_snapshot(datetime.date(2024, 6, 14), force=True, sync_result=sr)
        assert sr.status == SyncStatus.SUCCESS.value

    @pytest.mark.asyncio
    async def test_verify_data_integrity_non_strict_loss_above_threshold_stays_success(
        self,
    ):
        """strict=False (non-critical table) with data loss > 5% must stay SUCCESS.

        Backward-compatibility: non-critical tables only warn, never flag PARTIAL.
        Uses moneyflow (strict=False by default) with 10% data loss.
        """
        ctx = make_ctx()
        # daily_quotes: default make_ctx has fetched=1, saved=10 (gain, not loss) → no PARTIAL
        # moneyflow: fetched=20, saved=18 → 10% loss, but strict=False → only warn
        ctx.api.get_moneyflow = AsyncMock(
            return_value=pd.DataFrame(
                {
                    "ts_code": [f"{i:06d}.SZ" for i in range(20)],
                    "trade_date": ["20240614"] * 20,
                }
            )
        )
        ctx.cache.quote_dao.save_moneyflow = AsyncMock(return_value=18)
        strategy = HistoricalSyncStrategy(ctx)
        sr = SyncResult()
        await strategy.sync_daily_market_snapshot(datetime.date(2024, 6, 14), force=True, sync_result=sr)
        assert sr.status == SyncStatus.SUCCESS.value
        # Warning should still be recorded for the mismatch
        assert any("mf" in w for w in sr.warnings)

    @pytest.mark.asyncio
    async def test_missing_quote_columns(self):
        ctx = make_ctx()
        ctx.api.get_daily_quotes = AsyncMock(
            return_value=pd.DataFrame({"ts_code": ["000001.SZ"], "trade_date": ["20240614"], "adj_factor": [1.0]})
        )
        strategy = HistoricalSyncStrategy(ctx)
        result = await strategy.sync_daily_market_snapshot(datetime.date(2024, 6, 14), force=True)
        assert result is True

    @pytest.mark.asyncio
    async def test_missing_adj_factor_not_ready(self):
        """D03-03（R21/R22）：adj_factor 列缺失 → 本日不得报成功，须进入失败清单以待重拉。"""
        ctx = make_ctx()
        ctx.api.get_daily_quotes = AsyncMock(
            return_value=pd.DataFrame(
                {
                    "ts_code": ["000001.SZ"],
                    "trade_date": ["20240614"],
                    "close": [10.0],
                    "pct_chg": [1.0],
                    "vol": [1000],
                }
            )
        )
        strategy = HistoricalSyncStrategy(ctx)
        sr = SyncResult()
        result = await strategy.sync_daily_market_snapshot(datetime.date(2024, 6, 14), force=True, sync_result=sr)
        assert result is False
        assert sr.failed_critical_tables == ["daily_quotes"]
        # 缺失必须仍然可见（DAT-02），不能被降级为「无问题」
        assert any("adj_factor missing" in w for w in sr.warnings)
        quotes_calls = [c for c in ctx.cache.sync_dao.update_sync_status.await_args_list if c.args[0] == "daily_quotes"]
        assert quotes_calls, "daily_quotes 的 sync_status 必须被写入"
        assert quotes_calls[-1].kwargs["status"] == "fetch_failed", "不得再写 success"

    @pytest.mark.asyncio
    async def test_adj_factor_all_null_not_ready(self):
        """D03-03：adj_factor 列存在但全 NULL 同样判未就绪（存量全 NULL 日可被补拉）。"""
        ctx = make_ctx()
        ctx.api.get_daily_quotes = AsyncMock(
            return_value=pd.DataFrame(
                {
                    "ts_code": ["000001.SZ"],
                    "trade_date": ["20240614"],
                    "close": [10.0],
                    "pct_chg": [1.0],
                    "vol": [1000],
                    "adj_factor": [None],
                }
            )
        )
        strategy = HistoricalSyncStrategy(ctx)
        sr = SyncResult()
        result = await strategy.sync_daily_market_snapshot(datetime.date(2024, 6, 14), force=True, sync_result=sr)
        assert result is False
        assert sr.failed_critical_tables == ["daily_quotes"]
        assert any("adj_factor missing" in w for w in sr.warnings)

    @pytest.mark.asyncio
    async def test_adj_factor_fetch_failure_end_to_end_not_ready(self):
        """D03-03 全链路：pro.daily 返回 100 行、pro.adj_factor 抛 TimeoutError 时，

        TushareClient 标记 adj_factor_failed，同步层必须把本日判为不可就绪（返回 False、
        daily_quotes 进入 failed_critical_tables、sync_status 不写 success），从而触发
        Smart Retry 并把该日重新纳入断点续传（R21/R22）。
        """
        from data.external.tushare_client import TushareClient

        with (
            patch("data.external.tushare_client.ts") as mock_ts,
            patch("data.external.tushare_client.ConfigHandler") as mock_ch,
        ):
            mock_ts.pro_api.return_value = MagicMock()
            mock_ch.get_token.return_value = "test_token"
            mock_ch.get_tushare_timeout.return_value = 30
            mock_ch.get_request_max_retries.return_value = 3
            mock_ch.get_tushare_point_tier.return_value = "points_5000"
            client = TushareClient(token="test_token")

        daily_df = pd.DataFrame(
            {
                "ts_code": [f"{i:06d}.SZ" for i in range(100)],
                "trade_date": ["20240614"] * 100,
                "close": [10.0] * 100,
                "pct_chg": [1.0] * 100,
                "vol": [1000] * 100,
            }
        )
        calls = {"n": 0}

        async def mock_handle_api_call(func, **kwargs):
            calls["n"] += 1
            if calls["n"] == 1:
                return daily_df
            raise TimeoutError("adj_factor timeout")

        client._handle_api_call = mock_handle_api_call

        ctx = make_ctx()
        ctx.api.get_daily_quotes = client.get_daily_quotes
        ctx.cache.quote_dao.save_daily_quotes = AsyncMock(return_value=100)
        strategy = HistoricalSyncStrategy(ctx)
        sr = SyncResult()
        result = await strategy.sync_daily_market_snapshot(datetime.date(2024, 6, 14), force=True, sync_result=sr)

        assert result is False
        assert sr.failed_critical_tables == ["daily_quotes"]
        quotes_calls = [c for c in ctx.cache.sync_dao.update_sync_status.await_args_list if c.args[0] == "daily_quotes"]
        assert quotes_calls and quotes_calls[-1].kwargs["status"] == "fetch_failed"
        assert any("adj_factor missing" in w for w in sr.warnings)

    @pytest.mark.asyncio
    async def test_missing_basic_columns(self):
        ctx = make_ctx()
        ctx.api.get_daily_basic = AsyncMock(
            return_value=pd.DataFrame({"ts_code": ["000001.SZ"], "trade_date": ["20240614"]})
        )
        strategy = HistoricalSyncStrategy(ctx)
        result = await strategy.sync_daily_market_snapshot(datetime.date(2024, 6, 14), force=True)
        assert result is True

    @pytest.mark.asyncio
    async def test_fetch_indices_exception(self):
        """D05-F03：全部指数请求普通失败必须显式记 fetch_failed，不得伪装成合法空。"""
        ctx = make_ctx()
        ctx.api.get_index_daily = AsyncMock(side_effect=Exception("index err"))
        strategy = HistoricalSyncStrategy(ctx)
        sr = SyncResult()
        result = await strategy.sync_daily_market_snapshot(datetime.date(2024, 6, 14), force=True, sync_result=sr)
        assert result is True
        index_calls = [c for c in ctx.cache.sync_dao.update_sync_status.await_args_list if c.args[0] == "index_daily"]
        assert len(index_calls) == 1
        assert index_calls[0].kwargs["status"] == "fetch_failed"
        assert index_calls[0].kwargs["last_result_status"] == SYNC_RESULT_FETCH_FAILED
        assert sr.failed_optional_tables == ["index_daily"]
        recorded_tables = [c.args[0] for c in ctx.cache.sync_dao.mark_empty_days.await_args_list]
        assert "index_daily" not in recorded_tables

    @pytest.mark.asyncio
    async def test_fetch_indices_partial_failure_not_has_data(self):
        """部分失败：指数集合不完整时本次不落库，记 fetch_failed 而非 HAS_DATA。"""
        ctx = make_ctx()
        call_count = 0

        async def partial_failure(*args, **kwargs):
            nonlocal call_count
            call_count += 1
            if call_count == 1:
                return pd.DataFrame({"ts_code": ["000001.SH"], "trade_date": ["20240614"]})
            raise RuntimeError("index boom")

        ctx.api.get_index_daily = AsyncMock(side_effect=partial_failure)
        strategy = HistoricalSyncStrategy(ctx)
        sr = SyncResult()
        result = await strategy.sync_daily_market_snapshot(datetime.date(2024, 6, 14), force=True, sync_result=sr)
        assert result is True
        ctx.cache.quote_dao.save_index_daily.assert_not_awaited()
        index_calls = [c for c in ctx.cache.sync_dao.update_sync_status.await_args_list if c.args[0] == "index_daily"]
        assert len(index_calls) == 1
        assert index_calls[0].kwargs["status"] == "fetch_failed"
        assert index_calls[0].kwargs["last_result_status"] == SYNC_RESULT_FETCH_FAILED
        assert sr.failed_optional_tables == ["index_daily"]
        recorded_tables = [c.args[0] for c in ctx.cache.sync_dao.mark_empty_days.await_args_list]
        assert "index_daily" not in recorded_tables

    @pytest.mark.asyncio
    async def test_fetch_indices_all_empty_is_legal_empty(self):
        """全部请求成功且返回空载荷 → 仍按合法空登记（EMPTY + mark_empty_days）。"""
        ctx = make_ctx()  # 默认 get_index_daily 返回空 DataFrame
        strategy = HistoricalSyncStrategy(ctx)
        sr = SyncResult()
        result = await strategy.sync_daily_market_snapshot(datetime.date(2024, 6, 14), force=True, sync_result=sr)
        assert result is True
        index_calls = [c for c in ctx.cache.sync_dao.update_sync_status.await_args_list if c.args[0] == "index_daily"]
        assert len(index_calls) == 1
        assert index_calls[0].kwargs["status"] == "success"
        assert index_calls[0].kwargs["last_result_status"] == SYNC_RESULT_EMPTY
        assert sr.failed_optional_tables == []
        recorded_tables = [c.args[0] for c in ctx.cache.sync_dao.mark_empty_days.await_args_list]
        assert "index_daily" in recorded_tables

    @pytest.mark.asyncio
    async def test_fetch_indices_engine_disposed_propagates(self):
        """EngineDisposedError（R5）不得被普通失败分类吞没，必须向上传播。"""
        ctx = make_ctx()
        ctx.api.get_index_daily = AsyncMock(side_effect=EngineDisposedError("engine disposed"))
        strategy = HistoricalSyncStrategy(ctx)
        with pytest.raises(EngineDisposedError):
            await strategy.sync_daily_market_snapshot(datetime.date(2024, 6, 14), force=True)

    @pytest.mark.asyncio
    async def test_fetch_indices_cancelled_error_propagates(self):
        """R2：指数请求取消必须向上传播，不得被异常收集逻辑吞没。"""
        ctx = make_ctx()
        ctx.api.get_index_daily = AsyncMock(side_effect=asyncio.CancelledError)
        strategy = HistoricalSyncStrategy(ctx)
        with pytest.raises(asyncio.CancelledError):
            await strategy.sync_daily_market_snapshot(datetime.date(2024, 6, 14), force=True)

    @pytest.mark.asyncio
    async def test_fetch_indices_system_failure_propagates(self):
        """系统级异常（severity == system）必须传播，不得降级为可选表失败。"""
        ctx = make_ctx()
        exc = MemoryError("simulated oom")
        ctx.api.get_index_daily = AsyncMock(side_effect=exc)
        strategy = HistoricalSyncStrategy(ctx)
        with pytest.raises(MemoryError) as exc_info:
            await strategy.sync_daily_market_snapshot(datetime.date(2024, 6, 14), force=True)
        assert exc_info.value is exc
        ctx.cache.quote_dao.save_index_daily.assert_not_awaited()
        index_status_calls = [
            c for c in ctx.cache.sync_dao.update_sync_status.await_args_list if c.args[0] == "index_daily"
        ]
        assert index_status_calls == []

    @pytest.mark.asyncio
    async def test_fetch_indices_no_valid(self):
        ctx = make_ctx()
        ctx.api.get_index_daily = AsyncMock(return_value=None)
        strategy = HistoricalSyncStrategy(ctx)
        result = await strategy.sync_daily_market_snapshot(datetime.date(2024, 6, 14), force=True)
        assert result is True


class TestDailySnapshotCompleteness:
    """D1-2: sync_daily_market_snapshot 填充完整性维度。"""

    @pytest.mark.asyncio
    async def test_single_critical_table_failure_fills_failed_critical(self):
        """D03-04: quotes 失败（single critical）→ failed_critical_tables=["daily_quotes"]，
        is_complete False，且返回 False 令调用方进入 failed_dates/重试与降级（不伪装成功）。"""
        ctx = make_ctx()
        ctx.api.get_daily_quotes = AsyncMock(side_effect=RuntimeError("quotes fetch failed"))
        ctx.api.get_index_daily = AsyncMock(
            return_value=pd.DataFrame({"ts_code": ["000001.SH"], "trade_date": ["20240614"]})
        )
        strategy = HistoricalSyncStrategy(ctx)
        sr = SyncResult()
        result = await strategy.sync_daily_market_snapshot(datetime.date(2024, 6, 14), force=True, sync_result=sr)
        assert result is False  # 单关键表失败不 raise（S8 错误隔离）
        assert sr.failed_critical_tables == ["daily_quotes"]
        assert sr.is_complete is False

    @pytest.mark.asyncio
    async def test_critical_fetch_failure_degrades_batch_to_partial(self):
        """D03-04: quotes 连续失败而 basic 成功 → 该日进入 failed_dates（重试后仍失败），
        批终态为 partial 而非 success（R21：不得伪装初始化成功）。"""
        ctx = make_ctx()
        ctx.api.get_daily_quotes = AsyncMock(side_effect=RuntimeError("quotes fetch failed"))
        strategy = HistoricalSyncStrategy(ctx)
        result = SyncResult()
        with (
            patch("utils.config_handler.ConfigHandler.get_sync_retry_count", return_value=0),
            patch("data.sync.historical.asyncio.sleep", new_callable=AsyncMock),
            patch("data.sync.historical.asyncio.wait_for", side_effect=_timeout_without_wait),
        ):
            await strategy._run_historical_sync(5, None, result)
        assert result.status == SyncStatus.PARTIAL.value
        assert result.is_complete is False
        assert "daily_quotes" in result.failed_critical_tables
        assert any("dates failed after retries" in e for e in result.errors)

    @pytest.mark.asyncio
    async def test_critical_not_ready_without_failed_dates_degrades_to_partial(self):
        """D03-04: 关键表 EMPTY/权限不可用等未就绪不触发熔断（failed_dates 为空），
        批终态仍须由 failed_critical_tables 兜底降级为 partial（R21）。"""
        ctx = make_ctx()
        strategy = HistoricalSyncStrategy(ctx)

        async def not_ready_day(trade_date=None, force=False, sync_result=None, **kwargs):
            if sync_result is not None and "daily_quotes" not in sync_result.failed_critical_tables:
                sync_result.failed_critical_tables.append("daily_quotes")
            return True

        strategy.sync_daily_market_snapshot = AsyncMock(side_effect=not_ready_day)
        result = SyncResult()
        with (
            patch("utils.config_handler.ConfigHandler.get_sync_retry_count", return_value=0),
            patch("data.sync.historical.asyncio.sleep", new_callable=AsyncMock),
        ):
            await strategy._run_historical_sync(5, None, result)
        assert result.status == SyncStatus.PARTIAL.value
        assert result.is_complete is False
        assert any("critical tables not ready" in w for w in result.warnings)

    @pytest.mark.asyncio
    async def test_optional_table_failure_only_fills_optional(self):
        """非关键表（limit）失败 → 仅 failed_optional_tables 更新，is_complete 仍 True。"""
        ctx = make_ctx()
        ctx.api.get_limit_list = AsyncMock(side_effect=RuntimeError("limit fetch failed"))
        ctx.api.get_index_daily = AsyncMock(
            return_value=pd.DataFrame({"ts_code": ["000001.SH"], "trade_date": ["20240614"]})
        )
        strategy = HistoricalSyncStrategy(ctx)
        sr = SyncResult()
        result = await strategy.sync_daily_market_snapshot(datetime.date(2024, 6, 14), force=True, sync_result=sr)
        assert result is True
        assert sr.failed_optional_tables == ["limit_list"]
        assert sr.failed_critical_tables == []
        assert sr.is_complete is True

    @pytest.mark.asyncio
    async def test_all_success_fills_not_self_when_none(self):
        """全部成功 → 两字段为空，is_complete True；且不传 sync_result 时无副作用。"""
        ctx = make_ctx()
        ctx.api.get_index_daily = AsyncMock(
            return_value=pd.DataFrame({"ts_code": ["000001.SH"], "trade_date": ["20240614"]})
        )
        strategy = HistoricalSyncStrategy(ctx)
        sr = SyncResult()
        result = await strategy.sync_daily_market_snapshot(datetime.date(2024, 6, 14), force=True, sync_result=sr)
        assert result is True
        assert sr.failed_critical_tables == []
        assert sr.failed_optional_tables == []
        assert sr.is_complete is True
        # 不传 sync_result（standalone）不抛错
        result2 = await strategy.sync_daily_market_snapshot(datetime.date(2024, 6, 14), force=True)
        assert result2 is True

    @pytest.mark.asyncio
    async def test_rows_written_accumulated_from_saved(self):
        """D1-4: rows_written 累加各表实际落库行数（默认 make_ctx 下 quotes+basic 各 10，其余为空=0）。"""
        ctx = make_ctx()
        strategy = HistoricalSyncStrategy(ctx)
        sr = SyncResult()
        result = await strategy.sync_daily_market_snapshot(datetime.date(2024, 6, 14), force=True, sync_result=sr)
        assert result is True
        assert sr.rows_written == 20  # quotes(10) + basic(10)
        assert sr.days_processed == 0  # 天数由调用方（_run_historical_sync）递增，单日快照不私有递增

    @pytest.mark.asyncio
    async def test_rows_written_excludes_failed_save(self):
        """D1-4: save 失败（saved=None）的表不计入 rows_written，仅 quotes+basic 计数。"""
        ctx = make_ctx()
        ctx.api.get_limit_list = AsyncMock(
            return_value=pd.DataFrame({"ts_code": ["000001.SZ"], "trade_date": ["20240614"]})
        )
        ctx.cache.quote_dao.save_limit_list = AsyncMock(side_effect=RuntimeError("limit save failed"))
        strategy = HistoricalSyncStrategy(ctx)
        sr = SyncResult()
        result = await strategy.sync_daily_market_snapshot(datetime.date(2024, 6, 14), force=True, sync_result=sr)
        assert result is True
        assert sr.rows_written == 20  # limit save 失败不计入
        assert "limit_list" in sr.failed_optional_tables

    @pytest.mark.asyncio
    async def test_critical_empty_marks_not_ready(self):
        """UIR-F14-001 Given 关键表 quotes 返回空（每交易日必有数据），When 单日快照完成，
        Then daily_quotes 进入 failed_critical_tables 且 is_complete=False（EMPTY 不得伪装完整）。"""
        ctx = make_ctx()
        ctx.api.get_daily_quotes = AsyncMock(return_value=pd.DataFrame())
        strategy = HistoricalSyncStrategy(ctx)
        sr = SyncResult()
        result = await strategy.sync_daily_market_snapshot(datetime.date(2024, 6, 14), force=True, sync_result=sr)
        assert result is True  # 单关键表不可就绪不 raise（S8 错误隔离）
        assert sr.failed_critical_tables == ["daily_quotes"]
        assert sr.is_complete is False

    @pytest.mark.asyncio
    async def test_critical_permission_denied_marks_not_ready(self):
        """UIR-F14-001 Given 关键表 quotes 因权限被拒（SKIPPED_PERMISSION），When 单日快照完成，
        Then daily_quotes 进入 failed_critical_tables 且 is_complete=False（无权限≠合法空）。"""
        from data.external.tushare_client import TushareAPIPermissionError

        ctx = make_ctx()
        ctx.api.get_daily_quotes = AsyncMock(side_effect=TushareAPIPermissionError("daily_quotes", "no permission"))
        strategy = HistoricalSyncStrategy(ctx)
        sr = SyncResult()
        result = await strategy.sync_daily_market_snapshot(datetime.date(2024, 6, 14), force=True, sync_result=sr)
        assert result is True
        assert sr.failed_critical_tables == ["daily_quotes"]
        assert sr.is_complete is False

    @pytest.mark.asyncio
    async def test_optional_sparse_empty_does_not_affect_completeness(self):
        """UIR-F14-001 Given 可选稀疏表（limit/suspend/moneyflow 等）合法空日、关键表完整，
        When 单日快照完成，Then 可选表不进入失败清单且 is_complete=True（合法空≠不完整）。"""
        ctx = make_ctx()
        strategy = HistoricalSyncStrategy(ctx)
        sr = SyncResult()
        result = await strategy.sync_daily_market_snapshot(datetime.date(2024, 6, 14), force=True, sync_result=sr)
        assert result is True
        assert sr.failed_optional_tables == []
        assert sr.failed_critical_tables == []
        assert sr.is_complete is True


class TestHistoricalSyncConstants:
    def test_synced_tables(self):
        assert "daily_quotes" in HistoricalSyncStrategy.SYNCED_TABLES
        assert "daily_indicators" in HistoricalSyncStrategy.SYNCED_TABLES
        assert len(HistoricalSyncStrategy.SYNCED_TABLES) >= 10

    def test_core_resume_tables(self):
        assert "daily_quotes" in HistoricalSyncStrategy.CORE_RESUME_TABLES
        assert "daily_indicators" in HistoricalSyncStrategy.CORE_RESUME_TABLES
        assert set(HistoricalSyncStrategy.CORE_RESUME_TABLES) == set(HistoricalSyncStrategy.SYNCED_TABLES)

    def test_synced_tables_includes_top_inst(self):
        """Phase 2E：top_inst 加入 SYNCED_TABLES。"""
        assert "top_inst" in HistoricalSyncStrategy.SYNCED_TABLES

    def test_synced_tables_includes_stk_limit(self):
        """Phase 2G：stk_limit 加入 SYNCED_TABLES。"""
        assert "stk_limit" in HistoricalSyncStrategy.SYNCED_TABLES


class TestHistoricalSyncTopInst:
    """Phase 2E：top_inst 同步分支测试。"""

    @pytest.mark.asyncio
    async def test_sync_daily_market_snapshot_includes_top_inst(self):
        """sync_daily_market_snapshot 应调用 get_top_inst + save_top_inst，并更新 sync_status。"""
        ctx = make_ctx()
        ctx.api.get_top_inst = AsyncMock(
            return_value=pd.DataFrame(
                {
                    "ts_code": ["000001.SZ"],
                    "trade_date": ["20240614"],
                    "name": ["平安银行"],
                    "close": [10.0],
                    "pct_change": [1.0],
                    "amount": [1000000.0],
                    "net_amount": [500000.0],
                    "buy_amount": [800000.0],
                    "buy_value": [8000000.0],
                    "sell_amount": [300000.0],
                    "sell_value": [3000000.0],
                }
            )
        )
        ctx.cache.save_top_inst = AsyncMock(return_value=1)
        strategy = HistoricalSyncStrategy(ctx)

        result = await strategy.sync_daily_market_snapshot(datetime.date(2024, 6, 14), force=True)

        assert result is True
        ctx.api.get_top_inst.assert_awaited_once_with(trade_date=datetime.date(2024, 6, 14))
        ctx.cache.save_top_inst.assert_awaited_once()
        # sync_status 表名应为 "top_inst"
        update_calls = ctx.cache.sync_dao.update_sync_status.await_args_list
        table_names = [call.args[0] for call in update_calls]
        assert "top_inst" in table_names

    @pytest.mark.asyncio
    async def test_sync_daily_market_snapshot_top_inst_permission_denied(self):
        """top_inst 权限不足时应标记 skipped_permission，不阻断同步。"""
        from data.external.tushare_client import TushareAPIPermissionError

        ctx = make_ctx()
        ctx.api.get_top_inst = AsyncMock(side_effect=TushareAPIPermissionError("top_inst", "no permission"))
        strategy = HistoricalSyncStrategy(ctx)

        result = await strategy.sync_daily_market_snapshot(datetime.date(2024, 6, 14), force=True)

        assert result is True
        ctx.cache.save_top_inst.assert_not_awaited()


class TestHistoricalSyncStkLimit:
    """Phase 2G：stk_limit 同步分支测试（仅数据层，不注入 AI）。"""

    @pytest.mark.asyncio
    async def test_sync_daily_market_snapshot_includes_stk_limit(self):
        """sync_daily_market_snapshot 应调用 get_stk_limit + save_stk_limit，并更新 sync_status。"""
        ctx = make_ctx()
        ctx.api.get_stk_limit = AsyncMock(
            return_value=pd.DataFrame(
                {
                    "ts_code": ["000001.SZ"],
                    "trade_date": ["20240614"],
                    "pre_close": [9.5],
                    "up_limit": [10.45],
                    "down_limit": [8.55],
                    "limit": ["U"],
                }
            )
        )
        ctx.cache.save_stk_limit = AsyncMock(return_value=1)
        strategy = HistoricalSyncStrategy(ctx)

        result = await strategy.sync_daily_market_snapshot(datetime.date(2024, 6, 14), force=True)

        assert result is True
        ctx.api.get_stk_limit.assert_awaited_once_with(trade_date=datetime.date(2024, 6, 14))
        ctx.cache.save_stk_limit.assert_awaited_once()
        # sync_status 表名应为 "stk_limit"
        update_calls = ctx.cache.sync_dao.update_sync_status.await_args_list
        table_names = [call.args[0] for call in update_calls]
        assert "stk_limit" in table_names

    @pytest.mark.asyncio
    async def test_sync_daily_market_snapshot_stk_limit_permission_denied(self):
        """stk_limit 权限不足时应标记 skipped_permission，不阻断同步。"""
        from data.external.tushare_client import TushareAPIPermissionError

        ctx = make_ctx()
        ctx.api.get_stk_limit = AsyncMock(side_effect=TushareAPIPermissionError("stk_limit", "no permission"))
        strategy = HistoricalSyncStrategy(ctx)

        result = await strategy.sync_daily_market_snapshot(datetime.date(2024, 6, 14), force=True)

        assert result is True
        ctx.cache.save_stk_limit.assert_not_awaited()


class TestResultUpdatedAccumulation:
    """S14: 验证 result.skipped 正确累计跳过数量，result.updated 不被错误填充。"""

    @pytest.mark.asyncio
    async def test_skipped_dates_accumulate_to_skipped_field(self):
        """已缓存且高质量达标的日期应累计到 result.skipped，而非 result.updated。"""
        ctx = make_ctx()
        # 两个交易日都已缓存
        ctx.cache.get_cached_dates_for_table = AsyncMock(return_value={"20240614", "20240613"})
        # 两个日期质量分数均达标（>= 80）
        ctx.cache.get_bulk_sync_quality_scores = AsyncMock(
            return_value={
                datetime.date(2024, 6, 14): {"score": 90, "expected_base": 5000, "issues": []},
                datetime.date(2024, 6, 13): {"score": 90, "expected_base": 5000, "issues": []},
            }
        )
        strategy = HistoricalSyncStrategy(ctx)
        result = await strategy.run(days=5)
        # 两个日期都被跳过 → result.skipped == 2
        assert result.skipped == 2
        # result.updated 不应被跳过数污染（S14 修复前为 result.updated == 2）
        assert result.updated == 0
        # 没有新同步 → result.days_processed == 0
        assert result.days_processed == 0

    @pytest.mark.asyncio
    async def test_low_quality_dates_not_counted_as_skipped(self):
        """低质量日期不累计为 skipped，会进入重新同步流程（added 或 failed）。"""
        ctx = make_ctx()
        ctx.cache.get_cached_dates_for_table = AsyncMock(return_value={"20240614", "20240613"})
        # 20240614 低质量（< 80），20240613 高质量
        ctx.cache.get_bulk_sync_quality_scores = AsyncMock(
            return_value={
                datetime.date(2024, 6, 14): {"score": 50, "expected_base": 5000, "issues": ["low count"]},
                datetime.date(2024, 6, 13): {"score": 90, "expected_base": 5000, "issues": []},
            }
        )
        strategy = HistoricalSyncStrategy(ctx)
        result = await strategy.run(days=5)
        # 仅 20240613 被跳过 → result.skipped == 1
        assert result.skipped == 1
        # result.updated 不应被污染
        assert result.updated == 0

    @pytest.mark.asyncio
    async def test_skip_dates_report_progress_sync_skip_cached(self):
        """D1-8: 全部日期已缓存且高质量时，逐日上报 sync_skip_cached 而非静默跳过。

        分母应为过滤前的交易日总数（original_count），让增量同步进度可见推进。
        """
        ctx = make_ctx()
        # 两个交易日都已缓存且高质量 → 全部被跳过，无批次处理
        ctx.cache.get_cached_dates_for_table = AsyncMock(return_value={"20240614", "20240613"})
        ctx.cache.get_bulk_sync_quality_scores = AsyncMock(
            return_value={
                datetime.date(2024, 6, 14): {"score": 90, "expected_base": 5000, "issues": []},
                datetime.date(2024, 6, 13): {"score": 90, "expected_base": 5000, "issues": []},
            }
        )
        strategy = HistoricalSyncStrategy(ctx)

        calls: list[tuple[int, int, Message]] = []

        def progress_callback(current, total, msg):
            calls.append((current, total, msg))

        result = await strategy.run(days=5, progress_callback=progress_callback)
        assert result.skipped == 2
        # 跳过回调以"跳过已缓存"消息推进，日期参数取自被跳过日期
        skip_msg_dates = {
            msg.params.get("date") for _, _, msg in calls if isinstance(msg, Message) and msg.key == "sync_skip_cached"
        }
        assert skip_msg_dates == {"20240614", "20240613"}
        # 分母恒为过滤前交易日总数 2，任意 current 不超 total
        assert calls
        for current, total, _ in calls:
            assert current <= total
            assert total == 2

    @pytest.mark.asyncio
    async def test_skip_progress_monotonic_with_batch_processing(self):
        """D1-8: 跳过段 + 批次处理段共享同一分母，进度单调递增且最终封顶 100%。"""
        ctx = make_ctx()
        # 仅 20240614 已缓存且高质量（被跳过）；20240613 未缓存需实际处理
        ctx.cache.get_cached_dates_for_table = AsyncMock(return_value={"20240614"})
        ctx.cache.get_bulk_sync_quality_scores = AsyncMock(
            return_value={
                datetime.date(2024, 6, 14): {"score": 90, "expected_base": 5000, "issues": []},
            }
        )
        strategy = HistoricalSyncStrategy(ctx)

        calls: list[tuple[int, int, Message]] = []

        def progress_callback(current, total, msg):
            calls.append((current, total, msg))

        result = await strategy.run(days=5, progress_callback=progress_callback)
        assert result.skipped == 1
        # D1-4 语义：历史同步处理天数累加至 days_processed（added 为条数语义，此处应为 0）
        assert result.days_processed == 1
        assert calls
        # 跳过段 current=1/total=2 → 批次成功段 current=2/total=2，单调不减且不超限
        ratios = [current / total for current, total, _ in calls if total]
        assert ratios == sorted(ratios)
        for current, total, _ in calls:
            assert current <= total
        assert calls[-1][0] == calls[-1][1] == 2
        # 批次成功段仍上报 progress_sync_market
        assert any(isinstance(msg, Message) and msg.key == "progress_sync_market" for _, _, msg in calls)


class TestHistoricalSyncRunDeepBranches:
    @pytest.mark.asyncio
    async def test_trade_calendar_exception(self):
        ctx = make_ctx()
        ctx.processor.trade_calendar.get_trade_dates = AsyncMock(side_effect=Exception("cal error"))
        strategy = HistoricalSyncStrategy(ctx)
        result = SyncResult()
        await strategy._run_historical_sync(5, None, result)
        assert result.status == "failed"

    @pytest.mark.asyncio
    async def test_sync_integrity_config_exception(self):
        ctx = make_ctx()
        with patch(
            "utils.config_handler.ConfigHandler.get_sync_integrity_config",
            side_effect=Exception("cfg err"),
        ):
            strategy = HistoricalSyncStrategy(ctx)
            result = SyncResult()
            await strategy._run_historical_sync(5, None, result)
            assert result is not None

    @pytest.mark.asyncio
    async def test_cached_dates_intersection(self):
        ctx = make_ctx()
        ctx.cache.get_cached_dates_for_table = AsyncMock(return_value={"20240614", "20240613"})
        ctx.cache.get_bulk_sync_quality_scores = AsyncMock(
            return_value={
                datetime.date(2024, 6, 14): {
                    "score": 90,
                    "expected_base": 5000,
                    "issues": [],
                },
                datetime.date(2024, 6, 13): {
                    "score": 90,
                    "expected_base": 5000,
                    "issues": [],
                },
            }
        )
        strategy = HistoricalSyncStrategy(ctx)
        result = SyncResult()
        await strategy._run_historical_sync(5, None, result)
        assert result is not None

    @pytest.mark.asyncio
    async def test_quality_check_exception(self):
        ctx = make_ctx()
        ctx.cache.get_cached_dates_for_table = AsyncMock(return_value={"20240614"})

        async def side_effect(**kwargs):
            raise Exception("quality check error")

        ctx.cache.get_bulk_sync_quality_scores = AsyncMock(side_effect=side_effect)
        strategy = HistoricalSyncStrategy(ctx)
        result = SyncResult()
        await strategy._run_historical_sync(5, None, result)
        assert result is not None

    @pytest.mark.asyncio
    async def test_cache_check_exception(self):
        ctx = make_ctx()
        ctx.cache.get_cached_dates_for_table = AsyncMock(side_effect=Exception("cache error"))
        strategy = HistoricalSyncStrategy(ctx)
        result = SyncResult()
        await strategy._run_historical_sync(5, None, result)
        assert result is not None

    @pytest.mark.asyncio
    async def test_progress_callback(self):
        ctx = make_ctx()
        callback = MagicMock()
        strategy = HistoricalSyncStrategy(ctx)
        result = SyncResult()
        await strategy._run_historical_sync(5, callback, result)
        assert result is not None

    @pytest.mark.asyncio
    async def test_circuit_breaker(self):
        ctx = make_ctx()
        ctx.api.get_daily_quotes = AsyncMock(side_effect=Exception("API fail"))
        ctx.api.get_daily_basic = AsyncMock(side_effect=Exception("API fail"))
        strategy = HistoricalSyncStrategy(ctx)
        result = SyncResult()
        # 批次退避（wait_for）与智能重试间隔（sleep 2s）在单测中跳过，避免白等约 4s。
        with (
            patch("data.sync.historical.asyncio.wait_for", side_effect=_timeout_without_wait),
            patch("data.sync.historical.asyncio.sleep", new_callable=AsyncMock),
            patch(
                "utils.config_handler.ConfigHandler.get_sync_max_concurrent_heavy",
                return_value=1,
            ),
        ):
            await strategy._run_historical_sync(5, None, result)
        assert result.status in ("failed", "partial")
        assert len(result.errors) > 0

    @pytest.mark.asyncio
    async def test_cancelled_batch_not_downgraded_to_partial(self):
        """UIR-F14-001 Given 单日同步因取消/停机中止（返回 False 且 status=cancelled），
        When 批处理收集到 failed_dates，Then 整体状态保持 cancelled 而非降级为 partial，
        is_complete=False（否则关键表已成功的半途中止会被误判为完整）。"""
        ctx = make_ctx()
        strategy = HistoricalSyncStrategy(ctx)

        async def aborted_day(trade_date=None, force=False, sync_result=None, **kwargs):
            if sync_result is not None:
                sync_result.status = SyncStatus.CANCELLED.value
            return False

        strategy.sync_daily_market_snapshot = AsyncMock(side_effect=aborted_day)
        result = SyncResult()
        with (
            patch("utils.config_handler.ConfigHandler.get_sync_retry_count", return_value=0),
            patch("data.sync.historical.asyncio.sleep", new_callable=AsyncMock),
        ):
            await strategy._run_historical_sync(1, None, result)
        assert result.status == SyncStatus.CANCELLED.value
        assert result.is_complete is False

    @pytest.mark.asyncio
    async def test_smart_retry(self):
        ctx = make_ctx()
        call_count = 0

        async def failing_then_success(trade_date=None):
            nonlocal call_count
            call_count += 1
            if call_count <= 2:
                raise Exception("transient fail")
            return pd.DataFrame(
                {
                    "ts_code": ["000001.SZ"],
                    "trade_date": ["20240614"],
                    "close": [10.0],
                    "pct_chg": [1.0],
                    "vol": [1000],
                    "adj_factor": [1.0],
                }
            )

        ctx.api.get_daily_quotes = AsyncMock(side_effect=failing_then_success)
        strategy = HistoricalSyncStrategy(ctx)
        result = SyncResult()
        with (
            patch(
                "utils.config_handler.ConfigHandler.get_sync_max_concurrent_heavy",
                return_value=1,
            ),
            patch(
                "utils.config_handler.ConfigHandler.get_sync_retry_count",
                return_value=1,
            ),
        ):
            await strategy._run_historical_sync(5, None, result)
        assert result is not None

    @pytest.mark.asyncio
    async def test_retry_progress_callback_and_breaker_record(self):
        """SYNC-05：重试路径复用主批次同一套进度计数与熔断窗口。
        主循环首日失败（窗口 size=3 未满不熔断），重试成功后 progress_callback 推进、
        failure_window.record(ok=True)，不再让进度条在重试阶段停滞。
        """
        ctx = make_ctx()
        calls = {"n": 0}

        async def transient_then_success(trade_date=None):
            calls["n"] += 1
            if calls["n"] <= 2:
                raise Exception("transient fail")
            return pd.DataFrame(
                {
                    "ts_code": ["000001.SZ"],
                    "trade_date": ["20240614"],
                    "close": [10.0],
                    "pct_chg": [1.0],
                    "vol": [1000],
                    "adj_factor": [1.0],
                }
            )

        # 主路径与重试路径共用同一 fetch 计数：前两次调用失败（触发首日进 failed_dates），
        # 之后全部成功（重试恢复），保证 snapshot 的整体成败由真实 main/retry 逻辑决定。
        ctx.api.get_daily_quotes = AsyncMock(side_effect=transient_then_success)
        ctx.api.get_daily_basic = AsyncMock(side_effect=transient_then_success)

        strategy = HistoricalSyncStrategy(ctx)
        result = SyncResult()
        progress_values: list[int] = []

        def cb(done: int, _total: int, _msg) -> None:
            progress_values.append(done)

        with (
            patch("data.sync.historical.asyncio.wait_for", side_effect=_timeout_without_wait),
            patch("data.sync.historical.asyncio.sleep", new_callable=AsyncMock),
            patch(
                "utils.config_handler.ConfigHandler.get_sync_max_concurrent_heavy",
                return_value=1,
            ),
            patch(
                "utils.config_handler.ConfigHandler.get_sync_retry_count",
                return_value=2,
            ),
        ):
            await strategy._run_historical_sync(2, cb, result)

        # 进度条最终推进到全部交易日（重试成功的日期也被计入，而非停驻在主循环失败数）
        assert progress_values, "重试成功应推进进度回调"
        assert progress_values[-1] == 2, f"进度应推进到总交易日数，got {progress_values}"
        assert result.days_processed == 2

    @pytest.mark.asyncio
    async def test_retry_circuit_breaker_aborts_retry(self):
        """SYNC-05：重试阶段持续失败计入熔断窗口并中止后续重试。
        主循环 2 天全失败（窗口 size=3 未满不会先熔断）；重试第 1 天再失败即填满窗口并触发熔断，
        重试提前中止而不会把 MAX_RETRIES 轮全部跑完，避免 API 完全不可用时无谓消耗配额。
        """
        ctx = make_ctx()
        ctx.api.get_daily_quotes = AsyncMock(side_effect=Exception("API down"))
        ctx.api.get_daily_basic = AsyncMock(side_effect=Exception("API down"))
        strategy = HistoricalSyncStrategy(ctx)
        result = SyncResult()
        with (
            patch("data.sync.historical.asyncio.wait_for", side_effect=_timeout_without_wait),
            patch("data.sync.historical.asyncio.sleep", new_callable=AsyncMock),
            patch(
                "utils.config_handler.ConfigHandler.get_sync_max_concurrent_heavy",
                return_value=1,
            ),
            patch(
                "utils.config_handler.ConfigHandler.get_sync_retry_count",
                return_value=5,
            ),
        ):
            await strategy._run_historical_sync(2, None, result)

        # 熔断消息必须进入 result.errors（重试阶段触发的熔断，区别于主批次熔断消息）
        assert any("Circuit breaker triggered during retry" in e for e in result.errors), result.errors
        # 主循环 2 天各 fetch 1 次 + 重试本轮并发 2 个 task 各 fetch 1 次 = 4 次；
        # 若熔断未生效会跑满 MAX_RETRIES(5) 轮，远超此值（2 + 5×2 = 12）。
        # 同一轮内后一个 task 查到窗口未满即早于前一个 task 的 record，故允许本轮 2 次。
        assert ctx.api.get_daily_quotes.call_count <= 4

    @pytest.mark.asyncio
    async def test_partial_status_after_failed_dates(self):
        ctx = make_ctx()
        ctx.api.get_daily_quotes = AsyncMock(side_effect=Exception("fail"))
        ctx.api.get_daily_basic = AsyncMock(side_effect=Exception("fail"))
        strategy = HistoricalSyncStrategy(ctx)
        result = SyncResult()
        with (
            patch(
                "utils.config_handler.ConfigHandler.get_sync_max_concurrent_heavy",
                return_value=1,
            ),
            patch(
                "utils.config_handler.ConfigHandler.get_sync_retry_count",
                return_value=0,
            ),
        ):
            await strategy._run_historical_sync(5, None, result)
        assert result.status in ("failed", "partial")

    @pytest.mark.asyncio
    async def test_shutdown_event_stops_batch(self):
        ctx = make_ctx()
        strategy = HistoricalSyncStrategy(ctx)
        strategy._shutdown_event.set()
        result = SyncResult()
        await strategy._run_historical_sync(5, None, result)
        assert result is not None


class TestHistoricalSyncBatchSystemFailurePropagation:
    """UIR-F14-005: 主批次与重试批次都必须回检 gather 返回值，系统级异常一律传播。

    旧实现仅回检主批次 `batch_results`，重试批次 `r_tasks` 的 gather 返回值被丢弃：
    retry_one 内 `severity == "system"` 与 EngineDisposedError 的 re-raise 被 collect 后
    静默吞没，系统级失败既不改变终态、也不阻止重试阶段水位 flush，最终仍返回 success。
    """

    @staticmethod
    def _strategy_with_snapshot_failure(exc, *, fail_main_batch: bool):
        ctx = make_ctx()
        ctx.processor.trade_calendar.get_trade_dates = AsyncMock(return_value=["20240614"])
        strategy = HistoricalSyncStrategy(ctx)
        calls = {"n": 0}
        captured: dict[str, SyncResult] = {}

        # D03-07：单日同步改用独立临时 SyncResult，批结果不再透传给 snapshot，
        # 故经 _run_historical_sync 入参捕获聚合结果（R5 断言的对象仍是批终态）。
        original_run = strategy._run_historical_sync

        async def run_wrapper(days, progress_callback, result):
            captured["result"] = result
            return await original_run(days, progress_callback, result)

        strategy._run_historical_sync = run_wrapper

        async def snapshot(trade_date=None, force=False, sync_result=None, **kwargs):
            calls["n"] += 1
            if fail_main_batch:
                raise exc
            if calls["n"] == 1:
                # 主批次可恢复失败 → 该日进入 failed_dates，触发后续重试批次
                return False
            raise exc

        strategy.sync_daily_market_snapshot = AsyncMock(side_effect=snapshot)
        return strategy, calls, captured

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "exc",
        [MemoryError("simulated oom"), EngineDisposedError("engine disposed")],
        ids=["memory_error", "engine_disposed"],
    )
    async def test_main_batch_system_failure_propagates(self, exc):
        strategy, calls, _captured = self._strategy_with_snapshot_failure(exc, fail_main_batch=True)
        with (
            patch("utils.config_handler.ConfigHandler.get_sync_max_concurrent_heavy", return_value=1),
            patch("utils.config_handler.ConfigHandler.get_sync_retry_count", return_value=0),
            patch("data.sync.historical.asyncio.sleep", new_callable=AsyncMock),
        ):
            with pytest.raises(type(exc)) as exc_info:
                await strategy._run_impl(days=1)
        assert exc_info.value is exc
        # 系统级失败必须中断主批次，而不是被 gather 吞成普通返回值
        assert calls["n"] == 1

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "exc",
        [MemoryError("simulated oom"), EngineDisposedError("engine disposed")],
        ids=["memory_error", "engine_disposed"],
    )
    async def test_retry_batch_system_failure_propagates(self, exc):
        strategy, calls, captured = self._strategy_with_snapshot_failure(exc, fail_main_batch=False)
        with (
            patch("utils.config_handler.ConfigHandler.get_sync_max_concurrent_heavy", return_value=1),
            patch("utils.config_handler.ConfigHandler.get_sync_retry_count", return_value=2),
            patch("data.sync.historical.asyncio.sleep", new_callable=AsyncMock),
        ):
            # 修复前：重试批次异常被静默丢弃 → 返回 SyncResult(status="success")
            with pytest.raises(type(exc)) as exc_info:
                await strategy._run_impl(days=1)
        # 传播的必须是子任务抛出的原始异常，而非无关错误
        assert exc_info.value is exc
        # 主批次失败 1 次 + 重试批次抛出 1 次，未进入第二轮重试
        assert calls["n"] == 2
        # EngineDisposedError 由 _run_impl 既有分支置 FAILED 后重抛（R5）；
        # MemoryError 由 _run_impl 的 system 分支重抛，不返回 success，
        # TaskManager 捕获后置任务终态 FAILED。
        if isinstance(exc, EngineDisposedError):
            assert captured["result"].status == SyncStatus.FAILED.value


class TestHistoricalSyncRunEngineDisposedError:
    """R5 举一反三 fix: EngineDisposedError 必须 raise 让调用方感知，不可 swallow"""

    @pytest.mark.asyncio
    async def test_run_reraises_engine_disposed(self):
        ctx = MagicMock()
        ctx.cache = MagicMock()
        ctx.cache.engine = MagicMock()
        strategy = HistoricalSyncStrategy(ctx)

        async def mock_run_hist(days, progress_callback, result):
            raise EngineDisposedError("Engine disposed")

        strategy._run_historical_sync = mock_run_hist
        with pytest.raises(EngineDisposedError):
            await strategy._run_impl()


class TestHistoricalSyncOneDayReturnValue:
    """P0-1: sync_one_day 必须检查 sync_daily_market_snapshot 返回值，False 时不计为成功"""

    @pytest.mark.asyncio
    async def test_false_return_does_not_increment_days_processed(self):
        """sync_daily_market_snapshot 返回 False 时，result.days_processed 不递增"""
        ctx = make_ctx()
        ctx.processor.trade_calendar.get_trade_dates = AsyncMock(return_value=["20240614"])
        strategy = HistoricalSyncStrategy(ctx)

        with patch.object(
            HistoricalSyncStrategy,
            "sync_daily_market_snapshot",
            new_callable=AsyncMock,
            return_value=False,
        ):
            # 避免 backoff 等待
            with patch("data.sync.historical.asyncio.sleep", new_callable=AsyncMock):
                with patch("data.sync.historical.asyncio.wait_for", new_callable=AsyncMock):
                    result = await strategy.run(days=1)

        assert result.days_processed == 0

    @pytest.mark.asyncio
    async def test_true_return_increments_days_processed(self):
        """sync_daily_market_snapshot 返回 True 时，result.days_processed 正常递增"""
        ctx = make_ctx()
        ctx.processor.trade_calendar.get_trade_dates = AsyncMock(return_value=["20240614"])
        strategy = HistoricalSyncStrategy(ctx)

        with patch.object(
            HistoricalSyncStrategy,
            "sync_daily_market_snapshot",
            new_callable=AsyncMock,
            return_value=True,
        ):
            with patch("data.sync.historical.asyncio.sleep", new_callable=AsyncMock):
                result = await strategy.run(days=1)

        assert result.days_processed == 1


class TestSyncDailyMarketSnapshotCancellation:
    """S2: 验证 sync_daily_market_snapshot 长循环中取消信号响应"""

    @pytest.mark.asyncio
    async def test_shutdown_at_entry_returns_false(self):
        """入口检查取消信号，返回 False，不执行任何 IO；
        UIR-F14-001：并向调用方 SyncResult 标记 cancelled，is_complete=False（取消不记成功）。

        UIR-F14-006：取消信号只在其所属轮次内有效，独立调用会复位上一轮遗留状态；故本
        用例显式登记活动轮次（等价 run 内部经 sync_one_day 调用）后再取消，验证入口拦截。
        """
        ctx = make_ctx()
        strategy = HistoricalSyncStrategy(ctx)
        strategy._begin_execution_round()
        try:
            strategy.cancel()
            sr = SyncResult()
            result = await strategy.sync_daily_market_snapshot(datetime.date(2024, 6, 14), force=True, sync_result=sr)
        finally:
            strategy._end_execution_round()
        assert result is False
        ctx.api.get_daily_quotes.assert_not_awaited()
        assert sr.status == SyncStatus.CANCELLED.value
        assert sr.is_complete is False

    @pytest.mark.asyncio
    async def test_shutdown_after_fetch_returns_false(self):
        """fetch 完成后检查取消信号，返回 False，不执行 save"""
        ctx = make_ctx()
        strategy = HistoricalSyncStrategy(ctx)

        original_get_quotes = ctx.api.get_daily_quotes

        async def set_shutdown_after_fetch(*args, **kwargs):
            df = await original_get_quotes(*args, **kwargs)
            strategy._shutdown_event.set()
            return df

        ctx.api.get_daily_quotes = AsyncMock(side_effect=set_shutdown_after_fetch)
        result = await strategy.sync_daily_market_snapshot(datetime.date(2024, 6, 14), force=True)
        assert result is False
        ctx.cache.quote_dao.save_daily_quotes.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_shutdown_after_critical_saves_returns_false(self):
        """critical 表 save 完成后检查取消信号，返回 False，不执行非 critical save；
        UIR-F14-001：关键表虽已成功（failed_critical_tables 为空）仍须标记 cancelled，
        is_complete=False——半途中止不得被当成当日完整成功。"""
        ctx = make_ctx()
        strategy = HistoricalSyncStrategy(ctx)

        async def set_shutdown_after_basic(*args, **kwargs):
            strategy._shutdown_event.set()
            return 10

        ctx.cache.market_dao.save_daily_indicators = AsyncMock(side_effect=set_shutdown_after_basic)
        sr = SyncResult()
        result = await strategy.sync_daily_market_snapshot(datetime.date(2024, 6, 14), force=True, sync_result=sr)
        assert result is False
        ctx.cache.quote_dao.save_limit_list.assert_not_awaited()
        assert sr.failed_critical_tables == []
        assert sr.status == SyncStatus.CANCELLED.value
        assert sr.is_complete is False

    @pytest.mark.asyncio
    async def test_shutdown_before_northbound_returns_false(self):
        """northbound 处理前检查取消信号，返回 False，不执行 sync_status 更新"""
        ctx = make_ctx()
        # 让 index_basic 返回非空数据，使 save_index_dailybasic 被调用
        ctx.api.get_index_dailybasic = AsyncMock(
            return_value=pd.DataFrame({"ts_code": ["000001.SH"], "trade_date": ["20240614"]})
        )
        strategy = HistoricalSyncStrategy(ctx)

        async def set_shutdown_after_index_basic(*args, **kwargs):
            strategy._shutdown_event.set()
            return 3

        ctx.cache.quote_dao.save_index_dailybasic = AsyncMock(side_effect=set_shutdown_after_index_basic)
        result = await strategy.sync_daily_market_snapshot(datetime.date(2024, 6, 14), force=True)
        assert result is False
        ctx.cache.sync_dao.update_sync_status.assert_not_awaited()


class TestSyncDailyMarketSnapshotSystemFailure:
    """SYNC-03: 单路 fetch 系统级异常统一中止本日，且其余 fetch 协程被安全回收（无孤儿任务）。
    改用 gather_return_exceptions_propagating_cancel 等待全部 fetch 后再统一 raise，
    替代裸 asyncio.gather 在首个异常即中断、遗留孤儿协程持续消耗 API 配额的问题。"""

    @pytest.mark.asyncio
    async def test_engine_disposed_reraises_and_recovers_siblings(self):
        """EngineDisposedError 传播中止本日（R5），且其余 fetch 协程已被等待完成（非孤儿）。"""
        ctx = make_ctx()

        async def _boom(*args, **kwargs):
            raise EngineDisposedError("engine disposed")

        ctx.api.get_daily_quotes = AsyncMock(side_effect=_boom)
        ctx.api.get_suspend_d = AsyncMock(return_value=pd.DataFrame())
        strategy = HistoricalSyncStrategy(ctx)
        with pytest.raises(EngineDisposedError):
            await strategy.sync_daily_market_snapshot(datetime.date(2024, 6, 14), force=True)
        # 其余 fetch 协程在统一 raise 前已被 gather 封装等待完成（非孤儿），正常被回收。
        ctx.api.get_suspend_d.assert_awaited()


class TestCriticalTableErrorIsolation:
    """S8: 验证 critical 表失败不终止整个同步（错误隔离）"""

    @pytest.mark.asyncio
    async def test_quotes_fetch_failure_continues_sync(self):
        """D03-04: quotes 失败、basic 成功 → 不 raise（错误隔离），basic 仍落库，但返回 False。"""
        ctx = make_ctx()
        ctx.api.get_daily_quotes = AsyncMock(side_effect=Exception("quotes fetch err"))
        strategy = HistoricalSyncStrategy(ctx)
        result = await strategy.sync_daily_market_snapshot(datetime.date(2024, 6, 14), force=True)
        assert result is False
        ctx.cache.market_dao.save_daily_indicators.assert_awaited()

    @pytest.mark.asyncio
    async def test_basic_save_failure_continues_sync(self):
        """D03-04: basic save 失败、quotes 成功 → 不 raise，sync_status 仍更新，但返回 False。"""
        ctx = make_ctx()
        ctx.cache.market_dao.save_daily_indicators = AsyncMock(side_effect=Exception("basic save err"))
        strategy = HistoricalSyncStrategy(ctx)
        result = await strategy.sync_daily_market_snapshot(datetime.date(2024, 6, 14), force=True)
        assert result is False
        # 验证 basic 被标记为 save_failed（方法执行到 sync_status 更新阶段）
        update_calls = ctx.cache.sync_dao.update_sync_status.await_args_list
        basic_calls = [c for c in update_calls if c.args[0] == "daily_indicators"]
        assert len(basic_calls) > 0
        assert basic_calls[0].kwargs.get("status") == "save_failed"

    @pytest.mark.asyncio
    async def test_all_critical_fetch_failures_raises(self):
        """quotes 和 basic fetch 都失败，raise RuntimeError 触发 circuit breaker"""
        ctx = make_ctx()
        ctx.api.get_daily_quotes = AsyncMock(side_effect=Exception("quotes err"))
        ctx.api.get_daily_basic = AsyncMock(side_effect=Exception("basic err"))
        strategy = HistoricalSyncStrategy(ctx)
        with pytest.raises(RuntimeError, match="All critical tables"):
            await strategy.sync_daily_market_snapshot(datetime.date(2024, 6, 14), force=True)

    @pytest.mark.asyncio
    async def test_all_critical_save_failures_raises(self):
        """quotes 和 basic save 都失败，raise RuntimeError 触发 circuit breaker"""
        ctx = make_ctx()
        ctx.cache.quote_dao.save_daily_quotes = AsyncMock(side_effect=Exception("quotes save err"))
        ctx.cache.market_dao.save_daily_indicators = AsyncMock(side_effect=Exception("basic save err"))
        strategy = HistoricalSyncStrategy(ctx)
        with pytest.raises(RuntimeError, match="All critical tables"):
            await strategy.sync_daily_market_snapshot(datetime.date(2024, 6, 14), force=True)

    @pytest.mark.asyncio
    async def test_single_critical_failure_counts_toward_circuit_breaker(self):
        """D03-04: 单关键表失败不得被当成成功；须计入熔断窗口，连续失败触发 circuit breaker。"""
        ctx = make_ctx()
        ctx.processor.trade_calendar.get_trade_dates = AsyncMock(
            return_value=["20240614", "20240613", "20240612", "20240611", "20240607", "20240606"]
        )
        ctx.api.get_daily_quotes = AsyncMock(side_effect=Exception("quotes err"))
        strategy = HistoricalSyncStrategy(ctx)
        result = SyncResult()
        with (
            patch("utils.config_handler.ConfigHandler.get_sync_max_concurrent_heavy", return_value=1),
            patch("utils.config_handler.ConfigHandler.get_sync_retry_count", return_value=0),
            patch("data.sync.historical.asyncio.sleep", new_callable=AsyncMock),
            patch("data.sync.historical.asyncio.wait_for", side_effect=_timeout_without_wait),
        ):
            await strategy._run_historical_sync(5, None, result)
        assert any("Circuit breaker triggered" in e for e in result.errors)
        assert result.status == SyncStatus.FAILED.value


class TestFetchIndicesPermissionError:
    """S9: 验证 fetch_indices 中 TushareAPIPermissionError 被标记为 skipped_permission"""

    @pytest.mark.asyncio
    async def test_fetch_indices_permission_error_marks_skipped(self):
        """index_daily 抛 TushareAPIPermissionError，标记 skipped_permission"""
        from data.external.tushare_client import TushareAPIPermissionError

        ctx = make_ctx()
        ctx.api.get_index_daily = AsyncMock(side_effect=TushareAPIPermissionError("index_daily", "no permission"))
        strategy = HistoricalSyncStrategy(ctx)
        result = await strategy.sync_daily_market_snapshot(datetime.date(2024, 6, 14), force=True)
        assert result is True
        update_calls = ctx.cache.sync_dao.update_sync_status.await_args_list
        index_calls = [c for c in update_calls if c.args[0] == "index_daily"]
        assert len(index_calls) > 0
        assert index_calls[0].kwargs.get("status") == "skipped_permission"

    @pytest.mark.asyncio
    async def test_fetch_indices_partial_permission_error_marks_skipped(self):
        """部分 index_daily 抛 TushareAPIPermissionError，仍标记 skipped_permission"""
        from data.external.tushare_client import TushareAPIPermissionError

        ctx = make_ctx()
        call_count = 0

        async def partial_permission(*args, **kwargs):
            nonlocal call_count
            call_count += 1
            if call_count == 1:
                raise TushareAPIPermissionError("index_daily", "no permission")
            return pd.DataFrame({"ts_code": ["000001.SH"], "trade_date": ["20240614"]})

        ctx.api.get_index_daily = AsyncMock(side_effect=partial_permission)
        strategy = HistoricalSyncStrategy(ctx)
        result = await strategy.sync_daily_market_snapshot(datetime.date(2024, 6, 14), force=True)
        assert result is True
        update_calls = ctx.cache.sync_dao.update_sync_status.await_args_list
        index_calls = [c for c in update_calls if c.args[0] == "index_daily"]
        assert len(index_calls) > 0
        assert index_calls[0].kwargs.get("status") == "skipped_permission"


class TestHistoricalSyncCompletedDates:
    """D1-1：断点续传"已完成日期"判定语义（仅 DENSE 表参与交集）。"""

    def test_dense_present_sparse_missing_returns_dense(self):
        cached = {
            "daily_quotes": {"20240612", "20240613", "20240614"},
            "daily_indicators": {"20240612", "20240613", "20240614"},
            "moneyflow_daily": set(),
        }
        assert HistoricalSyncStrategy._completed_dates(cached) == {"20240612", "20240613", "20240614"}

    def test_dense_disagree_returns_intersection(self):
        cached = {
            "daily_quotes": {"20240612", "20240613", "20240614"},
            "daily_indicators": {"20240612", "20240613"},
            "moneyflow_daily": {"20240612"},
        }
        assert HistoricalSyncStrategy._completed_dates(cached) == {"20240612", "20240613"}

    def test_no_dense_tables_returns_empty(self):
        cached = {
            "moneyflow_daily": {"20240612"},
            "top_list": {"20240612"},
        }
        assert HistoricalSyncStrategy._completed_dates(cached) == set()

    def test_dense_all_missing_returns_empty(self):
        cached = {
            "daily_quotes": set(),
            "daily_indicators": set(),
            "moneyflow_daily": {"20240612"},
        }
        assert HistoricalSyncStrategy._completed_dates(cached) == set()

    def test_single_dense_key_present_uses_remaining_dense(self):
        cached = {
            "daily_quotes": {"20240612", "20240613"},
            "moneyflow_daily": {"20240612"},
        }
        assert HistoricalSyncStrategy._completed_dates(cached) == {"20240612", "20240613"}


class TestHistoricalSyncWatermark:
    """D1-1：稀疏表"已尝试水位"写入行为。"""

    @pytest.mark.asyncio
    async def test_record_attempted_upto_writes_app_state(self):
        ctx = make_ctx()
        strategy = HistoricalSyncStrategy(ctx)
        with patch("data.sync.historical.set_app_state_max", new_callable=AsyncMock) as mock_sp:
            await strategy._record_attempted_upto("moneyflow_daily", datetime.date(2024, 6, 14))
        mock_sp.assert_awaited_once_with(ctx.cache.engine, "sync_attempted_upto:moneyflow_daily", "20240614")

    @pytest.mark.asyncio
    async def test_record_attempted_upto_noop_when_no_engine(self):
        ctx = make_ctx()
        ctx.cache.engine = None
        strategy = HistoricalSyncStrategy(ctx)
        with patch("data.sync.historical.set_app_state_max", new_callable=AsyncMock) as mock_sp:
            await strategy._record_attempted_upto("moneyflow_daily", datetime.date(2024, 6, 14))
        mock_sp.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_sync_snapshot_records_watermark_for_sparse_tables(self):
        """fetch 成功的稀疏表（含合法空）记水位；dense 表不记。"""
        ctx = make_ctx()
        strategy = HistoricalSyncStrategy(ctx)
        with patch.object(strategy, "_record_attempted_upto", new_callable=AsyncMock) as mock_rec:
            result = await strategy.sync_daily_market_snapshot(datetime.date(2024, 6, 14), force=True)
        assert result is True
        table_args = [c.args[0] for c in mock_rec.await_args_list]
        assert "moneyflow_daily" in table_args
        assert "moneyflow_hsgt" in table_args
        assert "northbound_holding" in table_args
        assert "daily_quotes" not in table_args
        assert "daily_indicators" not in table_args

    @pytest.mark.asyncio
    async def test_sync_snapshot_aggregates_watermark_into_sink(self):
        """SYNC-02：批处理路径传入 watermark_sink 时不写库，仅做内存聚合。"""
        ctx = make_ctx()
        strategy = HistoricalSyncStrategy(ctx)
        sink: dict[str, datetime.date] = {}
        with patch.object(strategy, "_record_attempted_upto", new_callable=AsyncMock) as mock_rec:
            result = await strategy.sync_daily_market_snapshot(
                datetime.date(2024, 6, 14), force=True, watermark_sink=sink
            )
        assert result is True
        mock_rec.assert_not_awaited()  # 有 sink 时不直接落库
        assert sink["moneyflow_daily"] == datetime.date(2024, 6, 14)
        assert sink["moneyflow_hsgt"] == datetime.date(2024, 6, 14)
        assert sink["northbound_holding"] == datetime.date(2024, 6, 14)
        assert "daily_quotes" not in sink
        assert "daily_indicators" not in sink

    @pytest.mark.asyncio
    async def test_sink_keeps_max_when_dates_out_of_order(self):
        """R22：乱序合并时内存聚合保留最大值（高水位单调）。"""
        ctx = make_ctx()
        strategy = HistoricalSyncStrategy(ctx)
        sink: dict[str, datetime.date] = {}
        await strategy.sync_daily_market_snapshot(datetime.date(2024, 6, 14), force=True, watermark_sink=sink)
        await strategy.sync_daily_market_snapshot(datetime.date(2024, 6, 13), force=True, watermark_sink=sink)
        assert sink["moneyflow_daily"] == datetime.date(2024, 6, 14)

    @pytest.mark.asyncio
    async def test_watermark_is_newest_after_reverse_order_sync(self):
        """SYNC-01/02 端到端：批次按新→旧推进，聚合 + 单调写使总水位=最新日期。"""
        ctx = make_ctx()
        ctx.processor.trade_calendar.get_trade_dates = AsyncMock(
            return_value=["20240612", "20240613", "20240614"]  # 升序 → reversed 后为新→旧
        )
        strategy = HistoricalSyncStrategy(ctx)
        result = SyncResult()
        with (
            patch("data.sync.historical.set_app_state_max", new_callable=AsyncMock) as mock_max,
            patch.object(strategy, "_record_attempted_upto", new_callable=AsyncMock) as mock_direct,
            patch("data.sync.historical.ConfigHandler.get_sync_batch_size", return_value=1),
        ):
            await strategy._run_historical_sync(3, None, result)
        mock_direct.assert_not_awaited()
        by_table: dict[str, list[str]] = {}
        for call in mock_max.await_args_list:
            key = call.args[1]
            if key.startswith("sync_attempted_upto:"):
                table = key[len("sync_attempted_upto:") :]
                by_table.setdefault(table, []).append(call.args[2])
        assert by_table, "批处理应至少 flush 过一次稀疏表水位"
        for table, dates in by_table.items():
            assert max(dates) == "20240614", f"{table} 最终水位应为最新日期，实为 {max(dates)}"

    @pytest.mark.asyncio
    async def test_watermark_all_missing_adds_warning(self):
        """SYNC-04：全部稀疏表水位缺失 → 追加告警标记（读循环仅在缓存数据已存在时执行，非首次运行异常）。"""
        ctx = make_ctx()
        ctx.cache.get_cached_dates_for_table = AsyncMock(return_value={"20240614"})
        ctx.cache.get_bulk_sync_quality_scores = AsyncMock(
            return_value={
                datetime.date(2024, 6, 14): {"score": 90, "expected_base": 5000, "issues": []},
            }
        )
        strategy = HistoricalSyncStrategy(ctx)
        strategy.sync_daily_market_snapshot = AsyncMock(return_value=True)
        result = SyncResult()
        with patch("data.sync.historical.get_app_state", new_callable=AsyncMock, return_value=None):
            await strategy._run_historical_sync(5, None, result)
        assert "watermark_all_missing" in result.warnings

    @pytest.mark.asyncio
    async def test_watermark_all_missing_warning_suppressed_when_watermarks_present(self):
        """SYNC-04：存在水位时不再评估为"全部缺失"，不追加告警标记。"""

        async def _present(engine, key):
            return "20240613"

        ctx = make_ctx()
        ctx.cache.get_cached_dates_for_table = AsyncMock(return_value={"20240614"})
        ctx.cache.get_bulk_sync_quality_scores = AsyncMock(
            return_value={
                datetime.date(2024, 6, 14): {"score": 90, "expected_base": 5000, "issues": []},
            }
        )
        strategy = HistoricalSyncStrategy(ctx)
        strategy.sync_daily_market_snapshot = AsyncMock(return_value=True)
        result = SyncResult()
        with patch("data.sync.historical.get_app_state", new=_present):
            await strategy._run_historical_sync(5, None, result)
        assert "watermark_all_missing" not in result.warnings

    @pytest.mark.asyncio
    async def test_watermark_missing_warning_suppressed_when_no_sparse_tables(self):
        """SYNC-04：无稀疏表待校验（全 dense 或无权限）时不误报"全部缺失"。"""
        ctx = make_ctx()
        ctx.cache.get_cached_dates_for_table = AsyncMock(return_value={"20240614"})
        ctx.cache.get_bulk_sync_quality_scores = AsyncMock(
            return_value={
                datetime.date(2024, 6, 14): {"score": 90, "expected_base": 5000, "issues": []},
            }
        )
        strategy = HistoricalSyncStrategy(ctx)
        strategy.sync_daily_market_snapshot = AsyncMock(return_value=True)
        result = SyncResult()
        with (
            patch("data.sync.historical.get_app_state", new_callable=AsyncMock, return_value=None),
            patch(
                "data.external.tushare_client.TushareClient.get_effective_synced_tables",
                return_value=["daily_quotes", "daily_indicators"],
            ),
        ):
            await strategy._run_historical_sync(5, None, result)
        assert "watermark_all_missing" not in result.warnings


class TestHistoricalSyncEmptyDays:
    """MAJOR-03：稀疏表"已核实合法为空"登记（sync_empty_days）。"""

    @pytest.mark.asyncio
    async def test_snapshot_records_empty_days_directly_when_no_sink(self):
        """无 sink（独立单日调用）时逐表直接落库，且 dense 表不登记。"""
        ctx = make_ctx()
        strategy = HistoricalSyncStrategy(ctx)
        result = await strategy.sync_daily_market_snapshot(datetime.date(2024, 6, 14), force=True)
        assert result is True
        recorded_tables = [c.args[0] for c in ctx.cache.sync_dao.mark_empty_days.await_args_list]
        assert "moneyflow_daily" in recorded_tables
        assert "moneyflow_hsgt" in recorded_tables
        assert "northbound_holding" in recorded_tables
        assert "daily_quotes" not in recorded_tables
        assert "daily_indicators" not in recorded_tables
        for call in ctx.cache.sync_dao.mark_empty_days.await_args_list:
            assert call.args[1] == [datetime.date(2024, 6, 14)]

    @pytest.mark.asyncio
    async def test_snapshot_aggregates_empty_days_into_sink(self):
        """批处理路径传入 empty_day_sink 时不落库，仅做内存聚合。"""
        ctx = make_ctx()
        strategy = HistoricalSyncStrategy(ctx)
        sink: dict[str, set[datetime.date]] = {}
        result = await strategy.sync_daily_market_snapshot(datetime.date(2024, 6, 14), force=True, empty_day_sink=sink)
        assert result is True
        ctx.cache.sync_dao.mark_empty_days.assert_not_awaited()
        assert sink["moneyflow_daily"] == {datetime.date(2024, 6, 14)}
        assert sink["northbound_holding"] == {datetime.date(2024, 6, 14)}
        assert "daily_quotes" not in sink

    @pytest.mark.asyncio
    async def test_fetch_failed_sparse_table_not_registered_as_empty(self):
        """fetch 失败的稀疏表（result_status=FETCH_FAILED）不得登记为合法空（R21 精神）。"""
        ctx = make_ctx()
        ctx.api.get_moneyflow = AsyncMock(side_effect=RuntimeError("boom"))
        strategy = HistoricalSyncStrategy(ctx)
        result = await strategy.sync_daily_market_snapshot(datetime.date(2024, 6, 14), force=True)
        assert result is True
        recorded_tables = [c.args[0] for c in ctx.cache.sync_dao.mark_empty_days.await_args_list]
        assert "moneyflow_daily" not in recorded_tables

    @pytest.mark.asyncio
    async def test_northbound_missing_frame_not_registered_as_empty(self):
        """north 无数据帧且无异常（疑似失败日）不得登记为合法空。"""
        ctx = make_ctx()
        ctx.api.get_hk_hold = AsyncMock(return_value=None)
        strategy = HistoricalSyncStrategy(ctx)
        result = await strategy.sync_daily_market_snapshot(datetime.date(2024, 6, 14), force=True)
        assert result is True
        recorded_tables = [c.args[0] for c in ctx.cache.sync_dao.mark_empty_days.await_args_list]
        assert "northbound_holding" not in recorded_tables

    @pytest.mark.asyncio
    async def test_batch_flush_aggregates_empty_days(self):
        """批处理边界经 _flush_empty_days 将同日多表聚合批量落库。"""
        ctx = make_ctx()
        ctx.processor.trade_calendar.get_trade_dates = AsyncMock(return_value=["20240614"])
        strategy = HistoricalSyncStrategy(ctx)
        result = SyncResult()
        with patch("data.sync.historical.ConfigHandler.get_sync_batch_size", return_value=1):
            await strategy._run_historical_sync(1, None, result)
        by_table: dict[str, list[datetime.date]] = {}
        for call in ctx.cache.sync_dao.mark_empty_days.await_args_list:
            by_table[call.args[0]] = call.args[1]
        assert by_table["moneyflow_daily"] == [datetime.date(2024, 6, 14)]
        assert by_table["northbound_holding"] == [datetime.date(2024, 6, 14)]


class TestHistoricalSyncCancellationRound:
    """UIR-F14-006：取消信号只对发起它的那一轮有效。

    `DataProcessor.request_cancel` 会对全部策略置 `_cancelled=True`，若同实例下一轮
    不复位，取消后再次初始化会在首批 `_check_cancelled` 立即返回 cancelled，行情不再
    补抓。以下用例均使用真实 `cancel()`（不 mock strategy.cancel），验证轮次归属判定。
    """

    @pytest.mark.asyncio
    async def test_new_round_after_previous_cancelled_refetches_once(self):
        """Given 同一 historical 实例已被取消且旧轮已退出（仅一个未缓存日期），
        When 再次初始化，Then 该日抓取恰好一次且不因旧 `_cancelled` 被判 cancelled。"""
        ctx = make_ctx()
        ctx.processor.trade_calendar.get_trade_dates = AsyncMock(return_value=["20240614"])
        ctx.cache.quote_dao.check_data_exists = AsyncMock(return_value=False)
        strategy = HistoricalSyncStrategy(ctx)

        strategy.cancel()  # 真实取消：等价 request_cancel 后旧轮次已退出
        assert strategy._cancelled is True

        result = await strategy.run(days=1)

        assert result.status != "cancelled"
        assert ctx.api.get_daily_quotes.await_count == 1
        assert strategy._cancelled is False

    @pytest.mark.asyncio
    async def test_cancel_during_new_round_reports_cancelled(self):
        """Given 新一轮运行中再次收到取消，When 轮次结束，Then 明确 CANCELLED 而非 COMPLETED。"""
        ctx = make_ctx()
        strategy = HistoricalSyncStrategy(ctx)

        async def _cancel_mid_round(days, progress_callback, result):
            strategy.cancel()

        with patch.object(strategy, "_run_historical_sync", side_effect=_cancel_mid_round):
            result = await strategy.run(days=1)

        assert result.status == "cancelled"
        assert result.is_complete is False

    @pytest.mark.asyncio
    async def test_previous_round_still_running_keeps_cancel_signal(self):
        """Given 旧轮尚未退出（已有活动轮次），When 新轮进入，Then 不得清除旧轮取消意图。"""
        ctx = make_ctx()
        strategy = HistoricalSyncStrategy(ctx)
        strategy._cancelled = True
        strategy._active_runs = 1  # 模拟旧轮仍在执行

        result = await strategy.run(days=1)

        assert result.status == "cancelled"

    @pytest.mark.asyncio
    async def test_daily_snapshot_recovers_after_cancel(self):
        """Given 独立单日同步入口收到过取消，When 旧轮已退出后再次单日同步，
        Then 复位取消状态并正常抓取（否则同会话日更会永久在入口 abort）。"""
        ctx = make_ctx()
        ctx.cache.quote_dao.check_data_exists = AsyncMock(return_value=False)
        strategy = HistoricalSyncStrategy(ctx)

        strategy.cancel()

        ok = await strategy.sync_daily_market_snapshot(datetime.date(2024, 6, 14))

        assert ok is True
        assert strategy._cancelled is False
        ctx.api.get_daily_quotes.assert_awaited_once()


class TestHistoricalSyncD03_07QualityFailClosed:
    """D03-07：质量校验异常不得 fail-open 跳过未校验缓存日（R21：未知不得伪装为高质量）。"""

    @pytest.mark.asyncio
    async def test_quality_check_timeout_resyncs_cached_dates(self):
        """Given 缓存日已存在但质量校验抛 TimeoutError（可恢复级），
        When 历史同步执行，Then 不得跳过任何缓存日（skipped=0），全部重扫并记 warning。"""
        ctx = make_ctx()
        ctx.cache.get_cached_dates_for_table = AsyncMock(return_value={"20240614", "20240613"})
        ctx.cache.get_bulk_sync_quality_scores = AsyncMock(side_effect=TimeoutError("quality timeout"))
        strategy = HistoricalSyncStrategy(ctx)
        resynced: list[str] = []

        async def snapshot(trade_date=None, force=False, sync_result=None, **kwargs):
            resynced.append(to_date(trade_date).strftime("%Y%m%d"))
            return True

        strategy.sync_daily_market_snapshot = AsyncMock(side_effect=snapshot)
        result = SyncResult()
        with patch("data.sync.historical.asyncio.sleep", new_callable=AsyncMock):
            await strategy._run_historical_sync(5, None, result)

        assert result.skipped == 0, "质量校验不可用时不得把缓存日当作高质量跳过"
        assert sorted(resynced) == ["20240613", "20240614"], "缓存日必须全部重扫"
        assert result.days_processed == 2
        assert "quality_check_unavailable" in result.warnings

    @pytest.mark.asyncio
    async def test_quality_check_system_error_still_propagates(self):
        """Given 质量校验抛系统级异常，When 历史同步执行，Then 原异常向上传播且不被降级为 fail-closed 跳过。"""
        ctx = make_ctx()
        ctx.cache.get_cached_dates_for_table = AsyncMock(return_value={"20240614"})
        ctx.cache.get_bulk_sync_quality_scores = AsyncMock(side_effect=MemoryError("oom"))
        strategy = HistoricalSyncStrategy(ctx)
        result = SyncResult()
        with pytest.raises(MemoryError) as exc_info:
            await strategy._run_historical_sync(5, None, result)

        assert str(exc_info.value) == "oom", "须传播质量校验抛出的原始系统级异常"
        assert result.skipped == 0, "系统级异常路径不得把缓存日记为已跳过"
        assert result.days_processed == 0, "系统级异常路径不得计入已完成天数"
        assert "quality_check_unavailable" not in result.warnings, "系统级异常走传播路径，不得降级为 fail-closed"


class TestHistoricalSyncD03_07DayResultAggregation:
    """D03-07：单日同步改用独立临时 SyncResult，批尾统一聚合后再判定终态。"""

    @staticmethod
    def _single_day_strategy(ctx, snapshot, dates: tuple[str, ...] = ("20240614",)):
        ctx.processor.trade_calendar.get_trade_dates = AsyncMock(return_value=list(dates))
        strategy = HistoricalSyncStrategy(ctx)
        strategy.sync_daily_market_snapshot = AsyncMock(side_effect=snapshot)
        return strategy

    @pytest.mark.asyncio
    async def test_retry_success_clears_failed_critical_tables(self):
        """Given 主批次把 daily_quotes 写入失败表且该日未就绪，When Smart Retry 成功恢复，
        Then 批终态回到 success 且 failed_critical_tables 清空（已恢复的失败不得残留降级）。"""
        ctx = make_ctx()
        calls = {"n": 0}

        async def snapshot(trade_date=None, force=False, sync_result=None, **kwargs):
            # 调用方（_run_historical_sync）恒传入独立临时 SyncResult，故此处收窄为 SyncResult。
            day_result = cast(SyncResult, sync_result)
            calls["n"] += 1
            if calls["n"] == 1:
                day_result.failed_critical_tables.append("daily_quotes")
                day_result.status = SyncStatus.PARTIAL.value
                return False
            return True

        strategy = self._single_day_strategy(ctx, snapshot)
        result = SyncResult()
        with (
            patch("data.sync.historical.asyncio.wait_for", side_effect=_timeout_without_wait),
            patch("data.sync.historical.asyncio.sleep", new_callable=AsyncMock),
            patch("utils.config_handler.ConfigHandler.get_sync_retry_count", return_value=1),
        ):
            await strategy._run_historical_sync(1, None, result)

        assert calls["n"] == 2, "主批次 1 次 + 重试 1 次"
        assert result.failed_critical_tables == []
        assert result.status == SyncStatus.SUCCESS.value
        assert result.is_complete is True

    @pytest.mark.asyncio
    async def test_retry_exhausted_keeps_failure_and_partial(self):
        """Given 单日持续未就绪且重试耗尽，When 批处理结束，Then 失败表仍登记且终态 partial（聚合不掩盖真实失败）。"""
        ctx = make_ctx()

        async def snapshot(trade_date=None, force=False, sync_result=None, **kwargs):
            cast(SyncResult, sync_result).failed_critical_tables.append("daily_quotes")
            return False

        strategy = self._single_day_strategy(ctx, snapshot)
        result = SyncResult()
        with (
            patch("data.sync.historical.asyncio.wait_for", side_effect=_timeout_without_wait),
            patch("data.sync.historical.asyncio.sleep", new_callable=AsyncMock),
            patch("utils.config_handler.ConfigHandler.get_sync_retry_count", return_value=1),
        ):
            await strategy._run_historical_sync(1, None, result)

        assert result.failed_critical_tables == ["daily_quotes"]
        assert result.status == SyncStatus.PARTIAL.value
        assert result.is_complete is False
        assert any("dates failed after retries" in e for e in result.errors)

    @pytest.mark.asyncio
    async def test_recovered_day_does_not_clear_other_day_not_ready(self):
        """Given A 日失败后重试恢复、B 日关键表未就绪（不可重试），When 批处理结束，
        Then B 日的未就绪仍登记并降级 partial（聚合按日覆盖，不得跨日互相清除）。"""
        ctx = make_ctx()
        attempts: dict[str, int] = {}

        async def snapshot(trade_date=None, force=False, sync_result=None, **kwargs):
            day_result = cast(SyncResult, sync_result)
            key = to_date(trade_date).strftime("%Y%m%d")
            attempts[key] = attempts.get(key, 0) + 1
            if key == "20240613":
                if attempts[key] == 1:
                    day_result.failed_critical_tables.append("daily_indicators")
                    return False
                return True  # 重试完全恢复：本次结果不含任何失败表
            day_result.failed_critical_tables.append("daily_quotes")
            return True

        strategy = self._single_day_strategy(ctx, snapshot, dates=("20240614", "20240613"))
        result = SyncResult()
        with (
            patch("data.sync.historical.asyncio.wait_for", side_effect=_timeout_without_wait),
            patch("data.sync.historical.asyncio.sleep", new_callable=AsyncMock),
            patch("utils.config_handler.ConfigHandler.get_sync_retry_count", return_value=1),
        ):
            await strategy._run_historical_sync(5, None, result)

        assert attempts["20240613"] == 2, "A 日应经重试恢复"
        assert result.failed_critical_tables == ["daily_quotes"]
        assert result.status == SyncStatus.PARTIAL.value
        assert result.is_complete is False
