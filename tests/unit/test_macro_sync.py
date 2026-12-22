# pyright: reportArgumentType=false
# 本文件含测试替身/mock/monkey-patch 模式，触发 参数类型不兼容（替身类/Optional/dict 替代）。
# pyright 无法验证替身类与生产类型的兼容性，统一在此文件局部禁用相关告警，
# 测试行为由测试用例本身验证。

import pytest
import datetime
import asyncio
from itertools import count
from unittest.mock import patch, MagicMock, AsyncMock
import pandas as pd

from data.sync.macro import (
    MacroSyncStrategy,
    _parse_period,
    _quarter_to_period_end,
    _compute_gdp_publish_date,
    _latest_quarter_before,
)
from data.sync.base import SyncContext, SyncResult, SyncStatus
from data.constants import MAJOR_INDICES
from data.persistence.daos.base_dao import EngineDisposedError
from data.domain_services.trade_calendar_service import TradeDateUnavailableError
from data.external.tushare_client import TushareAPIPermissionError

pytestmark = pytest.mark.unit


class TestParsePeriod:
    def test_valid_yyyymm(self):
        assert _parse_period("202406") == "2024-06-01"

    def test_nan_returns_none(self):
        assert _parse_period(float("nan")) is None

    def test_none_returns_none(self):
        assert _parse_period(None) is None

    def test_non_yyyymm_returns_original(self):
        assert _parse_period("2024-06-01") == "2024-06-01"

    def test_short_string_returns_original(self):
        assert _parse_period("2024") == "2024"


class TestMacroSyncCancel:
    @pytest.mark.asyncio
    async def test_cancel(self):
        ctx = MagicMock()
        ctx.cache = MagicMock()
        ctx.cache.engine = MagicMock()
        strategy = MacroSyncStrategy(ctx)
        assert not strategy._cancelled
        strategy.cancel()
        assert strategy._cancelled


class TestMacroSyncGetEffectiveTradeDate:
    @pytest.mark.asyncio
    async def test_with_processor(self):
        ctx = MagicMock()
        ctx.cache = MagicMock()
        ctx.cache.engine = MagicMock()
        ctx.processor = MagicMock()
        ctx.processor.trade_calendar.get_latest_trade_date = AsyncMock(return_value=datetime.datetime(2024, 6, 14))
        strategy = MacroSyncStrategy(ctx)
        result = await strategy._get_effective_trade_date()
        assert result == datetime.date(2024, 6, 14)

    @pytest.mark.asyncio
    async def test_fallback_to_synced_data(self):
        """review03-C14: 一级交易日历失败 → 二级已同步行情最大日期兜底。"""
        ctx = MagicMock()
        ctx.cache = MagicMock()
        ctx.cache.engine = MagicMock()
        ctx.processor = MagicMock()
        ctx.processor.trade_calendar.get_latest_trade_date = AsyncMock(side_effect=Exception("test error"))
        ctx.processor.cache.quote_dao.get_latest_trade_date = AsyncMock(return_value=datetime.date(2024, 6, 13))
        strategy = MacroSyncStrategy(ctx)
        result = await strategy._get_effective_trade_date()
        assert result == datetime.date(2024, 6, 13)

    @pytest.mark.asyncio
    async def test_unavailable_raises(self):
        """review03-C14: 交易日历与已同步数据均不可得 → 抛 TradeDateUnavailableError（不猜本地日期）。"""
        ctx = MagicMock()
        ctx.cache = MagicMock()
        ctx.cache.engine = MagicMock()
        ctx.processor = MagicMock()
        ctx.processor.trade_calendar.get_latest_trade_date = AsyncMock(return_value=None)
        ctx.processor.cache.quote_dao.get_latest_trade_date = AsyncMock(return_value=None)
        strategy = MacroSyncStrategy(ctx)
        with pytest.raises(TradeDateUnavailableError, match="无法确定有效交易日"):
            await strategy._get_effective_trade_date()


class TestMacroSyncMergeMacroData:
    def test_all_none(self):
        result = MacroSyncStrategy._merge_macro_data(None, None, None)
        assert result is None

    def test_m2_only(self):
        df_m2 = pd.DataFrame({"period": ["202406"], "m2": [100.0], "m2_yoy": [5.0]})
        result = MacroSyncStrategy._merge_macro_data(df_m2, None, None)
        assert result is not None
        assert "m2" in result.columns

    def test_merge_all(self):
        df_m2 = pd.DataFrame({"period": ["202406"], "m2": [100.0]})
        df_cpi = pd.DataFrame({"period": ["202406"], "cpi": [2.0]})
        df_ppi = pd.DataFrame({"period": ["202406"], "ppi": [1.0]})
        result = MacroSyncStrategy._merge_macro_data(df_m2, df_cpi, df_ppi)
        assert result is not None
        assert "m2" in result.columns
        assert "cpi" in result.columns
        assert "ppi" in result.columns

    def test_merge_missing_period_in_indicator(self):
        df_m2 = pd.DataFrame({"period": ["202406"], "m2": [100.0]})
        df_cpi = pd.DataFrame({"value": [2.0]})
        result = MacroSyncStrategy._merge_macro_data(df_m2, df_cpi, None)
        assert result is not None
        assert "cpi" not in result.columns

    def test_merge_missing_target_col(self):
        df_m2 = pd.DataFrame({"period": ["202406"], "m2": [100.0]})
        df_cpi = pd.DataFrame({"period": ["202406"], "other": [2.0]})
        result = MacroSyncStrategy._merge_macro_data(df_m2, df_cpi, None)
        assert isinstance(result, pd.DataFrame)


class TestMacroSyncQuarterHelpers:
    """Phase 2D §3.2.6：cn_gdp quarter 转换辅助函数测试。"""

    def test_quarter_to_period_end_q1(self):
        assert _quarter_to_period_end("2024Q1") == datetime.date(2024, 3, 31)

    def test_quarter_to_period_end_q2(self):
        assert _quarter_to_period_end("2024Q2") == datetime.date(2024, 6, 30)

    def test_quarter_to_period_end_q3(self):
        assert _quarter_to_period_end("2024Q3") == datetime.date(2024, 9, 30)

    def test_quarter_to_period_end_q4(self):
        assert _quarter_to_period_end("2024Q4") == datetime.date(2024, 12, 31)

    def test_quarter_to_period_end_lowercase_q(self):
        assert _quarter_to_period_end("2024q4") == datetime.date(2024, 12, 31)

    def test_quarter_to_period_end_invalid_returns_none(self):
        assert _quarter_to_period_end("invalid") is None
        assert _quarter_to_period_end("2024") is None
        assert _quarter_to_period_end("2024Q5") is None
        assert _quarter_to_period_end(None) is None

    def test_compute_gdp_publish_date_q4_crosses_year(self):
        """Q4 季度末日 12-31，发布日期为次年 1 月 20 日。"""
        period = datetime.date(2024, 12, 31)
        assert _compute_gdp_publish_date(period) == datetime.date(2025, 1, 20)

    def test_compute_gdp_publish_date_q1(self):
        period = datetime.date(2024, 3, 31)
        assert _compute_gdp_publish_date(period) == datetime.date(2024, 4, 20)

    def test_latest_quarter_before_q1_month(self):
        """1-3 月中旬应返回去年 Q4。"""
        assert _latest_quarter_before(datetime.date(2024, 2, 15)) == "2023Q4"

    def test_latest_quarter_before_q2_month(self):
        """4-6 月中旬应返回当年 Q1。"""
        assert _latest_quarter_before(datetime.date(2024, 5, 15)) == "2024Q1"

    def test_latest_quarter_before_q3_month(self):
        """7-9 月中旬应返回当年 Q2。"""
        assert _latest_quarter_before(datetime.date(2024, 8, 15)) == "2024Q2"

    def test_latest_quarter_before_q4_month(self):
        """10-12 月中旬应返回当年 Q3。"""
        assert _latest_quarter_before(datetime.date(2024, 11, 15)) == "2024Q3"

    def test_latest_quarter_before_quarter_end_inclusive(self):
        """D2-06：季末日当天应返回已结束的当季（旧实现 06-30 少算一季）。"""
        assert _latest_quarter_before(datetime.date(2024, 3, 31)) == "2024Q1"
        assert _latest_quarter_before(datetime.date(2024, 6, 30)) == "2024Q2"
        assert _latest_quarter_before(datetime.date(2024, 9, 30)) == "2024Q3"
        assert _latest_quarter_before(datetime.date(2024, 12, 31)) == "2024Q4"

    def test_latest_quarter_before_day_before_quarter_end(self):
        """季末日前一天仍属上一季。"""
        assert _latest_quarter_before(datetime.date(2024, 6, 29)) == "2024Q1"
        assert _latest_quarter_before(datetime.date(2025, 1, 1)) == "2024Q4"

    def test_latest_quarter_before_cross_year(self):
        """年初跨年边界：2025-01-05 → 2024Q4。"""
        assert _latest_quarter_before(datetime.date(2025, 1, 5)) == "2024Q4"


class TestMacroSyncMergeMacroDataWithGdp:
    """Phase 2D §3.2.6：_merge_macro_data 第 4 个 df 参数（GDP）测试。"""

    def test_merge_with_gdp_appends_gdp_rows(self):
        """GDP 数据应作为独立行 concat（period 为季度末日）。"""
        df_m2 = pd.DataFrame({"period": ["202412"], "m2": [100.0], "m2_yoy": [5.0]})
        df_gdp = pd.DataFrame(
            {
                "period": ["2024Q4"],
                "gdp": [35000000.0],
                "gdp_yoy": [5.2],
                "pi": [2500000.0],
                "pi_yoy": [3.1],
                "si": [14000000.0],
                "si_yoy": [5.0],
                "ti": [18500000.0],
                "ti_yoy": [5.8],
            }
        )
        result = MacroSyncStrategy._merge_macro_data(df_m2, None, None, df_gdp)

        assert result is not None
        assert not result.empty
        # 应有 2 行：月度行 + GDP 行
        assert len(result) == 2
        # GDP 字段应存在
        assert "gdp_yoy" in result.columns
        # GDP 行的 period 应为季度末日 2024-12-31
        gdp_row = result[result["gdp_yoy"].notna()]
        assert len(gdp_row) == 1
        assert gdp_row.iloc[0]["period"] == datetime.date(2024, 12, 31)
        # GDP 行的 publish_date 应为 2025-01-20（季度结束后次月 20 日）
        assert gdp_row.iloc[0]["publish_date"] == datetime.date(2025, 1, 20)

    def test_merge_with_gdp_only(self):
        """仅 GDP 数据（无 m2/cpi/ppi）时应返回 GDP 行。"""
        df_gdp = pd.DataFrame(
            {
                "period": ["2024Q4"],
                "gdp": [35000000.0],
                "gdp_yoy": [5.2],
            }
        )
        result = MacroSyncStrategy._merge_macro_data(None, None, None, df_gdp)

        assert result is not None
        assert not result.empty
        assert "gdp_yoy" in result.columns
        assert result.iloc[0]["period"] == datetime.date(2024, 12, 31)

    def test_merge_with_none_gdp_falls_back_to_original_behavior(self):
        """df_gdp=None 时应与原 3 参数行为一致。"""
        df_m2 = pd.DataFrame({"period": ["202412"], "m2": [100.0]})
        result = MacroSyncStrategy._merge_macro_data(df_m2, None, None, None)

        assert result is not None
        assert "m2" in result.columns
        # 不应有 GDP 字段（因为 df_gdp 为 None）
        assert "gdp_yoy" not in result.columns

    def test_merge_with_empty_gdp_falls_back_to_original_behavior(self):
        """df_gdp 为空 DataFrame 时应与原 3 参数行为一致。"""
        df_m2 = pd.DataFrame({"period": ["202412"], "m2": [100.0]})
        result = MacroSyncStrategy._merge_macro_data(df_m2, None, None, pd.DataFrame())

        assert result is not None
        assert "m2" in result.columns
        assert "gdp_yoy" not in result.columns


class TestMacroSyncCancelSemantics:
    @pytest.mark.asyncio
    async def test_cancel_sets_status(self):
        ctx = MagicMock()
        ctx.cache = MagicMock()
        ctx.cache.engine = MagicMock()
        strategy = MacroSyncStrategy(ctx)
        strategy._sync_macro_monthly = AsyncMock()
        strategy._sync_shibor_daily = AsyncMock()
        strategy._sync_index_weights = AsyncMock()

        async def cancel_after_first(result):
            strategy._cancelled = True

        strategy._sync_macro_monthly = cancel_after_first
        result = await strategy.run()
        assert result.status == "cancelled"

    @pytest.mark.asyncio
    async def test_complete_sets_no_cancel_status(self):
        ctx = MagicMock()
        ctx.cache = MagicMock()
        ctx.cache.engine = MagicMock()
        strategy = MacroSyncStrategy(ctx)
        strategy._sync_macro_monthly = AsyncMock()
        strategy._sync_shibor_daily = AsyncMock()
        strategy._sync_index_weights = AsyncMock()
        result = await strategy.run()
        assert result.status != "cancelled"


class TestMacroSyncMergeIndicator:
    def test_none_df(self):
        df = pd.DataFrame({"period": ["202406"], "cpi": [2.0]})
        result = MacroSyncStrategy._merge_indicator(None, df, "cpi")
        assert result is not None
        assert "cpi" in result.columns

    def test_empty_df(self):
        merged = pd.DataFrame({"period": ["202406"], "m2": [100.0]})
        result = MacroSyncStrategy._merge_indicator(merged, pd.DataFrame(), "cpi")
        assert "cpi" not in result.columns

    def test_none_merged(self):
        result = MacroSyncStrategy._merge_indicator(None, None, "cpi")
        assert result is None

    def test_missing_target_col(self):
        merged = pd.DataFrame({"period": ["202406"], "m2": [100.0]})
        df = pd.DataFrame({"period": ["202406"], "other": [2.0]})
        result = MacroSyncStrategy._merge_indicator(merged, df, "cpi")
        assert "cpi" not in result.columns

    def test_missing_period_in_df(self):
        merged = pd.DataFrame({"period": ["202406"], "m2": [100.0]})
        df = pd.DataFrame({"cpi": [2.0]})
        result = MacroSyncStrategy._merge_indicator(merged, df, "cpi")
        assert "cpi" not in result.columns


class TestMacroSyncSyncMacroMonthly:
    @pytest.mark.asyncio
    async def test_with_data(self):
        ctx = MagicMock()
        ctx.cache = MagicMock()
        ctx.cache.engine = MagicMock()
        ctx.cache.sync_dao.update_sync_status = AsyncMock()
        ctx.api = MagicMock()
        ctx.api.get_macro_data = AsyncMock(return_value=pd.DataFrame({"period": ["202406"], "m2": [100.0]}))
        ctx.api.get_cn_gdp = AsyncMock(return_value=None)
        strategy = MacroSyncStrategy(ctx)
        strategy.dao = MagicMock()
        strategy.dao.get_macro_monthly_latest_dates = AsyncMock(return_value={"m2": None, "cpi": None, "ppi": None})
        strategy.dao.get_gdp_periods = AsyncMock(return_value=[])
        strategy.dao.save_macro_economy = AsyncMock(return_value=1)
        result = SyncResult()
        await strategy._sync_macro_monthly(result)
        assert result.added >= 0

    @pytest.mark.asyncio
    async def test_error(self):
        ctx = MagicMock()
        ctx.cache = MagicMock()
        ctx.cache.engine = MagicMock()
        ctx.api = MagicMock()
        ctx.api.get_macro_data = AsyncMock(side_effect=Exception("API error"))
        strategy = MacroSyncStrategy(ctx)
        strategy.dao = MagicMock()
        strategy.dao.get_macro_monthly_latest_dates = AsyncMock(return_value={"m2": None, "cpi": None, "ppi": None})
        result = SyncResult()
        await strategy._sync_macro_monthly(result)
        assert len(result.errors) > 0

    @staticmethod
    def _make_gdp_strategy(existing_periods):
        """构造带 GDP 缺口查询桩的 strategy（月度数据固定为 202412）。"""
        ctx = MagicMock()
        ctx.cache = MagicMock()
        ctx.cache.engine = MagicMock()
        ctx.cache.sync_dao.update_sync_status = AsyncMock()
        ctx.api = MagicMock()
        ctx.api.get_macro_data = AsyncMock(
            return_value=pd.DataFrame({"period": ["202412"], "m2": [100.0], "m2_yoy": [5.0]})
        )
        ctx.api.get_cn_gdp = AsyncMock(
            return_value=pd.DataFrame(
                {
                    "period": ["2024Q2"],
                    "gdp": [35000000.0],
                    "gdp_yoy": [5.2],
                    "pi": [2500000.0],
                    "pi_yoy": [3.1],
                    "si": [14000000.0],
                    "si_yoy": [5.0],
                    "ti": [18500000.0],
                    "ti_yoy": [5.8],
                }
            )
        )
        strategy = MacroSyncStrategy(ctx)
        strategy.dao = MagicMock()
        strategy.dao.get_macro_monthly_latest_dates = AsyncMock(
            return_value={
                "m2": datetime.date(2024, 12, 1),
                "cpi": datetime.date(2024, 12, 1),
                "ppi": datetime.date(2024, 12, 1),
            }
        )
        strategy.dao.get_gdp_periods = AsyncMock(return_value=list(existing_periods))
        strategy.dao.save_macro_economy = AsyncMock(return_value=2)
        return strategy, ctx

    @staticmethod
    def _quarter_ends(start_year: int, start_q: int, end_year: int, end_q: int) -> list[datetime.date]:
        months = {1: 3, 2: 6, 3: 9, 4: 12}
        days = {1: 31, 2: 30, 3: 30, 4: 31}
        result = []
        for year in range(start_year, end_year + 1):
            q_lo = start_q if year == start_year else 1
            q_hi = end_q if year == end_year else 4
            for q in range(q_lo, q_hi + 1):
                result.append(datetime.date(year, months[q], days[q]))
        return result

    @pytest.mark.asyncio
    async def test_sync_macro_monthly_includes_cn_gdp(self):
        """D2-06：首轮无 GDP 时按历史窗口区间补齐（start_q/end_q），而非单季。"""
        strategy, ctx = self._make_gdp_strategy([])
        result = SyncResult()
        with (
            patch("data.sync.macro.get_now", return_value=datetime.datetime(2024, 12, 15)),
            patch("utils.config_handler.ConfigHandler.get_init_history_years", return_value=1),
        ):
            await strategy._sync_macro_monthly(result)

        # 2024-12-15 → 最近已结束季度 2024Q3；窗口 = 2023Q1..2024Q3
        ctx.api.get_cn_gdp.assert_called_once_with(start_q="2023Q1", end_q="2024Q3")
        strategy.dao.save_macro_economy.assert_called_once()
        saved_df = strategy.dao.save_macro_economy.call_args.args[0]
        assert "gdp_yoy" in saved_df.columns

    @pytest.mark.asyncio
    async def test_sync_macro_monthly_backfills_gap_not_after_max_period(self):
        """D2-06：最新季度已存在时仍补齐中间缺口（不依赖月度 MAX(period) 往后拉）。"""
        existing = [p for p in self._quarter_ends(2023, 1, 2024, 3) if p != datetime.date(2024, 6, 30)]
        strategy, ctx = self._make_gdp_strategy(existing)
        result = SyncResult()
        with (
            patch("data.sync.macro.get_now", return_value=datetime.datetime(2024, 12, 15)),
            patch("utils.config_handler.ConfigHandler.get_init_history_years", return_value=1),
        ):
            await strategy._sync_macro_monthly(result)

        ctx.api.get_cn_gdp.assert_called_once_with(start_q="2024Q2", end_q="2024Q2")

    @pytest.mark.asyncio
    async def test_sync_macro_monthly_gdp_multiple_missing_runs(self):
        """D2-06：离散缺口按连续区间合并为多次 start_q/end_q 调用。"""
        existing = [
            datetime.date(2023, 3, 31),
            datetime.date(2023, 9, 30),
            datetime.date(2024, 3, 31),
            datetime.date(2024, 9, 30),
        ]
        strategy, ctx = self._make_gdp_strategy(existing)
        result = SyncResult()
        with (
            patch("data.sync.macro.get_now", return_value=datetime.datetime(2024, 12, 15)),
            patch("utils.config_handler.ConfigHandler.get_init_history_years", return_value=1),
        ):
            await strategy._sync_macro_monthly(result)

        calls = [c.kwargs for c in ctx.api.get_cn_gdp.call_args_list]
        assert calls == [
            {"start_q": "2023Q2", "end_q": "2023Q2"},
            {"start_q": "2023Q4", "end_q": "2023Q4"},
            {"start_q": "2024Q2", "end_q": "2024Q2"},
        ]

    @pytest.mark.asyncio
    async def test_sync_macro_monthly_no_gdp_fetch_when_complete(self):
        """D2-06：窗口内 GDP 无缺口时不调用 cn_gdp。"""
        strategy, ctx = self._make_gdp_strategy(self._quarter_ends(2023, 1, 2024, 3))
        result = SyncResult()
        with (
            patch("data.sync.macro.get_now", return_value=datetime.datetime(2024, 12, 15)),
            patch("utils.config_handler.ConfigHandler.get_init_history_years", return_value=1),
        ):
            await strategy._sync_macro_monthly(result)

        ctx.api.get_cn_gdp.assert_not_called()
        strategy.dao.get_gdp_periods.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_sync_gdp_backfill_skips_unpublished_quarter(self):
        """D2-06：保守发布日未到的季度不请求（1 月 5 日不拉上年 Q4）。"""
        strategy, ctx = self._make_gdp_strategy([])
        result = SyncResult()
        with (
            patch("data.sync.macro.get_now", return_value=datetime.datetime(2025, 1, 5)),
            patch("utils.config_handler.ConfigHandler.get_init_history_years", return_value=1),
        ):
            await strategy._sync_macro_monthly(result)

        ctx.api.get_cn_gdp.assert_called_once_with(start_q="2024Q1", end_q="2024Q3")

    @pytest.mark.asyncio
    async def test_sync_macro_monthly_gdp_permission_denied_does_not_block_m2(self):
        """Phase 2D：cn_gdp 权限不足不应阻断 m2/cpi/ppi 同步。"""
        ctx = MagicMock()
        ctx.cache = MagicMock()
        ctx.cache.engine = MagicMock()
        ctx.cache.sync_dao.update_sync_status = AsyncMock()
        ctx.api = MagicMock()
        ctx.api.get_macro_data = AsyncMock(return_value=pd.DataFrame({"period": ["202412"], "m2": [100.0]}))
        ctx.api.get_cn_gdp = AsyncMock(side_effect=TushareAPIPermissionError("cn_gdp", "no permission"))
        strategy = MacroSyncStrategy(ctx)
        strategy.dao = MagicMock()
        strategy.dao.get_macro_monthly_latest_dates = AsyncMock(
            return_value={
                "m2": datetime.date(2024, 12, 1),
                "cpi": datetime.date(2024, 12, 1),
                "ppi": datetime.date(2024, 12, 1),
            }
        )
        strategy.dao.get_gdp_periods = AsyncMock(return_value=[])
        strategy.dao.save_macro_economy = AsyncMock(return_value=1)

        result = SyncResult()
        await strategy._sync_macro_monthly(result)

        # m2 数据应正常保存（不被 GDP 权限错误阻断）
        strategy.dao.save_macro_economy.assert_called_once()
        # 不应有 fatal error（GDP 权限不足只记录 warning，不写入 result.errors）
        assert all("Macro Monthly" not in e or "permission" not in e.lower() for e in result.errors)


class TestMacroSyncMonthlyWatermarks:
    """D03-09：月度指标使用各自独立水位，领先指标/季末 GDP 行不得越过滞后指标。"""

    @staticmethod
    def _make_strategy(monthly_latest):
        ctx = MagicMock()
        ctx.cache = MagicMock()
        ctx.cache.engine = MagicMock()
        ctx.cache.sync_dao.update_sync_status = AsyncMock()
        ctx.api = MagicMock()
        ctx.api.get_macro_data = AsyncMock(
            return_value=pd.DataFrame({"period": ["202411"], "m2": [100.0], "cpi": [0.2], "ppi": [-1.0]})
        )
        ctx.api.get_cn_gdp = AsyncMock(return_value=None)
        strategy = MacroSyncStrategy(ctx)
        strategy.dao = MagicMock()
        strategy.dao.get_macro_monthly_latest_dates = AsyncMock(return_value=monthly_latest)
        strategy.dao.get_gdp_periods = AsyncMock(return_value=[])
        strategy.dao.save_macro_economy = AsyncMock(return_value=1)
        return strategy, ctx

    @pytest.mark.asyncio
    async def test_each_indicator_uses_own_start_m(self):
        """M2 领先一月时，cn_cpi/cn_ppi 的 start_m 仍从自身水位开始。"""
        strategy, ctx = self._make_strategy(
            {
                "m2": datetime.date(2024, 12, 1),
                "cpi": datetime.date(2024, 10, 1),
                "ppi": datetime.date(2024, 9, 1),
            }
        )
        result = SyncResult()
        with (
            patch("data.sync.macro.get_now", return_value=datetime.datetime(2024, 12, 15)),
            patch("utils.config_handler.ConfigHandler.get_init_history_years", return_value=1),
        ):
            await strategy._sync_macro_monthly(result)

        calls = {c.args[0]: c.kwargs["start_m"] for c in ctx.api.get_macro_data.call_args_list}
        assert calls == {"cn_m": "202412", "cn_cpi": "202410", "cn_ppi": "202409"}
        assert result.status == SyncStatus.SUCCESS.value

    @pytest.mark.asyncio
    async def test_gdp_only_history_falls_back_to_full_window(self):
        """库内仅有季度 GDP 行时三个月度指标均无水位 → 全历史拉取（start_m=None）。"""
        strategy, ctx = self._make_strategy({"m2": None, "cpi": None, "ppi": None})
        result = SyncResult()
        with (
            patch("data.sync.macro.get_now", return_value=datetime.datetime(2024, 12, 15)),
            patch("utils.config_handler.ConfigHandler.get_init_history_years", return_value=1),
        ):
            await strategy._sync_macro_monthly(result)

        calls = {c.args[0]: c.kwargs["start_m"] for c in ctx.api.get_macro_data.call_args_list}
        assert calls == {"cn_m": None, "cn_cpi": None, "cn_ppi": None}


class TestMacroSyncSyncShiborDaily:
    @pytest.mark.asyncio
    async def test_with_data(self):
        ctx = MagicMock()
        ctx.cache = MagicMock()
        ctx.cache.engine = MagicMock()
        ctx.cache.sync_dao.update_sync_status = AsyncMock()
        ctx.api = MagicMock()
        ctx.api.get_shibor = AsyncMock(return_value=pd.DataFrame({"date": ["20240614"], "shibor": [2.0]}))
        ctx.api.get_shibor_lpr = AsyncMock(return_value=pd.DataFrame())
        strategy = MacroSyncStrategy(ctx)
        strategy.dao = MagicMock()
        strategy.dao.get_shibor_latest_date = AsyncMock(return_value=None)
        strategy.dao.get_lpr_latest_date = AsyncMock(return_value=None)
        strategy.dao.save_shibor_daily = AsyncMock(return_value=1)
        strategy.dao.save_lpr_daily = AsyncMock(return_value=0)
        strategy._get_effective_trade_date = AsyncMock(return_value=datetime.date(2024, 6, 14))
        with patch("utils.config_handler.ConfigHandler.get_init_history_years", return_value=1):
            ctx.processor = MagicMock()
            ctx.processor.trade_calendar.get_trade_dates = AsyncMock(
                return_value=[datetime.date(2023, 1, 1), datetime.date(2024, 6, 14)]
            )
            result = SyncResult()
            await strategy._sync_shibor_daily(result)
            assert result.added >= 0
            assert result.status == SyncStatus.SUCCESS.value

    @pytest.mark.asyncio
    async def test_already_up_to_date(self):
        ctx = MagicMock()
        ctx.cache = MagicMock()
        ctx.cache.engine = MagicMock()
        ctx.api = MagicMock()
        ctx.api.get_shibor = AsyncMock()
        ctx.api.get_shibor_lpr = AsyncMock()
        strategy = MacroSyncStrategy(ctx)
        strategy.dao = MagicMock()
        strategy.dao.get_shibor_latest_date = AsyncMock(return_value="2024-06-15")
        strategy.dao.get_lpr_latest_date = AsyncMock(return_value=datetime.date(2024, 6, 15))
        strategy._get_effective_trade_date = AsyncMock(return_value=datetime.date(2024, 6, 14))
        result = SyncResult()
        await strategy._sync_shibor_daily(result)
        assert result.added == 0
        ctx.api.get_shibor.assert_not_awaited()
        ctx.api.get_shibor_lpr.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_error(self):
        ctx = MagicMock()
        ctx.cache = MagicMock()
        ctx.cache.engine = MagicMock()
        strategy = MacroSyncStrategy(ctx)
        strategy.dao = MagicMock()
        strategy.dao.get_shibor_latest_date = AsyncMock(side_effect=Exception("DB error"))
        strategy._get_effective_trade_date = AsyncMock(return_value=datetime.date(2024, 6, 14))
        result = SyncResult()
        await strategy._sync_shibor_daily(result)
        assert len(result.errors) > 0


class TestMacroSyncSyncShiborDailyWithLpr:
    """Phase 3G §4.3.4：_sync_shibor_daily 同时拉取 LPR 并独立入库（S15 fix）。"""

    @pytest.mark.asyncio
    async def test_sync_shibor_daily_includes_lpr(self):
        """shibor + LPR 数据同时拉取时，shibor 入 save_shibor_daily，LPR 独立入 save_lpr_daily。"""
        ctx = MagicMock()
        ctx.cache = MagicMock()
        ctx.cache.engine = MagicMock()
        ctx.cache.sync_dao.update_sync_status = AsyncMock()
        ctx.api = MagicMock()
        # R17（迁移 0015）：TushareClient._COLUMN_RENAMES 将 date/on/1w/3m 重命名为 record_date/on_rate/week_1/month_3
        # mock 直接返回重命名后的 DataFrame（模拟 _handle_api_call 自动重命名后的结果）
        ctx.api.get_shibor = AsyncMock(
            return_value=pd.DataFrame(
                {
                    "record_date": ["20240614"],
                    "on_rate": [1.8],
                    "week_1": [1.9],
                    "month_3": [2.0],
                }
            )
        )
        # LPR 返回 lpr_1y/lpr_5y 列
        ctx.api.get_shibor_lpr = AsyncMock(
            return_value=pd.DataFrame(
                {
                    "record_date": ["20240614"],
                    "lpr_1y": [3.45],
                    "lpr_5y": [3.95],
                }
            )
        )
        strategy = MacroSyncStrategy(ctx)
        strategy.dao = MagicMock()
        strategy.dao.get_shibor_latest_date = AsyncMock(return_value=None)
        strategy.dao.get_lpr_latest_date = AsyncMock(return_value=None)
        strategy.dao.save_shibor_daily = AsyncMock(return_value=1)
        strategy.dao.save_lpr_daily = AsyncMock(return_value=1)
        strategy._get_effective_trade_date = AsyncMock(return_value=datetime.date(2024, 6, 14))
        with patch("utils.config_handler.ConfigHandler.get_init_history_years", return_value=1):
            ctx.processor = MagicMock()
            ctx.processor.trade_calendar.get_trade_dates = AsyncMock(
                return_value=[datetime.date(2023, 1, 1), datetime.date(2024, 6, 14)]
            )
            result = SyncResult()
            await strategy._sync_shibor_daily(result)

        # S15 fix: shibor 入库时 df 不含 LPR 列（独立 upsert）
        strategy.dao.save_shibor_daily.assert_awaited_once()
        saved_df: pd.DataFrame = strategy.dao.save_shibor_daily.call_args.args[0]
        assert "lpr_1y" not in saved_df.columns
        assert "lpr_5y" not in saved_df.columns

        # LPR 通过独立 save_lpr_daily 入库
        strategy.dao.save_lpr_daily.assert_awaited_once()
        lpr_saved_df: pd.DataFrame = strategy.dao.save_lpr_daily.call_args.args[0]
        assert "lpr_1y" in lpr_saved_df.columns
        assert "lpr_5y" in lpr_saved_df.columns
        row = lpr_saved_df[lpr_saved_df["record_date"] == "20240614"].iloc[0]
        assert row["lpr_1y"] == 3.45
        assert row["lpr_5y"] == 3.95

    @pytest.mark.asyncio
    async def test_sync_shibor_daily_lpr_permission_denied_fallback(self):
        """LPR 权限不足时降级为仅同步 shibor，不阻断主流程。"""
        ctx = MagicMock()
        ctx.cache = MagicMock()
        ctx.cache.engine = MagicMock()
        ctx.cache.sync_dao.update_sync_status = AsyncMock()
        ctx.api = MagicMock()
        ctx.api.get_shibor = AsyncMock(return_value=pd.DataFrame({"record_date": ["20240614"], "on_rate": [1.8]}))
        ctx.api.get_shibor_lpr = AsyncMock(side_effect=TushareAPIPermissionError("shibor_lpr", "denied"))
        strategy = MacroSyncStrategy(ctx)
        strategy.dao = MagicMock()
        strategy.dao.get_shibor_latest_date = AsyncMock(return_value=None)
        strategy.dao.get_lpr_latest_date = AsyncMock(return_value=None)
        strategy.dao.save_shibor_daily = AsyncMock(return_value=1)
        strategy._get_effective_trade_date = AsyncMock(return_value=datetime.date(2024, 6, 14))
        with patch("utils.config_handler.ConfigHandler.get_init_history_years", return_value=1):
            ctx.processor = MagicMock()
            ctx.processor.trade_calendar.get_trade_dates = AsyncMock(
                return_value=[datetime.date(2023, 1, 1), datetime.date(2024, 6, 14)]
            )
            result = SyncResult()
            await strategy._sync_shibor_daily(result)

        # 验证 shibor 仍被入库（降级路径）
        strategy.dao.save_shibor_daily.assert_awaited_once()
        saved_df: pd.DataFrame = strategy.dao.save_shibor_daily.call_args.args[0]
        # LPR 列不应出现（未 merge）
        assert "lpr_1y" not in saved_df.columns
        # 权限不足属既有降级语义，不应标记 partial 也不写入错误
        assert result.status == SyncStatus.SUCCESS.value
        assert not any("shibor_lpr" in err for err in result.errors)

    @pytest.mark.asyncio
    async def test_lpr_transient_failure_marks_partial_and_keeps_shibor(self):
        """D03-09：非权限原因 LPR 失败必须标记 partial，Shibor 数据仍正常落库。"""
        ctx = MagicMock()
        ctx.cache = MagicMock()
        ctx.cache.engine = MagicMock()
        ctx.cache.sync_dao.update_sync_status = AsyncMock()
        ctx.api = MagicMock()
        ctx.api.get_shibor = AsyncMock(return_value=pd.DataFrame({"record_date": ["20240614"], "on_rate": [1.8]}))
        ctx.api.get_shibor_lpr = AsyncMock(side_effect=RuntimeError("lpr network down"))
        strategy = MacroSyncStrategy(ctx)
        strategy.dao = MagicMock()
        strategy.dao.get_shibor_latest_date = AsyncMock(return_value=None)
        strategy.dao.get_lpr_latest_date = AsyncMock(return_value=None)
        strategy.dao.save_shibor_daily = AsyncMock(return_value=1)
        strategy.dao.save_lpr_daily = AsyncMock(return_value=0)
        strategy._get_effective_trade_date = AsyncMock(return_value=datetime.date(2024, 6, 14))
        with patch("utils.config_handler.ConfigHandler.get_init_history_years", return_value=1):
            ctx.processor = MagicMock()
            ctx.processor.trade_calendar.get_trade_dates = AsyncMock(
                return_value=[datetime.date(2023, 1, 1), datetime.date(2024, 6, 14)]
            )
            result = SyncResult()
            await strategy._sync_shibor_daily(result)

        strategy.dao.save_shibor_daily.assert_awaited_once()
        strategy.dao.save_lpr_daily.assert_not_awaited()
        assert result.status == SyncStatus.PARTIAL.value
        assert any("Shibor LPR" in err for err in result.errors)

    @pytest.mark.asyncio
    async def test_lpr_resumes_from_independent_watermark_when_shibor_uptodate(self):
        """D03-09：Shibor 已补齐但 LPR 落后时，仍从 LPR 自身水位补拉。"""
        ctx = MagicMock()
        ctx.cache = MagicMock()
        ctx.cache.engine = MagicMock()
        ctx.cache.sync_dao.update_sync_status = AsyncMock()
        ctx.api = MagicMock()
        ctx.api.get_shibor = AsyncMock()
        ctx.api.get_shibor_lpr = AsyncMock(
            return_value=pd.DataFrame({"record_date": ["20240611"], "lpr_1y": [3.4], "lpr_5y": [3.9]})
        )
        strategy = MacroSyncStrategy(ctx)
        strategy.dao = MagicMock()
        strategy.dao.get_shibor_latest_date = AsyncMock(return_value=datetime.date(2024, 6, 14))
        strategy.dao.get_lpr_latest_date = AsyncMock(return_value=datetime.date(2024, 6, 10))
        strategy.dao.save_shibor_daily = AsyncMock(return_value=0)
        strategy.dao.save_lpr_daily = AsyncMock(return_value=1)
        strategy._get_effective_trade_date = AsyncMock(return_value=datetime.date(2024, 6, 14))
        result = SyncResult()
        await strategy._sync_shibor_daily(result)

        # Shibor 无缺口：不重复拉取
        ctx.api.get_shibor.assert_not_awaited()
        # LPR 从自身水位次日（06-11）续传
        ctx.api.get_shibor_lpr.assert_awaited_once_with(start_date="20240611", end_date="20240614")
        strategy.dao.save_lpr_daily.assert_awaited_once()
        assert result.status == SyncStatus.SUCCESS.value


class TestMacroSyncSyncIndexWeights:
    @pytest.mark.asyncio
    async def test_already_up_to_date(self):
        ctx = MagicMock()
        ctx.cache = MagicMock()
        ctx.cache.engine = MagicMock()
        ctx.cache.market_dao = MagicMock()
        ctx.cache.market_dao.get_latest_index_weight_dates = AsyncMock(
            return_value={code: "2024-06-01" for code in MAJOR_INDICES}
        )
        ctx.cache.sync_dao.update_sync_status = AsyncMock()
        strategy = MacroSyncStrategy(ctx)
        strategy._get_effective_trade_date = AsyncMock(return_value=datetime.date(2024, 6, 14))
        result = SyncResult()
        await strategy._sync_index_weights(result)
        assert result.added == 0

    @pytest.mark.asyncio
    async def test_no_latest_date(self):
        ctx = MagicMock()
        ctx.cache = MagicMock()
        ctx.cache.engine = MagicMock()
        ctx.cache.market_dao = MagicMock()
        ctx.cache.market_dao.get_latest_index_weight_dates = AsyncMock(return_value={})
        ctx.cache.market_dao.save_index_weights = AsyncMock(return_value=1)
        ctx.cache.sync_dao.update_sync_status = AsyncMock()
        ctx.api = MagicMock()
        ctx.api.get_index_weight = AsyncMock(return_value=pd.DataFrame({"index_code": ["399300.SZ"]}))
        strategy = MacroSyncStrategy(ctx)
        strategy._get_effective_trade_date = AsyncMock(return_value=datetime.date(2024, 6, 14))
        with patch("utils.config_handler.ConfigHandler.get_init_history_years", return_value=1):
            ctx.processor = MagicMock()
            ctx.processor.trade_calendar.get_trade_dates = AsyncMock(
                return_value=[datetime.date(2023, 1, 1), datetime.date(2024, 6, 14)]
            )
            result = SyncResult()
            await strategy._sync_index_weights(result)

    @pytest.mark.asyncio
    async def test_index_weight_sync_status_uses_independent_count(self):
        ctx = MagicMock()
        ctx.cache = MagicMock()
        ctx.cache.engine = MagicMock()
        ctx.cache.market_dao = MagicMock()
        ctx.cache.market_dao.get_latest_index_weight_dates = AsyncMock(return_value={})
        ctx.cache.market_dao.save_index_weights = AsyncMock(return_value=3)
        ctx.cache.sync_dao.update_sync_status = AsyncMock()
        ctx.api = MagicMock()
        ctx.api.get_index_weight = AsyncMock(return_value=pd.DataFrame({"index_code": ["399300.SZ"]}))
        strategy = MacroSyncStrategy(ctx)
        strategy._get_effective_trade_date = AsyncMock(return_value=datetime.date(2024, 6, 14))
        with patch("utils.config_handler.ConfigHandler.get_init_history_years", return_value=1):
            ctx.processor = MagicMock()
            ctx.processor.trade_calendar.get_trade_dates = AsyncMock(
                return_value=[datetime.date(2023, 1, 1), datetime.date(2024, 6, 14)]
            )
            result = SyncResult()
            await strategy._sync_index_weights(result)
            call_args = ctx.cache.sync_dao.update_sync_status.call_args
            assert call_args[0][0] == "index_weight"
            assert call_args[0][2] == 21

    @pytest.mark.asyncio
    async def test_index_weight_count_excludes_other_api_counts(self):
        ctx = MagicMock()
        ctx.cache = MagicMock()
        ctx.cache.engine = MagicMock()
        ctx.cache.market_dao = MagicMock()
        ctx.cache.market_dao.get_latest_index_weight_dates = AsyncMock(return_value={})
        ctx.cache.market_dao.save_index_weights = AsyncMock(return_value=2)
        ctx.cache.sync_dao.update_sync_status = AsyncMock()
        ctx.api = MagicMock()
        ctx.api.get_index_weight = AsyncMock(return_value=pd.DataFrame({"index_code": ["399300.SZ"]}))
        strategy = MacroSyncStrategy(ctx)
        strategy._get_effective_trade_date = AsyncMock(return_value=datetime.date(2024, 6, 14))
        with patch("utils.config_handler.ConfigHandler.get_init_history_years", return_value=1):
            ctx.processor = MagicMock()
            ctx.processor.trade_calendar.get_trade_dates = AsyncMock(
                return_value=[datetime.date(2023, 1, 1), datetime.date(2024, 6, 14)]
            )
            result = SyncResult()
            result.added = 100
            await strategy._sync_index_weights(result)
            call_args = ctx.cache.sync_dao.update_sync_status.call_args
            assert call_args[0][2] == 14

    @pytest.mark.asyncio
    async def test_truncated_not_saved_and_partial_status(self):
        """D03-01：index_weight 分页截断不得落库（避免 MAX(trade_date) 越过缺口），
        并记 partial（不推进 success 水位，R21/R24）。"""
        ctx = MagicMock()
        ctx.cache = MagicMock()
        ctx.cache.engine = MagicMock()
        ctx.cache.market_dao = MagicMock()
        # 仅第一个指数无水位，其余视为已最新，缩小断言范围
        latest = {code: "2024-06-13" for code in MAJOR_INDICES[1:]}
        ctx.cache.market_dao.get_latest_index_weight_dates = AsyncMock(return_value=latest)
        ctx.cache.market_dao.save_index_weights = AsyncMock(return_value=5)
        ctx.cache.sync_dao.update_sync_status = AsyncMock()
        ctx.api = MagicMock()
        truncated_df = pd.DataFrame({"index_code": [MAJOR_INDICES[0]]})
        truncated_df.attrs["truncated"] = True
        ctx.api.get_index_weight = AsyncMock(return_value=truncated_df)
        strategy = MacroSyncStrategy(ctx)
        strategy._get_effective_trade_date = AsyncMock(return_value=datetime.date(2024, 6, 14))
        with patch("utils.config_handler.ConfigHandler.get_init_history_years", return_value=1):
            ctx.processor = MagicMock()
            ctx.processor.trade_calendar.get_trade_dates = AsyncMock(
                return_value=[datetime.date(2023, 1, 1), datetime.date(2024, 6, 14)]
            )
            result = SyncResult()
            await strategy._sync_index_weights(result)

        ctx.cache.market_dao.save_index_weights.assert_not_awaited()
        assert result.added == 0
        assert result.status == SyncStatus.PARTIAL.value
        assert any("truncated" in e for e in result.errors)
        call = ctx.cache.sync_dao.update_sync_status.call_args
        assert call.kwargs.get("status") == "partial"

    @pytest.mark.asyncio
    async def test_cancel_in_loop_skips_update_sync_status(self):
        """P3-MacroSync-BreakReturn-Inconsistency 回归：循环内取消时跳过 update_sync_status。

        原实现 ``break`` 退出循环后会继续执行 ``update_sync_status``，
        记录部分结果误导监控；与 ``_sync_macro_monthly`` / ``_sync_shibor_daily``
        的 ``return`` 模式不一致。改为 ``return`` 后跳过状态写入，
        已 fetch 的部分由 ``save_index_weights`` 幂等落库。
        """
        ctx = MagicMock()
        ctx.cache = MagicMock()
        ctx.cache.engine = MagicMock()
        ctx.cache.market_dao = MagicMock()
        ctx.cache.market_dao.get_latest_index_weight_dates = AsyncMock(return_value={})
        ctx.cache.market_dao.save_index_weights = AsyncMock(return_value=2)
        ctx.cache.sync_dao.update_sync_status = AsyncMock()
        ctx.api = MagicMock()
        ctx.cancel_event = None  # 直接通过 _cancelled 标志触发，与基类 _check_cancelled 兼容

        call_count = [0]

        async def fake_get_index_weight(*args, **kwargs):
            call_count[0] += 1
            # 第一次 fetch 后触发取消，模拟用户在长循环中点取消
            strategy._cancelled = True
            return pd.DataFrame({"index_code": ["399300.SZ"]})

        ctx.api.get_index_weight = fake_get_index_weight
        strategy = MacroSyncStrategy(ctx)
        strategy._get_effective_trade_date = AsyncMock(return_value=datetime.date(2024, 6, 14))
        # M7.8: 转时间维度取消检查（每 2s）。mock time.monotonic 让每次迭代
        # 间隔 3s（>= _CANCEL_CHECK_INTERVAL_SECONDS）以触发 _check_cancelled 检查。
        with (
            patch("data.sync.macro.time.monotonic", side_effect=count(0, 3.0)),
            patch("utils.config_handler.ConfigHandler.get_init_history_years", return_value=1),
        ):
            ctx.processor = MagicMock()
            ctx.processor.trade_calendar.get_trade_dates = AsyncMock(
                return_value=[datetime.date(2023, 1, 1), datetime.date(2024, 6, 14)]
            )
            result = SyncResult()
            await strategy._sync_index_weights(result)

        # 取消信号在第一个 index fetch 后触发，循环应在下一次 _check_cancelled 时 return
        assert result.status == "cancelled"
        # 关键断言：取消时不应调用 update_sync_status（与 sibling 方法一致）
        ctx.cache.sync_dao.update_sync_status.assert_not_called()
        # 已 fetch 的部分应已落库（幂等可重入，下次同步可继续）
        ctx.cache.market_dao.save_index_weights.assert_awaited_once()
        assert result.added == 2

    @pytest.mark.asyncio
    async def test_cancel_after_partial_failure_overwrites_status_and_skips_update(self):
        """边界场景：partial 失败后再取消，cancel 应覆盖 partial 状态并跳过 update_sync_status。

        验证点（Skeptic 检视发现）：
        1. 第一个 index fetch 失败 → result.status = PARTIAL，error 记入 result.errors
        2. 第二个 index fetch 成功并设置 _cancelled = True
        3. 第三个迭代 _check_cancelled 返回 True → return
        4. result.status 应被覆盖为 "cancelled"（cancel 优先于 partial）
        5. result.errors 应保留 partial 失败的脱敏记录
        6. update_sync_status 不应被调用（与循环内取消语义一致）
        """
        from data.constants import MAJOR_INDICES

        ctx = MagicMock()
        ctx.cache = MagicMock()
        ctx.cache.engine = MagicMock()
        ctx.cache.market_dao = MagicMock()
        ctx.cache.market_dao.get_latest_index_weight_dates = AsyncMock(return_value={})
        ctx.cache.market_dao.save_index_weights = AsyncMock(return_value=2)
        ctx.cache.sync_dao.update_sync_status = AsyncMock()
        ctx.cancel_event = None

        call_count = [0]
        failed_idx_code = MAJOR_INDICES[0]

        async def fake_get_index_weight(*args, **kwargs):
            call_count[0] += 1
            if call_count[0] == 1:
                raise RuntimeError(f"fetch failed for {failed_idx_code}")
            # 第二次 fetch 成功后触发取消，模拟用户在 partial 失败后点取消
            strategy._cancelled = True
            return pd.DataFrame({"index_code": [kwargs.get("index_code", "000300.SH")]})

        ctx.api = MagicMock()
        ctx.api.get_index_weight = fake_get_index_weight
        strategy = MacroSyncStrategy(ctx)
        strategy._get_effective_trade_date = AsyncMock(return_value=datetime.date(2024, 6, 14))
        # M7.8: 转时间维度取消检查（每 2s）。mock time.monotonic 让每次迭代
        # 间隔 3s（>= _CANCEL_CHECK_INTERVAL_SECONDS）以触发 _check_cancelled 检查。
        with (
            patch("data.sync.macro.time.monotonic", side_effect=count(0, 3.0)),
            patch("utils.config_handler.ConfigHandler.get_init_history_years", return_value=1),
        ):
            ctx.processor = MagicMock()
            ctx.processor.trade_calendar.get_trade_dates = AsyncMock(
                return_value=[datetime.date(2023, 1, 1), datetime.date(2024, 6, 14)]
            )
            result = SyncResult()
            await strategy._sync_index_weights(result)

        # cancel 应覆盖 partial 状态（_check_cancelled 直接写 result.status）
        assert result.status == "cancelled"
        # partial 失败的错误记录应保留（不被 cancel 抹除）
        assert any(f"index_code={failed_idx_code}:" in err for err in result.errors)
        # 取消时不应调用 update_sync_status
        ctx.cache.sync_dao.update_sync_status.assert_not_called()
        # 第二个 index 的数据应已落库
        ctx.cache.market_dao.save_index_weights.assert_awaited_once()
        assert result.added == 2

    @pytest.mark.asyncio
    async def test_error(self):
        ctx = MagicMock()
        ctx.cache = MagicMock()
        ctx.cache.engine = MagicMock()
        ctx.cache.market_dao = MagicMock()
        ctx.cache.market_dao.get_latest_index_weight_dates = AsyncMock(side_effect=Exception("DB error"))
        strategy = MacroSyncStrategy(ctx)
        strategy._get_effective_trade_date = AsyncMock(return_value=datetime.date(2024, 6, 14))
        result = SyncResult()
        await strategy._sync_index_weights(result)
        assert len(result.errors) > 0


class TestMacroSyncRun:
    @pytest.mark.asyncio
    async def test_run_success(self):
        ctx = MagicMock()
        ctx.cache = MagicMock()
        ctx.cache.engine = MagicMock()
        strategy = MacroSyncStrategy(ctx)
        strategy._sync_macro_monthly = AsyncMock()
        strategy._sync_shibor_daily = AsyncMock()
        strategy._sync_index_weights = AsyncMock()
        result = await strategy.run()
        assert result is not None

    @pytest.mark.asyncio
    async def test_run_cancelled_after_monthly(self):
        ctx = MagicMock()
        ctx.cache = MagicMock()
        ctx.cache.engine = MagicMock()
        strategy = MacroSyncStrategy(ctx)

        async def mock_monthly(result):
            strategy._cancelled = True

        strategy._sync_macro_monthly = mock_monthly
        strategy._sync_shibor_daily = AsyncMock()
        strategy._sync_index_weights = AsyncMock()
        result = await strategy.run()
        assert result is not None

    @pytest.mark.asyncio
    async def test_run_exception(self):
        ctx = MagicMock()
        ctx.cache = MagicMock()
        ctx.cache.engine = MagicMock()
        strategy = MacroSyncStrategy(ctx)

        async def mock_monthly(result):
            raise Exception("test error")

        strategy._sync_macro_monthly = mock_monthly
        strategy._sync_shibor_daily = AsyncMock()
        strategy._sync_index_weights = AsyncMock()
        result = await strategy.run()
        assert result.status == "failed"


class TestMacroMergeIndicator:
    def test_none_df(self):
        result = MacroSyncStrategy._merge_indicator(None, None, "cpi")
        assert result is None

    def test_empty_df(self):
        result = MacroSyncStrategy._merge_indicator(None, pd.DataFrame(), "cpi")
        assert result is None

    def test_missing_target_col(self):
        df = pd.DataFrame({"period": ["202406"], "other": [1.0]})
        result = MacroSyncStrategy._merge_indicator(None, df, "cpi")
        assert result is None

    def test_missing_period_col(self):
        df = pd.DataFrame({"cpi": [2.1]})
        result = MacroSyncStrategy._merge_indicator(None, df, "cpi")
        assert result is None

    def test_valid_indicator_new(self):
        df = pd.DataFrame({"period": ["202406"], "cpi": [2.1]})
        result = MacroSyncStrategy._merge_indicator(None, df, "cpi")
        assert result is not None
        assert "cpi" in result.columns

    def test_valid_indicator_merge(self):
        merged = pd.DataFrame({"period": ["202406"], "m2": [100]})
        df_cpi = pd.DataFrame({"period": ["202406"], "cpi": [2.1]})
        result = MacroSyncStrategy._merge_indicator(merged, df_cpi, "cpi")
        assert "m2" in result.columns
        assert "cpi" in result.columns


class TestMacroMergeMacroData:
    def test_all_none(self):
        ctx = MagicMock(spec=SyncContext)
        ctx.cache = MagicMock()
        ctx.cache.engine = MagicMock()
        result = MacroSyncStrategy._merge_macro_data(None, None, None)
        assert result is None

    def test_m2_only(self):
        ctx = MagicMock(spec=SyncContext)
        ctx.cache = MagicMock()
        ctx.cache.engine = MagicMock()
        df_m2 = pd.DataFrame({"period": ["202406"], "m2": [100], "m2_yoy": [5.0]})
        result = MacroSyncStrategy._merge_macro_data(df_m2, None, None)
        assert result is not None
        assert "m2" in result.columns

    def test_merge_all(self):
        ctx = MagicMock(spec=SyncContext)
        ctx.cache = MagicMock()
        ctx.cache.engine = MagicMock()
        df_m2 = pd.DataFrame({"period": ["202406"], "m2": [100], "m2_yoy": [5.0]})
        df_cpi = pd.DataFrame({"period": ["202406"], "cpi": [2.1]})
        df_ppi = pd.DataFrame({"period": ["202406"], "ppi": [-1.5]})
        result = MacroSyncStrategy._merge_macro_data(df_m2, df_cpi, df_ppi)
        assert result is not None
        assert "m2" in result.columns
        assert "cpi" in result.columns
        assert "ppi" in result.columns

    def test_no_period_column(self):
        ctx = MagicMock(spec=SyncContext)
        ctx.cache = MagicMock()
        ctx.cache.engine = MagicMock()
        df_m2 = pd.DataFrame({"m2": [100]})
        result = MacroSyncStrategy._merge_macro_data(df_m2, None, None)
        assert result is None


class TestMacroSyncStrategyRun:
    @pytest.mark.asyncio
    async def test_run_cancelled_after_monthly(self):
        ctx = MagicMock(spec=SyncContext)
        ctx.cache = MagicMock()
        ctx.cache.engine = MagicMock()
        strategy = MacroSyncStrategy(ctx)
        strategy._cancelled = True
        mock_dao_instance = MagicMock()
        mock_dao_instance.get_macro_monthly_latest_dates = AsyncMock(
            return_value={"m2": None, "cpi": None, "ppi": None}
        )
        mock_dao_instance.get_macro_latest_date = AsyncMock(return_value=None)
        mock_dao_instance.get_gdp_periods = AsyncMock(return_value=[])
        mock_dao_instance.save_macro_economy = AsyncMock(return_value=0)
        mock_dao_instance.get_shibor_latest_date = AsyncMock(return_value=datetime.date(2024, 6, 15))
        mock_dao_instance.get_lpr_latest_date = AsyncMock(return_value=datetime.date(2024, 6, 15))
        strategy.dao = mock_dao_instance
        strategy._get_effective_trade_date = AsyncMock(return_value=datetime.date(2024, 6, 14))
        ctx.api = MagicMock()
        ctx.api.get_macro_data = AsyncMock(return_value=None)
        result = await strategy.run()
        assert isinstance(result, SyncResult)

    @pytest.mark.asyncio
    async def test_run_exception(self):
        ctx = MagicMock(spec=SyncContext)
        ctx.cache = MagicMock()
        ctx.cache.engine = MagicMock()
        strategy = MacroSyncStrategy(ctx)
        mock_dao_instance = MagicMock()
        mock_dao_instance.get_macro_monthly_latest_dates = AsyncMock(
            return_value={"m2": None, "cpi": None, "ppi": None}
        )
        mock_dao_instance.get_macro_latest_date = AsyncMock(return_value=None)
        mock_dao_instance.get_gdp_periods = AsyncMock(return_value=[])
        mock_dao_instance.save_macro_economy = AsyncMock(return_value=0)
        mock_dao_instance.get_shibor_latest_date = AsyncMock(side_effect=RuntimeError("fatal db error"))
        strategy.dao = mock_dao_instance
        ctx.api = MagicMock()
        ctx.api.get_macro_data = AsyncMock(return_value=None)
        ctx.api.get_shibor = AsyncMock(side_effect=RuntimeError("fatal db error"))
        result = await strategy.run()
        assert result.status == "failed" or len(result.errors) > 0


class TestMacroSyncStrategySyncIndexWeights:
    @pytest.mark.asyncio
    async def test_index_weights_already_uptodate(self):
        import datetime

        ctx = MagicMock(spec=SyncContext)
        ctx.cache = MagicMock()
        ctx.cache.engine = MagicMock()
        strategy = MacroSyncStrategy(ctx)
        today = datetime.date(2024, 6, 15)
        strategy._get_effective_trade_date = AsyncMock(return_value=today)
        mock_market_dao = MagicMock()
        mock_market_dao.get_latest_index_weight_dates = AsyncMock(
            return_value={code: "2024-06-10" for code in MAJOR_INDICES}
        )
        ctx.cache.market_dao = mock_market_dao
        result = SyncResult()
        await strategy._sync_index_weights(result)
        assert result.added == 0


class TestMacroSyncStrategySyncShibor:
    @pytest.mark.asyncio
    async def test_shibor_already_uptodate(self):
        ctx = MagicMock(spec=SyncContext)
        ctx.cache = MagicMock()
        ctx.cache.engine = MagicMock()
        strategy = MacroSyncStrategy(ctx)
        mock_dao_instance = MagicMock()
        today = datetime.date(2024, 6, 15)
        mock_dao_instance.get_shibor_latest_date = AsyncMock(return_value="20240616")
        mock_dao_instance.get_lpr_latest_date = AsyncMock(return_value="20240616")
        strategy.dao = mock_dao_instance
        strategy._get_effective_trade_date = AsyncMock(return_value=today)
        result = SyncResult()
        await strategy._sync_shibor_daily(result)
        assert len(result.errors) == 0

    @pytest.mark.asyncio
    @patch("utils.config_handler.ConfigHandler")
    async def test_shibor_no_latest(self, mock_ch):
        mock_ch.get_init_history_years.return_value = 1
        ctx = MagicMock(spec=SyncContext)
        ctx.cache = MagicMock()
        ctx.cache.engine = MagicMock()
        strategy = MacroSyncStrategy(ctx)
        mock_dao_instance = MagicMock()
        mock_dao_instance.get_shibor_latest_date = AsyncMock(return_value=None)
        mock_dao_instance.get_lpr_latest_date = AsyncMock(return_value=None)
        mock_dao_instance.save_shibor_daily = AsyncMock(return_value=10)
        mock_dao_instance.save_lpr_daily = AsyncMock(return_value=0)
        strategy.dao = mock_dao_instance
        today = datetime.date(2024, 6, 15)
        strategy._get_effective_trade_date = AsyncMock(return_value=today)
        ctx.api = MagicMock()
        ctx.api.get_shibor = AsyncMock(return_value=pd.DataFrame({"record_date": ["20240615"], "on_rate": [2.0]}))
        ctx.api.get_shibor_lpr = AsyncMock(return_value=pd.DataFrame())
        ctx.processor = MagicMock()
        ctx.processor.trade_calendar.get_trade_dates = AsyncMock(return_value=[datetime.date(2024, 1, 1)])
        result = SyncResult()
        await strategy._sync_shibor_daily(result)
        assert result.added == 10


class TestMacroSyncIndexWeightCounterIsolation:
    @pytest.mark.asyncio
    async def test_index_weight_counter_excludes_prior_added(self):
        from data.constants import MAJOR_INDICES

        ctx = MagicMock()
        ctx.cache = MagicMock()
        ctx.cache.engine = MagicMock()
        ctx.cache.market_dao = MagicMock()
        ctx.cache.market_dao.get_latest_index_weight_dates = AsyncMock(return_value={})
        ctx.cache.market_dao.save_index_weights = AsyncMock(return_value=3)
        ctx.cache.sync_dao.update_sync_status = AsyncMock()
        ctx.api = MagicMock()
        ctx.api.get_index_weight = AsyncMock(
            return_value=pd.DataFrame({"index_code": ["000001.SH"], "con_code": ["600000.SH"]}),
        )
        strategy = MacroSyncStrategy(ctx)
        strategy._get_effective_trade_date = AsyncMock(return_value=datetime.date(2024, 6, 14))
        with patch("utils.config_handler.ConfigHandler.get_init_history_years", return_value=1):
            ctx.processor = MagicMock()
            ctx.processor.trade_calendar.get_trade_dates = AsyncMock(
                return_value=[datetime.date(2023, 1, 1), datetime.date(2024, 6, 14)],
            )
            result = SyncResult()
            result.added = 50
            await strategy._sync_index_weights(result)
            call_args = ctx.cache.sync_dao.update_sync_status.call_args
            assert call_args[0][0] == "index_weight"
            expected_iw_count = 3 * len(MAJOR_INDICES)
            assert call_args[0][2] == expected_iw_count
            assert call_args[0][2] != result.added


class TestMacroSyncEngineDisposedError:
    @pytest.mark.asyncio
    async def test_get_effective_trade_date_reraises_engine_disposed(self):
        ctx = MagicMock()
        ctx.cache = MagicMock()
        ctx.cache.engine = MagicMock()
        ctx.processor = MagicMock()
        ctx.processor.trade_calendar.get_latest_trade_date = AsyncMock(
            side_effect=EngineDisposedError("Engine disposed")
        )
        strategy = MacroSyncStrategy(ctx)
        with pytest.raises(EngineDisposedError):
            await strategy._get_effective_trade_date()

    @pytest.mark.asyncio
    async def test_run_handles_engine_disposed_error(self):
        # R5 举一反三 fix: EngineDisposedError 必须 raise 让调用方感知，不可 swallow
        ctx = MagicMock()
        ctx.cache = MagicMock()
        ctx.cache.engine = MagicMock()
        strategy = MacroSyncStrategy(ctx)

        async def mock_monthly(result):
            raise EngineDisposedError("Engine disposed")

        strategy._sync_macro_monthly = mock_monthly
        strategy._sync_shibor_daily = AsyncMock()
        strategy._sync_index_weights = AsyncMock()
        with pytest.raises(EngineDisposedError):
            await strategy.run()

    @pytest.mark.asyncio
    async def test_sync_macro_monthly_reraises_engine_disposed(self):
        ctx = MagicMock()
        ctx.cache = MagicMock()
        ctx.cache.engine = MagicMock()
        ctx.api = MagicMock()
        ctx.api.get_macro_data = AsyncMock(side_effect=EngineDisposedError("Engine disposed"))
        strategy = MacroSyncStrategy(ctx)
        strategy.dao = MagicMock()
        strategy.dao.get_macro_monthly_latest_dates = AsyncMock(return_value={"m2": None, "cpi": None, "ppi": None})
        result = SyncResult()
        with pytest.raises(EngineDisposedError):
            await strategy._sync_macro_monthly(result)

    @pytest.mark.asyncio
    async def test_sync_shibor_reraises_engine_disposed(self):
        ctx = MagicMock()
        ctx.cache = MagicMock()
        ctx.cache.engine = MagicMock()
        ctx.api = MagicMock()
        ctx.api.get_shibor = AsyncMock(side_effect=EngineDisposedError("Engine disposed"))
        strategy = MacroSyncStrategy(ctx)
        strategy.dao = MagicMock()
        strategy.dao.get_shibor_latest_date = AsyncMock(return_value=None)
        strategy.dao.get_lpr_latest_date = AsyncMock(return_value=None)
        strategy._get_effective_trade_date = AsyncMock(return_value=datetime.date(2024, 6, 14))
        with patch("utils.config_handler.ConfigHandler.get_init_history_years", return_value=1):
            ctx.processor = MagicMock()
            ctx.processor.trade_calendar.get_trade_dates = AsyncMock(return_value=[datetime.date(2023, 1, 1)])
            result = SyncResult()
            with pytest.raises(EngineDisposedError):
                await strategy._sync_shibor_daily(result)

    @pytest.mark.asyncio
    async def test_sync_index_weights_reraises_engine_disposed(self):
        ctx = MagicMock()
        ctx.cache = MagicMock()
        ctx.cache.engine = MagicMock()
        ctx.cache.market_dao = MagicMock()
        ctx.cache.market_dao.get_latest_index_weight_dates = AsyncMock(
            side_effect=EngineDisposedError("Engine disposed")
        )
        strategy = MacroSyncStrategy(ctx)
        strategy._get_effective_trade_date = AsyncMock(return_value=datetime.date(2024, 6, 14))
        result = SyncResult()
        with pytest.raises(EngineDisposedError):
            await strategy._sync_index_weights(result)


class TestMacroSyncCancelledError:
    @pytest.mark.asyncio
    async def test_run_propagates_cancelled_error(self):
        ctx = MagicMock()
        ctx.cache = MagicMock()
        ctx.cache.engine = MagicMock()
        strategy = MacroSyncStrategy(ctx)

        async def mock_monthly(result):
            raise asyncio.CancelledError()

        strategy._sync_macro_monthly = mock_monthly
        strategy._sync_shibor_daily = AsyncMock()
        strategy._sync_index_weights = AsyncMock()
        with pytest.raises(asyncio.CancelledError):
            await strategy.run()

    @pytest.mark.asyncio
    async def test_run_sets_cancelled_status_on_cancelled_flag(self):
        ctx = MagicMock()
        ctx.cache = MagicMock()
        ctx.cache.engine = MagicMock()
        strategy = MacroSyncStrategy(ctx)

        async def mock_monthly(result):
            pass

        async def mock_shibor(result):
            strategy._cancelled = True

        strategy._sync_macro_monthly = mock_monthly
        strategy._sync_shibor_daily = mock_shibor
        strategy._sync_index_weights = AsyncMock()
        result = await strategy.run()
        assert result.status == "cancelled"


class TestMacroSyncTusharePermissionError:
    @pytest.mark.asyncio
    async def test_sync_macro_monthly_handles_permission_error(self):
        ctx = MagicMock()
        ctx.cache = MagicMock()
        ctx.cache.engine = MagicMock()
        ctx.cache.sync_dao.update_sync_status = AsyncMock()
        ctx.api = MagicMock()
        ctx.api.get_macro_data = AsyncMock(side_effect=TushareAPIPermissionError("macro_data", "Permission denied"))
        strategy = MacroSyncStrategy(ctx)
        strategy.dao = MagicMock()
        strategy.dao.get_macro_monthly_latest_dates = AsyncMock(return_value={"m2": None, "cpi": None, "ppi": None})
        strategy.dao.get_macro_latest_date = AsyncMock(return_value="20240601")
        result = SyncResult()
        await strategy._sync_macro_monthly(result)
        # D03-12：权限不足是可见降级（warnings+partial），不计入 errors——
        # 否则 data_processor 会把账户档位限制当成真实失败，阻断初始化。
        assert result.errors == []
        assert len(result.warnings) == 1
        assert "permission denied" in result.warnings[0].lower()
        assert result.status == SyncStatus.PARTIAL.value
        call_kwargs = ctx.cache.sync_dao.update_sync_status.call_args
        assert call_kwargs[1].get("status") == "skipped_permission"

    @pytest.mark.asyncio
    async def test_sync_shibor_handles_permission_error(self):
        ctx = MagicMock()
        ctx.cache = MagicMock()
        ctx.cache.engine = MagicMock()
        ctx.cache.sync_dao.update_sync_status = AsyncMock()
        ctx.api = MagicMock()
        ctx.api.get_shibor = AsyncMock(side_effect=TushareAPIPermissionError("shibor", "Permission denied"))
        strategy = MacroSyncStrategy(ctx)
        strategy.dao = MagicMock()
        strategy.dao.get_shibor_latest_date = AsyncMock(return_value=None)
        strategy.dao.get_lpr_latest_date = AsyncMock(return_value=None)
        strategy._get_effective_trade_date = AsyncMock(return_value=datetime.date(2024, 6, 14))
        with patch("utils.config_handler.ConfigHandler.get_init_history_years", return_value=1):
            ctx.processor = MagicMock()
            ctx.processor.trade_calendar.get_trade_dates = AsyncMock(return_value=[datetime.date(2023, 1, 1)])
            result = SyncResult()
            await strategy._sync_shibor_daily(result)
            assert result.errors == []
            assert len(result.warnings) == 1
            assert "permission denied" in result.warnings[0].lower()
            assert result.status == SyncStatus.PARTIAL.value

    @pytest.mark.asyncio
    async def test_sync_index_weights_handles_permission_error(self):
        ctx = MagicMock()
        ctx.cache = MagicMock()
        ctx.cache.engine = MagicMock()
        ctx.cache.market_dao = MagicMock()
        ctx.cache.market_dao.get_latest_index_weight_dates = AsyncMock(return_value={})
        ctx.cache.sync_dao.update_sync_status = AsyncMock()
        ctx.api = MagicMock()
        ctx.api.get_index_weight = AsyncMock(side_effect=TushareAPIPermissionError("index_weight", "Permission denied"))
        strategy = MacroSyncStrategy(ctx)
        strategy._get_effective_trade_date = AsyncMock(return_value=datetime.date(2024, 6, 14))
        with patch("utils.config_handler.ConfigHandler.get_init_history_years", return_value=1):
            ctx.processor = MagicMock()
            ctx.processor.trade_calendar.get_trade_dates = AsyncMock(
                return_value=[datetime.date(2023, 1, 1), datetime.date(2024, 6, 14)]
            )
            result = SyncResult()
            await strategy._sync_index_weights(result)
            assert result.added == 0
            # D05-F04: 全部权限拒绝且无数据落库 → 如实记 skipped_permission（不伪装成合法空）
            assert ctx.cache.sync_dao.update_sync_status.call_args.kwargs["status"] == "skipped_permission"

    @pytest.mark.asyncio
    async def test_sync_index_weights_handles_outer_permission_error(self):
        ctx = MagicMock()
        ctx.cache = MagicMock()
        ctx.cache.engine = MagicMock()
        ctx.cache.market_dao = MagicMock()
        ctx.cache.market_dao.get_latest_index_weight_dates = AsyncMock(
            side_effect=TushareAPIPermissionError("index_weight", "Permission denied")
        )
        ctx.cache.sync_dao.update_sync_status = AsyncMock()
        strategy = MacroSyncStrategy(ctx)
        strategy._get_effective_trade_date = AsyncMock(return_value=datetime.date(2024, 6, 14))
        result = SyncResult()
        await strategy._sync_index_weights(result)
        assert result.added == 0


class TestMacroSyncShiborDateParsing:
    @pytest.mark.asyncio
    async def test_sync_shibor_invalid_date_fallback(self):
        ctx = MagicMock()
        ctx.cache = MagicMock()
        ctx.cache.engine = MagicMock()
        ctx.cache.sync_dao.update_sync_status = AsyncMock()
        ctx.api = MagicMock()
        ctx.api.get_shibor = AsyncMock(return_value=pd.DataFrame({"record_date": ["20240614"], "on_rate": [2.0]}))
        ctx.api.get_shibor_lpr = AsyncMock(return_value=pd.DataFrame())
        strategy = MacroSyncStrategy(ctx)
        strategy.dao = MagicMock()
        strategy.dao.get_shibor_latest_date = AsyncMock(return_value="invalid-date-format")
        strategy.dao.get_lpr_latest_date = AsyncMock(return_value=datetime.date(2024, 6, 13))
        strategy.dao.save_shibor_daily = AsyncMock(return_value=1)
        strategy.dao.save_lpr_daily = AsyncMock(return_value=0)
        strategy._get_effective_trade_date = AsyncMock(return_value=datetime.date(2024, 6, 14))
        result = SyncResult()
        await strategy._sync_shibor_daily(result)
        assert result.added == 1

    @pytest.mark.asyncio
    async def test_lpr_invalid_date_fallback_does_not_block_shibor(self):
        """D03-09：LPR 水位解析失败时回退一年窗口，不阻断 Shibor 同步。"""
        ctx = MagicMock()
        ctx.cache = MagicMock()
        ctx.cache.engine = MagicMock()
        ctx.cache.sync_dao.update_sync_status = AsyncMock()
        ctx.api = MagicMock()
        ctx.api.get_shibor = AsyncMock(return_value=pd.DataFrame({"record_date": ["20240614"], "on_rate": [2.0]}))
        ctx.api.get_shibor_lpr = AsyncMock(return_value=pd.DataFrame())
        strategy = MacroSyncStrategy(ctx)
        strategy.dao = MagicMock()
        strategy.dao.get_shibor_latest_date = AsyncMock(return_value=datetime.date(2024, 6, 13))
        strategy.dao.get_lpr_latest_date = AsyncMock(return_value="invalid-lpr-date")
        strategy.dao.save_shibor_daily = AsyncMock(return_value=1)
        strategy.dao.save_lpr_daily = AsyncMock(return_value=0)
        strategy._get_effective_trade_date = AsyncMock(return_value=datetime.date(2024, 6, 14))
        result = SyncResult()
        await strategy._sync_shibor_daily(result)
        assert result.added == 1
        ctx.api.get_shibor_lpr.assert_awaited_once()
        assert ctx.api.get_shibor_lpr.call_args.kwargs["end_date"] == "20240614"


class TestMacroSyncIndexWeightsIndividualError:
    @pytest.mark.asyncio
    async def test_index_weight_individual_index_error_continues(self):
        ctx = MagicMock()
        ctx.cache = MagicMock()
        ctx.cache.engine = MagicMock()
        ctx.cache.market_dao = MagicMock()
        ctx.cache.market_dao.get_latest_index_weight_dates = AsyncMock(return_value={})
        ctx.cache.market_dao.save_index_weights = AsyncMock(return_value=5)
        ctx.cache.sync_dao.update_sync_status = AsyncMock()

        call_count = 0

        def mock_get_index_weight(*args, **kwargs):
            nonlocal call_count
            call_count += 1
            if call_count == 1:
                raise Exception("Individual index error")
            return pd.DataFrame({"index_code": ["000001.SH"]})

        ctx.api = MagicMock()
        ctx.api.get_index_weight = AsyncMock(side_effect=mock_get_index_weight)
        strategy = MacroSyncStrategy(ctx)
        strategy._get_effective_trade_date = AsyncMock(return_value=datetime.date(2024, 6, 14))
        with patch("utils.config_handler.ConfigHandler.get_init_history_years", return_value=1):
            ctx.processor = MagicMock()
            ctx.processor.trade_calendar.get_trade_dates = AsyncMock(
                return_value=[datetime.date(2023, 1, 1), datetime.date(2024, 6, 14)]
            )
            result = SyncResult()
            await strategy._sync_index_weights(result)
            assert call_count >= 2

    @pytest.mark.asyncio
    async def test_index_weight_individual_engine_disposed_reraises(self):

        ctx = MagicMock()
        ctx.cache = MagicMock()
        ctx.cache.engine = MagicMock()
        ctx.cache.market_dao = MagicMock()
        ctx.cache.market_dao.get_latest_index_weight_dates = AsyncMock(return_value={})
        ctx.cache.market_dao.save_index_weights = AsyncMock()
        ctx.cache.sync_dao.update_sync_status = AsyncMock()

        call_count = 0

        def mock_get_index_weight(*args, **kwargs):
            nonlocal call_count
            call_count += 1
            if call_count == 1:
                raise EngineDisposedError("Engine disposed")
            return pd.DataFrame()

        ctx.api = MagicMock()
        ctx.api.get_index_weight = AsyncMock(side_effect=mock_get_index_weight)
        strategy = MacroSyncStrategy(ctx)
        strategy._get_effective_trade_date = AsyncMock(return_value=datetime.date(2024, 6, 14))
        with patch("utils.config_handler.ConfigHandler.get_init_history_years", return_value=1):
            ctx.processor = MagicMock()
            ctx.processor.trade_calendar.get_trade_dates = AsyncMock(
                return_value=[datetime.date(2023, 1, 1), datetime.date(2024, 6, 14)]
            )
            result = SyncResult()
            with pytest.raises(EngineDisposedError):
                await strategy._sync_index_weights(result)


class TestSyncIndexWeightsPartialFailure:
    """S18 fix: _sync_index_weights 循环内单个 index fetch 失败时，
    应标记 result.status=partial 并将失败原因记入 result.errors，
    避免部分失败时 status 仍为 success 误导监控。"""

    @pytest.mark.asyncio
    async def test_partial_failure_marks_partial_status_and_records_error(self):
        from data.constants import MAJOR_INDICES
        from data.sync.base import SyncStatus

        ctx = MagicMock()
        ctx.cache = MagicMock()
        ctx.cache.engine = MagicMock()
        ctx.cache.market_dao = MagicMock()
        ctx.cache.market_dao.get_latest_index_weight_dates = AsyncMock(return_value={})
        ctx.cache.market_dao.save_index_weights = AsyncMock(return_value=3)
        ctx.cache.sync_dao.update_sync_status = AsyncMock()

        call_count = 0
        failed_idx_code = MAJOR_INDICES[0]

        def mock_get_index_weight(*args, **kwargs):
            nonlocal call_count
            call_count += 1
            if call_count == 1:
                raise RuntimeError(f"fetch failed for {failed_idx_code}")
            return pd.DataFrame({"index_code": [kwargs.get("index_code", "000300.SH")]})

        ctx.api = MagicMock()
        ctx.api.get_index_weight = AsyncMock(side_effect=mock_get_index_weight)
        strategy = MacroSyncStrategy(ctx)
        strategy._get_effective_trade_date = AsyncMock(return_value=datetime.date(2024, 6, 14))
        with patch("utils.config_handler.ConfigHandler.get_init_history_years", return_value=1):
            ctx.processor = MagicMock()
            ctx.processor.trade_calendar.get_trade_dates = AsyncMock(
                return_value=[datetime.date(2023, 1, 1), datetime.date(2024, 6, 14)],
            )
            result = SyncResult()
            await strategy._sync_index_weights(result)

        # 循环未中断：应遍历全部 MAJOR_INDICES
        assert call_count == len(MAJOR_INDICES)
        # S18 fix: 部分失败应标记 partial
        assert result.status == SyncStatus.PARTIAL.value
        # errors 中应包含失败 index_code 的脱敏记录
        assert any(f"index_code={failed_idx_code}:" in err for err in result.errors)
        # 其他 index 数据仍应入库
        assert result.added == 3 * (len(MAJOR_INDICES) - 1)

    @pytest.mark.asyncio
    async def test_all_indices_succeed_keeps_success_status(self):
        """S18 反向验证：全部 index 成功时 status 不应被误改为 partial。"""
        from data.constants import MAJOR_INDICES
        from data.sync.base import SyncStatus

        ctx = MagicMock()
        ctx.cache = MagicMock()
        ctx.cache.engine = MagicMock()
        ctx.cache.market_dao = MagicMock()
        ctx.cache.market_dao.get_latest_index_weight_dates = AsyncMock(return_value={})
        ctx.cache.market_dao.save_index_weights = AsyncMock(return_value=2)
        ctx.cache.sync_dao.update_sync_status = AsyncMock()
        ctx.api = MagicMock()
        ctx.api.get_index_weight = AsyncMock(
            return_value=pd.DataFrame({"index_code": ["000001.SH"]}),
        )
        strategy = MacroSyncStrategy(ctx)
        strategy._get_effective_trade_date = AsyncMock(return_value=datetime.date(2024, 6, 14))
        with patch("utils.config_handler.ConfigHandler.get_init_history_years", return_value=1):
            ctx.processor = MagicMock()
            ctx.processor.trade_calendar.get_trade_dates = AsyncMock(
                return_value=[datetime.date(2023, 1, 1), datetime.date(2024, 6, 14)],
            )
            result = SyncResult()
            await strategy._sync_index_weights(result)

        # 无失败时 status 应保持 success
        assert result.status == SyncStatus.SUCCESS.value
        assert len(result.errors) == 0
        assert result.added == 2 * len(MAJOR_INDICES)


class TestMacroSyncGetEffectiveTradeDateEdgeCases:
    @pytest.mark.asyncio
    async def test_trade_date_returns_date_object(self):
        ctx = MagicMock()
        ctx.cache = MagicMock()
        ctx.cache.engine = MagicMock()
        ctx.processor = MagicMock()
        ctx.processor.trade_calendar.get_latest_trade_date = AsyncMock(return_value=datetime.date(2024, 6, 14))
        strategy = MacroSyncStrategy(ctx)
        result = await strategy._get_effective_trade_date()
        assert result == datetime.date(2024, 6, 14)

    @pytest.mark.asyncio
    async def test_trade_date_string_parsing(self):
        ctx = MagicMock()
        ctx.cache = MagicMock()
        ctx.cache.engine = MagicMock()
        ctx.processor = MagicMock()
        ctx.processor.trade_calendar.get_latest_trade_date = AsyncMock(return_value="2024-06-14")
        strategy = MacroSyncStrategy(ctx)
        result = await strategy._get_effective_trade_date()
        assert isinstance(result, datetime.date)


class TestMacroSyncMergeMacroDataEdgeCases:
    def test_merge_macro_data_missing_period_column_after_merge(self):
        df_m2 = pd.DataFrame({"m2": [100.0]})
        result = MacroSyncStrategy._merge_macro_data(df_m2, None, None)
        assert result is None

    def test_merge_macro_data_with_empty_indicator(self):
        df_m2 = pd.DataFrame({"period": ["202406"], "m2": [100.0]})
        df_cpi = pd.DataFrame()
        result = MacroSyncStrategy._merge_macro_data(df_m2, df_cpi, None)
        assert result is not None
        assert "m2" in result.columns

    def test_merge_indicator_missing_target_col_logs_warning(self):
        df = pd.DataFrame({"period": ["202406"], "other": [1.0]})
        result = MacroSyncStrategy._merge_indicator(None, df, "cpi")
        assert result is None


class TestMacroSyncRunSuccessPath:
    @pytest.mark.asyncio
    async def test_run_success_with_all_syncs(self):
        ctx = MagicMock()
        ctx.cache = MagicMock()
        ctx.cache.engine = MagicMock()
        strategy = MacroSyncStrategy(ctx)
        strategy._sync_macro_monthly = AsyncMock()
        strategy._sync_shibor_daily = AsyncMock()
        strategy._sync_index_weights = AsyncMock()
        result = await strategy.run()
        assert result.status != "failed"
        assert result.status != "cancelled"


class TestMacroSyncMonthlyWithSkippedPermission:
    @pytest.mark.asyncio
    async def test_sync_macro_monthly_skipped_permission_no_latest(self):
        ctx = MagicMock()
        ctx.cache = MagicMock()
        ctx.cache.engine = MagicMock()
        ctx.cache.sync_dao.update_sync_status = AsyncMock()
        ctx.api = MagicMock()
        ctx.api.get_macro_data = AsyncMock(side_effect=TushareAPIPermissionError("macro_data", "Permission denied"))
        strategy = MacroSyncStrategy(ctx)
        strategy.dao = MagicMock()
        strategy.dao.get_macro_monthly_latest_dates = AsyncMock(return_value={"m2": None, "cpi": None, "ppi": None})
        strategy.dao.get_macro_latest_date = AsyncMock(return_value=None)
        result = SyncResult()
        await strategy._sync_macro_monthly(result)
        assert result.errors == []
        assert len(result.warnings) == 1

    @pytest.mark.asyncio
    async def test_sync_shibor_skipped_permission_exception_in_status_update(self):
        ctx = MagicMock()
        ctx.cache = MagicMock()
        ctx.cache.engine = MagicMock()
        ctx.cache.sync_dao.update_sync_status = AsyncMock(side_effect=Exception("Status update failed"))
        ctx.api = MagicMock()
        ctx.api.get_shibor = AsyncMock(side_effect=TushareAPIPermissionError("shibor", "Permission denied"))
        strategy = MacroSyncStrategy(ctx)
        strategy.dao = MagicMock()
        strategy.dao.get_shibor_latest_date = AsyncMock(return_value=None)
        strategy.dao.get_lpr_latest_date = AsyncMock(return_value=None)
        strategy._get_effective_trade_date = AsyncMock(return_value=datetime.date(2024, 6, 14))
        with patch("utils.config_handler.ConfigHandler.get_init_history_years", return_value=1):
            ctx.processor = MagicMock()
            ctx.processor.trade_calendar.get_trade_dates = AsyncMock(return_value=[datetime.date(2023, 1, 1)])
            result = SyncResult()
            await strategy._sync_shibor_daily(result)
            # 状态回写失败不影响权限降级结论：warnings 仍可见、status 仍为 partial。
            assert result.errors == []
            assert len(result.warnings) == 1
            assert result.status == SyncStatus.PARTIAL.value


class TestPeriodToYyyymm:
    def test_none_returns_none(self):
        from data.sync.macro import _period_to_yyyymm

        assert _period_to_yyyymm(None) is None

    def test_date_object(self):
        from data.sync.macro import _period_to_yyyymm

        result = _period_to_yyyymm(datetime.date(2024, 3, 1))
        assert result == "202403"

    def test_timestamp(self):
        from data.sync.macro import _period_to_yyyymm

        result = _period_to_yyyymm(pd.Timestamp("2024-03-01"))
        assert result == "202403"

    def test_yyyymm_string(self):
        from data.sync.macro import _period_to_yyyymm

        result = _period_to_yyyymm("202403")
        assert result == "202403"

    def test_yyyymmdd_string(self):
        from data.sync.macro import _period_to_yyyymm

        result = _period_to_yyyymm("20240301")
        assert result == "202403"

    def test_iso_date_string(self):
        """ISO format string like '2024-03-01' should parse correctly, not truncate to '2024-0'."""
        from data.sync.macro import _period_to_yyyymm

        result = _period_to_yyyymm("2024-03-01")
        assert result == "202403"

    def test_december_wraps_year(self):
        from data.sync.macro import _period_to_yyyymm

        result = _period_to_yyyymm(datetime.date(2024, 12, 1))
        assert result == "202412"


class TestComputePublishDate:
    def test_regular_month(self):
        from data.sync.macro import _compute_publish_date

        result = _compute_publish_date(datetime.date(2024, 3, 1))
        assert result == datetime.date(2024, 4, 16)

    def test_december_wraps_year(self):
        from data.sync.macro import _compute_publish_date

        result = _compute_publish_date(datetime.date(2024, 12, 1))
        assert result == datetime.date(2025, 1, 16)

    def test_january(self):
        from data.sync.macro import _compute_publish_date

        result = _compute_publish_date(datetime.date(2024, 1, 1))
        assert result == datetime.date(2024, 2, 16)


class TestMacroSyncMonthlyUsesYyyymm:
    @pytest.mark.asyncio
    async def test_start_m_is_yyyymm_format(self):
        """MD-003: start_m should be YYYYMM, not YYYYMMDD"""
        ctx = MagicMock()
        ctx.cache = MagicMock()
        ctx.cache.engine = MagicMock()
        ctx.cache.sync_dao.update_sync_status = AsyncMock()
        ctx.api = MagicMock()
        ctx.api.get_macro_data = AsyncMock(return_value=pd.DataFrame({"period": ["202406"], "m2": [100.0]}))
        ctx.api.get_cn_gdp = AsyncMock(return_value=None)
        strategy = MacroSyncStrategy(ctx)
        strategy.dao = MagicMock()
        strategy.dao.get_macro_monthly_latest_dates = AsyncMock(
            return_value={
                "m2": pd.Timestamp("2024-06-01"),
                "cpi": pd.Timestamp("2024-05-01"),
                "ppi": pd.Timestamp("2024-05-01"),
            }
        )
        strategy.dao.get_gdp_periods = AsyncMock(return_value=[])
        strategy.dao.save_macro_economy = AsyncMock(return_value=1)
        result = SyncResult()
        await strategy._sync_macro_monthly(result)
        # Verify get_macro_data was called with YYYYMM format start_m
        for call in ctx.api.get_macro_data.call_args_list:
            start_m = call.kwargs.get("start_m")
            if start_m is not None:
                assert len(start_m) == 6, f"start_m should be YYYYMM format, got '{start_m}'"


class TestMergeMacroDataPublishDate:
    def test_publish_date_computed(self):
        """MD-002: _merge_macro_data should compute publish_date from period"""
        df_m2 = pd.DataFrame({"period": ["202406"], "m2": [100.0], "m2_yoy": [5.0]})
        result = MacroSyncStrategy._merge_macro_data(df_m2, None, None)
        assert result is not None
        assert "publish_date" in result.columns
        # period 2024-06-01 -> publish_date should be 2024-07-16
        assert result["publish_date"].iloc[0] == datetime.date(2024, 7, 16)


class TestMacroSyncPartialFailure:
    """Partial-failure boundary tests: some sub-syncs fail, some succeed,
    sync continues and preserves successfully fetched data."""

    @pytest.mark.asyncio
    async def test_partial_failure_monthly_fails_shibor_succeeds(self):
        """When macro monthly sync fails but shibor sync succeeds, the sync
        should continue, collect errors, and preserve successfully fetched data."""
        ctx = MagicMock()
        ctx.cache = MagicMock()
        ctx.cache.engine = MagicMock()
        ctx.cache.sync_dao.update_sync_status = AsyncMock()
        ctx.api = MagicMock()
        ctx.api.get_macro_data = AsyncMock(side_effect=RuntimeError("Macro API error"))
        ctx.api.get_shibor = AsyncMock(return_value=pd.DataFrame({"record_date": ["20240614"], "on_rate": [2.0]}))
        ctx.api.get_shibor_lpr = AsyncMock(return_value=pd.DataFrame())
        strategy = MacroSyncStrategy(ctx)
        strategy.dao = MagicMock()
        strategy.dao.get_macro_monthly_latest_dates = AsyncMock(return_value={"m2": None, "cpi": None, "ppi": None})
        strategy.dao.get_macro_latest_date = AsyncMock(return_value=None)
        strategy.dao.get_shibor_latest_date = AsyncMock(return_value=None)
        strategy.dao.get_lpr_latest_date = AsyncMock(return_value=None)
        strategy.dao.save_shibor_daily = AsyncMock(return_value=5)
        strategy.dao.save_lpr_daily = AsyncMock(return_value=0)
        strategy._get_effective_trade_date = AsyncMock(return_value=datetime.date(2024, 6, 14))
        ctx.cache.market_dao = MagicMock()
        ctx.cache.market_dao.get_latest_index_weight_dates = AsyncMock(
            return_value={code: "2024-06-10" for code in MAJOR_INDICES}
        )
        with patch("utils.config_handler.ConfigHandler.get_init_history_years", return_value=1):
            ctx.processor = MagicMock()
            ctx.processor.trade_calendar.get_trade_dates = AsyncMock(
                return_value=[datetime.date(2024, 1, 1), datetime.date(2024, 6, 14)]
            )
            result = await strategy.run()

        # Sync should not crash
        assert result is not None
        assert isinstance(result, SyncResult)
        # Monthly error should be collected
        assert len(result.errors) >= 1
        assert any("Macro Monthly" in e for e in result.errors)
        # Shibor data should be saved
        assert result.added >= 5
        # Sync should not be marked as fully failed
        assert result.status != "failed"


class TestMacroSubSyncOuterPartialStatus:
    """S18 同模式补全覆盖：子方法外层 recoverable 失败必须标记 partial，不再伪装 success。"""

    @pytest.mark.asyncio
    async def test_monthly_generic_error_marks_partial(self):
        """_sync_macro_monthly 外层 recoverable 失败：errors 追加且 status=partial。"""
        ctx = MagicMock()
        ctx.cache = MagicMock()
        ctx.cache.engine = MagicMock()
        ctx.cache.sync_dao.update_sync_status = AsyncMock()
        ctx.api = MagicMock()
        ctx.api.get_macro_data = AsyncMock(side_effect=RuntimeError("Macro API error"))
        strategy = MacroSyncStrategy(ctx)
        strategy.dao = MagicMock()
        strategy.dao.get_macro_monthly_latest_dates = AsyncMock(return_value={"m2": None, "cpi": None, "ppi": None})
        strategy.dao.get_macro_latest_date = AsyncMock(return_value=None)

        result = SyncResult()
        await strategy._sync_macro_monthly(result)

        assert result.status == SyncStatus.PARTIAL.value
        assert any("Macro Monthly" in e for e in result.errors)

    @pytest.mark.asyncio
    async def test_shibor_generic_error_marks_partial(self):
        """_sync_shibor_daily 外层 recoverable 失败：errors 追加且 status=partial。"""
        ctx = MagicMock()
        ctx.cache = MagicMock()
        ctx.cache.engine = MagicMock()
        ctx.cache.sync_dao.update_sync_status = AsyncMock()
        ctx.api = MagicMock()
        ctx.api.get_shibor = AsyncMock(side_effect=RuntimeError("shibor down"))
        strategy = MacroSyncStrategy(ctx)
        strategy.dao = MagicMock()
        strategy.dao.get_shibor_latest_date = AsyncMock(return_value=None)
        strategy.dao.get_lpr_latest_date = AsyncMock(return_value=None)
        strategy._get_effective_trade_date = AsyncMock(return_value=datetime.date(2024, 6, 14))
        ctx.processor = MagicMock()
        ctx.processor.trade_calendar.get_trade_dates = AsyncMock(return_value=[datetime.date(2024, 6, 14)])

        with patch("utils.config_handler.ConfigHandler.get_init_history_years", return_value=1):
            result = SyncResult()
            await strategy._sync_shibor_daily(result)

        assert result.status == SyncStatus.PARTIAL.value
        assert any("Shibor" in e for e in result.errors)

    @pytest.mark.asyncio
    async def test_index_weights_outer_error_marks_partial(self):
        """_sync_index_weights 外层（批次末尾状态写入）失败：errors 追加且 status=partial。"""
        ctx = MagicMock()
        ctx.cache = MagicMock()
        ctx.cache.engine = MagicMock()
        ctx.cache.sync_dao.update_sync_status = AsyncMock(side_effect=RuntimeError("db down"))
        ctx.cache.market_dao = MagicMock()
        ctx.cache.market_dao.get_latest_index_weight_dates = AsyncMock(
            return_value={code: "2024-05-01" for code in MAJOR_INDICES}
        )
        ctx.cache.market_dao.save_index_weights = AsyncMock(return_value=3)
        ctx.api = MagicMock()
        ctx.api.get_index_weight = AsyncMock(return_value=pd.DataFrame({"con_code": ["000001.SZ"]}))
        strategy = MacroSyncStrategy(ctx)
        strategy._get_effective_trade_date = AsyncMock(return_value=datetime.date(2024, 6, 14))

        result = SyncResult()
        await strategy._sync_index_weights(result)

        assert result.status == SyncStatus.PARTIAL.value
        assert any("IndexWeight" in e for e in result.errors)


class TestLprWeekendPersistence:
    """S15: LPR 发布日为周末时，shibor 主表无该日行，LPR 数据不应丢失。"""

    @pytest.mark.asyncio
    async def test_lpr_weekend_date_persisted_independently(self):
        """LPR 发布日为周末（shibor 主表无该日行）时，LPR 仍应独立入库。"""
        ctx = MagicMock()
        ctx.cache = MagicMock()
        ctx.cache.engine = MagicMock()
        ctx.cache.sync_dao.update_sync_status = AsyncMock()
        ctx.api = MagicMock()
        # shibor 数据：工作日 2024-06-14（周五）
        ctx.api.get_shibor = AsyncMock(
            return_value=pd.DataFrame(
                {
                    "record_date": ["20240614"],
                    "on_rate": [1.8],
                    "week_1": [1.9],
                }
            )
        )
        # LPR 数据：发布日 2024-06-15（周六），shibor 主表无该日
        ctx.api.get_shibor_lpr = AsyncMock(
            return_value=pd.DataFrame(
                {
                    "record_date": ["20240615"],
                    "lpr_1y": [3.45],
                    "lpr_5y": [3.95],
                }
            )
        )
        strategy = MacroSyncStrategy(ctx)
        strategy.dao = MagicMock()
        strategy.dao.get_shibor_latest_date = AsyncMock(return_value=None)
        strategy.dao.get_lpr_latest_date = AsyncMock(return_value=None)
        strategy.dao.save_shibor_daily = AsyncMock(return_value=1)
        strategy.dao.save_lpr_daily = AsyncMock(return_value=1)
        strategy._get_effective_trade_date = AsyncMock(return_value=datetime.date(2024, 6, 15))
        with patch("utils.config_handler.ConfigHandler.get_init_history_years", return_value=1):
            ctx.processor = MagicMock()
            ctx.processor.trade_calendar.get_trade_dates = AsyncMock(
                return_value=[datetime.date(2023, 1, 1), datetime.date(2024, 6, 15)]
            )
            result = SyncResult()
            await strategy._sync_shibor_daily(result)

        # shibor 入库（仅工作日数据）
        strategy.dao.save_shibor_daily.assert_awaited_once()
        shibor_df: pd.DataFrame = strategy.dao.save_shibor_daily.call_args.args[0]
        assert "20240614" in shibor_df["record_date"].values

        # LPR 独立入库（周末发布日不丢失）
        strategy.dao.save_lpr_daily.assert_awaited_once()
        lpr_df: pd.DataFrame = strategy.dao.save_lpr_daily.call_args.args[0]
        assert "20240615" in lpr_df["record_date"].values
        row = lpr_df[lpr_df["record_date"] == "20240615"].iloc[0]
        assert row["lpr_1y"] == 3.45
        assert row["lpr_5y"] == 3.95

    @pytest.mark.asyncio
    async def test_lpr_empty_not_saved(self):
        """LPR 数据为空时不应调用 save_lpr_daily。"""
        ctx = MagicMock()
        ctx.cache = MagicMock()
        ctx.cache.engine = MagicMock()
        ctx.cache.sync_dao.update_sync_status = AsyncMock()
        ctx.api = MagicMock()
        ctx.api.get_shibor = AsyncMock(return_value=pd.DataFrame({"record_date": ["20240614"], "on_rate": [1.8]}))
        ctx.api.get_shibor_lpr = AsyncMock(return_value=pd.DataFrame())
        strategy = MacroSyncStrategy(ctx)
        strategy.dao = MagicMock()
        strategy.dao.get_shibor_latest_date = AsyncMock(return_value=None)
        strategy.dao.get_lpr_latest_date = AsyncMock(return_value=None)
        strategy.dao.save_shibor_daily = AsyncMock(return_value=1)
        strategy.dao.save_lpr_daily = AsyncMock(return_value=0)
        strategy._get_effective_trade_date = AsyncMock(return_value=datetime.date(2024, 6, 14))
        with patch("utils.config_handler.ConfigHandler.get_init_history_years", return_value=1):
            ctx.processor = MagicMock()
            ctx.processor.trade_calendar.get_trade_dates = AsyncMock(
                return_value=[datetime.date(2023, 1, 1), datetime.date(2024, 6, 14)]
            )
            result = SyncResult()
            await strategy._sync_shibor_daily(result)

        strategy.dao.save_lpr_daily.assert_not_awaited()


class TestMacroSyncCancellationPoints:
    """覆盖 macro.py 各 _check_cancelled 后的 return 语句
    （L269/L272/L275/L319/L549/L587/L712）。

    使用真实 asyncio.Event 作为 context.cancel_event，因 _check_cancelled
    用 ``is True`` 严格匹配，MagicMock 的 is_set() 返回 Mock 对象非 True。
    """

    def _make_strategy_with_cancel_event(self):
        """创建带真实 asyncio.Event 的 strategy。"""
        ctx = MagicMock()
        ctx.cache = MagicMock()
        ctx.cache.engine = MagicMock()
        ctx.cache.sync_dao.update_sync_status = AsyncMock()
        ctx.api = MagicMock()
        ctx.processor = MagicMock()
        ctx.processor.trade_calendar.get_trade_dates = AsyncMock(
            return_value=[datetime.date(2023, 1, 1), datetime.date(2024, 6, 14)]
        )
        # 使用真实 asyncio.Event（_check_cancelled 用 `is True` 严格匹配）
        cancel_event = asyncio.Event()
        ctx.cancel_event = cancel_event
        strategy = MacroSyncStrategy(ctx)
        strategy.dao = MagicMock()
        return strategy, cancel_event

    @pytest.mark.asyncio
    async def test_sync_macro_monthly_cancel_after_cn_m(self):
        """L269: cn_m 拉取后触发取消 → return（后续 cn_cpi/cn_ppi 未调用）。"""
        strategy, cancel_event = self._make_strategy_with_cancel_event()
        strategy.dao.get_macro_monthly_latest_dates = AsyncMock(return_value={"m2": None, "cpi": None, "ppi": None})
        strategy.dao.get_macro_latest_date = AsyncMock(return_value=None)

        async def _set_cancel_after_cn_m(*args, **kwargs):
            cancel_event.set()
            return pd.DataFrame({"period": ["202406"], "m2": [100.0]})

        strategy.context.api.get_macro_data = AsyncMock(side_effect=_set_cancel_after_cn_m)
        strategy.dao.save_macro_economy = AsyncMock(return_value=0)

        result = SyncResult()
        await strategy._sync_macro_monthly(result)
        assert result.status == "cancelled"
        # 只调用了第一次 get_macro_data（cn_m），后续 cn_cpi/cn_ppi 未调用
        assert strategy.context.api.get_macro_data.call_count == 1
        strategy.dao.save_macro_economy.assert_not_called()

    @pytest.mark.asyncio
    async def test_sync_macro_monthly_cancel_after_cn_cpi(self):
        """L272: cn_cpi 拉取后触发取消 → return（后续 cn_ppi 未调用）。"""
        strategy, cancel_event = self._make_strategy_with_cancel_event()
        strategy.dao.get_macro_monthly_latest_dates = AsyncMock(return_value={"m2": None, "cpi": None, "ppi": None})
        strategy.dao.get_macro_latest_date = AsyncMock(return_value=None)

        call_count = [0]

        async def _set_cancel_after_cn_cpi(*args, **kwargs):
            call_count[0] += 1
            if call_count[0] == 2:  # cn_cpi
                cancel_event.set()
            return pd.DataFrame({"period": ["202406"], "m2": [100.0]})

        strategy.context.api.get_macro_data = AsyncMock(side_effect=_set_cancel_after_cn_cpi)
        strategy.dao.save_macro_economy = AsyncMock(return_value=0)

        result = SyncResult()
        await strategy._sync_macro_monthly(result)
        assert result.status == "cancelled"
        assert strategy.context.api.get_macro_data.call_count == 2
        strategy.dao.save_macro_economy.assert_not_called()

    @pytest.mark.asyncio
    async def test_sync_macro_monthly_cancel_after_cn_ppi(self):
        """L275: cn_ppi 拉取后触发取消 → return（cn_gdp 未调用）。"""
        strategy, cancel_event = self._make_strategy_with_cancel_event()
        strategy.dao.get_macro_monthly_latest_dates = AsyncMock(return_value={"m2": None, "cpi": None, "ppi": None})
        strategy.dao.get_macro_latest_date = AsyncMock(return_value=None)

        call_count = [0]

        async def _set_cancel_after_cn_ppi(*args, **kwargs):
            call_count[0] += 1
            if call_count[0] == 3:  # cn_ppi
                cancel_event.set()
            return pd.DataFrame({"period": ["202406"], "m2": [100.0]})

        strategy.context.api.get_macro_data = AsyncMock(side_effect=_set_cancel_after_cn_ppi)
        strategy.context.api.get_cn_gdp = AsyncMock()
        strategy.dao.save_macro_economy = AsyncMock(return_value=0)

        result = SyncResult()
        await strategy._sync_macro_monthly(result)
        assert result.status == "cancelled"
        assert strategy.context.api.get_macro_data.call_count == 3
        # cn_gdp 未被调用（取消在 cn_gdp 之前）
        strategy.context.api.get_cn_gdp.assert_not_called()
        strategy.dao.save_macro_economy.assert_not_called()

    @pytest.mark.asyncio
    async def test_sync_macro_monthly_cancel_after_cn_gdp(self):
        """L319: cn_gdp 处理后触发取消 → return（save_macro_economy 未调用）。"""
        strategy, cancel_event = self._make_strategy_with_cancel_event()
        strategy.dao.get_macro_monthly_latest_dates = AsyncMock(
            return_value={
                "m2": datetime.date(2024, 12, 1),
                "cpi": datetime.date(2024, 12, 1),
                "ppi": datetime.date(2024, 12, 1),
            }
        )
        strategy.dao.get_macro_latest_date = AsyncMock(return_value=datetime.date(2024, 12, 1))
        strategy.dao.get_gdp_periods = AsyncMock(return_value=[])

        strategy.context.api.get_macro_data = AsyncMock(
            return_value=pd.DataFrame({"period": ["202412"], "m2": [100.0]})
        )

        async def _set_cancel_after_cn_gdp(*args, **kwargs):
            cancel_event.set()
            return pd.DataFrame({"period": ["2024Q3"], "gdp": [100.0]})

        strategy.context.api.get_cn_gdp = AsyncMock(side_effect=_set_cancel_after_cn_gdp)
        strategy.dao.save_macro_economy = AsyncMock(return_value=0)

        result = SyncResult()
        await strategy._sync_macro_monthly(result)
        assert result.status == "cancelled"
        # save_macro_economy 不应被调用（取消在 save 之前）
        strategy.dao.save_macro_economy.assert_not_called()

    @pytest.mark.asyncio
    async def test_sync_shibor_daily_cancel_after_get_shibor(self):
        """L549: get_shibor 后触发取消 → return（save_shibor_daily 未调用）。"""
        strategy, cancel_event = self._make_strategy_with_cancel_event()
        strategy.dao.get_shibor_latest_date = AsyncMock(return_value=None)
        strategy.dao.get_lpr_latest_date = AsyncMock(return_value=None)
        strategy._get_effective_trade_date = AsyncMock(return_value=datetime.date(2024, 6, 14))

        async def _set_cancel_after_get_shibor(*args, **kwargs):
            cancel_event.set()
            return pd.DataFrame({"record_date": ["20240614"], "on_rate": [2.0]})

        strategy.context.api.get_shibor = AsyncMock(side_effect=_set_cancel_after_get_shibor)
        strategy.dao.save_shibor_daily = AsyncMock(return_value=1)

        with patch("utils.config_handler.ConfigHandler.get_init_history_years", return_value=1):
            result = SyncResult()
            await strategy._sync_shibor_daily(result)
        assert result.status == "cancelled"
        # save_shibor_daily 不应被调用（取消在 save 之前）
        strategy.dao.save_shibor_daily.assert_not_called()

    @pytest.mark.asyncio
    async def test_sync_shibor_daily_cancel_after_lpr(self):
        """L587: LPR 处理后触发取消 → return（save_shibor_daily 未调用）。"""
        strategy, cancel_event = self._make_strategy_with_cancel_event()
        strategy.dao.get_shibor_latest_date = AsyncMock(return_value=None)
        strategy.dao.get_lpr_latest_date = AsyncMock(return_value=None)
        strategy._get_effective_trade_date = AsyncMock(return_value=datetime.date(2024, 6, 14))

        strategy.context.api.get_shibor = AsyncMock(
            return_value=pd.DataFrame({"record_date": ["20240614"], "on_rate": [2.0]})
        )

        async def _set_cancel_after_lpr(*args, **kwargs):
            cancel_event.set()
            return pd.DataFrame({"record_date": ["20240614"], "lpr_1y": [3.45]})

        strategy.context.api.get_shibor_lpr = AsyncMock(side_effect=_set_cancel_after_lpr)
        strategy.dao.save_shibor_daily = AsyncMock(return_value=1)
        strategy.dao.save_lpr_daily = AsyncMock(return_value=1)

        with patch("utils.config_handler.ConfigHandler.get_init_history_years", return_value=1):
            result = SyncResult()
            await strategy._sync_shibor_daily(result)
        assert result.status == "cancelled"
        # save_shibor_daily 不应被调用（取消在 save 之前）
        strategy.dao.save_shibor_daily.assert_not_called()

    @pytest.mark.asyncio
    async def test_sync_index_weights_cancel_before_loop(self):
        """L712: 循环前触发取消 → return（get_index_weight 未调用）。"""
        strategy, cancel_event = self._make_strategy_with_cancel_event()
        strategy.context.cache.market_dao = MagicMock()
        strategy.context.cache.market_dao.get_latest_index_weight_dates = AsyncMock(return_value={})
        strategy.context.cache.market_dao.save_index_weights = AsyncMock(return_value=1)
        strategy._get_effective_trade_date = AsyncMock(return_value=datetime.date(2024, 6, 14))

        # 在 _get_effective_trade_date 返回后、循环前设置取消
        # 通过 market_dao.get_latest_index_weight_dates 的 side_effect 设置 cancel_event
        async def _set_cancel_on_get_latest(*args, **kwargs):
            cancel_event.set()
            return {}

        strategy.context.cache.market_dao.get_latest_index_weight_dates = AsyncMock(
            side_effect=_set_cancel_on_get_latest
        )
        strategy.context.api.get_index_weight = AsyncMock()

        with patch("utils.config_handler.ConfigHandler.get_init_history_years", return_value=1):
            result = SyncResult()
            await strategy._sync_index_weights(result)
        assert result.status == "cancelled"
        # get_index_weight 不应被调用（取消在循环之前）
        strategy.context.api.get_index_weight.assert_not_called()


class _PersistentIndexWeightDao:
    """跨两轮共享持久状态的 market_dao 替身（D05-F04）。

    以 ``{index_code: latest_date}`` 模拟 index_weight 表：``save_index_weights``
    只推进成功写入行的指数水位，失败/权限拒绝/合法空的指数保持旧值（或无记录），
    用于验证重跑不被其他成功指数推进的全表 MAX 节流。
    """

    def __init__(
        self,
        latest: dict[str, datetime.date] | None = None,
        saved_date: datetime.date | None = None,
    ):
        self.latest = dict(latest or {})
        self.saved_date = saved_date

    async def get_latest_index_weight_dates(self, index_codes=None):
        if index_codes:
            return {code: self.latest[code] for code in index_codes if code in self.latest}
        return dict(self.latest)

    async def save_index_weights(self, df):
        if self.saved_date is not None:
            for code in df["index_code"].unique():
                self.latest[str(code)] = self.saved_date
        return len(df)


class TestIndexWeightPerIndexResumeWindow:
    """D05-F04 回归：指数权重按指数独立续传窗口（跨两轮持久状态）。"""

    @staticmethod
    def _make_fetcher(fail_codes=(), permission_codes=(), empty_codes=()):
        calls: list[tuple[str, str]] = []

        async def _fetch(*, index_code, start_date, end_date):
            calls.append((index_code, start_date))
            if index_code in fail_codes:
                raise RuntimeError(f"fetch failed for {index_code}")
            if index_code in permission_codes:
                raise TushareAPIPermissionError("index_weight", "Permission denied")
            if index_code in empty_codes:
                return pd.DataFrame()
            return pd.DataFrame({"index_code": [index_code]})

        return _fetch, calls

    @staticmethod
    def _make_ctx(dao, fetcher, today):
        ctx = MagicMock()
        ctx.cache = MagicMock()
        ctx.cache.engine = MagicMock()
        ctx.cache.market_dao = dao
        ctx.cache.sync_dao.update_sync_status = AsyncMock()
        ctx.api = MagicMock()
        ctx.api.get_index_weight = AsyncMock(side_effect=fetcher)
        ctx.processor = MagicMock()
        ctx.processor.trade_calendar.get_trade_dates = AsyncMock(return_value=[datetime.date(2023, 1, 1), today])
        ctx.cancel_event = None
        return ctx

    @staticmethod
    async def _run(ctx, today):
        strategy = MacroSyncStrategy(ctx)
        strategy._get_effective_trade_date = AsyncMock(return_value=today)
        result = SyncResult()
        with patch("utils.config_handler.ConfigHandler.get_init_history_years", return_value=1):
            await strategy._sync_index_weights(result)
        return result

    @pytest.mark.asyncio
    async def test_failed_index_retried_next_run_while_succeeded_indexes_skip(self):
        """A 失败/B 成功后立即重跑：只重试 A，B 不重复拉取，窗口从 A 自身水位续传。"""
        today = datetime.date(2024, 6, 14)
        baseline = datetime.date(2024, 5, 1)
        failed = MAJOR_INDICES[0]
        dao = _PersistentIndexWeightDao({code: baseline for code in MAJOR_INDICES}, saved_date=today)

        fetcher, _ = self._make_fetcher(fail_codes={failed})
        ctx = self._make_ctx(dao, fetcher, today)
        result = await self._run(ctx, today)

        assert result.status == SyncStatus.PARTIAL.value
        assert dao.latest[failed] == baseline
        assert all(dao.latest[code] == today for code in MAJOR_INDICES[1:])
        # 尾部总体状态如实 partial，不把全表 MAX 当全部目标完成
        assert ctx.cache.sync_dao.update_sync_status.call_args.kwargs["status"] == "partial"

        fetcher2, calls2 = self._make_fetcher()
        ctx2 = self._make_ctx(dao, fetcher2, today)
        result2 = await self._run(ctx2, today)

        assert [code for code, _ in calls2] == [failed]
        assert calls2[0][1] == "20240502"  # 从失败指数自身最新日期 + 1 续传
        assert result2.added > 0
        assert dao.latest[failed] == today

    @pytest.mark.asyncio
    async def test_failure_window_not_jumped_after_31_days(self):
        """31 天后重跑：A 起点不越过失败窗口（非全局 MAX 2024-06-14 + 1）。"""
        first_today = datetime.date(2024, 6, 14)
        baseline = datetime.date(2024, 5, 1)
        failed = MAJOR_INDICES[0]
        dao = _PersistentIndexWeightDao({code: baseline for code in MAJOR_INDICES}, saved_date=first_today)

        fetcher, _ = self._make_fetcher(fail_codes={failed})
        await self._run(self._make_ctx(dao, fetcher, first_today), first_today)

        later_today = datetime.date(2024, 7, 15)
        dao.saved_date = later_today
        fetcher2, calls2 = self._make_fetcher(fail_codes={failed})
        await self._run(self._make_ctx(dao, fetcher2, later_today), later_today)

        start_a = next(start for code, start in calls2 if code == failed)
        assert start_a == "20240502"
        start_b = next(start for code, start in calls2 if code == MAJOR_INDICES[1])
        assert start_b == "20240615"  # B 从自身水位续传
        assert start_a != start_b

    @pytest.mark.asyncio
    async def test_all_success_refreshes_monthly_and_skips_within_window(self):
        """全部成功时仍每月刷新：窗口内不重复拉取，31 天后全部再次刷新。"""
        today = datetime.date(2024, 6, 14)
        baseline = datetime.date(2024, 5, 1)
        dao = _PersistentIndexWeightDao({code: baseline for code in MAJOR_INDICES}, saved_date=today)

        fetcher, calls = self._make_fetcher()
        ctx = self._make_ctx(dao, fetcher, today)
        result = await self._run(ctx, today)
        assert len(calls) == len(MAJOR_INDICES)
        assert {start for _, start in calls} == {"20240502"}
        assert result.added == len(MAJOR_INDICES)
        assert result.status == SyncStatus.SUCCESS.value
        assert ctx.cache.sync_dao.update_sync_status.call_args.kwargs["status"] == "success"

        # 同一次月度窗口内立即重跑 → 全部跳过，无状态写入
        fetcher2, calls2 = self._make_fetcher()
        ctx2 = self._make_ctx(dao, fetcher2, today)
        result2 = await self._run(ctx2, today)
        assert calls2 == []
        assert result2.added == 0
        ctx2.cache.sync_dao.update_sync_status.assert_not_called()

        # 31 天后 → 全部指数再次月度刷新
        later_today = datetime.date(2024, 7, 15)
        dao.saved_date = later_today
        fetcher3, calls3 = self._make_fetcher()
        result3 = await self._run(self._make_ctx(dao, fetcher3, later_today), later_today)
        assert len(calls3) == len(MAJOR_INDICES)
        assert {start for _, start in calls3} == {"20240615"}
        assert result3.added == len(MAJOR_INDICES)

    @pytest.mark.asyncio
    async def test_succeeded_index_does_not_refetch_initial_history(self):
        """无历史数据时 A 失败/B 成功后重跑：B 不重复初始历史，A 仍从初始窗口重试。"""
        today = datetime.date(2024, 6, 14)
        failed = MAJOR_INDICES[0]
        dao = _PersistentIndexWeightDao(saved_date=today)

        fetcher, calls = self._make_fetcher(fail_codes={failed})
        result = await self._run(self._make_ctx(dao, fetcher, today), today)
        assert result.status == SyncStatus.PARTIAL.value
        assert len(calls) == len(MAJOR_INDICES)
        assert {start for _, start in calls} == {"20230101"}

        fetcher2, calls2 = self._make_fetcher()
        result2 = await self._run(self._make_ctx(dao, fetcher2, today), today)
        assert [code for code, _ in calls2] == [failed]
        assert calls2[0][1] == "20230101"
        assert result2.added > 0

    @pytest.mark.asyncio
    async def test_permission_denied_and_legal_empty_are_not_failures(self, caplog):
        """权限拒绝与合法空均不标记失败/partial，且不推进对应指数窗口。"""
        import logging

        today = datetime.date(2024, 6, 14)
        permission_idx = MAJOR_INDICES[0]
        empty_idx = MAJOR_INDICES[1]
        dao = _PersistentIndexWeightDao(saved_date=today)

        fetcher, calls = self._make_fetcher(
            permission_codes={permission_idx},
            empty_codes={empty_idx},
        )
        ctx = self._make_ctx(dao, fetcher, today)
        with caplog.at_level(logging.WARNING, logger="data.sync.macro"):
            result = await self._run(ctx, today)

        assert len(calls) == len(MAJOR_INDICES)
        assert result.status == SyncStatus.SUCCESS.value
        assert result.errors == []
        assert ctx.cache.sync_dao.update_sync_status.call_args.kwargs["status"] == "success"
        # 权限拒绝与合法空都没有落库行 → 窗口不推进（下次仍会重试）
        assert permission_idx not in dao.latest
        assert empty_idx not in dao.latest
        assert len(dao.latest) == len(MAJOR_INDICES) - 2
        # 权限拒绝可见告警；合法空不应产生权限告警
        assert any("Permission denied" in record.getMessage() for record in caplog.records)

    @pytest.mark.asyncio
    async def test_all_legal_empty_reports_success(self):
        """合法空（fetch 成功但无数据）应记 success，不与权限拒绝混同。"""
        today = datetime.date(2024, 6, 14)
        dao = _PersistentIndexWeightDao(saved_date=today)
        fetcher, calls = self._make_fetcher(empty_codes=set(MAJOR_INDICES))
        ctx = self._make_ctx(dao, fetcher, today)

        result = await self._run(ctx, today)

        assert len(calls) == len(MAJOR_INDICES)
        assert result.status == SyncStatus.SUCCESS.value
        assert result.errors == []
        assert ctx.cache.sync_dao.update_sync_status.call_args.kwargs["status"] == "success"


class TestMacroRunEntryHostCancelGuard:
    """D2-08：macro 入口须先读宿主注入的轮次 cancel_event，不得复位后继续发请求。"""

    @pytest.mark.asyncio
    async def test_entry_host_cancel_returns_cancelled_without_sub_syncs(self):
        ctx = MagicMock()
        ctx.cache = MagicMock()
        ctx.cache.macro_dao = MagicMock()
        ctx.api = MagicMock()
        ctx.cancel_event = asyncio.Event()
        ctx.cancel_event.set()
        strategy = MacroSyncStrategy(ctx)
        strategy._sync_macro_monthly = AsyncMock()
        strategy._sync_shibor_daily = AsyncMock()
        strategy._sync_index_weights = AsyncMock()

        result = await strategy.run()

        assert result.status == SyncStatus.CANCELLED.value
        strategy._sync_macro_monthly.assert_not_awaited()
        strategy._sync_shibor_daily.assert_not_awaited()
        strategy._sync_index_weights.assert_not_awaited()
        # 宿主注入的轮次事件不得被子策略清除
        assert ctx.cancel_event.is_set() is True


class TestMacroSyncMonthlyStaggeredPublish:
    """R003-D03-01：CPI/PPI（次月 9-12 日）先于 M2（次月 10-15 日）发布，续传窗口错峰。

    同步层职责边界：水位月（含）回拉后如实交出「缺口 NaN」，不得用 0/他行值伪造（R21）；
    这些 NaN 在 UPSERT 边界被 MacroEconomy 的 null_protected coalesce 挡住，不会抹空
    既有指标（语句级验证见 tests/unit/test_macro_dao.py::TestMacroEconomyNullProtected）。
    """

    @staticmethod
    def _make_strategy(monthly_latest, frames):
        ctx = MagicMock()
        ctx.cache = MagicMock()
        ctx.cache.engine = MagicMock()
        ctx.cache.sync_dao.update_sync_status = AsyncMock()
        ctx.api = MagicMock()
        ctx.api.get_macro_data = AsyncMock(side_effect=lambda api_name, **_kw: frames[api_name])
        ctx.api.get_cn_gdp = AsyncMock(return_value=None)
        strategy = MacroSyncStrategy(ctx)
        strategy.dao = MagicMock()
        strategy.dao.get_macro_monthly_latest_dates = AsyncMock(return_value=monthly_latest)
        strategy.dao.get_gdp_periods = AsyncMock(return_value=[])
        strategy.dao.save_macro_economy = AsyncMock(return_value=2)
        return strategy, ctx

    @pytest.mark.asyncio
    async def test_staggered_rerun_resumes_water_month_and_keeps_gaps(self):
        """M2 停在上月、CPI/PPI 已到本月：各自从水位月起拉，缺口以 NaN 交库。"""
        strategy, ctx = self._make_strategy(
            {
                "m2": datetime.date(2026, 8, 1),
                "cpi": datetime.date(2026, 9, 1),
                "ppi": datetime.date(2026, 9, 1),
            },
            {
                "cn_m": pd.DataFrame({"period": ["202608"], "m2": [310.0], "m2_yoy": [8.1]}),
                "cn_cpi": pd.DataFrame({"period": ["202609"], "cpi": [0.4]}),
                "cn_ppi": pd.DataFrame({"period": ["202609"], "ppi": [-1.1]}),
            },
        )
        result = SyncResult()
        with (
            patch("data.sync.macro.get_now", return_value=datetime.datetime(2026, 10, 20)),
            patch("utils.config_handler.ConfigHandler.get_init_history_years", return_value=1),
        ):
            await strategy._sync_macro_monthly(result)

        calls = {c.args[0]: c.kwargs["start_m"] for c in ctx.api.get_macro_data.call_args_list}
        # 水位月含在内：改为次月会把该月缺口永久跳过（R22）
        assert calls == {"cn_m": "202608", "cn_cpi": "202609", "cn_ppi": "202609"}

        saved = strategy.dao.save_macro_economy.call_args.args[0]
        by_period = saved.set_index("period")
        prior = by_period.loc[datetime.date(2026, 8, 1)]
        # 上月行本轮未取 CPI/PPI → NaN（不填 0、不借他行值），由 UPSERT coalesce 保护库里既有值
        assert pd.isna(prior["cpi"]) and pd.isna(prior["ppi"])
        assert float(prior["m2"]) == pytest.approx(310.0)
        # 本月行尚无 M2 → NaN，不得伪造
        assert pd.isna(by_period.loc[datetime.date(2026, 9, 1)]["m2"])
        assert result.status == SyncStatus.SUCCESS.value
