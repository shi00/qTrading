# pyright: reportAttributeAccessIssue=false
# 本文件含测试替身/mock/monkey-patch 模式，触发 动态属性访问（mock/stub/monkey-patch）。
# pyright 无法验证替身类与生产类型的兼容性，统一在此文件局部禁用相关告警，
# 测试行为由测试用例本身验证。

import asyncio
from itertools import count

import pytest
import datetime
from unittest.mock import patch, MagicMock, AsyncMock, call
import pandas as pd

from data.external.tushare_client import TushareAPIPermissionError
from data.persistence.daos.base_dao import EngineDisposedError
from data.sync.holder import (
    HolderSyncStrategy,
    _MAX_ERRORS,
    _PROGRESS_LOG_INTERVAL,
    _CHECKPOINT_INTERVAL,
    _SUB_SYNC_SKIPPED_PERMISSION,
)
from data.sync.base import SyncContext, SyncResult, SyncStatus

pytestmark = pytest.mark.unit


class TestHolderSyncCancel:
    @pytest.mark.asyncio
    async def test_cancel(self):
        ctx = MagicMock()
        strategy = HolderSyncStrategy(ctx)
        assert not strategy._cancelled
        strategy.cancel()
        assert strategy._cancelled


class TestHolderSyncGetEffectiveTradeDate:
    @pytest.mark.asyncio
    async def test_with_processor(self):
        ctx = MagicMock()
        ctx.processor = MagicMock()
        ctx.processor.trade_calendar.get_latest_trade_date = AsyncMock(return_value=datetime.datetime(2024, 6, 14))
        strategy = HolderSyncStrategy(ctx)
        result = await strategy._get_effective_trade_date()
        assert result == datetime.date(2024, 6, 14)

    @pytest.mark.asyncio
    async def test_with_date_return(self):
        ctx = MagicMock()
        ctx.processor = MagicMock()
        ctx.processor.trade_calendar.get_latest_trade_date = AsyncMock(return_value=datetime.date(2024, 6, 14))
        strategy = HolderSyncStrategy(ctx)
        result = await strategy._get_effective_trade_date()
        assert isinstance(result, datetime.date)

    @pytest.mark.asyncio
    async def test_fallback_on_error(self):
        ctx = MagicMock()
        ctx.processor = MagicMock()
        ctx.processor.trade_calendar.get_latest_trade_date = AsyncMock(side_effect=Exception("test error"))
        ctx.processor.cache.quote_dao.get_latest_trade_date = AsyncMock(return_value=datetime.date(2024, 6, 14))
        strategy = HolderSyncStrategy(ctx)
        result = await strategy._get_effective_trade_date()
        assert result == datetime.date(2024, 6, 14)


class TestHolderSyncStkHoldernumber:
    @pytest.mark.asyncio
    async def test_with_data(self):
        ctx = MagicMock()
        ctx.api = MagicMock()
        ctx.api.get_stk_holdernumber = AsyncMock(
            return_value=pd.DataFrame({"ts_code": ["000001.SZ"], "holder_num": [100]})
        )
        ctx.cache = MagicMock()
        ctx.cache.holder_dao.save_holder_number = AsyncMock()
        strategy = HolderSyncStrategy(ctx)
        result = await strategy._sync_stk_holdernumber("20240331")
        assert result == 1

    @pytest.mark.asyncio
    async def test_empty_data(self):
        ctx = MagicMock()
        ctx.api = MagicMock()
        ctx.api.get_stk_holdernumber = AsyncMock(return_value=pd.DataFrame())
        strategy = HolderSyncStrategy(ctx)
        result = await strategy._sync_stk_holdernumber("20240331")
        assert result == 0

    @pytest.mark.asyncio
    async def test_none_data(self):
        ctx = MagicMock()
        ctx.api = MagicMock()
        ctx.api.get_stk_holdernumber = AsyncMock(return_value=None)
        strategy = HolderSyncStrategy(ctx)
        result = await strategy._sync_stk_holdernumber("20240331")
        assert result == 0

    @pytest.mark.asyncio
    async def test_error(self):
        ctx = MagicMock()
        ctx.api = MagicMock()
        ctx.api.get_stk_holdernumber = AsyncMock(side_effect=Exception("API error"))
        strategy = HolderSyncStrategy(ctx)
        result = await strategy._sync_stk_holdernumber("20240331")
        assert result == -1


class TestHolderSyncTop10Holders:
    @pytest.mark.asyncio
    async def test_no_stock_list(self):
        ctx = MagicMock()
        ctx.cache = MagicMock()
        ctx.cache.stock_dao.get_stock_basic = AsyncMock(return_value=None)
        strategy = HolderSyncStrategy(ctx)
        result = await strategy._sync_top10_holders("20240331")
        assert result == -1

    @pytest.mark.asyncio
    async def test_empty_stock_list(self):
        ctx = MagicMock()
        ctx.cache = MagicMock()
        ctx.cache.stock_dao.get_stock_basic = AsyncMock(return_value=pd.DataFrame())
        strategy = HolderSyncStrategy(ctx)
        result = await strategy._sync_top10_holders("20240331")
        assert result == -1

    @pytest.mark.asyncio
    async def test_all_already_synced(self):
        ctx = MagicMock()
        ctx.cache = MagicMock()
        ctx.cache.stock_dao.get_stock_basic = AsyncMock(return_value=pd.DataFrame({"ts_code": ["000001.SZ"]}))
        strategy = HolderSyncStrategy(ctx)
        strategy._get_existing_top10_ts_codes = AsyncMock(return_value={"000001.SZ"})
        result = await strategy._sync_top10_holders("20240331")
        assert result == 0

    @pytest.mark.asyncio
    async def test_with_data(self):
        ctx = MagicMock()
        ctx.cache = MagicMock()
        ctx.cache.stock_dao.get_stock_basic = AsyncMock(
            return_value=pd.DataFrame({"ts_code": ["000001.SZ", "000002.SZ"]})
        )
        ctx.cache.holder_dao.save_top10_holders = AsyncMock()
        ctx.api = MagicMock()
        ctx.api.get_top10_holders = AsyncMock(
            return_value=pd.DataFrame({"ts_code": ["000001.SZ"], "holder_name": ["Test"]})
        )
        strategy = HolderSyncStrategy(ctx)
        strategy._get_existing_top10_ts_codes = AsyncMock(return_value=set())
        result = await strategy._sync_top10_holders("20240331")
        assert result >= 0


class TestHolderSyncCancelReturnsMinusOne:
    """B-P1-7: Verify that cancelled sync operations return -1."""

    @pytest.mark.asyncio
    async def test_top10_holders_cancelled_returns_minus_one(self):
        ctx = MagicMock()
        ctx.cache = MagicMock()
        ctx.cache.stock_dao.get_stock_basic = AsyncMock(
            return_value=pd.DataFrame({"ts_code": ["000001.SZ", "000002.SZ", "000003.SZ"]})
        )
        ctx.cache.holder_dao.save_top10_holders = AsyncMock()
        ctx.api = MagicMock()
        ctx.api.get_top10_holders = AsyncMock(
            return_value=pd.DataFrame({"ts_code": ["000001.SZ"], "holder_name": ["Test"]})
        )
        strategy = HolderSyncStrategy(ctx)
        strategy._get_existing_top10_ts_codes = AsyncMock(return_value=set())
        strategy.cancel()
        result = await strategy._sync_top10_holders("20240331")
        assert result == -1, "B-P1-7: Cancelled _sync_top10_holders should return -1"

    @pytest.mark.asyncio
    async def test_pledge_stat_cancelled_returns_minus_one(self):
        ctx = MagicMock()
        ctx.cache = MagicMock()
        ctx.cache.engine = MagicMock()
        ctx.api = MagicMock()
        ctx.api.get_pledge_stat = AsyncMock(return_value=pd.DataFrame({"ts_code": ["000001.SZ"]}))
        ctx.cache.financial_dao.save_pledge_stat = AsyncMock()
        strategy = HolderSyncStrategy(ctx)
        strategy.cancel()
        result = await strategy._sync_pledge_stat()
        assert result[0] == -1, "B-P1-7: Cancelled _sync_pledge_stat should return -1"


class TestHolderSyncGetExistingTop10TsCodes:
    @pytest.mark.asyncio
    async def test_success(self):
        ctx = MagicMock()
        ctx.cache = MagicMock()
        ctx.cache.get_existing_top10_ts_codes = AsyncMock(return_value={"000001.SZ"})
        strategy = HolderSyncStrategy(ctx)
        result = await strategy._get_existing_top10_ts_codes("20240331")
        assert "000001.SZ" in result

    @pytest.mark.asyncio
    async def test_error_returns_empty(self):
        ctx = MagicMock()
        ctx.cache = MagicMock()
        ctx.cache.get_existing_top10_ts_codes = AsyncMock(side_effect=Exception("DB error"))
        strategy = HolderSyncStrategy(ctx)
        result = await strategy._get_existing_top10_ts_codes("20240331")
        assert result == set()


class TestHolderSyncSaveTop10Checkpoint:
    @pytest.mark.asyncio
    async def test_success(self):
        ctx = MagicMock()
        ctx.cache = MagicMock()
        ctx.cache.holder_dao.save_top10_holders = AsyncMock()
        strategy = HolderSyncStrategy(ctx)
        dfs = [pd.DataFrame({"ts_code": ["000001.SZ"], "holder_name": ["Test"]})]
        result = await strategy._save_top10_checkpoint(dfs, "20240331")
        assert result is True

    @pytest.mark.asyncio
    async def test_error(self):
        ctx = MagicMock()
        ctx.cache = MagicMock()
        ctx.cache.holder_dao.save_top10_holders = AsyncMock(side_effect=Exception("DB error"))
        strategy = HolderSyncStrategy(ctx)
        dfs = [pd.DataFrame({"ts_code": ["000001.SZ"], "holder_name": ["Test"]})]
        result = await strategy._save_top10_checkpoint(dfs, "20240331")
        assert result is False


class TestHolderSyncOneTable:
    @pytest.mark.asyncio
    async def test_with_data(self):
        ctx = MagicMock()
        save_func = AsyncMock()
        api_func = AsyncMock(return_value=pd.DataFrame({"ts_code": ["000001.SZ"]}))
        strategy = HolderSyncStrategy(ctx)
        result = await strategy._sync_one_table(api_func, save_func, "test_table", "20240331")
        assert result == 1

    @pytest.mark.asyncio
    async def test_empty_data(self):
        ctx = MagicMock()
        save_func = AsyncMock()
        api_func = AsyncMock(return_value=pd.DataFrame())
        strategy = HolderSyncStrategy(ctx)
        result = await strategy._sync_one_table(api_func, save_func, "test_table", "20240331")
        assert result == 0

    @pytest.mark.asyncio
    async def test_error(self):
        ctx = MagicMock()
        save_func = AsyncMock()
        api_func = AsyncMock(side_effect=Exception("API error"))
        strategy = HolderSyncStrategy(ctx)
        result = await strategy._sync_one_table(api_func, save_func, "test_table", "20240331")
        assert result == -1


class TestHolderSyncPledgeStat:
    @pytest.mark.asyncio
    async def test_with_data(self):
        ctx = MagicMock()
        ctx.api = MagicMock()
        ctx.api.get_pledge_stat = AsyncMock(
            return_value=pd.DataFrame({"ts_code": ["000001.SZ"], "end_date": [datetime.date(2024, 6, 14)]})
        )
        ctx.cache = MagicMock()
        ctx.cache.financial_dao.save_pledge_stat = AsyncMock()
        strategy = HolderSyncStrategy(ctx)
        strategy._get_effective_trade_date = AsyncMock(return_value=datetime.date(2024, 6, 14))
        result = await strategy._sync_pledge_stat()
        assert result[0] >= 0

    @pytest.mark.asyncio
    async def test_no_data(self):
        ctx = MagicMock()
        ctx.api = MagicMock()
        ctx.api.get_pledge_stat = AsyncMock(return_value=pd.DataFrame())
        strategy = HolderSyncStrategy(ctx)
        strategy._get_effective_trade_date = AsyncMock(return_value=datetime.date(2024, 6, 14))
        result = await strategy._sync_pledge_stat()
        assert result[0] == 0

    @pytest.mark.asyncio
    async def test_all_api_failed(self):
        ctx = MagicMock()
        ctx.api = MagicMock()
        ctx.api.get_pledge_stat = AsyncMock(side_effect=Exception("API error"))
        strategy = HolderSyncStrategy(ctx)
        strategy._get_effective_trade_date = AsyncMock(return_value=datetime.date(2024, 6, 14))
        result = await strategy._sync_pledge_stat()
        assert result[0] == -1

    @pytest.mark.asyncio
    async def test_cancelled(self):
        ctx = MagicMock()
        strategy = HolderSyncStrategy(ctx)
        strategy._cancelled = True
        strategy._get_effective_trade_date = AsyncMock(return_value=datetime.date(2024, 6, 14))
        result = await strategy._sync_pledge_stat()
        assert result[0] == -1


class TestHolderSyncGetRecentQuarterEnds:
    def test_returns_list(self):
        result = HolderSyncStrategy._get_recent_quarter_ends(count=2)
        assert isinstance(result, list)
        assert len(result) <= 2

    def test_returns_strings(self):
        result = HolderSyncStrategy._get_recent_quarter_ends(count=2)
        for item in result:
            assert isinstance(item, str)
            assert len(item) == 8


class TestHolderSyncLogSyncError:
    def test_permission_error(self):
        ctx = MagicMock()
        strategy = HolderSyncStrategy(ctx)
        strategy._log_sync_error("test_table", "20240331", Exception("permission denied"))

    def test_regular_error(self):
        ctx = MagicMock()
        strategy = HolderSyncStrategy(ctx)
        strategy._log_sync_error("test_table", "20240331", Exception("network error"))


class TestHolderSyncRun:
    @pytest.mark.asyncio
    async def test_basic_run(self):
        ctx = MagicMock()
        ctx.cache = MagicMock()
        ctx.cache.sync_dao.update_sync_status = AsyncMock()
        ctx.api = MagicMock()
        strategy = HolderSyncStrategy(ctx)
        strategy._sync_stk_holdernumber = AsyncMock(return_value=10)
        strategy._sync_top10_holders = AsyncMock(return_value=20)
        strategy._sync_pledge_stat = AsyncMock(return_value=(5, datetime.date(2024, 6, 14)))
        result = await strategy.run()
        assert result is not None
        assert result.added == 65

    @pytest.mark.asyncio
    async def test_cancelled_run(self):
        ctx = MagicMock()
        ctx.cache = MagicMock()
        ctx.cache.sync_dao.update_sync_status = AsyncMock()
        strategy = HolderSyncStrategy(ctx)
        strategy._sync_stk_holdernumber = AsyncMock(return_value=10)
        strategy._sync_top10_holders = AsyncMock(return_value=20)
        strategy._sync_pledge_stat = AsyncMock(return_value=(5, datetime.date(2024, 6, 14)))
        strategy._cancelled = True
        result = await strategy.run()
        assert result is not None


class TestHolderSyncInit:
    def test_init(self):
        ctx = MagicMock()
        strategy = HolderSyncStrategy(ctx)
        assert strategy.context is ctx
        assert strategy._cancelled is False


class TestHolderSyncStrategyCancel:
    @pytest.mark.asyncio
    async def test_cancel_sets_flag(self):
        ctx = MagicMock(spec=SyncContext)
        strategy = HolderSyncStrategy(ctx)
        strategy.cancel()
        assert strategy._cancelled is True


class TestHolderSyncStrategyConstants:
    def test_max_errors(self):
        assert _MAX_ERRORS == 5

    def test_progress_log_interval(self):
        assert _PROGRESS_LOG_INTERVAL == 200

    def test_checkpoint_interval(self):
        assert _CHECKPOINT_INTERVAL == 5000


class TestHolderSyncStrategyGetEffectiveTradeDate:
    @pytest.mark.asyncio
    async def test_no_processor_raises(self):
        """review03-C14: 无 processor（无任何数据源）→ 抛 TradeDateUnavailableError（不猜本地日期）。"""
        from data.domain_services.trade_calendar_service import TradeDateUnavailableError

        ctx = MagicMock(spec=SyncContext)
        ctx.processor = None
        strategy = HolderSyncStrategy(ctx)
        with pytest.raises(TradeDateUnavailableError, match="无法确定有效交易日"):
            await strategy._get_effective_trade_date()

    @pytest.mark.asyncio
    async def test_with_processor_date(self):
        import datetime

        ctx = MagicMock(spec=SyncContext)
        mock_processor = MagicMock()
        mock_processor.trade_calendar.get_latest_trade_date = AsyncMock(return_value=datetime.date(2024, 6, 15))
        ctx.processor = mock_processor
        strategy = HolderSyncStrategy(ctx)
        result = await strategy._get_effective_trade_date()
        assert result == datetime.date(2024, 6, 15)

    @pytest.mark.asyncio
    async def test_with_processor_datetime(self):
        import datetime

        ctx = MagicMock(spec=SyncContext)
        mock_processor = MagicMock()
        mock_processor.trade_calendar.get_latest_trade_date = AsyncMock(
            return_value=datetime.datetime(2024, 6, 15, 15, 0)
        )
        ctx.processor = mock_processor
        strategy = HolderSyncStrategy(ctx)
        result = await strategy._get_effective_trade_date()
        assert result == datetime.date(2024, 6, 15)

    @pytest.mark.asyncio
    async def test_processor_exception_fallback_to_synced_data(self):
        """review03-C14: L1 日历服务异常 → 回退到已同步行情最大日期。"""
        import datetime

        ctx = MagicMock(spec=SyncContext)
        mock_processor = MagicMock()
        mock_processor.trade_calendar.get_latest_trade_date = AsyncMock(side_effect=Exception("error"))
        mock_processor.cache.quote_dao.get_latest_trade_date = AsyncMock(return_value=datetime.date(2024, 6, 15))
        ctx.processor = mock_processor
        strategy = HolderSyncStrategy(ctx)
        result = await strategy._get_effective_trade_date()
        assert result == datetime.date(2024, 6, 15)


class TestHolderSyncStrategyInit:
    def test_init(self):
        ctx = MagicMock(spec=SyncContext)
        strategy = HolderSyncStrategy(ctx)
        assert strategy.context is ctx
        assert strategy._cancelled is False


class TestHolderSyncSyncPledgeStat:
    @pytest.mark.asyncio
    async def test_with_data(self):
        ctx = MagicMock()
        ctx.processor = MagicMock()
        ctx.processor.trade_calendar.get_latest_trade_date = AsyncMock(return_value=datetime.date(2024, 6, 14))
        ctx.api = MagicMock()
        ctx.api.get_pledge_stat = AsyncMock(
            return_value=pd.DataFrame(
                {
                    "ts_code": ["000001.SZ"],
                    "end_date": [datetime.date(2024, 6, 14)],
                }
            )
        )
        ctx.cache = MagicMock()
        ctx.cache.financial_dao.save_pledge_stat = AsyncMock()
        strategy = HolderSyncStrategy(ctx)
        count, date = await strategy._sync_pledge_stat()
        assert count >= 0

    @pytest.mark.asyncio
    async def test_no_data(self):
        ctx = MagicMock()
        ctx.processor = MagicMock()
        ctx.processor.trade_calendar.get_latest_trade_date = AsyncMock(return_value=datetime.date(2024, 6, 14))
        ctx.api = MagicMock()
        ctx.api.get_pledge_stat = AsyncMock(return_value=pd.DataFrame())
        strategy = HolderSyncStrategy(ctx)
        count, date = await strategy._sync_pledge_stat()
        assert count == 0

    @pytest.mark.asyncio
    async def test_api_error(self):
        ctx = MagicMock()
        ctx.api = MagicMock()
        ctx.api.get_pledge_stat = AsyncMock(side_effect=Exception("API Error"))
        strategy = HolderSyncStrategy(ctx)
        count, date = await strategy._sync_pledge_stat()
        assert count == -1

    @pytest.mark.asyncio
    async def test_truncated_saves_partial_without_watermark(self):
        """MAJOR-07: 候选快照分页截断 → 保存部分数据但返回 (-1, actual_date)。

        本层只断言「返回 -1（交由 _run_impl 记失败）+ 部分数据仍被保存」；
        「水位未推进」由 _run_impl 层用例 TestRunImplTruncatedNoWatermark 端到端验证
        （子方法层本就不调用 update_sync_status，在此断言属空转）。
        """
        ctx = MagicMock()
        ctx.api = MagicMock()
        truncated_df = pd.DataFrame({"ts_code": ["000001.SZ"], "end_date": [datetime.date(2024, 6, 14)]})
        truncated_df.attrs["truncated"] = True
        ctx.api.get_pledge_stat = AsyncMock(return_value=truncated_df)
        ctx.cache = MagicMock()
        ctx.cache.financial_dao.save_pledge_stat = AsyncMock()
        strategy = HolderSyncStrategy(ctx)
        strategy._get_effective_trade_date = AsyncMock(return_value=datetime.date(2024, 6, 14))

        count, date = await strategy._sync_pledge_stat()

        assert count == -1
        assert date == datetime.date(2024, 6, 14)
        ctx.cache.financial_dao.save_pledge_stat.assert_awaited_once()
        saved_arg = ctx.cache.financial_dao.save_pledge_stat.await_args.args[0]
        assert saved_arg.attrs.get("truncated") is True

    @pytest.mark.asyncio
    async def test_cancelled(self):
        ctx = MagicMock()
        strategy = HolderSyncStrategy(ctx)
        strategy._cancelled = True
        count, date = await strategy._sync_pledge_stat()
        assert count == -1

    @pytest.mark.asyncio
    async def test_no_synthetic_ann_date(self):
        """MD-001: pledge_stat API does not return ann_date; we must NOT synthesize it."""
        import datetime as _dt

        ctx = MagicMock()
        ctx.processor = MagicMock()
        ctx.processor.trade_calendar.get_latest_trade_date = AsyncMock(return_value=datetime.date(2024, 6, 14))
        ctx.api = MagicMock()
        ctx.api.get_pledge_stat = AsyncMock(
            return_value=pd.DataFrame(
                {
                    "ts_code": ["000001.SZ", "000002.SZ"],
                    "end_date": [_dt.date(2024, 6, 14), _dt.date(2024, 6, 7)],
                    "pledge_ratio": [10.0, 20.0],
                }
            )
        )
        ctx.cache = MagicMock()
        saved_df = None

        async def capture_save(df):
            nonlocal saved_df
            saved_df = df

        ctx.cache.financial_dao.save_pledge_stat = AsyncMock(side_effect=capture_save)
        strategy = HolderSyncStrategy(ctx)
        count, date = await strategy._sync_pledge_stat()
        assert count == 2
        assert saved_df is not None
        # ann_date should NOT be synthesized from end_date
        assert "ann_date" not in saved_df.columns

    @pytest.mark.asyncio
    async def test_preserves_existing_ann_date(self):
        """If Tushare ever returns ann_date, the sync layer preserves it in the DataFrame.

        Note: The DAO layer (save_pledge_stat) currently excludes ann_date from upsert
        columns (see MD-001). If Tushare starts returning ann_date, the DAO exclude
        must be removed for the data to persist. This test verifies sync-layer behavior only.
        """
        import datetime as _dt

        ctx = MagicMock()
        ctx.processor = MagicMock()
        ctx.processor.trade_calendar.get_latest_trade_date = AsyncMock(return_value=datetime.date(2024, 6, 14))
        ctx.api = MagicMock()
        ctx.api.get_pledge_stat = AsyncMock(
            return_value=pd.DataFrame(
                {
                    "ts_code": ["000001.SZ"],
                    "end_date": [_dt.date(2024, 6, 14)],
                    "ann_date": [_dt.date(2024, 6, 16)],
                    "pledge_ratio": [10.0],
                }
            )
        )
        ctx.cache = MagicMock()
        saved_df = None

        async def capture_save(df):
            nonlocal saved_df
            saved_df = df

        ctx.cache.financial_dao.save_pledge_stat = AsyncMock(side_effect=capture_save)
        strategy = HolderSyncStrategy(ctx)
        count, date = await strategy._sync_pledge_stat()
        assert count == 1
        assert saved_df is not None
        assert saved_df.loc[0, "ann_date"] == _dt.date(2024, 6, 16)


class TestHolderSyncShareFloat:
    """Phase 3D：_sync_share_float 单元测试。

    share_float 是事件驱动数据，sync 窗口 [today-90, today+30]，
    单次 API 调用全市场查询，无 pledge_stat 的循环重试逻辑。
    """

    @pytest.mark.asyncio
    async def test_with_data(self):
        ctx = MagicMock()
        ctx.api = MagicMock()
        ctx.api.get_share_float = AsyncMock(
            return_value=pd.DataFrame(
                {
                    "ts_code": ["000001.SZ"],
                    "ann_date": [datetime.date(2024, 6, 1)],
                    "float_date": [datetime.date(2024, 8, 15)],
                    "float_share": [1000.0],
                    "float_ratio": [5.2],
                    "share_type": ["定向增发"],
                }
            )
        )
        ctx.cache = MagicMock()
        ctx.cache.save_share_float = AsyncMock()
        strategy = HolderSyncStrategy(ctx)
        strategy._get_effective_trade_date = AsyncMock(return_value=datetime.date(2024, 6, 14))
        count, date = await strategy._sync_share_float()
        assert count == 1
        assert date == datetime.date(2024, 6, 14)
        ctx.cache.save_share_float.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_truncated_saves_partial_returns_error(self):
        """D03-01：分页截断 → 已抓部分幂等落库，但返回 -1 让上层记失败、不推进水位。"""
        ctx = MagicMock()
        ctx.api = MagicMock()
        truncated_df = pd.DataFrame({"ts_code": ["000001.SZ"], "ann_date": [datetime.date(2024, 6, 1)]})
        truncated_df.attrs["truncated"] = True
        ctx.api.get_share_float = AsyncMock(return_value=truncated_df)
        ctx.cache = MagicMock()
        ctx.cache.save_share_float = AsyncMock()
        strategy = HolderSyncStrategy(ctx)
        strategy._get_effective_trade_date = AsyncMock(return_value=datetime.date(2024, 6, 14))

        count, date = await strategy._sync_share_float()

        assert count == -1
        assert date == datetime.date(2024, 6, 14)
        ctx.cache.save_share_float.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_no_data(self):
        ctx = MagicMock()
        ctx.api = MagicMock()
        ctx.api.get_share_float = AsyncMock(return_value=pd.DataFrame())
        strategy = HolderSyncStrategy(ctx)
        strategy._get_effective_trade_date = AsyncMock(return_value=datetime.date(2024, 6, 14))
        count, date = await strategy._sync_share_float()
        assert count == 0
        assert date == datetime.date(2024, 6, 14)

    @pytest.mark.asyncio
    async def test_api_error(self):
        ctx = MagicMock()
        ctx.api = MagicMock()
        ctx.api.get_share_float = AsyncMock(side_effect=Exception("API Error"))
        strategy = HolderSyncStrategy(ctx)
        strategy._get_effective_trade_date = AsyncMock(return_value=datetime.date(2024, 6, 14))
        count, date = await strategy._sync_share_float()
        assert count == -1
        assert date is None

    @pytest.mark.asyncio
    async def test_cancelled(self):
        ctx = MagicMock()
        strategy = HolderSyncStrategy(ctx)
        strategy._cancelled = True
        strategy._get_effective_trade_date = AsyncMock(return_value=datetime.date(2024, 6, 14))
        count, date = await strategy._sync_share_float()
        assert count == -1
        assert date is None


class TestHolderSyncPledgeDetail:
    """DAT-09：_sync_pledge_detail 单元测试。

    pledge_detail 是事件驱动数据（按公告日期），sync 窗口 [today-90, today]。
    M1(review 730)：单次 API 限量 1000 行，按交易日逐日拉取规避截断。
    """

    def _make_ctx_with_trade_dates(self, trade_dates):
        ctx = MagicMock()
        ctx.api = MagicMock()
        ctx.processor = MagicMock()
        ctx.processor.trade_calendar = MagicMock()
        ctx.processor.trade_calendar.get_trade_dates = AsyncMock(return_value=trade_dates)
        ctx.cache = MagicMock()
        ctx.cache.save_pledge_detail = AsyncMock()
        return ctx

    @pytest.mark.asyncio
    async def test_with_data(self):
        ctx = self._make_ctx_with_trade_dates([datetime.date(2024, 6, 28)])
        ctx.api.get_pledge_detail = AsyncMock(
            return_value=pd.DataFrame(
                {
                    "ts_code": ["000001.SZ"],
                    "ann_date": [datetime.date(2024, 6, 28)],
                    "holder_name": ["张三"],
                    "pledge_amount": [1000000.0],
                    "start_date": [datetime.date(2024, 5, 1)],
                    "end_date": [datetime.date(2024, 6, 30)],
                }
            )
        )
        strategy = HolderSyncStrategy(ctx)
        strategy._get_effective_trade_date = AsyncMock(return_value=datetime.date(2024, 6, 30))
        count, date = await strategy._sync_pledge_detail()
        assert count == 1
        assert date == datetime.date(2024, 6, 30)
        # 按日拉取：ann_date 参数传入单个交易日
        ctx.api.get_pledge_detail.assert_awaited_once_with(ann_date="20240628")
        ctx.cache.save_pledge_detail.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_merges_multiple_trade_dates(self):
        """多交易日数据合并为单次 save，避免逐日批量写入。"""
        ctx = self._make_ctx_with_trade_dates([datetime.date(2024, 6, 27), datetime.date(2024, 6, 28)])
        ctx.api.get_pledge_detail = AsyncMock(
            return_value=pd.DataFrame(
                {
                    "ts_code": ["000001.SZ"],
                    "ann_date": [datetime.date(2024, 6, 28)],
                    "holder_name": ["张三"],
                    "pledge_amount": [1000000.0],
                    "start_date": [datetime.date(2024, 5, 1)],
                    "end_date": [datetime.date(2024, 6, 30)],
                }
            )
        )
        strategy = HolderSyncStrategy(ctx)
        strategy._get_effective_trade_date = AsyncMock(return_value=datetime.date(2024, 6, 30))
        count, date = await strategy._sync_pledge_detail()
        assert count == 2  # 两个交易日各 1 行合并
        assert date == datetime.date(2024, 6, 30)
        ctx.api.get_pledge_detail.assert_has_awaits([call(ann_date="20240627"), call(ann_date="20240628")])
        ctx.cache.save_pledge_detail.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_partial_day_failure_continues(self):
        """单日 API 失败不中断整批：其余日期数据仍保存，但不推进成功水位。

        D03-08：90 天窗口内任一日失败即存在缺口，已抓分片继续落库（UPSERT 幂等），
        但返回 (-1, None) 让 _run_impl 记失败、不推进 pledge_detail 水位（R21/R22）。
        """
        good_df = pd.DataFrame({"ts_code": ["000001.SZ"], "ann_date": [datetime.date(2024, 6, 28)]})
        ctx = self._make_ctx_with_trade_dates([datetime.date(2024, 6, 27), datetime.date(2024, 6, 28)])
        ctx.api.get_pledge_detail = AsyncMock(side_effect=[Exception("day1 down"), good_df])
        strategy = HolderSyncStrategy(ctx)
        strategy._get_effective_trade_date = AsyncMock(return_value=datetime.date(2024, 6, 30))

        count, date = await strategy._sync_pledge_detail()

        assert count == -1
        assert date is None
        assert ctx.api.get_pledge_detail.await_count == 2
        # 已抓分片仍落库，等待下次重跑补齐失败日。
        ctx.cache.save_pledge_detail.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_all_days_failed_returns_failure(self):
        """全部日期 API 失败：返回 (-1, None) 等待整批重跑（对齐 _sync_pledge_stat）。"""
        ctx = self._make_ctx_with_trade_dates([datetime.date(2024, 6, 27), datetime.date(2024, 6, 28)])
        ctx.api.get_pledge_detail = AsyncMock(side_effect=Exception("api down"))
        strategy = HolderSyncStrategy(ctx)
        strategy._get_effective_trade_date = AsyncMock(return_value=datetime.date(2024, 6, 30))

        count, date = await strategy._sync_pledge_detail()

        assert count == -1
        assert date is None
        ctx.cache.save_pledge_detail.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_falls_back_to_natural_days_without_calendar(self):
        """交易日历不可用时回退自然日循环（processor 为 None）。"""
        ctx = MagicMock()
        ctx.processor = None  # weakref 失效场景：无交易日历 → 走自然日回退
        ctx.api = MagicMock()
        ctx.api.get_pledge_detail = AsyncMock(
            return_value=pd.DataFrame(
                {
                    "ts_code": ["000001.SZ"],
                    "ann_date": [datetime.date(2024, 6, 28)],
                    "holder_name": ["张三"],
                    "pledge_amount": [1000000.0],
                    "start_date": [datetime.date(2024, 5, 1)],
                    "end_date": [datetime.date(2024, 6, 30)],
                }
            )
        )
        ctx.cache = MagicMock()
        ctx.cache.save_pledge_detail = AsyncMock()
        strategy = HolderSyncStrategy(ctx)
        strategy._get_effective_trade_date = AsyncMock(return_value=datetime.date(2024, 6, 30))
        count, date = await strategy._sync_pledge_detail()
        assert count > 0
        assert date == datetime.date(2024, 6, 30)
        ctx.cache.save_pledge_detail.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_no_data(self):
        ctx = self._make_ctx_with_trade_dates([datetime.date(2024, 6, 28)])
        ctx.api.get_pledge_detail = AsyncMock(return_value=pd.DataFrame())
        strategy = HolderSyncStrategy(ctx)
        strategy._get_effective_trade_date = AsyncMock(return_value=datetime.date(2024, 6, 30))
        count, date = await strategy._sync_pledge_detail()
        assert count == 0
        assert date == datetime.date(2024, 6, 30)
        ctx.cache.save_pledge_detail.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_api_error(self):
        ctx = self._make_ctx_with_trade_dates([datetime.date(2024, 6, 28)])
        ctx.api.get_pledge_detail = AsyncMock(side_effect=Exception("API Error"))
        strategy = HolderSyncStrategy(ctx)
        strategy._get_effective_trade_date = AsyncMock(return_value=datetime.date(2024, 6, 30))
        count, date = await strategy._sync_pledge_detail()
        assert count == -1
        assert date is None

    @pytest.mark.asyncio
    async def test_cancelled(self):
        ctx = MagicMock()
        strategy = HolderSyncStrategy(ctx)
        strategy._cancelled = True
        strategy._get_effective_trade_date = AsyncMock(return_value=datetime.date(2024, 6, 30))
        count, date = await strategy._sync_pledge_detail()
        assert count == -1
        assert date is None

    @pytest.mark.asyncio
    async def test_host_cancel_mid_batch_saves_partial_without_watermark(self):
        """D03-08：仅置位 context.cancel_event（不调 cancel()）也须中途中止。

        第 1 天抓取成功后宿主信号置位：第 2 天不再发请求，已抓分片落库，但返回
        (-1, None) 不推进 pledge_detail 成功水位。
        """
        ctx = self._make_ctx_with_trade_dates([datetime.date(2024, 6, 27), datetime.date(2024, 6, 28)])
        ctx.cancel_event = asyncio.Event()
        good_df = pd.DataFrame({"ts_code": ["000001.SZ"], "ann_date": [datetime.date(2024, 6, 27)]})

        async def _fetch_then_cancel(ann_date):
            ctx.cancel_event.set()
            return good_df

        ctx.api.get_pledge_detail = AsyncMock(side_effect=_fetch_then_cancel)
        strategy = HolderSyncStrategy(ctx)
        strategy._get_effective_trade_date = AsyncMock(return_value=datetime.date(2024, 6, 30))

        count, date = await strategy._sync_pledge_detail()

        assert count == -1
        assert date is None
        assert ctx.api.get_pledge_detail.await_count == 1
        ctx.cache.save_pledge_detail.assert_awaited_once()


class TestHolderSyncSyncStkHoldernumber:
    @pytest.mark.asyncio
    async def test_with_data(self):
        ctx = MagicMock()
        ctx.api = MagicMock()
        ctx.api.get_stk_holdernumber = AsyncMock(
            return_value=pd.DataFrame(
                {
                    "ts_code": ["000001.SZ"],
                    "end_date": ["20240331"],
                }
            )
        )
        ctx.cache = MagicMock()
        ctx.cache.holder_dao.save_holder_number = AsyncMock()
        strategy = HolderSyncStrategy(ctx)
        result = await strategy._sync_stk_holdernumber("20240331")
        assert result == 1

    @pytest.mark.asyncio
    async def test_empty(self):
        ctx = MagicMock()
        ctx.api = MagicMock()
        ctx.api.get_stk_holdernumber = AsyncMock(return_value=pd.DataFrame())
        strategy = HolderSyncStrategy(ctx)
        result = await strategy._sync_stk_holdernumber("20240331")
        assert result == 0

    @pytest.mark.asyncio
    async def test_none(self):
        ctx = MagicMock()
        ctx.api = MagicMock()
        ctx.api.get_stk_holdernumber = AsyncMock(return_value=None)
        strategy = HolderSyncStrategy(ctx)
        result = await strategy._sync_stk_holdernumber("20240331")
        assert result == 0

    @pytest.mark.asyncio
    async def test_error(self):
        ctx = MagicMock()
        ctx.api = MagicMock()
        ctx.api.get_stk_holdernumber = AsyncMock(side_effect=Exception("API Error"))
        strategy = HolderSyncStrategy(ctx)
        result = await strategy._sync_stk_holdernumber("20240331")
        assert result == -1

    @pytest.mark.asyncio
    async def test_truncated_saves_partial_without_watermark(self):
        """MAJOR-07: 分页中途失败（attrs['truncated']=True）→ 保存部分数据但返回 -1。

        本层只断言「返回 -1（交由 _run_impl 记失败）+ 部分数据仍被保存」；
        「水位未推进」由 _run_impl 层用例 TestRunImplTruncatedNoWatermark 端到端验证
        （子方法层本就不调用 update_sync_status，在此断言属空转）。
        """
        ctx = MagicMock()
        ctx.api = MagicMock()
        truncated_df = pd.DataFrame({"ts_code": ["000001.SZ"], "end_date": ["20240331"]})
        truncated_df.attrs["truncated"] = True
        ctx.api.get_stk_holdernumber = AsyncMock(return_value=truncated_df)
        ctx.cache = MagicMock()
        ctx.cache.holder_dao.save_holder_number = AsyncMock()
        strategy = HolderSyncStrategy(ctx)

        result = await strategy._sync_stk_holdernumber("20240331")

        assert result == -1
        ctx.cache.holder_dao.save_holder_number.assert_awaited_once()
        saved_arg = ctx.cache.holder_dao.save_holder_number.await_args.args[0]
        assert saved_arg.attrs.get("truncated") is True


class TestHolderSyncSyncTop10Holders:
    @pytest.mark.asyncio
    async def test_no_stocks(self):
        ctx = MagicMock()
        ctx.cache = MagicMock()
        ctx.cache.stock_dao.get_stock_basic = AsyncMock(return_value=pd.DataFrame())
        strategy = HolderSyncStrategy(ctx)
        result = await strategy._sync_top10_holders("20240331")
        assert result == -1

    @pytest.mark.asyncio
    async def test_all_already_synced(self):
        ctx = MagicMock()
        ctx.cache = MagicMock()
        ctx.cache.stock_dao.get_stock_basic = AsyncMock(
            return_value=pd.DataFrame(
                {
                    "ts_code": ["000001.SZ"],
                }
            )
        )
        strategy = HolderSyncStrategy(ctx)
        strategy._get_existing_top10_ts_codes = AsyncMock(return_value={"000001.SZ"})
        result = await strategy._sync_top10_holders("20240331")
        assert result == 0

    @pytest.mark.asyncio
    async def test_with_data(self):
        ctx = MagicMock()
        ctx.cache = MagicMock()
        ctx.cache.stock_dao.get_stock_basic = AsyncMock(
            return_value=pd.DataFrame(
                {
                    "ts_code": ["000001.SZ"],
                }
            )
        )
        ctx.cache.holder_dao.save_top10_holders = AsyncMock()
        ctx.api = MagicMock()
        ctx.api.get_top10_holders = AsyncMock(
            return_value=pd.DataFrame(
                {
                    "ts_code": ["000001.SZ"],
                    "holder_name": ["Test"],
                }
            )
        )
        strategy = HolderSyncStrategy(ctx)
        strategy._get_existing_top10_ts_codes = AsyncMock(return_value=set())
        result = await strategy._sync_top10_holders("20240331")
        assert result >= 0


class TestHolderSyncStkHoldertrade:
    """Phase 3E：_sync_stk_holdertrade 单元测试。

    stk_holdertrade 是事件驱动数据，sync 窗口 [today-90, today]，
    单次 API 调用全市场查询，无 pledge_stat 的循环重试逻辑。
    """

    @pytest.mark.asyncio
    async def test_with_data(self):
        ctx = MagicMock()
        ctx.api = MagicMock()
        ctx.api.get_stk_holdertrade = AsyncMock(
            return_value=pd.DataFrame(
                {
                    "ts_code": ["000001.SZ"],
                    "ann_date": [datetime.date(2024, 6, 1)],
                    "holder_name": ["张三"],
                    "holder_type": ["G"],
                    "in_de": ["IN"],
                    "change_vol": [10000.0],
                    "change_ratio": [0.5],
                    "after_share": [1000000.0],
                    "after_ratio": [50.0],
                }
            )
        )
        ctx.cache = MagicMock()
        ctx.cache.save_stk_holdertrade = AsyncMock()
        strategy = HolderSyncStrategy(ctx)
        strategy._get_effective_trade_date = AsyncMock(return_value=datetime.date(2024, 6, 14))
        count, date = await strategy._sync_stk_holdertrade()
        assert count == 1
        assert date == datetime.date(2024, 6, 14)
        ctx.cache.save_stk_holdertrade.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_truncated_saves_partial_returns_error(self):
        """D03-01：分页截断 → 已抓部分幂等落库，但返回 -1 让上层记失败、不推进水位。"""
        ctx = MagicMock()
        ctx.api = MagicMock()
        truncated_df = pd.DataFrame({"ts_code": ["000001.SZ"], "ann_date": [datetime.date(2024, 6, 1)]})
        truncated_df.attrs["truncated"] = True
        ctx.api.get_stk_holdertrade = AsyncMock(return_value=truncated_df)
        ctx.cache = MagicMock()
        ctx.cache.save_stk_holdertrade = AsyncMock()
        strategy = HolderSyncStrategy(ctx)
        strategy._get_effective_trade_date = AsyncMock(return_value=datetime.date(2024, 6, 14))

        count, date = await strategy._sync_stk_holdertrade()

        assert count == -1
        assert date == datetime.date(2024, 6, 14)
        ctx.cache.save_stk_holdertrade.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_no_data(self):
        ctx = MagicMock()
        ctx.api = MagicMock()
        ctx.api.get_stk_holdertrade = AsyncMock(return_value=pd.DataFrame())
        strategy = HolderSyncStrategy(ctx)
        strategy._get_effective_trade_date = AsyncMock(return_value=datetime.date(2024, 6, 14))
        count, date = await strategy._sync_stk_holdertrade()
        assert count == 0
        assert date == datetime.date(2024, 6, 14)

    @pytest.mark.asyncio
    async def test_api_error(self):
        ctx = MagicMock()
        ctx.api = MagicMock()
        ctx.api.get_stk_holdertrade = AsyncMock(side_effect=Exception("API Error"))
        strategy = HolderSyncStrategy(ctx)
        strategy._get_effective_trade_date = AsyncMock(return_value=datetime.date(2024, 6, 14))
        count, date = await strategy._sync_stk_holdertrade()
        assert count == -1
        assert date is None

    @pytest.mark.asyncio
    async def test_cancelled(self):
        ctx = MagicMock()
        strategy = HolderSyncStrategy(ctx)
        strategy._cancelled = True
        strategy._get_effective_trade_date = AsyncMock(return_value=datetime.date(2024, 6, 14))
        count, date = await strategy._sync_stk_holdertrade()
        assert count == -1
        assert date is None


class TestHolderSyncGetEffectiveTradeDateNone:
    @pytest.mark.asyncio
    async def test_none_return_falls_back(self):
        ctx = MagicMock()
        ctx.processor = MagicMock()
        ctx.processor.trade_calendar.get_latest_trade_date = AsyncMock(return_value=None)
        ctx.processor.cache.quote_dao.get_latest_trade_date = AsyncMock(return_value=datetime.date(2024, 6, 14))
        strategy = HolderSyncStrategy(ctx)
        result = await strategy._get_effective_trade_date()
        assert result == datetime.date(2024, 6, 14)


class TestHolderSyncRunErrorPaths:
    @pytest.mark.asyncio
    async def test_stk_holdernumber_error_accumulates(self):
        ctx = MagicMock()
        ctx.cache = MagicMock()
        ctx.cache.sync_dao.update_sync_status = AsyncMock()
        ctx.api = MagicMock()
        strategy = HolderSyncStrategy(ctx)
        strategy._sync_stk_holdernumber = AsyncMock(return_value=-1)
        strategy._sync_top10_holders = AsyncMock(return_value=20)
        strategy._sync_pledge_stat = AsyncMock(return_value=(5, datetime.date(2024, 6, 14)))
        result = await strategy.run()
        assert result is not None

    @pytest.mark.asyncio
    async def test_top10_holders_error_accumulates(self):
        ctx = MagicMock()
        ctx.cache = MagicMock()
        ctx.cache.sync_dao.update_sync_status = AsyncMock()
        ctx.api = MagicMock()
        strategy = HolderSyncStrategy(ctx)
        strategy._sync_stk_holdernumber = AsyncMock(return_value=10)
        strategy._sync_top10_holders = AsyncMock(return_value=-1)
        strategy._sync_pledge_stat = AsyncMock(return_value=(5, datetime.date(2024, 6, 14)))
        result = await strategy.run()
        assert result is not None

    @pytest.mark.asyncio
    async def test_pledge_stat_error_accumulates(self):
        ctx = MagicMock()
        ctx.cache = MagicMock()
        ctx.cache.sync_dao.update_sync_status = AsyncMock()
        ctx.api = MagicMock()
        strategy = HolderSyncStrategy(ctx)
        strategy._sync_stk_holdernumber = AsyncMock(return_value=10)
        strategy._sync_top10_holders = AsyncMock(return_value=20)
        strategy._sync_pledge_stat = AsyncMock(return_value=(-1, None))
        result = await strategy.run()
        assert result is not None

    @pytest.mark.asyncio
    async def test_max_errors_sets_partial(self):
        ctx = MagicMock()
        ctx.cache = MagicMock()
        ctx.cache.sync_dao.update_sync_status = AsyncMock()
        ctx.api = MagicMock()
        strategy = HolderSyncStrategy(ctx)
        strategy._sync_stk_holdernumber = AsyncMock(return_value=-1)
        strategy._sync_top10_holders = AsyncMock(return_value=-1)
        strategy._sync_pledge_stat = AsyncMock(return_value=(-1, None))
        result = await strategy.run()
        assert result.status == "partial"

    @pytest.mark.asyncio
    async def test_cancelled_during_run(self):
        ctx = MagicMock()
        ctx.cache = MagicMock()
        ctx.cache.sync_dao.update_sync_status = AsyncMock()
        ctx.api = MagicMock()
        strategy = HolderSyncStrategy(ctx)
        strategy._sync_stk_holdernumber = AsyncMock(return_value=10)
        strategy._sync_top10_holders = AsyncMock(return_value=20)
        strategy._sync_pledge_stat = AsyncMock(return_value=(5, datetime.date(2024, 6, 14)))
        check_count = 0

        def fake_check(result):
            nonlocal check_count
            check_count += 1
            if check_count >= 2:
                strategy._cancelled = True
                return True
            return False

        strategy._check_cancelled = fake_check
        result = await strategy.run()
        assert result.status == "cancelled"

    @pytest.mark.asyncio
    async def test_top_level_exception(self):
        ctx = MagicMock()
        ctx.cache = MagicMock()
        ctx.cache.sync_dao.update_sync_status = AsyncMock()
        ctx.api = MagicMock()
        strategy = HolderSyncStrategy(ctx)
        strategy._sync_stk_holdernumber = AsyncMock(side_effect=RuntimeError("unexpected"))
        result = await strategy.run()
        assert result.status == "failed"

    @pytest.mark.asyncio
    async def test_pledge_stat_zero_count_no_update(self):
        ctx = MagicMock()
        ctx.cache = MagicMock()
        ctx.cache.sync_dao.update_sync_status = AsyncMock()
        ctx.api = MagicMock()
        strategy = HolderSyncStrategy(ctx)
        strategy._sync_stk_holdernumber = AsyncMock(return_value=10)
        strategy._sync_top10_holders = AsyncMock(return_value=20)
        strategy._sync_pledge_stat = AsyncMock(return_value=(0, None))
        result = await strategy.run()
        assert result is not None


class TestHolderSyncTop10ErrorPaths:
    @pytest.mark.asyncio
    async def test_consecutive_errors_abort(self):
        ctx = MagicMock()
        ctx.cache = MagicMock()
        ctx.cache.stock_dao.get_stock_basic = AsyncMock(
            return_value=pd.DataFrame({"ts_code": [f"00000{i}.SZ" for i in range(10)]})
        )
        ctx.cache.holder_dao.save_top10_holders = AsyncMock()
        ctx.api = MagicMock()
        ctx.api.get_top10_holders = AsyncMock(side_effect=Exception("API error"))
        strategy = HolderSyncStrategy(ctx)
        strategy._get_existing_top10_ts_codes = AsyncMock(return_value=set())
        result = await strategy._sync_top10_holders("20240331")
        assert result == -1

    @pytest.mark.asyncio
    async def test_rate_limit_error_counted(self):
        ctx = MagicMock()
        ctx.cache = MagicMock()
        ctx.cache.stock_dao.get_stock_basic = AsyncMock(
            return_value=pd.DataFrame(
                {
                    "ts_code": [
                        "000001.SZ",
                        "000002.SZ",
                        "000003.SZ",
                        "000004.SZ",
                        "000005.SZ",
                        "000006.SZ",
                    ]
                }
            )
        )
        ctx.cache.holder_dao.save_top10_holders = AsyncMock()
        ctx.api = MagicMock()
        ctx.api.get_top10_holders = AsyncMock(side_effect=Exception("每分钟最多访问"))
        strategy = HolderSyncStrategy(ctx)
        strategy._get_existing_top10_ts_codes = AsyncMock(return_value=set())
        result = await strategy._sync_top10_holders("20240331")
        assert result == -1

    @pytest.mark.asyncio
    async def test_outer_exception_returns_minus_one(self):
        ctx = MagicMock()
        ctx.cache = MagicMock()
        ctx.cache.stock_dao.get_stock_basic = AsyncMock(side_effect=RuntimeError("DB error"))
        strategy = HolderSyncStrategy(ctx)
        result = await strategy._sync_top10_holders("20240331")
        assert result == -1


class TestHolderSyncTop10ProgressAndCheckpoint:
    @pytest.mark.asyncio
    async def test_progress_logging_at_interval(self):
        codes = [f"{i:06d}.SZ" for i in range(1, 250)]
        ctx = MagicMock()
        ctx.cache = MagicMock()
        ctx.cache.stock_dao.get_stock_basic = AsyncMock(return_value=pd.DataFrame({"ts_code": codes}))
        ctx.cache.holder_dao.save_top10_holders = AsyncMock()
        ctx.api = MagicMock()
        ctx.api.get_top10_holders = AsyncMock(
            return_value=pd.DataFrame({"ts_code": ["000001.SZ"], "holder_name": ["Test"]})
        )
        ctx.api._api_limiters = {}
        strategy = HolderSyncStrategy(ctx)
        strategy._get_existing_top10_ts_codes = AsyncMock(return_value=set())
        result = await strategy._sync_top10_holders("20240331")
        assert result >= 0

    @pytest.mark.asyncio
    async def test_checkpoint_save_triggered(self):
        codes = [f"{i:06d}.SZ" for i in range(1, 10)]
        ctx = MagicMock()
        ctx.cache = MagicMock()
        ctx.cache.stock_dao.get_stock_basic = AsyncMock(return_value=pd.DataFrame({"ts_code": codes}))
        ctx.cache.holder_dao.save_top10_holders = AsyncMock()
        ctx.api = MagicMock()
        big_df = pd.DataFrame(
            {
                "ts_code": [f"{i:06d}.SZ" for i in range(1000)],
                "holder_name": ["Test"] * 1000,
            }
        )
        ctx.api.get_top10_holders = AsyncMock(return_value=big_df)
        ctx.api._api_limiters = {}
        strategy = HolderSyncStrategy(ctx)
        strategy._get_existing_top10_ts_codes = AsyncMock(return_value=set())
        result = await strategy._sync_top10_holders("20240331")
        assert result >= 0

    @pytest.mark.asyncio
    async def test_progress_with_rate_limiter(self):
        codes = [f"{i:06d}.SZ" for i in range(1, 250)]
        ctx = MagicMock()
        ctx.cache = MagicMock()
        ctx.cache.stock_dao.get_stock_basic = AsyncMock(return_value=pd.DataFrame({"ts_code": codes}))
        ctx.cache.holder_dao.save_top10_holders = AsyncMock()
        ctx.api = MagicMock()
        ctx.api.get_top10_holders = AsyncMock(
            return_value=pd.DataFrame({"ts_code": ["000001.SZ"], "holder_name": ["Test"]})
        )
        mock_limiter = MagicMock()
        mock_limiter.current_rate_per_min = 120.0
        ctx.api._api_limiters = {"top10_holders": mock_limiter}
        strategy = HolderSyncStrategy(ctx)
        strategy._get_existing_top10_ts_codes = AsyncMock(return_value=set())
        result = await strategy._sync_top10_holders("20240331")
        assert result >= 0


class TestHolderSyncOneTablePermission:
    @pytest.mark.asyncio
    async def test_permission_error(self):
        ctx = MagicMock()
        save_func = AsyncMock()
        api_func = AsyncMock(side_effect=Exception("permission denied"))
        strategy = HolderSyncStrategy(ctx)
        result = await strategy._sync_one_table(api_func, save_func, "test_table", "20240331")
        assert result == -1

    @pytest.mark.asyncio
    async def test_jifen_error(self):
        ctx = MagicMock()
        save_func = AsyncMock()
        api_func = AsyncMock(side_effect=Exception("积分不足"))
        strategy = HolderSyncStrategy(ctx)
        result = await strategy._sync_one_table(api_func, save_func, "test_table", "20240331")
        assert result == -1


class TestHolderSyncPledgeStatErrorPaths:
    @pytest.mark.asyncio
    async def test_permission_error(self):
        ctx = MagicMock()
        ctx.api = MagicMock()
        ctx.api.get_pledge_stat = AsyncMock(side_effect=Exception("permission denied"))
        ctx.cache = MagicMock()
        strategy = HolderSyncStrategy(ctx)
        strategy._get_effective_trade_date = AsyncMock(return_value=datetime.date(2024, 6, 14))
        count, date = await strategy._sync_pledge_stat()
        assert count == -1

    @pytest.mark.asyncio
    async def test_outer_exception(self):
        ctx = MagicMock()
        ctx.api = MagicMock()
        ctx.cache = MagicMock()
        strategy = HolderSyncStrategy(ctx)
        strategy._get_effective_trade_date = AsyncMock(side_effect=RuntimeError("unexpected"))
        count, date = await strategy._sync_pledge_stat()
        assert count == -1

    @pytest.mark.asyncio
    async def test_api_error_continues_retry(self):
        ctx = MagicMock()
        ctx.api = MagicMock()
        call_count = 0

        async def mock_pledge(*args, **kwargs):
            nonlocal call_count
            call_count += 1
            if call_count <= 2:
                raise Exception("temporary error")
            return pd.DataFrame({"ts_code": ["000001.SZ"], "end_date": [datetime.date(2024, 6, 14)]})

        ctx.api.get_pledge_stat = AsyncMock(side_effect=mock_pledge)
        ctx.cache = MagicMock()
        ctx.cache.financial_dao.save_pledge_stat = AsyncMock()
        strategy = HolderSyncStrategy(ctx)
        strategy._get_effective_trade_date = AsyncMock(return_value=datetime.date(2024, 6, 14))
        count, date = await strategy._sync_pledge_stat()
        assert count >= 0


class TestHolderSyncGetRecentQuarterEndsEdge:
    def test_count_one(self):
        result = HolderSyncStrategy._get_recent_quarter_ends(count=1)
        assert len(result) <= 1

    def test_count_large(self):
        result = HolderSyncStrategy._get_recent_quarter_ends(count=10)
        assert len(result) <= 10


class TestHolderSyncRunEngineDisposedError:
    """R5 举一反三 fix: EngineDisposedError 必须 raise 让调用方感知，不可 swallow"""

    @pytest.mark.asyncio
    async def test_run_reraises_engine_disposed(self):
        ctx = MagicMock()
        ctx.cache = MagicMock()
        ctx.cache.engine = MagicMock()
        strategy = HolderSyncStrategy(ctx)
        strategy._get_recent_quarter_ends = MagicMock(return_value=["20240331"])

        async def mock_sync(qe):
            raise EngineDisposedError("Engine disposed")

        strategy._sync_stk_holdernumber = mock_sync
        with pytest.raises(EngineDisposedError) as exc_info:
            await strategy._run_impl()
        assert "disposed" in str(exc_info.value)


# =============================================================================
# Task 5.4: 补 data/sync/holder.py 测试（覆盖率 76% → ≥80%）
# 覆盖路径：R5 守卫 / R2 守卫 / TushareAPIPermissionError / severity 分支 /
#           跨年边界 / rate_limit_hits / cancel_event 长任务退出 / 数据场景
# =============================================================================


class TestR5EngineDisposedReraises:
    """R5 守卫：所有 sync handler 必须将 EngineDisposedError 透传 raise，不可 swallow。"""

    @pytest.mark.asyncio
    async def test_sync_stk_holdernumber_reraises(self):
        """_sync_stk_holdernumber 在 API 抛 EngineDisposedError 时必须 raise。"""
        ctx = MagicMock()
        ctx.api = MagicMock()
        ctx.api.get_stk_holdernumber = AsyncMock(side_effect=EngineDisposedError("disposed"))
        strategy = HolderSyncStrategy(ctx)
        with pytest.raises(EngineDisposedError) as exc_info:
            await strategy._sync_stk_holdernumber("20240331")
        assert "disposed" in str(exc_info.value)

    @pytest.mark.asyncio
    async def test_sync_one_table_reraises(self):
        """_sync_one_table 在 API 抛 EngineDisposedError 时必须 raise。"""
        ctx = MagicMock()
        save_func = AsyncMock()
        api_func = AsyncMock(side_effect=EngineDisposedError("disposed"))
        strategy = HolderSyncStrategy(ctx)
        with pytest.raises(EngineDisposedError) as exc_info:
            await strategy._sync_one_table(api_func, save_func, "test_table", "20240331")
        assert "disposed" in str(exc_info.value)

    @pytest.mark.asyncio
    async def test_sync_pledge_stat_reraises_in_api_call(self):
        """_sync_pledge_stat 在 API 调用抛 EngineDisposedError 时的现状行为测试。

        源码缺陷（R5 违规，登记为独立技术债）：
        `_sync_pledge_stat` 的 `except EngineDisposedError: raise`（holder.py:663-664）
        位于 inner try（for retry 循环内），reraise 后被 outer `except Exception as e`
        （holder.py:753）捕获。由于 classify_severity(EngineDisposedError) 返回
        "operational"（非 "system"），outer handler 走 else 分支记 error 日志并返回 -1，
        未 reraise。对比 _sync_share_float/_sync_stk_holdertrade 的
        `except EngineDisposedError: raise` 位于 outer try 层级，正确 reraise。

        R5 根因修复（PR #377）：classify_severity 现将 EngineDisposedError 归为 "system"，
        outer handler 的 `if severity == "system": raise` 触发，EngineDisposedError 正确传播。
        此测试验证根因修复后的 R5 合规行为。
        """
        ctx = MagicMock()
        ctx.api = MagicMock()
        ctx.api.get_pledge_stat = AsyncMock(side_effect=EngineDisposedError("disposed"))
        strategy = HolderSyncStrategy(ctx)
        strategy._get_effective_trade_date = AsyncMock(return_value=datetime.date(2024, 6, 14))
        with pytest.raises(EngineDisposedError) as exc_info:
            await strategy._sync_pledge_stat()
        assert "disposed" in str(exc_info.value)

    @pytest.mark.asyncio
    async def test_sync_share_float_reraises(self):
        """_sync_share_float 在 API 抛 EngineDisposedError 时必须 raise。"""
        ctx = MagicMock()
        ctx.api = MagicMock()
        ctx.api.get_share_float = AsyncMock(side_effect=EngineDisposedError("disposed"))
        strategy = HolderSyncStrategy(ctx)
        strategy._get_effective_trade_date = AsyncMock(return_value=datetime.date(2024, 6, 14))
        with pytest.raises(EngineDisposedError) as exc_info:
            await strategy._sync_share_float()
        assert "disposed" in str(exc_info.value)

    @pytest.mark.asyncio
    async def test_sync_stk_holdertrade_reraises(self):
        """_sync_stk_holdertrade 在 API 抛 EngineDisposedError 时必须 raise。"""
        ctx = MagicMock()
        ctx.api = MagicMock()
        ctx.api.get_stk_holdertrade = AsyncMock(side_effect=EngineDisposedError("disposed"))
        strategy = HolderSyncStrategy(ctx)
        strategy._get_effective_trade_date = AsyncMock(return_value=datetime.date(2024, 6, 14))
        with pytest.raises(EngineDisposedError) as exc_info:
            await strategy._sync_stk_holdertrade()
        assert "disposed" in str(exc_info.value)

    @pytest.mark.asyncio
    async def test_get_existing_top10_ts_codes_reraises(self):
        """_get_existing_top10_ts_codes 在 DB 查询抛 EngineDisposedError 时必须 raise。"""
        ctx = MagicMock()
        ctx.cache = MagicMock()
        ctx.cache.get_existing_top10_ts_codes = AsyncMock(side_effect=EngineDisposedError("disposed"))
        strategy = HolderSyncStrategy(ctx)
        with pytest.raises(EngineDisposedError) as exc_info:
            await strategy._get_existing_top10_ts_codes("20240331")
        assert "disposed" in str(exc_info.value)

    @pytest.mark.asyncio
    async def test_save_top10_checkpoint_reraises(self):
        """_save_top10_checkpoint 在 save 抛 EngineDisposedError 时必须 raise。"""
        ctx = MagicMock()
        ctx.cache = MagicMock()
        ctx.cache.holder_dao.save_top10_holders = AsyncMock(side_effect=EngineDisposedError("disposed"))
        strategy = HolderSyncStrategy(ctx)
        dfs = [pd.DataFrame({"ts_code": ["000001.SZ"], "holder_name": ["Test"]})]
        with pytest.raises(EngineDisposedError) as exc_info:
            await strategy._save_top10_checkpoint(dfs, "20240331")
        assert "disposed" in str(exc_info.value)

    @pytest.mark.asyncio
    async def test_sync_top10_holders_reraises_in_iteration(self):
        """_sync_top10_holders 在 per-stock 迭代中 EngineDisposedError 必须从外层 raise。"""
        ctx = MagicMock()
        ctx.cache = MagicMock()
        ctx.cache.stock_dao.get_stock_basic = AsyncMock(
            return_value=pd.DataFrame({"ts_code": ["000001.SZ", "000002.SZ"]})
        )
        ctx.api = MagicMock()
        ctx.api.get_top10_holders = AsyncMock(side_effect=EngineDisposedError("disposed"))
        strategy = HolderSyncStrategy(ctx)
        strategy._get_existing_top10_ts_codes = AsyncMock(return_value=set())
        with pytest.raises(EngineDisposedError) as exc_info:
            await strategy._sync_top10_holders("20240331")
        assert "disposed" in str(exc_info.value)

    @pytest.mark.asyncio
    async def test_sync_pledge_stat_permission_recording_engine_disposed(self):
        """D2-03：inner 循环不再吞权限异常 → outer handler 记录状态时 R5 必须传播。

        权限拒绝立即从 retry 循环 raise，进入 outer `except TushareAPIPermissionError`
        记录 skipped_permission；update_sync_status 抛 EngineDisposedError 时必须向上传播。
        """
        ctx = MagicMock()
        ctx.api = MagicMock()
        ctx.api.get_pledge_stat = AsyncMock(side_effect=TushareAPIPermissionError("test_api", "no perm"))
        ctx.cache = MagicMock()
        ctx.cache.sync_dao.update_sync_status = AsyncMock(side_effect=EngineDisposedError("disposed"))
        strategy = HolderSyncStrategy(ctx)
        strategy._get_effective_trade_date = AsyncMock(return_value=datetime.date(2024, 6, 14))
        with pytest.raises(EngineDisposedError) as exc_info:
            await strategy._sync_pledge_stat()
        assert "disposed" in str(exc_info.value)

    @pytest.mark.asyncio
    async def test_sync_share_float_permission_recording_engine_disposed(self):
        """R5 守卫：_sync_share_float 在 TushareAPIPermissionError 后记录状态时若 update_sync_status 抛
        EngineDisposedError，必须向上传播（不能吞没），避免在 disposed 引擎上继续操作。
        """
        ctx = MagicMock()
        ctx.api = MagicMock()
        ctx.api.get_share_float = AsyncMock(side_effect=TushareAPIPermissionError("test_api", "no perm"))
        ctx.cache = MagicMock()
        ctx.cache.sync_dao.update_sync_status = AsyncMock(side_effect=EngineDisposedError("disposed"))
        strategy = HolderSyncStrategy(ctx)
        strategy._get_effective_trade_date = AsyncMock(return_value=datetime.date(2024, 6, 14))
        with pytest.raises(EngineDisposedError) as exc_info:
            await strategy._sync_share_float()
        assert "disposed" in str(exc_info.value)

    @pytest.mark.asyncio
    async def test_sync_stk_holdertrade_permission_recording_engine_disposed(self):
        """R5 守卫：_sync_stk_holdertrade 在 TushareAPIPermissionError 后记录状态时若 update_sync_status 抛
        EngineDisposedError，必须向上传播（不能吞没），避免在 disposed 引擎上继续操作。
        """
        ctx = MagicMock()
        ctx.api = MagicMock()
        ctx.api.get_stk_holdertrade = AsyncMock(side_effect=TushareAPIPermissionError("test_api", "no perm"))
        ctx.cache = MagicMock()
        ctx.cache.sync_dao.update_sync_status = AsyncMock(side_effect=EngineDisposedError("disposed"))
        strategy = HolderSyncStrategy(ctx)
        strategy._get_effective_trade_date = AsyncMock(return_value=datetime.date(2024, 6, 14))
        with pytest.raises(EngineDisposedError) as exc_info:
            await strategy._sync_stk_holdertrade()
        assert "disposed" in str(exc_info.value)


class TestR2CancelledErrorReraises:
    """R2 守卫：_run_impl 必须将 asyncio.CancelledError 透传 raise，并设置 status=cancelled。"""

    @pytest.mark.asyncio
    async def test_run_reraises_cancelled_error(self):
        ctx = MagicMock()
        ctx.cache = MagicMock()
        ctx.cache.sync_dao.update_sync_status = AsyncMock()
        strategy = HolderSyncStrategy(ctx)
        strategy._get_recent_quarter_ends = MagicMock(return_value=["20240331"])

        async def mock_sync(qe):
            raise asyncio.CancelledError()

        strategy._sync_stk_holdernumber = mock_sync
        with pytest.raises(asyncio.CancelledError) as exc_info:
            await strategy._run_impl()
        assert isinstance(exc_info.value, asyncio.CancelledError)


class TestRunImplFullSuccessPaths:
    """覆盖 _run_impl 中所有 update_sync_status 调用路径（含 share_float / stk_holdertrade）。"""

    @pytest.mark.asyncio
    async def test_all_tables_success_updates_status(self):
        """全部 5 张表都成功时，update_sync_status 应被调用 7 次（含 share_float / stk_holdertrade）。"""
        ctx = MagicMock()
        ctx.cache = MagicMock()
        ctx.cache.sync_dao.update_sync_status = AsyncMock()
        strategy = HolderSyncStrategy(ctx)
        # 2 个季度 → stk_holdernumber + top10_holders 各 2 次，pledge/share/holdertrade 各 1 次
        strategy._get_recent_quarter_ends = MagicMock(return_value=["20240331", "20231231"])
        strategy._sync_stk_holdernumber = AsyncMock(return_value=10)
        strategy._sync_top10_holders = AsyncMock(return_value=20)
        strategy._sync_pledge_stat = AsyncMock(return_value=(5, datetime.date(2024, 6, 14)))
        strategy._sync_share_float = AsyncMock(return_value=(3, datetime.date(2024, 6, 14)))
        strategy._sync_pledge_detail = AsyncMock(return_value=(0, None))
        strategy._sync_stk_holdertrade = AsyncMock(return_value=(2, datetime.date(2024, 6, 14)))
        result = await strategy._run_impl()
        assert result.status == "success"
        assert result.added == 70  # (10+20)*2 + 5 + 3 + 2
        # 2 季度 stk_holdernumber + 2 季度 top10 + pledge + share_float + holdertrade = 7
        assert ctx.cache.sync_dao.update_sync_status.await_count == 7

    @pytest.mark.asyncio
    async def test_share_float_zero_count_skips_update(self):
        """share_float count=0 时不触发 update_sync_status（覆盖 elif count > 0 分支）。"""
        ctx = MagicMock()
        ctx.cache = MagicMock()
        ctx.cache.sync_dao.update_sync_status = AsyncMock()
        strategy = HolderSyncStrategy(ctx)
        strategy._get_recent_quarter_ends = MagicMock(return_value=["20240331"])
        strategy._sync_stk_holdernumber = AsyncMock(return_value=10)
        strategy._sync_top10_holders = AsyncMock(return_value=20)
        strategy._sync_pledge_stat = AsyncMock(return_value=(0, None))  # 跳过
        strategy._sync_share_float = AsyncMock(return_value=(0, None))  # 跳过
        strategy._sync_pledge_detail = AsyncMock(return_value=(0, None))  # 跳过
        strategy._sync_stk_holdertrade = AsyncMock(return_value=(0, None))  # 跳过
        result = await strategy._run_impl()
        assert result.status == "success"
        # 仅 stk_holdernumber + top10 触发 update
        assert ctx.cache.sync_dao.update_sync_status.await_count == 2


class TestRunImplTruncatedNoWatermark:
    """MAJOR-07: 子同步因分页截断返回 -1 时，_run_impl 不得推进对应表水位。

    「水位未推进」的真实门控在 _run_impl（子方法层本就不调用 update_sync_status），
    故不变量必须在此层端到端验证，否则断言恒真、无法证明修复有效。
    """

    @pytest.mark.asyncio
    async def test_truncated_tables_do_not_advance_watermark(self):
        ctx = MagicMock()
        ctx.cache = MagicMock()
        ctx.cache.sync_dao.update_sync_status = AsyncMock()
        strategy = HolderSyncStrategy(ctx)
        strategy._get_recent_quarter_ends = MagicMock(return_value=["20240331"])
        strategy._sync_stk_holdernumber = AsyncMock(return_value=-1)  # 分页截断
        strategy._sync_top10_holders = AsyncMock(return_value=20)  # 非截断（用于反证断言非空转）
        strategy._sync_pledge_stat = AsyncMock(return_value=(-1, datetime.date(2024, 6, 14)))  # 分页截断
        strategy._sync_share_float = AsyncMock(return_value=(0, None))
        strategy._sync_pledge_detail = AsyncMock(return_value=(0, None))
        strategy._sync_stk_holdertrade = AsyncMock(return_value=(0, None))

        result = await strategy._run_impl()

        advanced_tables = [call.args[0] for call in ctx.cache.sync_dao.update_sync_status.await_args_list]
        # 反证：非截断表确实走了 update_sync_status 路径，证明断言非空转
        assert "top10_holders" in advanced_tables
        # 截断表不得推进水位
        assert "stk_holdernumber" not in advanced_tables
        assert "pledge_stat" not in advanced_tables
        assert result.added == 20
        # D05-F05：截断（-1）不是成功，整体状态必须如实为 partial 并登记目标
        assert result.status == SyncStatus.PARTIAL.value
        assert result.errors == ["stk_holdernumber period=20240331", "pledge_stat"]


class TestRunImplSystemSeverityReraises:
    """覆盖 _run_impl 外层 except 的 system severity raise 分支。"""

    @pytest.mark.asyncio
    async def test_system_severity_reraises(self):
        ctx = MagicMock()
        ctx.cache = MagicMock()
        ctx.cache.sync_dao.update_sync_status = AsyncMock()
        strategy = HolderSyncStrategy(ctx)
        strategy._get_recent_quarter_ends = MagicMock(return_value=["20240331"])

        async def mock_sync(qe):
            raise MemoryError("system down")

        strategy._sync_stk_holdernumber = mock_sync
        with pytest.raises(MemoryError) as exc_info:
            await strategy._run_impl()
        assert "system down" in str(exc_info.value)


class TestTushareAPIPermissionPaths:
    """覆盖 5 个 sync handler 的 TushareAPIPermissionError 处理路径。"""

    @pytest.mark.asyncio
    async def test_sync_stk_holdernumber_permission_denied(self):
        """_sync_stk_holdernumber 在 TushareAPIPermissionError 时记录 skipped_permission 并返回权限跳过码。"""
        ctx = MagicMock()
        ctx.api = MagicMock()
        ctx.api.get_stk_holdernumber = AsyncMock(side_effect=TushareAPIPermissionError("test_api", "no perm"))
        ctx.cache = MagicMock()
        ctx.cache.sync_dao.update_sync_status = AsyncMock()
        strategy = HolderSyncStrategy(ctx)
        result = await strategy._sync_stk_holdernumber("20240331")
        assert result == _SUB_SYNC_SKIPPED_PERMISSION
        ctx.cache.sync_dao.update_sync_status.assert_awaited_once()
        args = ctx.cache.sync_dao.update_sync_status.await_args
        assert args is not None
        assert args.kwargs.get("status") == "skipped_permission" or args.args[3] == "skipped_permission"

    @pytest.mark.asyncio
    async def test_sync_one_table_permission_denied(self):
        """_sync_one_table 在 TushareAPIPermissionError 时记录 skipped_permission 并返回权限跳过码。"""
        ctx = MagicMock()
        ctx.cache = MagicMock()
        ctx.cache.sync_dao.update_sync_status = AsyncMock()
        save_func = AsyncMock()
        api_func = AsyncMock(side_effect=TushareAPIPermissionError("test_api", "no perm"))
        strategy = HolderSyncStrategy(ctx)
        result = await strategy._sync_one_table(api_func, save_func, "test_table", "20240331")
        assert result == _SUB_SYNC_SKIPPED_PERMISSION
        ctx.cache.sync_dao.update_sync_status.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_sync_one_table_permission_denied_no_end_date(self):
        """_sync_one_table 在 end_date=None 时不写 update_sync_status（覆盖 if end_date 分支）。"""
        ctx = MagicMock()
        ctx.cache = MagicMock()
        ctx.cache.sync_dao.update_sync_status = AsyncMock()
        save_func = AsyncMock()
        api_func = AsyncMock(side_effect=TushareAPIPermissionError("test_api", "no perm"))
        strategy = HolderSyncStrategy(ctx)
        result = await strategy._sync_one_table(api_func, save_func, "test_table", None)
        assert result == _SUB_SYNC_SKIPPED_PERMISSION
        ctx.cache.sync_dao.update_sync_status.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_sync_pledge_stat_permission_denied(self):
        """D2-03：权限拒绝立即从 retry 循环传播 → outer handler 记录 skipped_permission。

        仅发起一次 API 调用（不再 4 次无效重试），返回 (权限跳过码, None)。
        """
        ctx = MagicMock()
        ctx.api = MagicMock()
        ctx.api.get_pledge_stat = AsyncMock(side_effect=TushareAPIPermissionError("test_api", "no perm"))
        ctx.cache = MagicMock()
        ctx.cache.sync_dao.update_sync_status = AsyncMock()
        strategy = HolderSyncStrategy(ctx)
        strategy._get_effective_trade_date = AsyncMock(return_value=datetime.date(2024, 6, 14))
        count, date = await strategy._sync_pledge_stat()
        assert count == _SUB_SYNC_SKIPPED_PERMISSION
        assert date is None
        ctx.api.get_pledge_stat.assert_awaited_once()
        ctx.cache.sync_dao.update_sync_status.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_sync_pledge_stat_outer_permission_denied(self):
        """_sync_pledge_stat 在 save_pledge_stat 抛 TushareAPIPermissionError 时走 outer handler。

        覆盖 outer `except TushareAPIPermissionError` 分支（lines 715-752）：
        save_pledge_stat 抛 TushareAPIPermissionError → 记 skipped_permission → 返回 -1。
        """
        ctx = MagicMock()
        ctx.api = MagicMock()
        ctx.api.get_pledge_stat = AsyncMock(
            return_value=pd.DataFrame({"ts_code": ["000001.SZ"], "end_date": [datetime.date(2024, 6, 14)]})
        )
        ctx.cache = MagicMock()
        ctx.cache.financial_dao.save_pledge_stat = AsyncMock(
            side_effect=TushareAPIPermissionError("test_api", "no perm")
        )
        ctx.cache.sync_dao.update_sync_status = AsyncMock()
        strategy = HolderSyncStrategy(ctx)
        strategy._get_effective_trade_date = AsyncMock(return_value=datetime.date(2024, 6, 14))
        count, date = await strategy._sync_pledge_stat()
        assert count == _SUB_SYNC_SKIPPED_PERMISSION
        ctx.cache.sync_dao.update_sync_status.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_sync_share_float_permission_denied(self):
        """_sync_share_float 在 TushareAPIPermissionError 时记录 skipped_permission 并返回权限跳过码。"""
        ctx = MagicMock()
        ctx.api = MagicMock()
        ctx.api.get_share_float = AsyncMock(side_effect=TushareAPIPermissionError("test_api", "no perm"))
        ctx.cache = MagicMock()
        ctx.cache.sync_dao.update_sync_status = AsyncMock()
        strategy = HolderSyncStrategy(ctx)
        strategy._get_effective_trade_date = AsyncMock(return_value=datetime.date(2024, 6, 14))
        count, date = await strategy._sync_share_float()
        assert count == _SUB_SYNC_SKIPPED_PERMISSION
        ctx.cache.sync_dao.update_sync_status.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_sync_stk_holdertrade_permission_denied(self):
        """_sync_stk_holdertrade 在 TushareAPIPermissionError 时记录 skipped_permission 并返回权限跳过码。"""
        ctx = MagicMock()
        ctx.api = MagicMock()
        ctx.api.get_stk_holdertrade = AsyncMock(side_effect=TushareAPIPermissionError("test_api", "no perm"))
        ctx.cache = MagicMock()
        ctx.cache.sync_dao.update_sync_status = AsyncMock()
        strategy = HolderSyncStrategy(ctx)
        strategy._get_effective_trade_date = AsyncMock(return_value=datetime.date(2024, 6, 14))
        count, date = await strategy._sync_stk_holdertrade()
        assert count == _SUB_SYNC_SKIPPED_PERMISSION
        ctx.cache.sync_dao.update_sync_status.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_sync_pledge_stat_permission_recording_failure(self):
        """_sync_pledge_stat 在 outer TushareAPIPermissionError handler 中 update_sync_status 抛异常时仍返回 -1。

        场景：save_pledge_stat 抛 TushareAPIPermissionError → 走 outer handler →
        update_sync_status 抛 RuntimeError → inner except 捕获 → 返回 -1（不二次 raise）。
        """
        ctx = MagicMock()
        ctx.api = MagicMock()
        ctx.api.get_pledge_stat = AsyncMock(
            return_value=pd.DataFrame({"ts_code": ["000001.SZ"], "end_date": [datetime.date(2024, 6, 14)]})
        )
        ctx.cache = MagicMock()
        ctx.cache.financial_dao.save_pledge_stat = AsyncMock(
            side_effect=TushareAPIPermissionError("test_api", "no perm")
        )
        ctx.cache.sync_dao.update_sync_status = AsyncMock(side_effect=RuntimeError("recording failed"))
        strategy = HolderSyncStrategy(ctx)
        strategy._get_effective_trade_date = AsyncMock(return_value=datetime.date(2024, 6, 14))
        count, date = await strategy._sync_pledge_stat()
        assert count == _SUB_SYNC_SKIPPED_PERMISSION  # 不二次 raise

    @pytest.mark.asyncio
    async def test_sync_share_float_permission_recording_failure(self):
        """_sync_share_float 在 TushareAPIPermissionError 后 update_sync_status 抛异常时仍返回权限跳过码。"""
        ctx = MagicMock()
        ctx.api = MagicMock()
        ctx.api.get_share_float = AsyncMock(side_effect=TushareAPIPermissionError("test_api", "no perm"))
        ctx.cache = MagicMock()
        ctx.cache.sync_dao.update_sync_status = AsyncMock(side_effect=RuntimeError("recording failed"))
        strategy = HolderSyncStrategy(ctx)
        strategy._get_effective_trade_date = AsyncMock(return_value=datetime.date(2024, 6, 14))
        count, date = await strategy._sync_share_float()
        assert count == _SUB_SYNC_SKIPPED_PERMISSION

    @pytest.mark.asyncio
    async def test_sync_stk_holdertrade_permission_recording_failure(self):
        """_sync_stk_holdertrade 在 TushareAPIPermissionError 后 update_sync_status 抛异常时仍返回权限跳过码。"""
        ctx = MagicMock()
        ctx.api = MagicMock()
        ctx.api.get_stk_holdertrade = AsyncMock(side_effect=TushareAPIPermissionError("test_api", "no perm"))
        ctx.cache = MagicMock()
        ctx.cache.sync_dao.update_sync_status = AsyncMock(side_effect=RuntimeError("recording failed"))
        strategy = HolderSyncStrategy(ctx)
        strategy._get_effective_trade_date = AsyncMock(return_value=datetime.date(2024, 6, 14))
        count, date = await strategy._sync_stk_holdertrade()
        assert count == _SUB_SYNC_SKIPPED_PERMISSION


class TestD2PermissionPropagation:
    """D2-03：权限拒绝必须在首次请求即向外传播，不得在内外层循环中重复无效请求。"""

    @pytest.mark.asyncio
    async def test_top10_holders_permission_aborts_single_request(self):
        """权限拒绝时 top10_holders 仅发起一次请求，不再遍历全部股票。"""
        ctx = MagicMock()
        ctx.cache = MagicMock()
        ctx.cache.stock_dao.get_stock_basic = AsyncMock(
            return_value=pd.DataFrame({"ts_code": [f"{i:06d}.SZ" for i in range(10)]})
        )
        ctx.cache.sync_dao.update_sync_status = AsyncMock()
        ctx.api = MagicMock()
        ctx.api.get_top10_holders = AsyncMock(side_effect=TushareAPIPermissionError("top10_holders", "no perm"))
        strategy = HolderSyncStrategy(ctx)
        strategy._get_existing_top10_ts_codes = AsyncMock(return_value=set())
        result = await strategy._sync_top10_holders("20240331")
        assert result == _SUB_SYNC_SKIPPED_PERMISSION
        ctx.api.get_top10_holders.assert_awaited_once()
        ctx.cache.sync_dao.update_sync_status.assert_awaited_once()
        assert ctx.cache.sync_dao.update_sync_status.await_args.kwargs["status"] == "skipped_permission"

    @pytest.mark.asyncio
    async def test_pledge_detail_permission_aborts_single_day(self):
        """权限拒绝时 pledge_detail 仅发起一次请求，不再逐日无效请求。"""
        ctx = MagicMock()
        ctx.api = MagicMock()
        ctx.api.get_pledge_detail = AsyncMock(side_effect=TushareAPIPermissionError("pledge_detail", "no perm"))
        ctx.cache = MagicMock()
        ctx.cache.sync_dao.update_sync_status = AsyncMock()
        ctx.processor.trade_calendar.get_trade_dates = AsyncMock(
            return_value=[datetime.date(2024, 6, d) for d in range(3, 8)]
        )
        strategy = HolderSyncStrategy(ctx)
        strategy._get_effective_trade_date = AsyncMock(return_value=datetime.date(2024, 6, 14))
        count, date = await strategy._sync_pledge_detail()
        assert count == _SUB_SYNC_SKIPPED_PERMISSION
        assert date is None
        ctx.api.get_pledge_detail.assert_awaited_once()
        assert ctx.cache.sync_dao.update_sync_status.await_args.kwargs["status"] == "skipped_permission"

    @pytest.mark.asyncio
    async def test_top10_holders_cancelled_error_propagates(self):
        """R2：per-stock 循环内的 CancelledError 必须原样传播。"""
        ctx = MagicMock()
        ctx.cache = MagicMock()
        ctx.cache.stock_dao.get_stock_basic = AsyncMock(return_value=pd.DataFrame({"ts_code": ["000001.SZ"]}))
        ctx.api = MagicMock()
        ctx.api.get_top10_holders = AsyncMock(side_effect=asyncio.CancelledError())
        strategy = HolderSyncStrategy(ctx)
        strategy._get_existing_top10_ts_codes = AsyncMock(return_value=set())
        with pytest.raises(asyncio.CancelledError) as ei:
            await strategy._sync_top10_holders("20240331")
        assert ei.type is asyncio.CancelledError

    @pytest.mark.asyncio
    async def test_run_permission_skips_do_not_trip_error_breaker(self):
        """权限跳过不进 errors / 不触发 _MAX_ERRORS 熔断，后续子表仍全部尝试。"""
        ctx = MagicMock()
        ctx.cache = MagicMock()
        ctx.cache.sync_dao.update_sync_status = AsyncMock()
        strategy = HolderSyncStrategy(ctx)
        calls: list[str] = []

        async def _skip(name: str):
            calls.append(name)
            return _SUB_SYNC_SKIPPED_PERMISSION

        async def _skip_pair(name: str):
            calls.append(name)
            return _SUB_SYNC_SKIPPED_PERMISSION, None

        strategy._get_recent_quarter_ends = MagicMock(return_value=["20240331", "20231231", "20230930"])
        strategy._sync_stk_holdernumber = lambda qe: _skip("stk_holdernumber")
        strategy._sync_top10_holders = lambda qe, result=None: _skip("top10_holders")
        strategy._sync_pledge_stat = lambda: _skip_pair("pledge_stat")
        strategy._sync_share_float = lambda: _skip_pair("share_float")
        strategy._sync_pledge_detail = lambda: _skip_pair("pledge_detail")
        strategy._sync_stk_holdertrade = lambda: _skip_pair("stk_holdertrade")

        result = await strategy._run_impl()

        # 3 个季度 × 2 张季报表 + 4 张事件表 = 10 次权限跳过，全部尝试（未被 5 次熔断截断）
        assert calls.count("stk_holdernumber") == 3
        assert calls.count("top10_holders") == 3
        for table in ("pledge_stat", "share_float", "pledge_detail", "stk_holdertrade"):
            assert calls.count(table) == 1
        assert result.errors == []
        assert len(result.warnings) == 10
        assert result.status == SyncStatus.PARTIAL.value


class TestLogSyncErrorSeverityBranches:
    """覆盖 _log_sync_error 的 system / recoverable / operational 三分支。"""

    def test_system_severity_reraises(self):
        """system severity（MemoryError）必须 raise（在 except 上下文中）。"""
        ctx = MagicMock()
        strategy = HolderSyncStrategy(ctx)
        with pytest.raises(MemoryError) as exc_info:
            try:
                raise MemoryError("oom")
            except Exception as e:
                strategy._log_sync_error("test_table", "20240331", e)
        assert "oom" in str(exc_info.value)

    def test_recoverable_severity_warns(self):
        """recoverable severity（OSError with network）应走 warning 分支，不 raise。"""
        ctx = MagicMock()
        strategy = HolderSyncStrategy(ctx)
        # OSError with "network" → recoverable
        try:
            raise OSError("network connection refused")
        except Exception as e:
            strategy._log_sync_error("test_table", "20240331", e)

    def test_operational_severity_errors(self):
        """operational severity（普通 ValueError）应走 error 分支，不 raise。"""
        ctx = MagicMock()
        strategy = HolderSyncStrategy(ctx)
        try:
            raise ValueError("bad input")
        except Exception as e:
            strategy._log_sync_error("test_table", "20240331", e)


class TestGetRecentQuarterEndsEdgeCases:
    """覆盖 _get_recent_quarter_ends 跨年边界 / 当前季度末未来日期。"""

    def test_cross_year_boundary(self, monkeypatch):
        """跨年边界：today=2026-01-15 应返回 ['20250930', '20251231']（升序）。"""

        class FakeNow:
            @classmethod
            def now(cls):
                return datetime.datetime(2026, 1, 15, 10, 0, 0)

        monkeypatch.setattr("data.sync.holder.get_now", FakeNow.now)
        result = HolderSyncStrategy._get_recent_quarter_ends(count=2)
        assert result == ["20250930", "20251231"]

    def test_current_quarter_end_future_excluded(self, monkeypatch):
        """当前季度末未来日期应被排除：today=2026-03-30 → 20260331 未到，不返回。"""

        class FakeNow:
            @classmethod
            def now(cls):
                return datetime.datetime(2026, 3, 30, 10, 0, 0)

        monkeypatch.setattr("data.sync.holder.get_now", FakeNow.now)
        result = HolderSyncStrategy._get_recent_quarter_ends(count=2)
        # today=2026-03-30，20260331 未到，应跳过；返回 ['20250930', '20251231']
        assert "20260331" not in result
        assert result[-1] == "20251231"

    def test_returns_oldest_first(self, monkeypatch):
        """D03-06（R22）：返回值必须按 oldest first 升序，保证水位单调推进。"""

        class FakeNow:
            @classmethod
            def now(cls):
                return datetime.datetime(2026, 7, 15, 10, 0, 0)

        monkeypatch.setattr("data.sync.holder.get_now", FakeNow.now)
        result = HolderSyncStrategy._get_recent_quarter_ends(count=3)
        # today=2026-07-15 → ['20251231', '20260331', '20260630']
        assert result == ["20251231", "20260331", "20260630"]
        assert result == sorted(result)

    def test_count_one_at_year_start(self, monkeypatch):
        """count=1 在年初应返回去年年末。"""

        class FakeNow:
            @classmethod
            def now(cls):
                return datetime.datetime(2026, 1, 5, 10, 0, 0)

        monkeypatch.setattr("data.sync.holder.get_now", FakeNow.now)
        result = HolderSyncStrategy._get_recent_quarter_ends(count=1)
        assert result == ["20251231"]


class TestGetExistingTop10TsCodesSeverityBranches:
    """覆盖 _get_existing_top10_ts_codes 的 system / recoverable / operational 分支。"""

    @pytest.mark.asyncio
    async def test_system_severity_reraises(self):
        """system severity（MemoryError）必须 raise。"""
        ctx = MagicMock()
        ctx.cache = MagicMock()
        ctx.cache.get_existing_top10_ts_codes = AsyncMock(side_effect=MemoryError("oom"))
        strategy = HolderSyncStrategy(ctx)
        with pytest.raises(MemoryError) as exc_info:
            await strategy._get_existing_top10_ts_codes("20240331")
        assert "oom" in str(exc_info.value)

    @pytest.mark.asyncio
    async def test_recoverable_severity_returns_empty(self):
        """recoverable severity（OSError with network）应返回空集（fallback to full sync）。"""
        ctx = MagicMock()
        ctx.cache = MagicMock()
        ctx.cache.get_existing_top10_ts_codes = AsyncMock(side_effect=OSError("network down"))
        strategy = HolderSyncStrategy(ctx)
        result = await strategy._get_existing_top10_ts_codes("20240331")
        assert result == set()

    @pytest.mark.asyncio
    async def test_operational_severity_returns_empty(self):
        """operational severity（普通 ValueError）应返回空集。"""
        ctx = MagicMock()
        ctx.cache = MagicMock()
        ctx.cache.get_existing_top10_ts_codes = AsyncMock(side_effect=ValueError("bad input"))
        strategy = HolderSyncStrategy(ctx)
        result = await strategy._get_existing_top10_ts_codes("20240331")
        assert result == set()


class TestSaveTop10CheckpointSeverityBranches:
    """覆盖 _save_top10_checkpoint 的 system / recoverable / operational 分支。"""

    @pytest.mark.asyncio
    async def test_system_severity_reraises(self):
        """system severity（MemoryError）必须 raise。"""
        ctx = MagicMock()
        ctx.cache = MagicMock()
        ctx.cache.holder_dao.save_top10_holders = AsyncMock(side_effect=MemoryError("oom"))
        strategy = HolderSyncStrategy(ctx)
        dfs = [pd.DataFrame({"ts_code": ["000001.SZ"], "holder_name": ["Test"]})]
        with pytest.raises(MemoryError) as exc_info:
            await strategy._save_top10_checkpoint(dfs, "20240331")
        assert "oom" in str(exc_info.value)

    @pytest.mark.asyncio
    async def test_recoverable_severity_returns_false(self):
        """recoverable severity（OSError with network）应返回 False（不 raise）。"""
        ctx = MagicMock()
        ctx.cache = MagicMock()
        ctx.cache.holder_dao.save_top10_holders = AsyncMock(side_effect=OSError("network down"))
        strategy = HolderSyncStrategy(ctx)
        dfs = [pd.DataFrame({"ts_code": ["000001.SZ"], "holder_name": ["Test"]})]
        result = await strategy._save_top10_checkpoint(dfs, "20240331")
        assert result is False

    @pytest.mark.asyncio
    async def test_operational_severity_returns_false(self):
        """operational severity（普通 ValueError）应返回 False。"""
        ctx = MagicMock()
        ctx.cache = MagicMock()
        ctx.cache.holder_dao.save_top10_holders = AsyncMock(side_effect=ValueError("bad input"))
        strategy = HolderSyncStrategy(ctx)
        dfs = [pd.DataFrame({"ts_code": ["000001.SZ"], "holder_name": ["Test"]})]
        result = await strategy._save_top10_checkpoint(dfs, "20240331")
        assert result is False


class TestSyncOneTableSeverityBranches:
    """覆盖 _sync_one_table 的 system / recoverable / operational 分支。"""

    @pytest.mark.asyncio
    async def test_system_severity_reraises(self):
        """system severity（MemoryError）必须 raise。"""
        ctx = MagicMock()
        save_func = AsyncMock()
        api_func = AsyncMock(side_effect=MemoryError("oom"))
        strategy = HolderSyncStrategy(ctx)
        with pytest.raises(MemoryError) as exc_info:
            await strategy._sync_one_table(api_func, save_func, "test_table", "20240331")
        assert "oom" in str(exc_info.value)

    @pytest.mark.asyncio
    async def test_recoverable_severity_returns_minus_one(self):
        """recoverable severity（OSError with network）应返回 -1（不 raise）。"""
        ctx = MagicMock()
        save_func = AsyncMock()
        api_func = AsyncMock(side_effect=OSError("network down"))
        strategy = HolderSyncStrategy(ctx)
        result = await strategy._sync_one_table(api_func, save_func, "test_table", "20240331")
        assert result == -1

    @pytest.mark.asyncio
    async def test_operational_severity_returns_minus_one(self):
        """operational severity（普通 ValueError）应返回 -1。"""
        ctx = MagicMock()
        save_func = AsyncMock()
        api_func = AsyncMock(side_effect=ValueError("bad input"))
        strategy = HolderSyncStrategy(ctx)
        result = await strategy._sync_one_table(api_func, save_func, "test_table", "20240331")
        assert result == -1


class TestSyncPledgeStatSeverityBranches:
    """覆盖 _sync_pledge_stat API 调用 + outer exception 的 severity 分支。"""

    @pytest.mark.asyncio
    async def test_api_system_severity_reraises(self):
        """API 调用 system severity（MemoryError）必须 raise。"""
        ctx = MagicMock()
        ctx.api = MagicMock()
        ctx.api.get_pledge_stat = AsyncMock(side_effect=MemoryError("oom"))
        strategy = HolderSyncStrategy(ctx)
        strategy._get_effective_trade_date = AsyncMock(return_value=datetime.date(2024, 6, 14))
        with pytest.raises(MemoryError) as exc_info:
            await strategy._sync_pledge_stat()
        assert "oom" in str(exc_info.value)

    @pytest.mark.asyncio
    async def test_api_recoverable_severity_continues_retry(self):
        """API 调用 recoverable severity（OSError network）应继续 retry loop。"""
        ctx = MagicMock()
        ctx.api = MagicMock()
        ctx.cache = MagicMock()
        ctx.cache.financial_dao.save_pledge_stat = AsyncMock()
        call_count = 0

        async def mock_pledge(end_date):
            nonlocal call_count
            call_count += 1
            if call_count <= 2:
                raise OSError("network connection refused")
            return pd.DataFrame({"ts_code": ["000001.SZ"], "end_date": [datetime.date(2024, 6, 14)]})

        ctx.api.get_pledge_stat = AsyncMock(side_effect=mock_pledge)
        strategy = HolderSyncStrategy(ctx)
        strategy._get_effective_trade_date = AsyncMock(return_value=datetime.date(2024, 6, 14))
        count, date = await strategy._sync_pledge_stat()
        assert count == 1
        assert call_count == 3  # 前 2 次失败，第 3 次成功

    @pytest.mark.asyncio
    async def test_outer_system_severity_reraises(self):
        """outer exception system severity（_get_effective_trade_date 抛 MemoryError）必须 raise。"""
        ctx = MagicMock()
        ctx.api = MagicMock()
        strategy = HolderSyncStrategy(ctx)
        strategy._get_effective_trade_date = AsyncMock(side_effect=MemoryError("oom"))
        with pytest.raises(MemoryError) as exc_info:
            await strategy._sync_pledge_stat()
        assert "oom" in str(exc_info.value)

    @pytest.mark.asyncio
    async def test_outer_recoverable_severity_returns_minus_one(self):
        """outer exception recoverable severity 应返回 -1。"""
        ctx = MagicMock()
        ctx.api = MagicMock()
        strategy = HolderSyncStrategy(ctx)
        strategy._get_effective_trade_date = AsyncMock(side_effect=OSError("network down"))
        count, date = await strategy._sync_pledge_stat()
        assert count == -1

    @pytest.mark.asyncio
    async def test_outer_operational_severity_returns_minus_one(self):
        """outer exception operational severity 应返回 -1。"""
        ctx = MagicMock()
        ctx.api = MagicMock()
        strategy = HolderSyncStrategy(ctx)
        strategy._get_effective_trade_date = AsyncMock(side_effect=ValueError("bad input"))
        count, date = await strategy._sync_pledge_stat()
        assert count == -1


class TestSyncShareFloatSeverityBranches:
    """覆盖 _sync_share_float 的 outer exception system / recoverable / operational 分支。"""

    @pytest.mark.asyncio
    async def test_outer_system_severity_reraises(self):
        ctx = MagicMock()
        ctx.api = MagicMock()
        strategy = HolderSyncStrategy(ctx)
        strategy._get_effective_trade_date = AsyncMock(side_effect=MemoryError("oom"))
        with pytest.raises(MemoryError) as exc_info:
            await strategy._sync_share_float()
        assert "oom" in str(exc_info.value)

    @pytest.mark.asyncio
    async def test_outer_recoverable_severity_returns_minus_one(self):
        ctx = MagicMock()
        ctx.api = MagicMock()
        strategy = HolderSyncStrategy(ctx)
        strategy._get_effective_trade_date = AsyncMock(side_effect=OSError("network down"))
        count, date = await strategy._sync_share_float()
        assert count == -1

    @pytest.mark.asyncio
    async def test_outer_operational_severity_returns_minus_one(self):
        ctx = MagicMock()
        ctx.api = MagicMock()
        strategy = HolderSyncStrategy(ctx)
        strategy._get_effective_trade_date = AsyncMock(side_effect=ValueError("bad input"))
        count, date = await strategy._sync_share_float()
        assert count == -1


class TestSyncStkHoldertradeSeverityBranches:
    """覆盖 _sync_stk_holdertrade 的 outer exception system / recoverable / operational 分支。"""

    @pytest.mark.asyncio
    async def test_outer_system_severity_reraises(self):
        ctx = MagicMock()
        ctx.api = MagicMock()
        strategy = HolderSyncStrategy(ctx)
        strategy._get_effective_trade_date = AsyncMock(side_effect=MemoryError("oom"))
        with pytest.raises(MemoryError) as exc_info:
            await strategy._sync_stk_holdertrade()
        assert "oom" in str(exc_info.value)

    @pytest.mark.asyncio
    async def test_outer_recoverable_severity_returns_minus_one(self):
        ctx = MagicMock()
        ctx.api = MagicMock()
        strategy = HolderSyncStrategy(ctx)
        strategy._get_effective_trade_date = AsyncMock(side_effect=OSError("network down"))
        count, date = await strategy._sync_stk_holdertrade()
        assert count == -1

    @pytest.mark.asyncio
    async def test_outer_operational_severity_returns_minus_one(self):
        ctx = MagicMock()
        ctx.api = MagicMock()
        strategy = HolderSyncStrategy(ctx)
        strategy._get_effective_trade_date = AsyncMock(side_effect=ValueError("bad input"))
        count, date = await strategy._sync_stk_holdertrade()
        assert count == -1


class TestSyncTop10HoldersSystemSeverityAndRateLimit:
    """覆盖 _sync_top10_holders 的 system severity raise + rate_limit_hits 计数分支。"""

    @pytest.mark.asyncio
    async def test_system_error_reraises(self):
        """per-stock 迭代中 system severity（MemoryError）必须 raise。"""
        ctx = MagicMock()
        ctx.cache = MagicMock()
        ctx.cache.stock_dao.get_stock_basic = AsyncMock(
            return_value=pd.DataFrame({"ts_code": ["000001.SZ", "000002.SZ"]})
        )
        ctx.api = MagicMock()
        ctx.api.get_top10_holders = AsyncMock(side_effect=MemoryError("oom"))
        strategy = HolderSyncStrategy(ctx)
        strategy._get_existing_top10_ts_codes = AsyncMock(return_value=set())
        with pytest.raises(MemoryError) as exc_info:
            await strategy._sync_top10_holders("20240331")
        assert "oom" in str(exc_info.value)

    @pytest.mark.asyncio
    async def test_rate_limit_hits_counted_across_variants(self):
        """覆盖 4 种 rate-limit 错误字符串都被识别（每分钟最多访问 / 抱歉 / 频次超限 / 429）。"""
        ctx = MagicMock()
        ctx.cache = MagicMock()
        ctx.cache.stock_dao.get_stock_basic = AsyncMock(
            return_value=pd.DataFrame(
                {"ts_code": ["000001.SZ", "000002.SZ", "000003.SZ", "000004.SZ", "000005.SZ", "000006.SZ"]}
            )
        )
        ctx.cache.holder_dao.save_top10_holders = AsyncMock()
        ctx.api = MagicMock()
        # 前 4 次抛不同 rate-limit 字符串，第 5 次成功，第 6 次普通错误
        errors = [
            Exception("每分钟最多访问该接口"),
            Exception("抱歉，您访问频率过快"),
            Exception("频次超限"),
            Exception("HTTP 429 too many requests"),
        ]

        async def mock_api(ts_code, period):
            if errors:
                raise errors.pop(0)
            return pd.DataFrame({"ts_code": [ts_code], "holder_name": ["Test"]})

        ctx.api.get_top10_holders = AsyncMock(side_effect=mock_api)
        strategy = HolderSyncStrategy(ctx)
        strategy._get_existing_top10_ts_codes = AsyncMock(return_value=set())
        result = await strategy._sync_top10_holders("20240331")
        # 4 次 rate-limit 错误 < _MAX_ERRORS=5，不 abort；剩余 2 个成功
        assert result > 0

    @pytest.mark.asyncio
    async def test_consecutive_errors_abort_at_max(self):
        """连续 5 次错误（非 rate-limit）后应 abort 并返回 -1。"""
        ctx = MagicMock()
        ctx.cache = MagicMock()
        ctx.cache.stock_dao.get_stock_basic = AsyncMock(
            return_value=pd.DataFrame({"ts_code": [f"00000{i}.SZ" for i in range(1, 8)]})
        )
        ctx.cache.holder_dao.save_top10_holders = AsyncMock()
        ctx.api = MagicMock()
        ctx.api.get_top10_holders = AsyncMock(side_effect=ValueError("bad input"))
        strategy = HolderSyncStrategy(ctx)
        strategy._get_existing_top10_ts_codes = AsyncMock(return_value=set())
        result = await strategy._sync_top10_holders("20240331")
        assert result == -1


class TestSyncTop10HoldersCancelDuringIteration:
    """cancel_event 2 秒检查一次（项目内存约束）：长任务迭代中 cancel 触发应即时退出。

    holder.py 用 self._cancelled 标志位在 per-stock 循环顶部检查（line 313），
    满足 SyncContext.cancel_event 注释中"poll cancel state every ~2 seconds"的约束。
    本测试验证：在迭代中途设置 _cancelled 后，下一次循环顶部即 break，并返回 -1。
    """

    @pytest.mark.asyncio
    async def test_cancel_mid_iteration_breaks_loop(self):
        """在迭代中途 cancel 后，下次循环顶部 break，未处理的 ts_code 不再调 API。"""
        ctx = MagicMock()
        ctx.cache = MagicMock()
        ctx.cache.stock_dao.get_stock_basic = AsyncMock(
            return_value=pd.DataFrame({"ts_code": [f"00000{i}.SZ" for i in range(1, 6)]})
        )
        ctx.cache.holder_dao.save_top10_holders = AsyncMock()
        ctx.api = MagicMock()
        api_call_count = 0

        async def mock_api(ts_code, period):
            nonlocal api_call_count
            api_call_count += 1
            # 第 3 个股票后触发 cancel
            if api_call_count >= 3:
                strategy._cancelled = True
            return pd.DataFrame({"ts_code": [ts_code], "holder_name": ["Test"]})

        ctx.api.get_top10_holders = AsyncMock(side_effect=mock_api)
        strategy = HolderSyncStrategy(ctx)
        strategy._get_existing_top10_ts_codes = AsyncMock(return_value=set())
        # M7.7: 转时间维度取消检查（每 2s）。mock time.monotonic 让每次迭代
        # 间隔 3s（>= _CANCEL_CHECK_INTERVAL_SECONDS）以触发 _cancelled 检查。
        with patch("data.sync.holder.time.monotonic", side_effect=count(0, 3.0)):
            result = await strategy._sync_top10_holders("20240331")
        # cancel 后 break，返回 -1
        assert result == -1
        # 第 4 个股票不应被调用（break 在循环顶部）
        assert api_call_count == 3

    @pytest.mark.asyncio
    async def test_cancel_at_start_returns_minus_one(self):
        """cancel 在循环开始前已设置时，第一次迭代即 break，返回 -1。"""
        ctx = MagicMock()
        ctx.cache = MagicMock()
        ctx.cache.stock_dao.get_stock_basic = AsyncMock(
            return_value=pd.DataFrame({"ts_code": ["000001.SZ", "000002.SZ"]})
        )
        ctx.cache.holder_dao.save_top10_holders = AsyncMock()
        ctx.api = MagicMock()
        ctx.api.get_top10_holders = AsyncMock(
            return_value=pd.DataFrame({"ts_code": ["000001.SZ"], "holder_name": ["Test"]})
        )
        strategy = HolderSyncStrategy(ctx)
        strategy._get_existing_top10_ts_codes = AsyncMock(return_value=set())
        strategy._cancelled = True
        # M7.7: 时间维度检查需要 mock time.monotonic 让首次迭代时间间隔 >= 2s 触发检查。
        with patch("data.sync.holder.time.monotonic", side_effect=count(0, 3.0)):
            result = await strategy._sync_top10_holders("20240331")
        assert result == -1
        # cancel 在循环顶部 break，api 不应被调用
        ctx.api.get_top10_holders.assert_not_awaited()


class TestSyncPledgeStatDataScenarios:
    """覆盖 _sync_pledge_stat 数据空 / 部分公司无质押场景。"""

    @pytest.mark.asyncio
    async def test_empty_data_returns_zero(self):
        """API 返回空 DataFrame 时应返回 (0, None)。"""
        ctx = MagicMock()
        ctx.api = MagicMock()
        ctx.api.get_pledge_stat = AsyncMock(return_value=pd.DataFrame())
        strategy = HolderSyncStrategy(ctx)
        strategy._get_effective_trade_date = AsyncMock(return_value=datetime.date(2024, 6, 14))
        count, date = await strategy._sync_pledge_stat()
        assert count == 0
        assert date is None

    @pytest.mark.asyncio
    async def test_partial_companies_no_pledge(self):
        """部分公司无质押：API 返回仅含部分公司数据。"""
        ctx = MagicMock()
        ctx.api = MagicMock()
        ctx.api.get_pledge_stat = AsyncMock(
            return_value=pd.DataFrame(
                {
                    "ts_code": ["000001.SZ"],  # 仅 1 家公司有质押
                    "end_date": [datetime.date(2024, 6, 14)],
                    "pledge_count": [1],
                    "pledge_ratio": [5.0],
                }
            )
        )
        ctx.cache = MagicMock()
        saved_df = None

        async def capture_save(df):
            nonlocal saved_df
            saved_df = df

        ctx.cache.financial_dao.save_pledge_stat = AsyncMock(side_effect=capture_save)
        strategy = HolderSyncStrategy(ctx)
        strategy._get_effective_trade_date = AsyncMock(return_value=datetime.date(2024, 6, 14))
        count, date = await strategy._sync_pledge_stat()
        assert count == 1
        assert saved_df is not None
        assert len(saved_df) == 1

    @pytest.mark.asyncio
    async def test_first_friday_no_data_second_has_data(self):
        """最近周五无数据，次近周五有数据：应返回次近周五的数据。"""
        ctx = MagicMock()
        ctx.api = MagicMock()
        call_count = 0

        async def mock_pledge(end_date):
            nonlocal call_count
            call_count += 1
            if call_count == 1:
                return pd.DataFrame()  # 最近周五无数据
            return pd.DataFrame(
                {
                    "ts_code": ["000001.SZ"],
                    "end_date": [datetime.date(2024, 6, 7)],
                }
            )

        ctx.api.get_pledge_stat = AsyncMock(side_effect=mock_pledge)
        ctx.cache = MagicMock()
        ctx.cache.financial_dao.save_pledge_stat = AsyncMock()
        strategy = HolderSyncStrategy(ctx)
        strategy._get_effective_trade_date = AsyncMock(return_value=datetime.date(2024, 6, 14))
        count, date = await strategy._sync_pledge_stat()
        assert count == 1
        assert date == datetime.date(2024, 6, 7)  # 次近周五


class TestSyncShareFloatMultipleFloats:
    """覆盖 _sync_share_float 多次解禁同一股票场景。"""

    @pytest.mark.asyncio
    async def test_multiple_floats_same_stock(self):
        """同一股票多次解禁：DataFrame 含多行同 ts_code 不同 float_date。"""
        ctx = MagicMock()
        ctx.api = MagicMock()
        ctx.api.get_share_float = AsyncMock(
            return_value=pd.DataFrame(
                {
                    "ts_code": ["000001.SZ", "000001.SZ", "000001.SZ"],
                    "ann_date": [
                        datetime.date(2024, 6, 1),
                        datetime.date(2024, 6, 5),
                        datetime.date(2024, 6, 10),
                    ],
                    "float_date": [
                        datetime.date(2024, 8, 15),
                        datetime.date(2024, 9, 1),
                        datetime.date(2024, 10, 1),
                    ],
                    "float_share": [1000.0, 2000.0, 3000.0],
                    "float_ratio": [5.2, 10.4, 15.6],
                    "share_type": ["定向增发", "首发原股东", "股权激励"],
                }
            )
        )
        ctx.cache = MagicMock()
        saved_df = None

        async def capture_save(df):
            nonlocal saved_df
            saved_df = df

        ctx.cache.save_share_float = AsyncMock(side_effect=capture_save)
        strategy = HolderSyncStrategy(ctx)
        strategy._get_effective_trade_date = AsyncMock(return_value=datetime.date(2024, 6, 14))
        count, date = await strategy._sync_share_float()
        assert count == 3
        assert saved_df is not None
        assert len(saved_df) == 3

    @pytest.mark.asyncio
    async def test_none_data_returns_zero(self):
        """API 返回 None 时应返回 (0, today)。"""
        ctx = MagicMock()
        ctx.api = MagicMock()
        ctx.api.get_share_float = AsyncMock(return_value=None)
        strategy = HolderSyncStrategy(ctx)
        strategy._get_effective_trade_date = AsyncMock(return_value=datetime.date(2024, 6, 14))
        count, date = await strategy._sync_share_float()
        assert count == 0
        assert date == datetime.date(2024, 6, 14)


class TestSyncStkHoldertradeMultipleRecords:
    """覆盖 _sync_stk_holdertrade 大股东增减持多记录 / 异常日期场景。"""

    @pytest.mark.asyncio
    async def test_multiple_records(self):
        """大股东增减持多记录：DataFrame 含多行不同股东不同行为。"""
        ctx = MagicMock()
        ctx.api = MagicMock()
        ctx.api.get_stk_holdertrade = AsyncMock(
            return_value=pd.DataFrame(
                {
                    "ts_code": ["000001.SZ", "000001.SZ", "000002.SZ"],
                    "ann_date": [
                        datetime.date(2024, 6, 1),
                        datetime.date(2024, 6, 5),
                        datetime.date(2024, 6, 10),
                    ],
                    "holder_name": ["张三", "李四", "王五"],
                    "holder_type": ["G", "G", "P"],
                    "in_de": ["IN", "DE", "IN"],
                    "change_vol": [10000.0, -5000.0, 20000.0],
                    "change_ratio": [0.5, -0.25, 1.0],
                    "after_share": [1000000.0, 995000.0, 2000000.0],
                    "after_ratio": [50.0, 49.75, 100.0],
                }
            )
        )
        ctx.cache = MagicMock()
        saved_df = None

        async def capture_save(df):
            nonlocal saved_df
            saved_df = df

        ctx.cache.save_stk_holdertrade = AsyncMock(side_effect=capture_save)
        strategy = HolderSyncStrategy(ctx)
        strategy._get_effective_trade_date = AsyncMock(return_value=datetime.date(2024, 6, 14))
        count, date = await strategy._sync_stk_holdertrade()
        assert count == 3
        assert saved_df is not None
        assert len(saved_df) == 3

    @pytest.mark.asyncio
    async def test_abnormal_dates_extreme_range(self):
        """异常日期：ann_date 极早 / 极晚，验证不抛错。"""
        ctx = MagicMock()
        ctx.api = MagicMock()
        ctx.api.get_stk_holdertrade = AsyncMock(
            return_value=pd.DataFrame(
                {
                    "ts_code": ["000001.SZ", "000002.SZ"],
                    "ann_date": [
                        datetime.date(1990, 1, 1),  # 极早
                        datetime.date(2099, 12, 31),  # 极晚
                    ],
                    "holder_name": ["张三", "李四"],
                    "holder_type": ["G", "G"],
                    "in_de": ["IN", "DE"],
                    "change_vol": [10000.0, -5000.0],
                    "change_ratio": [0.5, -0.25],
                    "after_share": [1000000.0, 995000.0],
                    "after_ratio": [50.0, 49.75],
                }
            )
        )
        ctx.cache = MagicMock()
        ctx.cache.save_stk_holdertrade = AsyncMock()
        strategy = HolderSyncStrategy(ctx)
        strategy._get_effective_trade_date = AsyncMock(return_value=datetime.date(2024, 6, 14))
        count, date = await strategy._sync_stk_holdertrade()
        assert count == 2

    @pytest.mark.asyncio
    async def test_none_data_returns_zero(self):
        """API 返回 None 时应返回 (0, today)。"""
        ctx = MagicMock()
        ctx.api = MagicMock()
        ctx.api.get_stk_holdertrade = AsyncMock(return_value=None)
        strategy = HolderSyncStrategy(ctx)
        strategy._get_effective_trade_date = AsyncMock(return_value=datetime.date(2024, 6, 14))
        count, date = await strategy._sync_stk_holdertrade()
        assert count == 0
        assert date == datetime.date(2024, 6, 14)


class TestGetEffectiveTradeDateSeverityBranches:
    """覆盖 _get_effective_trade_date 的 system / recoverable / operational 分支。"""

    @pytest.mark.asyncio
    async def test_system_severity_reraises(self):
        """system severity（MemoryError）必须 raise。"""
        ctx = MagicMock()
        ctx.processor = MagicMock()
        ctx.processor.trade_calendar.get_latest_trade_date = AsyncMock(side_effect=MemoryError("oom"))
        strategy = HolderSyncStrategy(ctx)
        with pytest.raises(MemoryError) as exc_info:
            await strategy._get_effective_trade_date()
        assert "oom" in str(exc_info.value)

    @pytest.mark.asyncio
    async def test_recoverable_severity_falls_back(self):
        """recoverable severity（OSError network）应回退到已同步行情最大日期。"""
        ctx = MagicMock()
        ctx.processor = MagicMock()
        ctx.processor.trade_calendar.get_latest_trade_date = AsyncMock(side_effect=OSError("network down"))
        ctx.processor.cache.quote_dao.get_latest_trade_date = AsyncMock(return_value=datetime.date(2024, 6, 14))
        strategy = HolderSyncStrategy(ctx)
        result = await strategy._get_effective_trade_date()
        assert result == datetime.date(2024, 6, 14)

    @pytest.mark.asyncio
    async def test_engine_disposed_reraises(self):
        """EngineDisposedError 必须 raise（R5 守卫）。"""
        ctx = MagicMock()
        ctx.processor = MagicMock()
        ctx.processor.trade_calendar.get_latest_trade_date = AsyncMock(side_effect=EngineDisposedError("disposed"))
        strategy = HolderSyncStrategy(ctx)
        with pytest.raises(EngineDisposedError) as exc_info:
            await strategy._get_effective_trade_date()
        assert "disposed" in str(exc_info.value)


class TestRunImplRecoverableErrorPath:
    """覆盖 _run_impl 外层 except 的 recoverable severity 分支（不 raise，仅 warning）。"""

    @pytest.mark.asyncio
    async def test_recoverable_severity_logs_warning(self):
        """recoverable severity 应记 warning 并设置 status=failed，不 raise。"""
        ctx = MagicMock()
        ctx.cache = MagicMock()
        ctx.cache.sync_dao.update_sync_status = AsyncMock()
        strategy = HolderSyncStrategy(ctx)
        strategy._get_recent_quarter_ends = MagicMock(return_value=["20240331"])

        async def mock_sync(qe):
            raise OSError("network connection refused")

        strategy._sync_stk_holdernumber = mock_sync
        result = await strategy._run_impl()
        assert result.status == "failed"


# =============================================================================
# S6 + S17: _sync_top10_holders 取消响应 + 部分失败标记 partial
# =============================================================================


class TestSyncTop10HoldersCancellation:
    """S6: _sync_top10_holders 串行循环必须响应 _shutdown_event。

    holder.py 5500 次串行调用，原仅检查 self._cancelled 标志位。
    现已增加 _shutdown_event.is_set() 检查，break 退出循环。
    cancel() 同时设置 _cancelled 与 _shutdown_event。
    """

    @pytest.mark.asyncio
    async def test_cancel_sets_shutdown_event(self):
        """cancel() 必须同时设置 _cancelled 与 _shutdown_event。"""
        ctx = MagicMock()
        strategy = HolderSyncStrategy(ctx)
        strategy.cancel()
        assert strategy._cancelled is True
        assert strategy._shutdown_event.is_set()

    @pytest.mark.asyncio
    async def test_shutdown_event_mid_iteration_breaks_loop(self):
        """在迭代中途触发 _shutdown_event 后，下次循环顶部 break。"""
        ctx = MagicMock()
        ctx.cache = MagicMock()
        ctx.cache.stock_dao.get_stock_basic = AsyncMock(
            return_value=pd.DataFrame({"ts_code": [f"00000{i}.SZ" for i in range(1, 6)]})
        )
        ctx.cache.holder_dao.save_top10_holders = AsyncMock()
        ctx.api = MagicMock()
        api_call_count = 0

        async def mock_api(ts_code, period):
            nonlocal api_call_count
            api_call_count += 1
            # 第 3 个股票后触发 shutdown_event
            if api_call_count >= 3:
                strategy._shutdown_event.set()
            return pd.DataFrame({"ts_code": [ts_code], "holder_name": ["Test"]})

        ctx.api.get_top10_holders = AsyncMock(side_effect=mock_api)
        strategy = HolderSyncStrategy(ctx)
        strategy._get_existing_top10_ts_codes = AsyncMock(return_value=set())
        # M7.7: 时间维度检查需要 mock time.monotonic 让每次迭代间隔 >= 2s 触发检查。
        with patch("data.sync.holder.time.monotonic", side_effect=count(0, 3.0)):
            result = await strategy._sync_top10_holders("20240331")
        # shutdown_event 触发后 break，返回 -1
        assert result == -1
        # 第 4 个股票不应被调用（break 在循环顶部）
        assert api_call_count == 3

    @pytest.mark.asyncio
    async def test_shutdown_event_at_start_returns_minus_one(self):
        """shutdown_event 在循环开始前已设置时，第一次迭代即 break，返回 -1。"""
        ctx = MagicMock()
        ctx.cache = MagicMock()
        ctx.cache.stock_dao.get_stock_basic = AsyncMock(
            return_value=pd.DataFrame({"ts_code": ["000001.SZ", "000002.SZ"]})
        )
        ctx.cache.holder_dao.save_top10_holders = AsyncMock()
        ctx.api = MagicMock()
        ctx.api.get_top10_holders = AsyncMock(
            return_value=pd.DataFrame({"ts_code": ["000001.SZ"], "holder_name": ["Test"]})
        )
        strategy = HolderSyncStrategy(ctx)
        strategy._get_existing_top10_ts_codes = AsyncMock(return_value=set())
        strategy._shutdown_event.set()
        # M7.7: 时间维度检查需要 mock time.monotonic 让首次迭代时间间隔 >= 2s 触发检查。
        with patch("data.sync.holder.time.monotonic", side_effect=count(0, 3.0)):
            result = await strategy._sync_top10_holders("20240331")
        assert result == -1
        # shutdown_event 在循环顶部 break，api 不应被调用
        ctx.api.get_top10_holders.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_run_impl_clears_shutdown_event_at_start(self):
        """_run_impl 开始时必须 clear _shutdown_event，避免上次 cancel 残留。"""
        ctx = MagicMock()
        ctx.cache = MagicMock()
        ctx.cache.sync_dao.update_sync_status = AsyncMock()
        strategy = HolderSyncStrategy(ctx)
        # 模拟上次运行残留的 shutdown_event
        strategy._shutdown_event.set()
        assert strategy._shutdown_event.is_set()
        # _run_impl 开始时应 clear
        strategy._get_recent_quarter_ends = MagicMock(return_value=["20240331"])
        strategy._sync_stk_holdernumber = AsyncMock(return_value=10)
        strategy._sync_top10_holders = AsyncMock(return_value=20)
        strategy._sync_pledge_stat = AsyncMock(return_value=(5, datetime.date(2024, 6, 14)))
        await strategy._run_impl()
        # clear 后应不再被设置（除非 cancel 被调用）
        assert not strategy._shutdown_event.is_set()


class TestSyncTop10HoldersPartialFailure:
    """S17: _sync_top10_holders 部分股票 fetch 失败时必须标记 PARTIAL 并记录 ts_code。

    原代码部分失败时仍返回 total_rows，调用方无法区分全成功与部分失败。
    现已增加 result 参数：部分失败时 status=PARTIAL，errors 记录失败 ts_code。
    """

    @pytest.mark.asyncio
    async def test_partial_failure_marks_partial_and_records_ts_code(self):
        """部分股票失败时，result.status 应为 partial，result.errors 含失败 ts_code。"""
        ctx = MagicMock()
        ctx.cache = MagicMock()
        ctx.cache.stock_dao.get_stock_basic = AsyncMock(
            return_value=pd.DataFrame({"ts_code": ["000001.SZ", "000002.SZ", "FAIL.SZ", "000004.SZ"]})
        )
        ctx.cache.holder_dao.save_top10_holders = AsyncMock()
        ctx.api = MagicMock()

        async def mock_api(ts_code, period):
            if ts_code == "FAIL.SZ":
                raise ValueError("mock failure")
            return pd.DataFrame({"ts_code": [ts_code], "holder_name": ["Test"]})

        ctx.api.get_top10_holders = AsyncMock(side_effect=mock_api)
        strategy = HolderSyncStrategy(ctx)
        strategy._get_existing_top10_ts_codes = AsyncMock(return_value=set())

        result = SyncResult()
        count = await strategy._sync_top10_holders("20240331", result)
        # 1 个失败，3 个成功，未 abort，返回 total_rows > 0
        assert count > 0
        # status 应为 partial
        assert result.status == SyncStatus.PARTIAL.value
        # errors 应包含失败 ts_code
        assert any("FAIL.SZ" in err for err in result.errors)
        assert len(result.errors) == 1

    @pytest.mark.asyncio
    async def test_no_failure_keeps_success_status(self):
        """无失败时，result.status 应保持 success。"""
        ctx = MagicMock()
        ctx.cache = MagicMock()
        ctx.cache.stock_dao.get_stock_basic = AsyncMock(
            return_value=pd.DataFrame({"ts_code": ["000001.SZ", "000002.SZ"]})
        )
        ctx.cache.holder_dao.save_top10_holders = AsyncMock()
        ctx.api = MagicMock()
        ctx.api.get_top10_holders = AsyncMock(
            return_value=pd.DataFrame({"ts_code": ["000001.SZ"], "holder_name": ["Test"]})
        )
        strategy = HolderSyncStrategy(ctx)
        strategy._get_existing_top10_ts_codes = AsyncMock(return_value=set())

        result = SyncResult()
        count = await strategy._sync_top10_holders("20240331", result)
        assert count > 0
        assert result.status == SyncStatus.SUCCESS.value
        assert len(result.errors) == 0

    @pytest.mark.asyncio
    async def test_result_none_does_not_crash(self):
        """result=None 时不应崩溃，保持原有行为（仅返回 count）。"""
        ctx = MagicMock()
        ctx.cache = MagicMock()
        ctx.cache.stock_dao.get_stock_basic = AsyncMock(
            return_value=pd.DataFrame({"ts_code": ["000001.SZ", "FAIL.SZ"]})
        )
        ctx.cache.holder_dao.save_top10_holders = AsyncMock()
        ctx.api = MagicMock()

        async def mock_api(ts_code, period):
            if ts_code == "FAIL.SZ":
                raise ValueError("mock failure")
            return pd.DataFrame({"ts_code": [ts_code], "holder_name": ["Test"]})

        ctx.api.get_top10_holders = AsyncMock(side_effect=mock_api)
        strategy = HolderSyncStrategy(ctx)
        strategy._get_existing_top10_ts_codes = AsyncMock(return_value=set())
        # 不传 result，应保持向后兼容
        count = await strategy._sync_top10_holders("20240331")
        assert count > 0  # 部分成功，返回 total_rows

    @pytest.mark.asyncio
    async def test_abort_does_not_set_partial(self):
        """连续错误 abort 时返回 -1，不应标记 partial（由 _run_impl 通过 errors 计数处理）。"""
        ctx = MagicMock()
        ctx.cache = MagicMock()
        ctx.cache.stock_dao.get_stock_basic = AsyncMock(
            return_value=pd.DataFrame({"ts_code": [f"00000{i}.SZ" for i in range(1, 8)]})
        )
        ctx.cache.holder_dao.save_top10_holders = AsyncMock()
        ctx.api = MagicMock()
        ctx.api.get_top10_holders = AsyncMock(side_effect=ValueError("bad input"))
        strategy = HolderSyncStrategy(ctx)
        strategy._get_existing_top10_ts_codes = AsyncMock(return_value=set())

        result = SyncResult()
        count = await strategy._sync_top10_holders("20240331", result)
        # 连续 5 次错误 abort，返回 -1
        assert count == -1
        # abort 时不设 partial（_run_impl 通过 errors 计数处理）
        assert result.status != SyncStatus.PARTIAL.value

    @pytest.mark.asyncio
    async def test_multiple_failures_all_recorded(self):
        """多个失败股票都应记录到 result.errors。"""
        ctx = MagicMock()
        ctx.cache = MagicMock()
        ctx.cache.stock_dao.get_stock_basic = AsyncMock(
            return_value=pd.DataFrame({"ts_code": ["OK1.SZ", "FAIL1.SZ", "OK2.SZ", "FAIL2.SZ", "OK3.SZ"]})
        )
        ctx.cache.holder_dao.save_top10_holders = AsyncMock()
        ctx.api = MagicMock()

        async def mock_api(ts_code, period):
            if ts_code.startswith("FAIL"):
                raise ValueError(f"mock failure for {ts_code}")
            return pd.DataFrame({"ts_code": [ts_code], "holder_name": ["Test"]})

        ctx.api.get_top10_holders = AsyncMock(side_effect=mock_api)
        strategy = HolderSyncStrategy(ctx)
        strategy._get_existing_top10_ts_codes = AsyncMock(return_value=set())

        result = SyncResult()
        count = await strategy._sync_top10_holders("20240331", result)
        assert count > 0
        assert result.status == SyncStatus.PARTIAL.value
        # 两个失败都应记录
        assert any("FAIL1.SZ" in err for err in result.errors)
        assert any("FAIL2.SZ" in err for err in result.errors)
        assert len(result.errors) == 2

    @pytest.mark.asyncio
    async def test_run_impl_propagates_partial_from_top10(self):
        """_run_impl 调用 _sync_top10_holders 时应传 result 参数，
        部分失败时最终 status 应为 partial。"""
        ctx = MagicMock()
        ctx.cache = MagicMock()
        ctx.cache.sync_dao.update_sync_status = AsyncMock()
        ctx.api = MagicMock()
        ctx.cache.stock_dao.get_stock_basic = AsyncMock(
            return_value=pd.DataFrame({"ts_code": ["OK1.SZ", "FAIL.SZ", "OK2.SZ"]})
        )
        ctx.cache.holder_dao.save_top10_holders = AsyncMock()
        ctx.cache.get_existing_top10_ts_codes = AsyncMock(return_value=set())

        async def mock_api(ts_code, period):
            if ts_code == "FAIL.SZ":
                raise ValueError("mock failure")
            return pd.DataFrame({"ts_code": [ts_code], "holder_name": ["Test"]})

        ctx.api.get_top10_holders = AsyncMock(side_effect=mock_api)
        strategy = HolderSyncStrategy(ctx)
        strategy._get_recent_quarter_ends = MagicMock(return_value=["20240331"])
        strategy._sync_stk_holdernumber = AsyncMock(return_value=10)
        # _sync_pledge_stat / share_float / stk_holdertrade 返回 0 跳过
        strategy._sync_pledge_stat = AsyncMock(return_value=(0, None))
        strategy._sync_share_float = AsyncMock(return_value=(0, None))
        strategy._sync_stk_holdertrade = AsyncMock(return_value=(0, None))
        result = await strategy._run_impl()
        # 部分失败应传播到 _run_impl 的 result
        assert result.status == SyncStatus.PARTIAL.value
        assert any("FAIL.SZ" in err for err in result.errors)


class TestRunImplPartialStatus:
    """D05-F05：少量表失败（1~4 个 -1）不得回落默认 success。

    中止阈值（_MAX_ERRORS=5）与最终判据分离：任一 -1 登记失败目标，errors>0
    且无更严重终态即 partial；5 次仍提前中止；取消/失败终态不被覆盖。
    """

    def _make_strategy(self, quarter_ends=("20240331",)):
        ctx = MagicMock()
        ctx.cache = MagicMock()
        ctx.cache.sync_dao.update_sync_status = AsyncMock()
        strategy = HolderSyncStrategy(ctx)
        strategy._get_recent_quarter_ends = MagicMock(return_value=list(quarter_ends))
        strategy._sync_pledge_stat = AsyncMock(return_value=(5, datetime.date(2024, 6, 14)))
        strategy._sync_share_float = AsyncMock(return_value=(3, datetime.date(2024, 6, 14)))
        strategy._sync_pledge_detail = AsyncMock(return_value=(2, datetime.date(2024, 6, 14)))
        strategy._sync_stk_holdertrade = AsyncMock(return_value=(1, datetime.date(2024, 6, 14)))
        return strategy

    @pytest.mark.asyncio
    async def test_single_failure_reports_partial_with_target(self):
        strategy = self._make_strategy()
        strategy._sync_stk_holdernumber = AsyncMock(return_value=-1)
        strategy._sync_top10_holders = AsyncMock(return_value=20)

        result = await strategy._run_impl()

        assert result.status == SyncStatus.PARTIAL.value
        assert result.errors == ["stk_holdernumber period=20240331"]
        # 其余表继续被补齐（errors<5 不提前中止），并保留已同步计数
        assert result.added == 31
        advanced = [c.args[0] for c in strategy.context.cache.sync_dao.update_sync_status.await_args_list]
        assert "pledge_stat" in advanced
        assert "stk_holdernumber" not in advanced

    @pytest.mark.asyncio
    async def test_two_failures_report_partial_with_targets(self):
        strategy = self._make_strategy()
        strategy._sync_stk_holdernumber = AsyncMock(return_value=-1)
        strategy._sync_top10_holders = AsyncMock(return_value=-1)

        result = await strategy._run_impl()

        assert result.status == SyncStatus.PARTIAL.value
        assert result.errors == [
            "stk_holdernumber period=20240331",
            "top10_holders period=20240331",
        ]

    @pytest.mark.asyncio
    async def test_four_failures_report_partial_without_aborting(self):
        strategy = self._make_strategy(("20240331", "20231231"))
        strategy._sync_stk_holdernumber = AsyncMock(return_value=-1)
        strategy._sync_top10_holders = AsyncMock(return_value=-1)

        result = await strategy._run_impl()

        assert result.status == SyncStatus.PARTIAL.value
        assert result.errors == [
            "stk_holdernumber period=20240331",
            "top10_holders period=20240331",
            "stk_holdernumber period=20231231",
            "top10_holders period=20231231",
        ]
        # 4 < _MAX_ERRORS：后续 pledge/share/pledge_detail/holdertrade 仍执行
        advanced = [c.args[0] for c in strategy.context.cache.sync_dao.update_sync_status.await_args_list]
        assert {"pledge_stat", "share_float", "pledge_detail", "stk_holdertrade"} <= set(advanced)

    @pytest.mark.asyncio
    async def test_five_failures_still_abort_early(self):
        strategy = self._make_strategy(("20240331", "20231231"))
        strategy._sync_stk_holdernumber = AsyncMock(return_value=-1)
        strategy._sync_top10_holders = AsyncMock(return_value=-1)
        strategy._sync_pledge_stat = AsyncMock(return_value=(-1, None))

        result = await strategy._run_impl()

        assert result.status == SyncStatus.PARTIAL.value
        assert "Aborted after 5 errors" in result.errors
        assert len(result.errors) == 6  # 5 个失败目标 + abort 标记
        strategy._sync_share_float.assert_not_awaited()
        strategy._sync_pledge_detail.assert_not_awaited()
        strategy._sync_stk_holdertrade.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_zero_failures_stays_success_with_empty_errors(self):
        strategy = self._make_strategy()
        strategy._sync_stk_holdernumber = AsyncMock(return_value=10)
        strategy._sync_top10_holders = AsyncMock(return_value=20)

        result = await strategy._run_impl()

        assert result.status == SyncStatus.SUCCESS.value
        assert result.errors == []
        assert result.added == 10 + 20 + 5 + 3 + 2 + 1

    @pytest.mark.asyncio
    async def test_top10_internal_partial_does_not_fall_back_to_success(self):
        strategy = self._make_strategy()
        strategy._sync_stk_holdernumber = AsyncMock(return_value=10)

        async def _top10_partial(period, result):
            result.status = SyncStatus.PARTIAL.value
            return 20

        strategy._sync_top10_holders = _top10_partial

        result = await strategy._run_impl()

        assert result.status == SyncStatus.PARTIAL.value
        assert result.errors == []

    @pytest.mark.asyncio
    async def test_cancelled_takes_precedence_over_accumulated_errors(self):
        strategy = self._make_strategy()
        strategy._sync_stk_holdernumber = AsyncMock(return_value=-1)
        strategy._sync_top10_holders = AsyncMock(return_value=20)
        check_count = 0

        def fake_check(result):
            nonlocal check_count
            check_count += 1
            if check_count >= 2:
                strategy._cancelled = True
                result.status = SyncStatus.CANCELLED.value
                return True
            return False

        strategy._check_cancelled = fake_check
        result = await strategy._run_impl()

        assert result.status == SyncStatus.CANCELLED.value
        # 取消产生的 -1 仍登记，但终态不得被 partial 覆盖
        assert result.errors == ["stk_holdernumber period=20240331"]
        strategy._sync_pledge_stat.assert_not_awaited()


class TestRunEntryHostCancelGuard:
    """D2-08：子策略入口须先读宿主注入的轮次 cancel_event，不得复位后继续发请求。"""

    @pytest.mark.asyncio
    async def test_entry_host_cancel_returns_cancelled_without_api_calls(self):
        ctx = MagicMock()
        ctx.cache = MagicMock()
        ctx.cancel_event = asyncio.Event()
        ctx.cancel_event.set()
        strategy = HolderSyncStrategy(ctx)
        strategy._sync_stk_holdernumber = AsyncMock(return_value=10)
        strategy._sync_top10_holders = AsyncMock(return_value=20)
        strategy._sync_pledge_stat = AsyncMock(return_value=(5, datetime.date(2024, 6, 14)))
        strategy._sync_share_float = AsyncMock(return_value=(0, None))
        strategy._sync_pledge_detail = AsyncMock(return_value=(0, None))
        strategy._sync_stk_holdertrade = AsyncMock(return_value=(0, None))

        result = await strategy.run()

        assert result.status == SyncStatus.CANCELLED.value
        # 已取消轮次不得再发起任何子表请求
        strategy._sync_stk_holdernumber.assert_not_awaited()
        strategy._sync_top10_holders.assert_not_awaited()
        # 宿主注入的轮次事件不得被子策略清除
        assert ctx.cancel_event.is_set() is True

    @pytest.mark.asyncio
    async def test_entry_host_event_clear_resets_stale_flag(self):
        """宿主事件未置位时仍复位上一轮残留的 _cancelled（正常重入）。"""
        ctx = MagicMock()
        ctx.cache = MagicMock()
        ctx.cache.sync_dao.update_sync_status = AsyncMock()
        ctx.cancel_event = asyncio.Event()
        strategy = HolderSyncStrategy(ctx)
        strategy._cancelled = True
        strategy._get_recent_quarter_ends = MagicMock(return_value=["20240331"])
        strategy._sync_stk_holdernumber = AsyncMock(return_value=10)
        strategy._sync_top10_holders = AsyncMock(return_value=20)
        strategy._sync_pledge_stat = AsyncMock(return_value=(0, None))
        strategy._sync_share_float = AsyncMock(return_value=(0, None))
        strategy._sync_pledge_detail = AsyncMock(return_value=(0, None))
        strategy._sync_stk_holdertrade = AsyncMock(return_value=(0, None))

        result = await strategy.run()

        assert result.status == SyncStatus.SUCCESS.value
        strategy._sync_stk_holdernumber.assert_awaited()


class _WatermarkEmulatingSyncDao:
    """按 SyncStatusDao.update_sync_status 的公开契约模拟 sync_status 单行状态。

    仅 ``status='success'`` 推进 ``last_data_date`` 且经 GREATEST 单调（R22），
    ``record_count`` 只由推进水位的成功写入覆盖。用于断言 _run_impl 的调用序列
    在真实 DAO 单调守卫下产生的最终水位（「看起来成功但水位锁死」只能在此层暴露）。
    """

    def __init__(self):
        self.last_data_date: datetime.date | None = None
        self.record_count = 0
        self.status = None
        self.calls: list[tuple] = []

    async def update_sync_status(self, table_name, last_data_date, record_count, status="success", **kwargs):
        self.calls.append((table_name, last_data_date, record_count, status))
        self.status = status
        if status == "success" and (self.last_data_date is None or last_data_date >= self.last_data_date):
            self.last_data_date = last_data_date
            self.record_count = record_count


class TestQuarterWatermarkMonotonic:
    """D03-06（R21/R22）：季度水位只能由「确有数据」的季度推进，且不得被 0 行季锁死。"""

    @pytest.mark.asyncio
    async def test_newest_quarter_zero_rows_keeps_older_watermark(self):
        """最新季 0 行 + 旧季 500 行 → sync_status 必须落在旧季 500 行。"""
        ctx = MagicMock()
        ctx.cache = MagicMock()
        sync_dao = _WatermarkEmulatingSyncDao()
        ctx.cache.sync_dao = sync_dao
        strategy = HolderSyncStrategy(ctx)
        strategy._get_recent_quarter_ends = MagicMock(return_value=["20240930", "20241231"])
        # 旧季 500 行；最新季季报未披露 → 0 行
        strategy._sync_stk_holdernumber = AsyncMock(side_effect=[500, 0])
        strategy._sync_top10_holders = AsyncMock(return_value=0)
        strategy._sync_pledge_stat = AsyncMock(return_value=(0, None))
        strategy._sync_share_float = AsyncMock(return_value=(0, None))
        strategy._sync_pledge_detail = AsyncMock(return_value=(0, None))
        strategy._sync_stk_holdertrade = AsyncMock(return_value=(0, None))

        result = await strategy._run_impl()

        assert result.status == SyncStatus.SUCCESS.value
        # 0 行季不得写 sync_status（否则把水位推到无数据的季度 = 缺失值伪装）
        assert sync_dao.calls == [("stk_holdernumber", datetime.date(2024, 9, 30), 500, "success")]
        assert sync_dao.last_data_date == datetime.date(2024, 9, 30)
        assert sync_dao.record_count == 500
        assert result.added == 500

    @pytest.mark.asyncio
    async def test_watermark_writes_are_monotonic_when_both_quarters_have_data(self):
        """两季都有数据时，写序必须升序（乱序会被 GREATEST 拦下并锁死旧水位）。"""
        ctx = MagicMock()
        ctx.cache = MagicMock()
        sync_dao = _WatermarkEmulatingSyncDao()
        ctx.cache.sync_dao = sync_dao
        strategy = HolderSyncStrategy(ctx)
        strategy._get_recent_quarter_ends = MagicMock(return_value=["20240930", "20241231"])
        strategy._sync_stk_holdernumber = AsyncMock(side_effect=[500, 600])
        strategy._sync_top10_holders = AsyncMock(return_value=0)
        strategy._sync_pledge_stat = AsyncMock(return_value=(0, None))
        strategy._sync_share_float = AsyncMock(return_value=(0, None))
        strategy._sync_pledge_detail = AsyncMock(return_value=(0, None))
        strategy._sync_stk_holdertrade = AsyncMock(return_value=(0, None))

        await strategy._run_impl()

        dates = [c[1] for c in sync_dao.calls if c[0] == "stk_holdernumber"]
        assert dates == sorted(dates)
        assert sync_dao.last_data_date == datetime.date(2024, 12, 31)
        assert sync_dao.record_count == 600

    @pytest.mark.asyncio
    async def test_out_of_order_quarters_end_with_max_watermark(self):
        """R22 乱序用例：季度列表乱序（新季先写 600、旧季后写 500）时，最终水位取最大值。"""
        ctx = MagicMock()
        ctx.cache = MagicMock()
        sync_dao = _WatermarkEmulatingSyncDao()
        ctx.cache.sync_dao = sync_dao
        strategy = HolderSyncStrategy(ctx)
        # 反序喂入（上游若回退到 newest first 的旧行为）
        strategy._get_recent_quarter_ends = MagicMock(return_value=["20241231", "20240930"])
        strategy._sync_stk_holdernumber = AsyncMock(side_effect=[600, 500])
        strategy._sync_top10_holders = AsyncMock(return_value=0)
        strategy._sync_pledge_stat = AsyncMock(return_value=(0, None))
        strategy._sync_share_float = AsyncMock(return_value=(0, None))
        strategy._sync_pledge_detail = AsyncMock(return_value=(0, None))
        strategy._sync_stk_holdertrade = AsyncMock(return_value=(0, None))

        await strategy._run_impl()

        dates = [c[1] for c in sync_dao.calls if c[0] == "stk_holdernumber"]
        # 写序保持乱序（新季在前），但单调守卫保证最终水位取最大值
        assert dates == [datetime.date(2024, 12, 31), datetime.date(2024, 9, 30)]
        assert sync_dao.last_data_date == datetime.date(2024, 12, 31)
        assert sync_dao.record_count == 600


class TestTop10PartialWatermark:
    """D03-06：单股失败必须以 status="partial" 落 sync_status，不得默认 success 推水位。"""

    @pytest.mark.asyncio
    async def test_stock_errors_write_partial_status(self):
        ctx = MagicMock()
        ctx.cache = MagicMock()
        ctx.cache.sync_dao.update_sync_status = AsyncMock()
        ctx.cache.stock_dao.get_stock_basic = AsyncMock(
            return_value=pd.DataFrame({"ts_code": ["OK1.SZ", "FAIL.SZ", "OK2.SZ"]})
        )
        ctx.cache.holder_dao.save_top10_holders = AsyncMock()
        ctx.cache.get_existing_top10_ts_codes = AsyncMock(return_value=set())
        ctx.api = MagicMock()

        async def mock_api(ts_code, period):
            if ts_code == "FAIL.SZ":
                raise ValueError("mock failure")
            return pd.DataFrame({"ts_code": [ts_code], "holder_name": ["Test"]})

        ctx.api.get_top10_holders = AsyncMock(side_effect=mock_api)
        strategy = HolderSyncStrategy(ctx)
        strategy._get_recent_quarter_ends = MagicMock(return_value=["20240331"])
        strategy._sync_stk_holdernumber = AsyncMock(return_value=10)
        strategy._sync_pledge_stat = AsyncMock(return_value=(0, None))
        strategy._sync_share_float = AsyncMock(return_value=(0, None))
        strategy._sync_pledge_detail = AsyncMock(return_value=(0, None))
        strategy._sync_stk_holdertrade = AsyncMock(return_value=(0, None))

        result = await strategy._run_impl()

        top10_calls = [c for c in ctx.cache.sync_dao.update_sync_status.await_args_list if c.args[0] == "top10_holders"]
        assert len(top10_calls) == 1
        assert top10_calls[0].kwargs["status"] == SyncStatus.PARTIAL.value
        assert result.status == SyncStatus.PARTIAL.value

    @pytest.mark.asyncio
    async def test_no_stock_errors_keeps_success_status(self):
        """反证：无单股失败时仍以 success 推进水位（修复不得变成永不推进）。"""
        ctx = MagicMock()
        ctx.cache = MagicMock()
        ctx.cache.sync_dao.update_sync_status = AsyncMock()
        ctx.cache.stock_dao.get_stock_basic = AsyncMock(return_value=pd.DataFrame({"ts_code": ["OK1.SZ"]}))
        ctx.cache.holder_dao.save_top10_holders = AsyncMock()
        ctx.cache.get_existing_top10_ts_codes = AsyncMock(return_value=set())
        ctx.api = MagicMock()
        ctx.api.get_top10_holders = AsyncMock(
            return_value=pd.DataFrame({"ts_code": ["OK1.SZ"], "holder_name": ["Test"]})
        )
        strategy = HolderSyncStrategy(ctx)
        strategy._get_recent_quarter_ends = MagicMock(return_value=["20240331"])
        strategy._sync_stk_holdernumber = AsyncMock(return_value=10)
        strategy._sync_pledge_stat = AsyncMock(return_value=(0, None))
        strategy._sync_share_float = AsyncMock(return_value=(0, None))
        strategy._sync_pledge_detail = AsyncMock(return_value=(0, None))
        strategy._sync_stk_holdertrade = AsyncMock(return_value=(0, None))

        await strategy._run_impl()

        top10_calls = [c for c in ctx.cache.sync_dao.update_sync_status.await_args_list if c.args[0] == "top10_holders"]
        assert len(top10_calls) == 1
        assert top10_calls[0].kwargs["status"] == SyncStatus.SUCCESS.value


class TestPledgeDetailTruncation:
    """D03-06：分页不完整（df.attrs["truncated"]）须记失败日且不推进水位。"""

    @pytest.mark.asyncio
    async def test_truncated_pagination_returns_failure(self):
        ctx = MagicMock()
        ctx.api = MagicMock()
        ctx.processor = MagicMock()
        ctx.processor.trade_calendar.get_trade_dates = AsyncMock(return_value=[datetime.date(2024, 6, 28)])
        ctx.cache = MagicMock()
        ctx.cache.save_pledge_detail = AsyncMock()
        truncated_df = pd.DataFrame({"ts_code": ["000001.SZ"], "ann_date": [datetime.date(2024, 6, 28)]})
        truncated_df.attrs["truncated"] = True
        ctx.api.get_pledge_detail = AsyncMock(return_value=truncated_df)
        strategy = HolderSyncStrategy(ctx)
        strategy._get_effective_trade_date = AsyncMock(return_value=datetime.date(2024, 6, 30))

        count, date = await strategy._sync_pledge_detail()

        assert count == -1
        assert date is None
        # 已抓分片仍落库（UPSERT 幂等、重跑收敛），但按失败日处理
        ctx.cache.save_pledge_detail.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_complete_pagination_advances_watermark(self):
        """反证：分页完整（无 truncated 标记）时正常返回行数与水位日。"""
        ctx = MagicMock()
        ctx.api = MagicMock()
        ctx.processor = MagicMock()
        ctx.processor.trade_calendar.get_trade_dates = AsyncMock(return_value=[datetime.date(2024, 6, 28)])
        ctx.cache = MagicMock()
        ctx.cache.save_pledge_detail = AsyncMock()
        ctx.api.get_pledge_detail = AsyncMock(
            return_value=pd.DataFrame({"ts_code": ["000001.SZ"], "ann_date": [datetime.date(2024, 6, 28)]})
        )
        strategy = HolderSyncStrategy(ctx)
        strategy._get_effective_trade_date = AsyncMock(return_value=datetime.date(2024, 6, 30))

        count, date = await strategy._sync_pledge_detail()

        assert count == 1
        assert date == datetime.date(2024, 6, 30)
