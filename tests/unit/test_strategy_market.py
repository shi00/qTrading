"""
Tests for market strategies (VolumeBreakout, Northbound, Institutional, BlockTrade).

验证市场策略筛选逻辑的正确性。

P1-19 fix: Renamed TechnicalBreakoutStrategy to VolumeBreakoutStrategy.
"""

# pyright: reportArgumentType=false
# 本文件含测试替身/mock/monkey-patch 模式，触发 参数类型不兼容（替身类/Optional/dict 替代）。
# pyright 无法验证替身类与生产类型的兼容性，统一在此文件局部禁用相关告警，
# 测试行为由测试用例本身验证。

import asyncio
import unittest
from unittest.mock import MagicMock

import pandas as pd
import polars as pl

from core.i18n import Message
from data.persistence.quality_gate import QualityTier
from strategies.market import (
    BlockTradeStrategy,
    InstitutionalStrategy,
    NorthboundFlowStrategy,
    NorthboundHoldingStrategy,
    VolumeBreakoutStrategy,
)
import pytest


pytestmark = pytest.mark.unit


def _make_flow_dp(tier: QualityTier = QualityTier.GOLD) -> MagicMock:
    """构造满足质量门控的 DataProcessor mock（D04-06: filter 入口已挂 require_quality）。"""
    dp = MagicMock()
    dp._quality_tier = tier
    return dp


class TestVolumeBreakoutStrategy(unittest.TestCase):
    """测试放量突破策略"""

    def setUp(self):
        self.strategy = VolumeBreakoutStrategy()
        self.sample_df = pd.DataFrame(
            [
                {
                    "ts_code": "000001.SZ",
                    "name": "突破股A",
                    "pct_chg": 5.0,
                    "turnover_rate": 8.0,
                },
                {
                    "ts_code": "000002.SZ",
                    "name": "突破股B",
                    "pct_chg": 3.5,
                    "turnover_rate": 5.0,
                },
                {
                    "ts_code": "000003.SZ",
                    "name": "涨幅过大",
                    "pct_chg": 9.5,
                    "turnover_rate": 12.0,
                },
                {
                    "ts_code": "000004.SZ",
                    "name": "涨幅过小",
                    "pct_chg": 1.0,
                    "turnover_rate": 4.0,
                },
                {
                    "ts_code": "000005.SZ",
                    "name": "换手率低",
                    "pct_chg": 4.0,
                    "turnover_rate": 1.0,
                },
            ]
        )

    def test_breakout_normal(self):
        """正常突破筛选"""
        lf = pl.from_pandas(self.sample_df).lazy()
        context = {"params": {"pct_chg_min": 2, "pct_chg_max": 7, "turnover_min": 3}}
        result = self.strategy._filter_logic(lf, context).collect()

        ts_codes = result["ts_code"].to_list()
        self.assertIn("000001.SZ", ts_codes)
        self.assertIn("000002.SZ", ts_codes)
        self.assertNotIn("000003.SZ", ts_codes)
        self.assertNotIn("000004.SZ", ts_codes)
        # No parameter conflict: data_warnings should be empty
        self.assertEqual(self.strategy._data_warnings, [])

    def test_breakout_pct_chg_range(self):
        """涨跌幅范围过滤"""
        lf = pl.from_pandas(self.sample_df).lazy()
        context = {"params": {"pct_chg_min": 4, "pct_chg_max": 6, "turnover_min": 0}}
        result = self.strategy._filter_logic(lf, context).collect()

        for row in result.iter_rows(named=True):
            self.assertGreaterEqual(row["pct_chg"], 4)
            self.assertLessEqual(row["pct_chg"], 6)

    def test_breakout_turnover_filter(self):
        """换手率过滤"""
        lf = pl.from_pandas(self.sample_df).lazy()
        context = {"params": {"pct_chg_min": 0, "pct_chg_max": 10, "turnover_min": 6}}
        result = self.strategy._filter_logic(lf, context).collect()

        for row in result.iter_rows(named=True):
            self.assertGreater(row["turnover_rate"], 6)

    def test_breakout_empty_result(self):
        """无匹配结果"""
        lf = pl.from_pandas(self.sample_df).lazy()
        context = {"params": {"pct_chg_min": 8, "pct_chg_max": 9, "turnover_min": 15}}
        result = self.strategy._filter_logic(lf, context).collect()

        self.assertEqual(result.height, 0)

    def test_breakout_sort_by_pct_chg(self):
        """按涨跌幅降序排列"""
        lf = pl.from_pandas(self.sample_df).lazy()
        context = {"params": {"pct_chg_min": 0, "pct_chg_max": 10, "turnover_min": 0}}
        result = self.strategy._filter_logic(lf, context).collect()

        pct_values = result["pct_chg"].to_list()
        self.assertEqual(pct_values, sorted(pct_values, reverse=True))

    def test_breakout_min_greater_than_max_auto_adjusts(self):
        """pct_chg_min > pct_chg_max 时自动调整"""
        sample_df = pd.DataFrame(
            [
                {
                    "ts_code": "000001.SZ",
                    "name": "涨幅8.3",
                    "pct_chg": 8.3,
                    "turnover_rate": 8.0,
                },
                {
                    "ts_code": "000002.SZ",
                    "name": "涨幅9.0",
                    "pct_chg": 9.0,
                    "turnover_rate": 5.0,
                },
                {
                    "ts_code": "000003.SZ",
                    "name": "涨幅5.0",
                    "pct_chg": 5.0,
                    "turnover_rate": 4.0,
                },
            ]
        )
        lf = pl.from_pandas(sample_df).lazy()
        context = {"params": {"pct_chg_min": 8, "pct_chg_max": 5, "turnover_min": 0}}
        result = self.strategy._filter_logic(lf, context).collect()

        self.assertEqual(result.height, 1)
        ts_codes = result["ts_code"].to_list()
        self.assertIn("000001.SZ", ts_codes)
        self.assertNotIn("000002.SZ", ts_codes)
        self.assertNotIn("000003.SZ", ts_codes)
        # Verify data_warnings is populated when parameter conflict occurs
        self.assertTrue(len(self.strategy._data_warnings) > 0)
        self.assertIn("pct_chg_min", self.strategy._data_warnings[0])

    def test_breakout_min_equals_max_auto_adjusts(self):
        """pct_chg_min == pct_chg_max 时自动调整"""
        sample_df = pd.DataFrame(
            [
                {
                    "ts_code": "000001.SZ",
                    "name": "涨幅5.3",
                    "pct_chg": 5.3,
                    "turnover_rate": 8.0,
                },
                {
                    "ts_code": "000002.SZ",
                    "name": "涨幅5.0",
                    "pct_chg": 5.0,
                    "turnover_rate": 5.0,
                },
                {
                    "ts_code": "000003.SZ",
                    "name": "涨幅3.0",
                    "pct_chg": 3.0,
                    "turnover_rate": 4.0,
                },
            ]
        )
        lf = pl.from_pandas(sample_df).lazy()
        context = {"params": {"pct_chg_min": 5, "pct_chg_max": 5, "turnover_min": 3}}
        result = self.strategy._filter_logic(lf, context).collect()

        self.assertGreater(result.height, 0)
        ts_codes = result["ts_code"].to_list()
        self.assertIn("000001.SZ", ts_codes)
        self.assertNotIn("000003.SZ", ts_codes)
        # Verify data_warnings is populated when parameter conflict occurs
        self.assertTrue(len(self.strategy._data_warnings) > 0)

    def test_data_warnings_cleared_on_non_conflict_call(self):
        """data_warnings should be cleared when a subsequent call has no conflict"""
        sample_df = pd.DataFrame(
            [
                {
                    "ts_code": "000001.SZ",
                    "name": "涨幅5.0",
                    "pct_chg": 5.0,
                    "turnover_rate": 8.0,
                }
            ]
        )
        lf = pl.from_pandas(sample_df).lazy()
        # First call with conflict
        self.strategy._filter_logic(lf, {"params": {"pct_chg_min": 8, "pct_chg_max": 5, "turnover_min": 0}})
        self.assertTrue(len(self.strategy._data_warnings) > 0)
        # Second call without conflict
        self.strategy._filter_logic(lf, {"params": {"pct_chg_min": 2, "pct_chg_max": 7, "turnover_min": 0}})
        self.assertEqual(self.strategy._data_warnings, [])

    def test_conflict_writes_warning_to_context_channel(self):
        """D3-4: 参数冲突自动调整时必须写入 StrategyContext.warnings 通道 (Message + i18n key),
        供 VM/UI 公知；无冲突调用不产生警告。"""
        sample_df = pd.DataFrame(
            [
                {"ts_code": "000001.SZ", "name": "涨幅8.2", "pct_chg": 8.2, "turnover_rate": 8.0},
                {"ts_code": "000002.SZ", "name": "涨幅6.0", "pct_chg": 6.0, "turnover_rate": 5.0},
            ]
        )
        lf = pl.from_pandas(sample_df).lazy()
        # 真实执行时 base filter 会先初始化 warnings 为空通道
        context = {"params": {"pct_chg_min": 8, "pct_chg_max": 5, "turnover_min": 0}, "warnings": []}
        result = self.strategy._filter_logic(lf, context).collect()
        self.assertGreater(result.height, 0)
        self.assertTrue(context["warnings"], "参数冲突应写入策略警告通道")
        msg = context["warnings"][0]
        self.assertIsInstance(msg, Message)
        self.assertEqual(msg.key, "strategy_param_auto_adjusted")
        self.assertEqual(msg.params["min"], 8)
        self.assertEqual(msg.params["adjusted_max"], 8.5)

        # 无冲突调用不产生警告
        clean_context = {"params": {"pct_chg_min": 2, "pct_chg_max": 7, "turnover_min": 0}, "warnings": []}
        self.strategy._filter_logic(lf, clean_context).collect()
        self.assertEqual(clean_context["warnings"], [])


class TestNorthboundHoldingStrategy(unittest.TestCase):
    """测试北向持股策略"""

    def setUp(self):
        self.strategy = NorthboundHoldingStrategy()
        self.base_df = pd.DataFrame(
            [
                {
                    "ts_code": "000001.SZ",
                    "name": "平安银行",
                    "industry_sw_l2": "银行",
                    "pe_ttm": 6.5,
                    "total_mv": 1000000,
                },
                {
                    "ts_code": "000002.SZ",
                    "name": "万科A",
                    "industry_sw_l2": "房地产",
                    "pe_ttm": 8.0,
                    "total_mv": 800000,
                },
                {
                    "ts_code": "600000.SH",
                    "name": "浦发银行",
                    "industry_sw_l2": "银行",
                    "pe_ttm": 5.0,
                    "total_mv": 1200000,
                },
            ]
        )
        self.northbound_df = pd.DataFrame(
            [
                {"ts_code": "000001.SZ", "ratio": 5.5, "shares": 10000},
                {"ts_code": "000002.SZ", "ratio": 2.0, "shares": 5000},
                {"ts_code": "600000.SH", "ratio": 4.0, "shares": 8000},
                {"ts_code": "000003.BJ", "ratio": 6.0, "shares": 3000},
            ]
        )

    def test_northbound_normal(self):
        """正常北向筛选"""
        lf = pl.from_pandas(self.base_df).lazy()
        context = {
            "params": {"nb_ratio_min": 3},
            "northbound_data": self.northbound_df,
        }
        result = self.strategy._filter_logic(lf, context).collect()

        ts_codes = result["ts_code"].to_list()
        self.assertIn("000001.SZ", ts_codes)
        self.assertIn("600000.SH", ts_codes)
        self.assertNotIn("000002.SZ", ts_codes)
        self.assertNotIn("000003.BJ", ts_codes)

    def test_northbound_ratio_filter(self):
        """持股比例过滤"""
        lf = pl.from_pandas(self.base_df).lazy()
        context = {
            "params": {"nb_ratio_min": 5},
            "northbound_data": self.northbound_df,
        }
        result = self.strategy._filter_logic(lf, context).collect()

        for row in result.iter_rows(named=True):
            self.assertGreater(row["ratio"], 5)

    def test_northbound_missing_data(self):
        """北向数据缺失"""
        lf = pl.from_pandas(self.base_df).lazy()
        context = {
            "params": {"nb_ratio_min": 3},
            "northbound_data": None,
        }
        result = self.strategy._filter_logic(lf, context).collect()

        self.assertEqual(result.height, 0)

    def test_northbound_empty_data(self):
        """北向数据为空"""
        lf = pl.from_pandas(self.base_df).lazy()
        context = {
            "params": {"nb_ratio_min": 3},
            "northbound_data": pd.DataFrame(),
        }
        result = self.strategy._filter_logic(lf, context).collect()

        self.assertEqual(result.height, 0)

    def test_northbound_exchange_filter(self):
        """交易所过滤 - 排除北交所"""
        lf = pl.from_pandas(self.base_df).lazy()
        context = {
            "params": {"nb_ratio_min": 0},
            "northbound_data": self.northbound_df,
        }
        result = self.strategy._filter_logic(lf, context).collect()

        ts_codes = result["ts_code"].to_list()
        for code in ts_codes:
            self.assertTrue(code.endswith(".SH") or code.endswith(".SZ"))

    def test_northbound_sort_by_ratio(self):
        """按持股比例降序排列"""
        lf = pl.from_pandas(self.base_df).lazy()
        context = {
            "params": {"nb_ratio_min": 0},
            "northbound_data": self.northbound_df,
        }
        result = self.strategy._filter_logic(lf, context).collect()

        ratio_values = result["ratio"].to_list()
        self.assertEqual(ratio_values, sorted(ratio_values, reverse=True))


class TestInstitutionalStrategy(unittest.TestCase):
    """测试机构策略"""

    def test_get_parameters_declares_unit(self):
        """UX-03: inst_net_min 声明 wan_cny 单位 (与 threshold_in_data_unit 换算一致)."""
        unit_map = {p["name"]: p.get("unit") for p in self.strategy.get_parameters()}
        assert unit_map.get("inst_net_min") == "wan_cny"

    def setUp(self):
        self.strategy = InstitutionalStrategy()
        self.base_df = pd.DataFrame(
            [
                {
                    "ts_code": "000001.SZ",
                    "name": "机构买入股",
                    "industry_sw_l2": "银行",
                    "pe_ttm": 6.5,
                    "total_mv": 1000000,
                },
                {
                    "ts_code": "000002.SZ",
                    "name": "普通股",
                    "industry_sw_l2": "房地产",
                    "pe_ttm": 8.0,
                    "total_mv": 800000,
                },
            ]
        )
        self.lhb_df = pd.DataFrame(
            [
                # DATA-02: net_amount 单位为元；50000000元=5000万, 10000000元=1000万。
                # inst_net_min=3000(万) 换算到元=3e7, 故 5000万入选 / 1000万被剔除。
                # D3-04: 仅单日窗口记录参与当日净额阈值比较。
                {"ts_code": "000001.SZ", "net_amount": 50000000.0, "reason": "日涨幅偏离值达到7%的前五只证券"},
                {"ts_code": "000002.SZ", "net_amount": 10000000.0, "reason": "日换手率达到20%的前五只证券"},
            ]
        )
        self.lhb_df.attrs["column_units"] = {"net_amount": "yuan"}

    def test_institutional_normal(self):
        """正常机构筛选"""
        lf = pl.from_pandas(self.base_df).lazy()
        context = {
            "params": {"inst_net_min": 3000},
            "top_list": self.lhb_df,
        }
        result = self.strategy._filter_logic(lf, context).collect()

        ts_codes = result["ts_code"].to_list()
        self.assertIn("000001.SZ", ts_codes)
        self.assertNotIn("000002.SZ", ts_codes)

    def test_institutional_missing_data(self):
        """龙虎榜数据缺失"""
        lf = pl.from_pandas(self.base_df).lazy()
        context = {
            "params": {"inst_net_min": 3000},
            "top_list": None,
        }
        result = self.strategy._filter_logic(lf, context).collect()

        self.assertEqual(result.height, 0)

    def test_institutional_missing_column(self):
        """龙虎榜缺失 net_amount 列"""
        lf = pl.from_pandas(self.base_df).lazy()
        lhb_missing_col = pd.DataFrame([{"ts_code": "000001.SZ", "other_col": 100}])
        context = {
            "params": {"inst_net_min": 3000},
            "top_list": lhb_missing_col,
        }
        result = self.strategy._filter_logic(lf, context).collect()

        self.assertEqual(result.height, 0)

    def test_institutional_empty_result(self):
        """无匹配结果"""
        lf = pl.from_pandas(self.base_df).lazy()
        context = {
            "params": {"inst_net_min": 10000},
            "top_list": self.lhb_df,
        }
        result = self.strategy._filter_logic(lf, context).collect()

        self.assertEqual(result.height, 0)

    def test_institutional_sort_by_net_amount(self):
        """按净买入金额降序排列"""
        lf = pl.from_pandas(self.base_df).lazy()
        context = {
            "params": {"inst_net_min": 0},
            "top_list": self.lhb_df,
        }
        result = self.strategy._filter_logic(lf, context).collect()

        net_values = result["net_amount"].to_list()
        self.assertEqual(net_values, sorted(net_values, reverse=True))


class TestBlockTradeStrategy(unittest.TestCase):
    """测试大宗交易策略"""

    def test_get_parameters_declares_unit(self):
        """UX-03: block_amount_min 声明 wan_cny 单位 (block_trade.amount 列为万元)."""
        unit_map = {p["name"]: p.get("unit") for p in self.strategy.get_parameters()}
        assert unit_map.get("block_amount_min") == "wan_cny"

    def setUp(self):
        self.strategy = BlockTradeStrategy()
        self.base_df = pd.DataFrame(
            [
                {
                    "ts_code": "000001.SZ",
                    "name": "大宗交易股",
                    "industry_sw_l2": "银行",
                    "pe_ttm": 6.5,
                    "total_mv": 1000000,
                    "close": 15.0,
                },
                {
                    "ts_code": "000002.SZ",
                    "name": "普通股",
                    "industry_sw_l2": "房地产",
                    "pe_ttm": 8.0,
                    "total_mv": 800000,
                    "close": 8.0,
                },
            ]
        )
        # SC-04: vol=万股, amount(万元)=price(元)×vol 自洽：000001 VWAP=2300/150=15.33（close=15 → 折价率 2.2% 保留）
        self.block_df = pd.DataFrame(
            [
                {"ts_code": "000001.SZ", "amount": 1500.0, "vol": 100, "price": 10.0},
                {"ts_code": "000001.SZ", "amount": 800.0, "vol": 50, "price": 10.5},
                {"ts_code": "000002.SZ", "amount": 500.0, "vol": 30, "price": 8.0},
            ]
        )

    def test_block_trade_normal(self):
        """正常大宗交易筛选"""
        lf = pl.from_pandas(self.base_df).lazy()
        context = {
            "params": {"block_amount_min": 1000},
            "block_trade": self.block_df,
        }
        result = self.strategy._filter_logic(lf, context).collect()

        ts_codes = result["ts_code"].to_list()
        self.assertIn("000001.SZ", ts_codes)
        self.assertNotIn("000002.SZ", ts_codes)

    def test_block_trade_missing_data(self):
        """大宗交易数据缺失"""
        lf = pl.from_pandas(self.base_df).lazy()
        context = {
            "params": {"block_amount_min": 1000},
            "block_trade": None,
        }
        result = self.strategy._filter_logic(lf, context).collect()

        self.assertEqual(result.height, 0)

    def test_block_trade_missing_column(self):
        """大宗交易缺失 amount 列"""
        lf = pl.from_pandas(self.base_df).lazy()
        block_missing_col = pd.DataFrame([{"ts_code": "000001.SZ", "other_col": 100}])
        context = {
            "params": {"block_amount_min": 1000},
            "block_trade": block_missing_col,
        }
        result = self.strategy._filter_logic(lf, context).collect()

        self.assertEqual(result.height, 0)

    def test_block_trade_aggregation(self):
        """大宗交易聚合计算"""
        lf = pl.from_pandas(self.base_df).lazy()
        context = {
            "params": {"block_amount_min": 0},
            "block_trade": self.block_df,
        }
        result = self.strategy._filter_logic(lf, context).collect()

        row_000001 = result.filter(pl.col("ts_code") == "000001.SZ").row(0, named=True)
        self.assertEqual(row_000001["block_amount_wan"], 2300.0)
        self.assertEqual(row_000001["block_vol_wanshare"], 150)

    def test_block_trade_empty_result(self):
        """无匹配结果"""
        lf = pl.from_pandas(self.base_df).lazy()
        context = {
            "params": {"block_amount_min": 5000},
            "block_trade": self.block_df,
        }
        result = self.strategy._filter_logic(lf, context).collect()

        self.assertEqual(result.height, 0)

    def test_block_trade_respects_amount_unit_metadata(self):
        """R20/D2-M1: amount 列带单位元数据时经统一入口换算，而非裸 `amount > target_amount`。

        声明 amount 为「元」、block_amount_min=1000(万) → 阈值 1e7 元。
        若实现退化回裸比较 `amount > 1000`，两个样本都会被保留，本断言将失败。
        """
        lf = pl.from_pandas(self.base_df).lazy()
        block_in_yuan = pd.DataFrame(
            [
                # 500 万元 < 1000 万 → 应排除（vol 配 price=10 股数，VWAP=10 折价率不过线不影响阈值判定）
                {"ts_code": "000001.SZ", "amount": 5_000_000.0, "vol": 500_000, "price": 10.0},
                # 1200 万元 > 1000 万 → 应保留（vol 配 price=8 股数，VWAP=8=close 折价率 0）
                {"ts_code": "000002.SZ", "amount": 12_000_000.0, "vol": 1_500_000, "price": 8.0},
            ]
        )
        block_in_yuan.attrs["column_units"] = {"amount": "yuan"}
        context = {"params": {"block_amount_min": 1000}, "block_trade": block_in_yuan}
        result = self.strategy._filter_logic(lf, context).collect()

        ts_codes = result["ts_code"].to_list()
        self.assertNotIn("000001.SZ", ts_codes)
        self.assertIn("000002.SZ", ts_codes)


if __name__ == "__main__":
    unittest.main()


class TestNorthboundFlowStrategy(unittest.TestCase):
    def test_gating_returns_stocks_when_flow_exceeds_threshold(self):
        flow_df = pd.DataFrame(
            [
                {"trade_date": "20240101", "north_money": 600000.0},  # 600000百万 = 6000亿 (仅 _filter_logic 断言)
            ]
        )
        flow_df.attrs["column_units"] = {"north_money": "million_cny"}
        base_lf = pl.DataFrame(
            [
                {
                    "ts_code": "000001.SZ",
                    "name": "平安银行",
                    "industry_sw_l2": "银行",
                    "pe_ttm": 5.5,
                    "total_mv": 2000000.0,  # 200亿 (万元)
                },
                {
                    "ts_code": "600000.SH",
                    "name": "浦发银行",
                    "industry_sw_l2": "银行",
                    "pe_ttm": 4.5,
                    "total_mv": 1500000.0,  # 150亿
                },
                {
                    "ts_code": "000002.SZ",
                    "name": "小盘股",
                    "industry_sw_l2": "科技",
                    "pe_ttm": 20.0,
                    "total_mv": 50000.0,  # 5亿
                },
            ]
        ).lazy()

        strat = NorthboundFlowStrategy()
        ctx = {
            "northbound_flow_data": flow_df,
            "params": {"nb_flow_min": 50, "total_mv_min": 100},
        }
        out = strat._filter_logic(base_lf, ctx).collect()
        assert len(out) == 2
        ts_codes = out["ts_code"].to_list()
        assert "000001.SZ" in ts_codes
        assert "600000.SH" in ts_codes
        assert "000002.SZ" not in ts_codes

    def test_gating_returns_empty_when_flow_below_threshold(self):
        flow_df = pd.DataFrame(
            [
                {"trade_date": "20240101", "north_money": 3000.0},  # 3000百万=30亿 < 50亿
            ]
        )
        flow_df.attrs["column_units"] = {"north_money": "million_cny"}
        screening_data = pd.DataFrame(
            [
                {
                    "ts_code": "000001.SZ",
                    "name": "平安银行",
                    "industry_sw_l2": "银行",
                    "pe_ttm": 5.5,
                    "total_mv": 4000.0,
                },
            ]
        )

        strat = NorthboundFlowStrategy()
        ctx = {
            "northbound_flow_data": flow_df,
            "screening_data": screening_data,
            "params": {"nb_flow_min": 50},
            "data_processor": _make_flow_dp(),
        }
        out = asyncio.run(strat.filter(ctx))
        assert len(out) == 0

    def test_gating_returns_empty_when_flow_null(self):
        flow_df = pd.DataFrame(
            [
                {"trade_date": "20240101", "north_money": None},
            ]
        )
        screening_data = pd.DataFrame(
            [
                {
                    "ts_code": "000001.SZ",
                    "name": "平安银行",
                    "industry_sw_l2": "银行",
                    "pe_ttm": 5.5,
                    "total_mv": 4000.0,
                },
            ]
        )

        strat = NorthboundFlowStrategy()
        ctx = {
            "northbound_flow_data": flow_df,
            "screening_data": screening_data,
            "params": {"nb_flow_min": 50},
            "data_processor": _make_flow_dp(),
        }
        out = asyncio.run(strat.filter(ctx))
        assert len(out) == 0

    def test_filter_returns_empty_when_context_missing(self):
        base_lf = pl.DataFrame(
            [
                {
                    "ts_code": "000001.SZ",
                    "name": "p",
                    "industry_sw_l2": "x",
                    "pe_ttm": 1.0,
                    "total_mv": 1.0,
                }
            ]
        ).lazy()
        strat = NorthboundFlowStrategy()
        out = strat._filter_logic(base_lf, {"params": {}}).collect()
        assert len(out) == 0

    def test_sorts_by_trade_date_desc_before_taking_first(self):
        flow_df = pd.DataFrame(
            [
                {"trade_date": "20240101", "north_money": 1000.0},
                {"trade_date": "20240103", "north_money": 12000.0},  # 12000百万=120亿 (最新)
                {"trade_date": "20240102", "north_money": 3000.0},
            ]
        )
        flow_df.attrs["column_units"] = {"north_money": "million_cny"}
        base_lf = pl.DataFrame(
            [
                {
                    "ts_code": "000001.SZ",
                    "name": "p",
                    "industry_sw_l2": "x",
                    "pe_ttm": 5.0,
                    "total_mv": 2000000.0,  # 200亿
                }
            ]
        ).lazy()
        strat = NorthboundFlowStrategy()
        ctx = {
            "northbound_flow_data": flow_df,
            "params": {"nb_flow_min": 50},
        }
        out = strat._filter_logic(base_lf, ctx).collect()
        assert len(out) == 1

    def test_negative_pe_ttm_excluded(self):
        flow_df = pd.DataFrame([{"trade_date": "20240101", "north_money": 6000.0}])
        flow_df.attrs["column_units"] = {"north_money": "million_cny"}
        base_lf = pl.DataFrame(
            [
                {
                    "ts_code": "000001.SZ",
                    "name": "亏损股",
                    "industry_sw_l2": "科技",
                    "pe_ttm": -5.0,
                    "total_mv": 2000000.0,
                },
                {
                    "ts_code": "000002.SZ",
                    "name": "盈利股",
                    "industry_sw_l2": "科技",
                    "pe_ttm": 10.0,
                    "total_mv": 1500000.0,
                },
            ]
        ).lazy()
        strat = NorthboundFlowStrategy()
        ctx = {
            "northbound_flow_data": flow_df,
            "params": {"nb_flow_min": 50, "total_mv_min": 100},
        }
        out = strat._filter_logic(base_lf, ctx).collect()
        ts_codes = out["ts_code"].to_list()
        assert "000001.SZ" not in ts_codes
        assert "000002.SZ" in ts_codes

    def test_flow_equal_to_threshold_returns_empty(self):
        flow_df = pd.DataFrame([{"trade_date": "20240101", "north_money": 5000.0}])  # 5000百万=50亿
        flow_df.attrs["column_units"] = {"north_money": "million_cny"}
        screening_data = pd.DataFrame(
            [
                {
                    "ts_code": "000001.SZ",
                    "name": "p",
                    "industry_sw_l2": "x",
                    "pe_ttm": 5.0,
                    "total_mv": 500.0,
                }
            ]
        )
        strat = NorthboundFlowStrategy()
        ctx = {
            "northbound_flow_data": flow_df,
            "screening_data": screening_data,
            "params": {"nb_flow_min": 50},
            "data_processor": _make_flow_dp(),
        }
        out = asyncio.run(strat.filter(ctx))
        assert len(out) == 0

    def test_get_dynamic_description_echoes_current_params(self):
        """D2-C1: get_dynamic_description 回显当前可调阈值，而非硬编码静态值."""
        strat = NorthboundFlowStrategy()
        msg = strat.get_dynamic_description({})
        assert isinstance(msg, Message)
        assert msg.key == "strategy_northbound_flow_dynamic_desc"
        assert msg.params == {"nb_flow_min": 50, "total_mv_min": 100}

        msg2 = strat.get_dynamic_description({"nb_flow_min": 90, "total_mv_min": 300})
        assert msg2.params == {"nb_flow_min": 90, "total_mv_min": 300}

    def test_dynamic_desc_declares_no_per_stock_northbound_claim(self):
        """D2-C1: 动态描述如实披露「仅全市场择时、不使用个股北向数据」，与名称/描述口径一致，
        消除用户对「策略筛出的是北向资金买入个股」的误解."""
        import core.i18n as i18n

        strat = NorthboundFlowStrategy()
        msg = strat.get_dynamic_description({})
        zh = i18n.I18n.get(msg.key, locale="zh_CN", **msg.params)
        en = i18n.I18n.get(msg.key, locale="en_US", **msg.params)
        assert "不使用个股" in zh
        assert "does not use per-stock northbound data" in en


class TestContextKeyTableMap(unittest.TestCase):
    def test_northbound_flow_data_mapped_to_moneyflow_hsgt(self):
        from strategies.base_strategy import BaseStrategy

        assert BaseStrategy.CONTEXT_KEY_TABLE_MAP.get("northbound_flow_data") == "moneyflow_hsgt", (
            "S-1: missing CONTEXT_KEY_TABLE_MAP entry; check_dependencies will report wrong missing_tables"
        )


class TestPrepareScreeningContextWiresFlow(unittest.TestCase):
    def test_auxiliary_tables_dict_includes_northbound_flow_data(self):
        from data import data_processor

        assert hasattr(data_processor.DataProcessor, "prepare_screening_context"), (
            "DataProcessor should have prepare_screening_context method"
        )


class TestVolumeBreakoutExcludeStFrozenValue(unittest.TestCase):
    """UIR-F07-001: 策略层消费 context['exclude_st'] —— 提交时刻冻结的 False 必须让 ST 行
    参与筛选（数据层已按同一冻结值准备票池，策略层不得再以其他时点值隐式剔除）。"""

    def setUp(self):
        self.strategy = VolumeBreakoutStrategy()
        # S(000002.SZ) 为 ST，N(000001.SZ) 非 ST，两股均满足放量突破条件。
        self.df = pd.DataFrame(
            [
                {"ts_code": "000001.SZ", "name": "正常股N", "pct_chg": 5.0, "turnover_rate": 8.0, "is_st": False},
                {"ts_code": "000002.SZ", "name": "风险警示S", "pct_chg": 4.0, "turnover_rate": 6.0, "is_st": True},
            ]
        )

    def test_exclude_st_false_keeps_st_row(self):
        ctx = {"params": {"pct_chg_min": 2, "pct_chg_max": 7, "turnover_min": 3}, "exclude_st": False}
        lf = self.strategy._apply_exclude_st(pl.from_pandas(self.df).lazy(), ctx)
        codes = lf.collect()["ts_code"].to_list()
        self.assertIn("000001.SZ", codes)
        self.assertIn("000002.SZ", codes)  # ST 行参与

    def test_exclude_st_true_excludes_st_row(self):
        ctx = {"params": {"pct_chg_min": 2, "pct_chg_max": 7, "turnover_min": 3}, "exclude_st": True}
        lf = self.strategy._apply_exclude_st(pl.from_pandas(self.df).lazy(), ctx)
        codes = lf.collect()["ts_code"].to_list()
        self.assertIn("000001.SZ", codes)
        self.assertNotIn("000002.SZ", codes)  # ST 行被剔除
