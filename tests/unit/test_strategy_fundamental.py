"""
Tests for fundamental strategies (Value, Growth, Dividend, CashFlow, LargePE).

验证基本面策略筛选逻辑的正确性。
"""

import asyncio
import datetime
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

import pandas as pd
import polars as pl

from core.errors import StrategyParamError
from data.persistence.quality_gate import QualityTier
from strategies.fundamental import (
    CashFlowStrategy,
    DividendStrategy,
    GrowthStrategy,
    LargePEStrategy,
    ValueStrategy,
)
from strategies.utils import StrategyContext
from utils.config_handler import ConfigHandler
import pytest


pytestmark = pytest.mark.unit


class TestValueStrategy(unittest.TestCase):
    """测试价值策略"""

    def setUp(self):
        self.strategy = ValueStrategy()
        self.sample_df = pd.DataFrame(
            [
                {
                    "ts_code": "000001.SZ",
                    "name": "平安银行",
                    "pe_ttm": 6.5,
                    "pb": 0.8,
                    "dv_ttm": 3.5,
                },
                {
                    "ts_code": "000002.SZ",
                    "name": "万科A",
                    "pe_ttm": 8.0,
                    "pb": 1.2,
                    "dv_ttm": 2.8,
                },
                {
                    "ts_code": "000003.SZ",
                    "name": "测试股票",
                    "pe_ttm": 25.0,
                    "pb": 2.5,
                    "dv_ttm": 1.0,
                },
                {
                    "ts_code": "000004.SZ",
                    "name": "高PE股",
                    "pe_ttm": 50.0,
                    "pb": 4.0,
                    "dv_ttm": 0.5,
                },
                {
                    "ts_code": "000005.SZ",
                    "name": "亏损股",
                    "pe_ttm": -5.0,
                    "pb": 0.5,
                    "dv_ttm": 0.0,
                },
            ]
        )

    def test_value_strategy_normal(self):
        """正常价值筛选"""
        lf = pl.from_pandas(self.sample_df).lazy()
        context = {"params": {"pe_min": 5, "pe_max": 20, "pb_max": 3, "dv_min": 2}}
        result = self.strategy._filter_logic(lf, context).collect()

        self.assertTrue(result.height > 0)
        ts_codes = result["ts_code"].to_list()
        self.assertIn("000001.SZ", ts_codes)
        self.assertIn("000002.SZ", ts_codes)
        self.assertNotIn("000003.SZ", ts_codes)

    def test_value_strategy_pe_range(self):
        """PE 范围过滤"""
        lf = pl.from_pandas(self.sample_df).lazy()
        context = {"params": {"pe_min": 7, "pe_max": 10, "pb_max": 5, "dv_min": 0}}
        result = self.strategy._filter_logic(lf, context).collect()

        ts_codes = result["ts_code"].to_list()
        self.assertIn("000002.SZ", ts_codes)
        self.assertNotIn("000001.SZ", ts_codes)

    def test_value_strategy_pb_filter(self):
        """PB 过滤"""
        lf = pl.from_pandas(self.sample_df).lazy()
        context = {"params": {"pe_min": 0, "pe_max": 100, "pb_max": 1.0, "dv_min": 0}}
        result = self.strategy._filter_logic(lf, context).collect()

        for row in result.iter_rows(named=True):
            self.assertLessEqual(row["pb"], 1.0)

    def test_value_strategy_dividend_yield(self):
        """股息率过滤"""
        lf = pl.from_pandas(self.sample_df).lazy()
        context = {"params": {"pe_min": 0, "pe_max": 100, "pb_max": 10, "dv_min": 3.0}}
        result = self.strategy._filter_logic(lf, context).collect()

        for row in result.iter_rows(named=True):
            self.assertGreater(row["dv_ttm"], 3.0)

    def test_value_strategy_empty_result(self):
        """无匹配结果"""
        lf = pl.from_pandas(self.sample_df).lazy()
        context = {"params": {"pe_min": 5, "pe_max": 6, "pb_max": 0.5, "dv_min": 5.0}}
        result = self.strategy._filter_logic(lf, context).collect()

        self.assertEqual(result.height, 0)

    def test_value_strategy_missing_columns(self):
        """缺失列处理 - 应抛出异常"""
        df = pd.DataFrame(
            [
                {"ts_code": "000001.SZ", "name": "测试"},
            ]
        )
        lf = pl.from_pandas(df).lazy()
        context = {"params": {"pe_min": 5, "pe_max": 20, "pb_max": 3, "dv_min": 2}}
        with self.assertRaises(pl.exceptions.ColumnNotFoundError):
            self.strategy._filter_logic(lf, context).collect()

    def test_value_strategy_contradictory_pe_range(self):
        """矛盾区间参数 (pe_min > pe_max) 应抛 StrategyParamError，绝不静默返回空集。

        D3-3: 参数下限大于上限时，若静默返回空集，UI 会误读为
        "市场上没有这种股票"（虚假市场信息），而真相是参数矛盾。
        """
        lf = pl.from_pandas(self.sample_df).lazy()
        context = {"params": {"pe_min": 30, "pe_max": 20, "pb_max": 3, "dv_min": 2}}
        with self.assertRaises(StrategyParamError):
            self.strategy._filter_logic(lf, context).collect()

    def test_value_strategy_sort_by_dividend(self):
        """按股息率降序排列"""
        lf = pl.from_pandas(self.sample_df).lazy()
        context = {"params": {"pe_min": 0, "pe_max": 100, "pb_max": 10, "dv_min": 0}}
        result = self.strategy._filter_logic(lf, context).collect()

        dv_values = result["dv_ttm"].to_list()
        self.assertEqual(dv_values, sorted(dv_values, reverse=True))

    def test_value_strategy_excludes_zero_pb_dirty_row(self):
        """D04-10/R21: pb==0.0 属缺失/脏数据，不得当作「最低估值」放行（原闭区间放行）。"""
        df = pd.DataFrame(
            [
                {"ts_code": "000001.SZ", "name": "合法低估", "pe_ttm": 8.0, "pb": 0.8, "dv_ttm": 3.5},
                {"ts_code": "000002.SZ", "name": "PB脏值", "pe_ttm": 8.0, "pb": 0.0, "dv_ttm": 3.5},
            ]
        )
        context = {"params": {"pe_min": 5, "pe_max": 20, "pb_max": 3, "dv_min": 2}}
        result = self.strategy._filter_logic(pl.from_pandas(df).lazy(), context).collect()

        self.assertEqual(result["ts_code"].to_list(), ["000001.SZ"])

    def test_value_strategy_excludes_zero_pe_when_pe_min_zero(self):
        """D04-10/R21: pe_min 取滑块下限 0 时，pe_ttm==0.0 脏值同样不得放行。"""
        df = pd.DataFrame(
            [
                {"ts_code": "000001.SZ", "name": "合法低PE", "pe_ttm": 6.5, "pb": 0.8, "dv_ttm": 3.5},
                {"ts_code": "000002.SZ", "name": "PE脏值", "pe_ttm": 0.0, "pb": 0.8, "dv_ttm": 3.5},
            ]
        )
        context = {"params": {"pe_min": 0, "pe_max": 100, "pb_max": 3, "dv_min": 2}}
        result = self.strategy._filter_logic(pl.from_pandas(df).lazy(), context).collect()

        self.assertEqual(result["ts_code"].to_list(), ["000001.SZ"])

    def test_value_strategy_keeps_inclusive_upper_bounds(self):
        """防误杀：上下界仍按含端语义放行（PE 恰等于 pe_min/pe_max、PB 恰等于 pb_max）。"""
        df = pd.DataFrame(
            [
                {"ts_code": "000001.SZ", "name": "PE下界", "pe_ttm": 5.0, "pb": 3.0, "dv_ttm": 3.5},
                {"ts_code": "000002.SZ", "name": "PE上界", "pe_ttm": 20.0, "pb": 0.5, "dv_ttm": 3.5},
            ]
        )
        context = {"params": {"pe_min": 5, "pe_max": 20, "pb_max": 3, "dv_min": 2}}
        result = self.strategy._filter_logic(pl.from_pandas(df).lazy(), context).collect()

        self.assertEqual(sorted(result["ts_code"].to_list()), ["000001.SZ", "000002.SZ"])

    def test_value_strategy_attribution_matches_filter_semantics(self):
        """D04-10: 归因条件与过滤条件同语义——pb 拆 (gt 0.0, leq max)，pe_min<=0 时 pe 同办。

        逐条件施加到同一批样本，通过集须与 ``_filter_logic`` 输出一致；脏值 pb==0 /
        pe_ttm==0 在两侧都被排除，避免空集归因把开下界误判成闭区间条件。
        """
        from strategies.attribution import condition_to_expr

        df = pl.DataFrame(
            {
                "ts_code": ["合法", "PB脏值", "PE脏值", "PE上界"],
                "pe_ttm": [8.0, 8.0, 0.0, 20.0],
                "pb": [0.8, 0.0, 1.0, 1.0],
                "dv_ttm": [3.5, 3.5, 3.5, 3.5],
            }
        )
        for params in ({"pe_min": 5, "pe_max": 20, "pb_max": 3, "dv_min": 2}, {"pe_min": 0, "pe_max": 20}):
            conds = self.strategy.declared_conditions({"params": params})
            expr = None
            for cond in conds:
                part = condition_to_expr(cond)
                expr = part if expr is None else expr & part
            self.assertIsNotNone(expr)
            by_conditions = set(df.filter(expr)["ts_code"].to_list())
            by_filter = set(self.strategy._filter_logic(df.lazy(), {"params": params}).collect()["ts_code"].to_list())
            self.assertEqual(by_conditions, by_filter, f"归因条件与过滤不一致：{params}")
            self.assertNotIn("PB脏值", by_conditions)

        # 默认参数：pe 仍为闭区间 between，pb 拆成 gt 0.0 + leq pb_max
        shapes = [(c.column, c.operator, c.threshold) for c in self.strategy.declared_conditions({"params": {}})]
        self.assertEqual(
            shapes,
            [
                ("pe_ttm", "between", (5.0, 20.0)),
                ("pb", "gt", 0.0),
                ("pb", "leq", 3.0),
                ("dv_ttm", "gt", 2.0),
            ],
        )
        # pe_min=0 路径：pe 同样开下界（避免归因宣称「PE ∈ (0, 20)」放行 0 脏值）
        pe_zero = self.strategy.declared_conditions({"params": {"pe_min": 0}})[:2]
        self.assertEqual(
            [(c.column, c.operator, c.threshold) for c in pe_zero], [("pe_ttm", "gt", 0.0), ("pe_ttm", "leq", 20.0)]
        )

    def test_value_strategy_build_attribution_splits_open_lower_bound(self):
        """D04-10: build_attribution 与 declared_conditions 同构，携带行实际值。"""
        attr = self.strategy.build_attribution(
            {"pe_ttm": 8.0, "pb": 1.2, "dv_ttm": 3.5}, total_candidates=4, context={"params": {}}
        )
        self.assertEqual(
            [(c.column, c.operator, c.threshold, c.actual) for c in attr.conditions],
            [
                ("pe_ttm", "between", (5.0, 20.0), 8.0),
                ("pb", "gt", 0.0, 1.2),
                ("pb", "leq", 3.0, 1.2),
                ("dv_ttm", "gt", 2.0, 3.5),
            ],
        )


class TestGrowthStrategy(unittest.TestCase):
    """测试成长策略"""

    def setUp(self):
        self.strategy = GrowthStrategy()
        self.sample_df = pd.DataFrame(
            [
                {
                    "ts_code": "000001.SZ",
                    "name": "高成长",
                    "or_yoy": 30.0,
                    "netprofit_yoy": 40.0,
                    "roe": 20.0,
                    "n_income": 5000.0,
                    "grossprofit_margin": 40.0,
                    "gpm_prev": 38.0,
                },
                {
                    "ts_code": "000002.SZ",
                    "name": "中成长",
                    "or_yoy": 25.0,
                    "netprofit_yoy": 30.0,
                    "roe": 18.0,
                    "n_income": 3000.0,
                    "grossprofit_margin": 35.0,
                    "gpm_prev": 36.0,
                },
                {
                    "ts_code": "000003.SZ",
                    "name": "低成长",
                    "or_yoy": 15.0,
                    "netprofit_yoy": 20.0,
                    "roe": 10.0,
                    "n_income": 1000.0,
                    "grossprofit_margin": 30.0,
                    "gpm_prev": 32.0,
                },
                {
                    "ts_code": "000004.SZ",
                    "name": "负增长",
                    "or_yoy": -5.0,
                    "netprofit_yoy": -10.0,
                    "roe": 5.0,
                    "n_income": -500.0,
                    "grossprofit_margin": 20.0,
                    "gpm_prev": 22.0,
                },
            ]
        )

    def test_growth_strategy_normal(self):
        """正常成长筛选"""
        lf = pl.from_pandas(self.sample_df).lazy()
        context = {"params": {"revenue_growth_min": 20, "profit_growth_min": 25, "roe_min": 15}}
        result = self.strategy._filter_logic(lf, context).collect()

        self.assertTrue(result.height > 0)
        ts_codes = result["ts_code"].to_list()
        self.assertIn("000001.SZ", ts_codes)
        self.assertIn("000002.SZ", ts_codes)
        self.assertNotIn("000003.SZ", ts_codes)
        self.assertNotIn("000004.SZ", ts_codes)

    def test_growth_strategy_revenue_growth(self):
        """营收增长过滤"""
        lf = pl.from_pandas(self.sample_df).lazy()
        context = {"params": {"revenue_growth_min": 28, "profit_growth_min": 0, "roe_min": 0}}
        result = self.strategy._filter_logic(lf, context).collect()

        ts_codes = result["ts_code"].to_list()
        self.assertIn("000001.SZ", ts_codes)
        self.assertNotIn("000002.SZ", ts_codes)

    def test_growth_strategy_profit_growth(self):
        """利润增长过滤"""
        lf = pl.from_pandas(self.sample_df).lazy()
        context = {"params": {"revenue_growth_min": 0, "profit_growth_min": 35, "roe_min": 0}}
        result = self.strategy._filter_logic(lf, context).collect()

        ts_codes = result["ts_code"].to_list()
        self.assertIn("000001.SZ", ts_codes)

    def test_growth_strategy_roe_filter(self):
        """ROE 过滤"""
        lf = pl.from_pandas(self.sample_df).lazy()
        context = {"params": {"revenue_growth_min": 0, "profit_growth_min": 0, "roe_min": 19}}
        result = self.strategy._filter_logic(lf, context).collect()

        for row in result.iter_rows(named=True):
            self.assertGreater(row["roe"], 19)

    def test_growth_strategy_empty_result(self):
        """无匹配结果"""
        lf = pl.from_pandas(self.sample_df).lazy()
        context = {"params": {"revenue_growth_min": 50, "profit_growth_min": 50, "roe_min": 30}}
        result = self.strategy._filter_logic(lf, context).collect()

        self.assertEqual(result.height, 0)

    def test_growth_strategy_sort_by_roe(self):
        """按 ROE 降序排列"""
        lf = pl.from_pandas(self.sample_df).lazy()
        context = {"params": {"revenue_growth_min": 0, "profit_growth_min": 0, "roe_min": 0}}
        result = self.strategy._filter_logic(lf, context).collect()

        roe_values = result["roe"].to_list()
        self.assertEqual(roe_values, sorted(roe_values, reverse=True))

    def test_growth_strategy_base_loss_loss_narrowing_excluded(self):
        """SC-03: 基期亏损"亏损收窄"（上年-1000万→本期-100万）netprofit_yoy=+90 无业务含义，
        绝对盈利下限 n_income > 0 必须剔除仍在亏损的股票。"""
        df = pd.DataFrame(
            [
                {
                    "ts_code": "000009.SZ",
                    "name": "亏损收窄",
                    "or_yoy": 30.0,
                    "netprofit_yoy": 90.0,
                    "roe": 20.0,
                    "n_income": -100.0,
                    "grossprofit_margin": 40.0,
                    "gpm_prev": 38.0,
                }
            ]
        )
        lf = pl.from_pandas(df).lazy()
        context = {"params": {"revenue_growth_min": 0, "profit_growth_min": 25, "roe_min": 0}}
        result = self.strategy._filter_logic(lf, context).collect()
        self.assertEqual(result.height, 0)

    def test_growth_strategy_loss_to_profit_passes(self):
        """SC-03: 扭亏为盈（本期已盈利）n_income > 0 放行，netprofit_yoy 高位通过门槛。"""
        df = pd.DataFrame(
            [
                {
                    "ts_code": "000010.SZ",
                    "name": "扭亏为盈",
                    "or_yoy": 30.0,
                    "netprofit_yoy": 300.0,
                    "roe": 20.0,
                    "n_income": 200.0,
                    "grossprofit_margin": 40.0,
                    "gpm_prev": 38.0,
                }
            ]
        )
        lf = pl.from_pandas(df).lazy()
        context = {"params": {"revenue_growth_min": 0, "profit_growth_min": 25, "roe_min": 0}}
        result = self.strategy._filter_logic(lf, context).collect()
        self.assertEqual(result.height, 1)

    def test_growth_strategy_null_net_income_passes(self):
        """SC-03: n_income 缺失（null）放行不伪造（R21），交数据/AI 后续处理。"""
        df = (
            pd.DataFrame(
                [
                    {
                        "ts_code": "000011.SZ",
                        "name": "数据缺失",
                        "or_yoy": 30.0,
                        "netprofit_yoy": 40.0,
                        "roe": 20.0,
                        "n_income": None,
                        "grossprofit_margin": 40.0,
                        "gpm_prev": 38.0,
                    }
                ]
            )
            # 全 None 列被 pandas 推断为 object，显式转 float64 模拟 SQL 数值列缺失（NaN→null）
            .astype({"n_income": "float64"})
        )
        lf = pl.from_pandas(df).lazy()
        context = {"params": {"revenue_growth_min": 0, "profit_growth_min": 25, "roe_min": 0}}
        result = self.strategy._filter_logic(lf, context).collect()
        self.assertEqual(result.height, 1)

    def test_growth_strategy_growth_quality_doubt_downranks(self):
        """SC-03: 增长质量存疑（净利增速 > 2 倍营收增速 且 毛利率未改善）降权置后，而非硬过滤。"""
        df = pd.DataFrame(
            [
                {
                    "ts_code": "000021.SZ",
                    "name": "存疑高增长",
                    "or_yoy": 20.0,
                    "netprofit_yoy": 60.0,
                    "roe": 22.0,
                    "n_income": 5000.0,
                    "grossprofit_margin": 35.0,
                    "gpm_prev": 38.0,
                },
                {
                    "ts_code": "000022.SZ",
                    "name": "正常高增长",
                    "or_yoy": 20.0,
                    "netprofit_yoy": 30.0,
                    "roe": 20.0,
                    "n_income": 4000.0,
                    "grossprofit_margin": 35.0,
                    "gpm_prev": 30.0,
                },
            ]
        )
        lf = pl.from_pandas(df).lazy()
        context = {"params": {"revenue_growth_min": 0, "profit_growth_min": 25, "roe_min": 0}}
        result = self.strategy._filter_logic(lf, context).collect()
        # 存疑行 netprofit_yoy=60 > 2*or_yoy=40 且 gpm(35) <= gpm_prev(38) → doubt=1，排后
        self.assertEqual(result["ts_code"].to_list(), ["000022.SZ", "000021.SZ"])
        doubts = dict(zip(result["ts_code"].to_list(), result["growth_quality_doubt"].to_list(), strict=True))
        self.assertEqual(doubts["000021.SZ"], 1)
        self.assertEqual(doubts["000022.SZ"], 0)

    def test_growth_strategy_build_attribution_doubt_condition(self):
        """SC-03: 归因仅对存疑行（doubt=1）追加 growth_quality_doubt 条件；正常行不渲染该条件。"""
        s = self.strategy
        attr_doubt = s.build_attribution(
            {"or_yoy": 20.0, "netprofit_yoy": 60.0, "roe": 22.0, "growth_quality_doubt": 1},
            total_candidates=10,
            context={"params": {}},
        )
        self.assertTrue(any(c.column == "growth_quality_doubt" for c in attr_doubt.conditions))
        attr_normal = s.build_attribution(
            {"or_yoy": 20.0, "netprofit_yoy": 30.0, "roe": 20.0, "growth_quality_doubt": 0},
            total_candidates=10,
            context={"params": {}},
        )
        self.assertFalse(any(c.column == "growth_quality_doubt" for c in attr_normal.conditions))

    def test_growth_attribution_position_matches_list_order_with_doubt(self):
        """MINOR-01: 存在 growth_quality_doubt=1 行时, 归因序位须与列表序位一致。

        ``_filter_logic`` 按 (growth_quality_doubt 升序, roe_annualized 降序) 复合排序;
        基类归因若按单一 roe 字段重排, 会把置后的存疑行算成第 1 名, 与列表位置对不上。
        """
        from strategies.attribution import ATTRIBUTION_COLUMN, attribution_from_json
        from strategies.polars_base import _build_attributions

        # 列表序 (即 _filter_logic 输出序): 先非存疑 (roe 高→低), 存疑行置后
        df = pd.DataFrame(
            [
                {
                    "ts_code": "000001.SZ",
                    "or_yoy": 20.0,
                    "netprofit_yoy": 30.0,
                    "roe_annualized": 30.0,
                    "growth_quality_doubt": 0,
                },
                {
                    "ts_code": "000002.SZ",
                    "or_yoy": 20.0,
                    "netprofit_yoy": 30.0,
                    "roe_annualized": 22.0,
                    "growth_quality_doubt": 0,
                },
                {
                    "ts_code": "000003.SZ",
                    "or_yoy": 20.0,
                    "netprofit_yoy": 60.0,
                    "roe_annualized": 50.0,
                    "growth_quality_doubt": 1,
                },
            ]
        )
        out = _build_attributions(self.strategy, df, total=3, context={"params": {}})
        pos: dict[str, int | None] = {}
        for code, raw in zip(out["ts_code"], out[ATTRIBUTION_COLUMN], strict=True):
            attr = attribution_from_json(raw)
            pos[code] = attr.rank.position if attr is not None and attr.rank is not None else None
        # 存疑行 roe 最高 (50) 但被置后, 应排第 3, 与列表序一致 (旧实现会给出第 1)
        self.assertEqual(pos["000003.SZ"], 3)
        self.assertEqual(pos["000001.SZ"], 1)
        self.assertEqual(pos["000002.SZ"], 2)


class TestDividendStrategy(unittest.TestCase):
    """测试红利策略"""

    def setUp(self):
        self.strategy = DividendStrategy()
        self.sample_df = pd.DataFrame(
            [
                {"ts_code": "000001.SZ", "name": "高股息", "dv_ttm": 5.5, "roe": 15.0, "or_yoy": 10.0},
                {"ts_code": "000002.SZ", "name": "中股息", "dv_ttm": 3.5, "roe": 12.0, "or_yoy": 5.0},
                {"ts_code": "000003.SZ", "name": "低股息", "dv_ttm": 1.5, "roe": 8.0, "or_yoy": 0.0},
                {"ts_code": "000004.SZ", "name": "无股息", "dv_ttm": 0.0, "roe": 6.0, "or_yoy": -5.0},
            ]
        )

    def test_dividend_strategy_normal(self):
        """正常红利筛选"""
        lf = pl.from_pandas(self.sample_df).lazy()
        context = {"params": {"dv_min": 4.0}}
        result = self.strategy._filter_logic(lf, context).collect()

        self.assertEqual(result.height, 1)
        self.assertEqual(result["ts_code"][0], "000001.SZ")

    def test_dividend_strategy_yield_range(self):
        """股息率范围"""
        lf = pl.from_pandas(self.sample_df).lazy()
        context = {"params": {"dv_min": 2.0}}
        result = self.strategy._filter_logic(lf, context).collect()

        ts_codes = result["ts_code"].to_list()
        self.assertIn("000001.SZ", ts_codes)
        self.assertIn("000002.SZ", ts_codes)
        self.assertNotIn("000003.SZ", ts_codes)

    def test_dividend_strategy_empty_result(self):
        """无匹配结果"""
        lf = pl.from_pandas(self.sample_df).lazy()
        context = {"params": {"dv_min": 10.0}}
        result = self.strategy._filter_logic(lf, context).collect()

        self.assertEqual(result.height, 0)

    def test_dividend_strategy_sort_by_yield(self):
        """按股息率降序排列"""
        lf = pl.from_pandas(self.sample_df).lazy()
        context = {"params": {"dv_min": 0}}
        result = self.strategy._filter_logic(lf, context).collect()

        dv_values = result["dv_ttm"].to_list()
        self.assertEqual(dv_values, sorted(dv_values, reverse=True))

    def test_dividend_strategy_fake_high_yield_roe_excluded(self):
        """SC-02: 假高息防护——roe<=0（盈利能力恶化）的高股息标的不属于"真高息"，必须剔除。"""
        df = pd.DataFrame(
            [
                {"ts_code": "000001.SZ", "name": "正常", "dv_ttm": 5.5, "roe": 15.0, "or_yoy": 10.0},
                {"ts_code": "000002.SZ", "name": "亏损", "dv_ttm": 6.0, "roe": 0.0, "or_yoy": 10.0},
            ]
        )
        lf = pl.from_pandas(df).lazy()
        context = {"params": {"dv_min": 4.0}}
        result = self.strategy._filter_logic(lf, context).collect()

        ts_codes = result["ts_code"].to_list()
        self.assertIn("000001.SZ", ts_codes)
        self.assertNotIn("000002.SZ", ts_codes)

    def test_dividend_strategy_fake_high_yield_or_yoy_excluded(self):
        """SC-02: 假高息防护——or_yoy<=-20（成长性显著恶化）的高股息标的不属于"真高息"，必须剔除。"""
        df = pd.DataFrame(
            [
                {"ts_code": "000001.SZ", "name": "正常", "dv_ttm": 5.5, "roe": 15.0, "or_yoy": 10.0},
                {"ts_code": "000002.SZ", "name": "衰退", "dv_ttm": 6.0, "roe": 10.0, "or_yoy": -20.0},
            ]
        )
        lf = pl.from_pandas(df).lazy()
        context = {"params": {"dv_min": 4.0}}
        result = self.strategy._filter_logic(lf, context).collect()

        ts_codes = result["ts_code"].to_list()
        self.assertIn("000001.SZ", ts_codes)
        self.assertNotIn("000002.SZ", ts_codes)

    def test_dividend_strategy_null_roe_or_yoy_passes(self):
        """SC-02: 假高息防护对财务缺失（null）放行——财报缺失属数据问题而非风险信号（R21 精神）。"""
        df = pd.DataFrame(
            [
                {"ts_code": "000001.SZ", "name": "有财报", "dv_ttm": 5.5, "roe": 15.0, "or_yoy": 10.0},
                {"ts_code": "000002.SZ", "name": "财报缺失", "dv_ttm": 6.0, "roe": None, "or_yoy": None},
            ]
        )
        lf = pl.from_pandas(df).lazy()
        context = {"params": {"dv_min": 4.0}}
        result = self.strategy._filter_logic(lf, context).collect()

        ts_codes = result["ts_code"].to_list()
        self.assertEqual(sorted(ts_codes), ["000001.SZ", "000002.SZ"])

    def test_dividend_sort_for_ai_is_noop_preserving_order(self):
        """删除升序覆写后，_sort_for_ai 回退基类保序 no-op（保持 _filter_logic 的 dv_ttm 降序）。

        AI 候选截断不再反向剔除高股息标的：队列首位仍是股息率最高者。
        """
        df = self.sample_df.copy()
        out = self.strategy._sort_for_ai(df)
        self.assertEqual(out["dv_ttm"].to_list(), [5.5, 3.5, 1.5, 0.0])
        self.assertEqual(out["ts_code"].to_list(), df["ts_code"].to_list())
        self.assertEqual(list(out.index), list(range(len(out))))

    def test_dividend_sort_for_ai_empty(self):
        """基类 _sort_for_ai：空候选集直接返回，不报错。"""
        out = self.strategy._sort_for_ai(pd.DataFrame())
        self.assertTrue(out.empty)

    def test_dividend_sort_for_ai_missing_column(self):
        """基类 _sort_for_ai：候选集缺 dv_ttm 列时也不重排，行序保持不变（防御）。"""
        df = pd.DataFrame({"ts_code": ["000002.SZ", "000001.SZ"], "name": ["乙", "甲"]})
        out = self.strategy._sort_for_ai(df)
        self.assertEqual(out["ts_code"].to_list(), ["000002.SZ", "000001.SZ"])

    def test_dividend_ai_cap_keeps_highest_yield_candidates(self):
        """AI 候选池按 dv_ttm 降序送入，截断后名额落在股息率最高者（不再反向剔除）。

        截断 ``head(cap)`` 与 ``strategy_ai_candidate_truncated`` 警告由
        ``AIStrategyMixin.run_ai_analysis`` 内部产生，其语义已由
        ``tests/unit/test_ai_mixin.py`` 的 ``test_with_candidates_cap`` 覆盖；本测试
        负责策略侧的另一半契约：经真实 ``filter()`` 路径确认送入 AI 的候选池**按
        dv_ttm 降序、且池首即全局最大股息率**（旧升序覆写会使该断言失败）。不断言
        ``filter()`` 返回值行序——AI-on 终态按 ``[_ai_status_order, ai_score]`` 重排，
        行序不承载本契约。
        """
        dv_values = [4.1 + 0.05 * i for i in range(100)]  # 4.1 → 9.05，共 100 行
        df = pd.DataFrame(
            {
                "ts_code": [f"{i:06d}.SZ" for i in range(100)],
                "name": [f"股{i}" for i in range(100)],
                "dv_ttm": dv_values,
                "roe": [10.0] * 100,
                "or_yoy": [5.0] * 100,
            }
        )
        dp = MagicMock()
        dp._quality_tier = QualityTier.GOLD
        context: StrategyContext = {
            "screening_data": df,
            "fundamental_screening_data": df,
            "data_processor": dp,
            "params": {},
        }
        captured: dict = {}

        async def _fake_run_ai_analysis(candidates_df, _context, max_stocks=None):
            captured["df"] = candidates_df
            return candidates_df

        with (
            patch.object(
                self.strategy,
                "check_dependencies",
                return_value={"status": "ready", "missing_keys": [], "missing_tables": []},
            ),
            patch("strategies.ai_mixin.ConfigHandler.get_ai_max_candidates", return_value=10),
            patch.object(self.strategy, "run_ai_analysis", new=AsyncMock(side_effect=_fake_run_ai_analysis)),
        ):
            asyncio.run(self.strategy.filter(context))
            cap = ConfigHandler.get_ai_max_candidates()

        self.assertIn("df", captured, "AI 路径未到达 run_ai_analysis")
        sent = captured["df"]
        # 池规模大于 cap 时生产侧 head(cap) 截断才实际生效，后续断言方具业务含义。
        self.assertGreater(len(sent), cap)
        # 送 AI 的候选池保持 _filter_logic 的 dv_ttm 降序（旧升序覆写会使本断言失败）。
        self.assertEqual(sent["dv_ttm"].to_list(), sorted(sent["dv_ttm"].to_list(), reverse=True))
        # 池首即全局最大股息率 ⇒ 生产 head(cap) 保留的 cap 行必然含最高股息标的。
        self.assertEqual(sent["dv_ttm"].iloc[0], max(dv_values))


class TestCashFlowStrategy(unittest.TestCase):
    """测试现金流策略"""

    def setUp(self):
        self.strategy = CashFlowStrategy()
        self.sample_df = pd.DataFrame(
            [
                {
                    "ts_code": "000001.SZ",
                    "name": "低负债高ROE",
                    "debt_to_assets": 30.0,
                    "roe": 15.0,
                },
                {
                    "ts_code": "000002.SZ",
                    "name": "中负债中ROE",
                    "debt_to_assets": 45.0,
                    "roe": 12.0,
                },
                {
                    "ts_code": "000003.SZ",
                    "name": "高负债低ROE",
                    "debt_to_assets": 70.0,
                    "roe": 5.0,
                },
                {
                    "ts_code": "000004.SZ",
                    "name": "低负债低ROE",
                    "debt_to_assets": 20.0,
                    "roe": 8.0,
                },
            ]
        )

    def test_cashflow_strategy_normal(self):
        """正常现金流筛选"""
        lf = pl.from_pandas(self.sample_df).lazy()
        context = {"params": {"debt_max": 50, "roe_min": 10}}
        result = self.strategy._filter_logic(lf, context).collect()

        ts_codes = result["ts_code"].to_list()
        self.assertIn("000001.SZ", ts_codes)
        self.assertIn("000002.SZ", ts_codes)
        self.assertNotIn("000003.SZ", ts_codes)

    def test_cashflow_strategy_debt_filter(self):
        """负债率过滤"""
        lf = pl.from_pandas(self.sample_df).lazy()
        context = {"params": {"debt_max": 35, "roe_min": 0}}
        result = self.strategy._filter_logic(lf, context).collect()

        for row in result.iter_rows(named=True):
            self.assertLess(row["debt_to_assets"], 35)

    def test_cashflow_strategy_roe_filter(self):
        """ROE 过滤"""
        lf = pl.from_pandas(self.sample_df).lazy()
        context = {"params": {"debt_max": 100, "roe_min": 13}}
        result = self.strategy._filter_logic(lf, context).collect()

        for row in result.iter_rows(named=True):
            self.assertGreater(row["roe"], 13)

    def test_cashflow_strategy_empty_result(self):
        """无匹配结果"""
        lf = pl.from_pandas(self.sample_df).lazy()
        context = {"params": {"debt_max": 20, "roe_min": 20}}
        result = self.strategy._filter_logic(lf, context).collect()

        self.assertEqual(result.height, 0)


class TestLargePEStrategy(unittest.TestCase):
    """测试大盘低PE策略"""

    def test_get_parameters_declares_unit(self):
        """UX-03: market_cap_min 声明 yi_cny 单位 (total_mv 万元列, *10000=亿)."""
        unit_map = {p["name"]: p.get("unit") for p in self.strategy.get_parameters()}
        assert unit_map.get("market_cap_min") == "yi_cny"

    def setUp(self):
        self.strategy = LargePEStrategy()
        self.sample_df = pd.DataFrame(
            [
                {
                    "ts_code": "000001.SZ",
                    "name": "大盘低PE",
                    "total_mv": 10000000,
                    "pe_ttm": 10.0,
                },
                {
                    "ts_code": "000002.SZ",
                    "name": "中盘中PE",
                    "total_mv": 3000000,
                    "pe_ttm": 15.0,
                },
                {
                    "ts_code": "000003.SZ",
                    "name": "小盘高PE",
                    "total_mv": 500000,
                    "pe_ttm": 25.0,
                },
                {
                    "ts_code": "000004.SZ",
                    "name": "大盘高PE",
                    "total_mv": 8000000,
                    "pe_ttm": 30.0,
                },
            ]
        )

    def test_large_pe_strategy_normal(self):
        """正常大盘低PE筛选"""
        lf = pl.from_pandas(self.sample_df).lazy()
        context = {"params": {"market_cap_min": 500, "pe_max": 15}}
        result = self.strategy._filter_logic(lf, context).collect()

        ts_codes = result["ts_code"].to_list()
        self.assertIn("000001.SZ", ts_codes)
        self.assertNotIn("000003.SZ", ts_codes)

    def test_large_pe_strategy_market_cap_filter(self):
        """市值过滤"""
        lf = pl.from_pandas(self.sample_df).lazy()
        context = {"params": {"market_cap_min": 800, "pe_max": 100}}
        result = self.strategy._filter_logic(lf, context).collect()

        for row in result.iter_rows(named=True):
            self.assertGreater(row["total_mv"], 800 * 10000)

    def test_large_pe_strategy_pe_filter(self):
        """PE 过滤"""
        lf = pl.from_pandas(self.sample_df).lazy()
        context = {"params": {"market_cap_min": 0, "pe_max": 12}}
        result = self.strategy._filter_logic(lf, context).collect()

        for row in result.iter_rows(named=True):
            self.assertLessEqual(row["pe_ttm"], 12)

    def test_large_pe_strategy_empty_result(self):
        """无匹配结果"""
        lf = pl.from_pandas(self.sample_df).lazy()
        context = {"params": {"market_cap_min": 2000, "pe_max": 5}}
        result = self.strategy._filter_logic(lf, context).collect()

        self.assertEqual(result.height, 0)

    def test_large_pe_strategy_sort_by_market_cap(self):
        """按市值降序排列"""
        lf = pl.from_pandas(self.sample_df).lazy()
        context = {"params": {"market_cap_min": 0, "pe_max": 100}}
        result = self.strategy._filter_logic(lf, context).collect()

        mv_values = result["total_mv"].to_list()
        self.assertEqual(mv_values, sorted(mv_values, reverse=True))

    def test_large_pe_boundary_uses_converted_threshold(self):
        """R20/D2-M1: cap_min 经统一入口换算为精确阈值，严格 `>` 排除恰等于阈值的行。

        500(亿) 换算到万元列 = 500 * 10000 = 5_000_000 万元。恰等于的行应被严格 `>`
        排除、高于一个单位（5_000_001）的行保留，以固定换算返回值的精确性。
        """
        df = pd.DataFrame(
            [
                {"ts_code": "000001.SZ", "name": "恰等边界", "total_mv": 5_000_000, "pe_ttm": 10.0},
                {"ts_code": "000002.SZ", "name": "超边界", "total_mv": 5_000_001, "pe_ttm": 10.0},
            ]
        )
        lf = pl.from_pandas(df).lazy()
        context = {"params": {"market_cap_min": 500, "pe_max": 100}}
        ts_codes = self.strategy._filter_logic(lf, context).collect()["ts_code"].to_list()
        self.assertNotIn("000001.SZ", ts_codes)
        self.assertIn("000002.SZ", ts_codes)

    def test_large_pe_strategy_declares_dependencies(self):
        """LargePEStrategy 显式声明 required_context_keys 与 required_tables"""
        self.assertEqual(self.strategy.required_context_keys, ("screening_data",))
        self.assertEqual(self.strategy.required_tables, ("daily_quotes",))

    def test_large_pe_excludes_zero_pe_dirty_row(self):
        """D04-10/R21: pe_ttm==0.0 属缺失/脏数据，不得入选（原闭区间放行且升序排 AI 第 1 位）。"""
        df = pd.DataFrame(
            [
                {"ts_code": "000001.SZ", "name": "PE脏值", "total_mv": 10_000_000, "pe_ttm": 0.0},
                {"ts_code": "000002.SZ", "name": "合法低PE", "total_mv": 8_000_000, "pe_ttm": 10.0},
            ]
        )
        context = {"params": {"market_cap_min": 500, "pe_max": 15}}
        result = self.strategy._filter_logic(pl.from_pandas(df).lazy(), context).collect()

        self.assertEqual(result["ts_code"].to_list(), ["000002.SZ"])
        # 送 AI 候选池首位不再是 pe_ttm==0.0 的脏数据
        sent = self.strategy._sort_for_ai(result.to_pandas())
        self.assertEqual(sent["pe_ttm"].iloc[0], 10.0)

    def test_large_pe_keeps_valid_low_pe_candidates(self):
        """防误杀：合法样本仍入选，pe_ttm 恰等于 pe_max（含上端）亦放行。"""
        df = pd.DataFrame(
            [
                {"ts_code": "000001.SZ", "name": "极小正PE", "total_mv": 9_000_000, "pe_ttm": 0.01},
                {"ts_code": "000002.SZ", "name": "PE上界", "total_mv": 8_000_000, "pe_ttm": 15.0},
            ]
        )
        context = {"params": {"market_cap_min": 500, "pe_max": 15}}
        result = self.strategy._filter_logic(pl.from_pandas(df).lazy(), context).collect()

        self.assertEqual(sorted(result["ts_code"].to_list()), ["000001.SZ", "000002.SZ"])


class TestAnnualizedRoePeriodUniformity(unittest.TestCase):
    """CRIT-01: 累计口径 ROE 年化——同一阈值在各披露期语义一致、跨期可比。

    Tushare fina_indicator.roe 为报告期累计口径（一季报仅约全年 1/4 量级），
    直接用固定阈值比较会随披露期切换筛出不同性质的公司。修复后按 fin_end_date
    季度序号年化（Q1×4 / H1×2 / Q3×4/3 / 年报×1）后再比较。
    """

    @staticmethod
    def _row(ts_code: str, roe: float, end_date: datetime.date) -> dict:
        return {
            "ts_code": ts_code,
            "or_yoy": 30.0,
            "netprofit_yoy": 40.0,
            "roe": roe,
            "n_income": 100.0,
            "grossprofit_margin": 40.0,
            "gpm_prev": 38.0,
            "fin_end_date": end_date,
        }

    def test_growth_annualized_roe_cross_period_comparable(self):
        """年报 16% 与一季报 4%（年化 16%）同门槛同判；一季报 3%（年化 12%）不通过。"""
        df = pd.DataFrame(
            [
                self._row("A", 16.0, datetime.date(2025, 12, 31)),
                self._row("B", 4.0, datetime.date(2026, 3, 31)),
                self._row("C", 3.0, datetime.date(2026, 3, 31)),
            ]
        )
        s = GrowthStrategy()
        ctx = {"params": {"revenue_growth_min": 0, "profit_growth_min": 0, "roe_min": 15}}
        base_lf = s._preprocess_lf(pl.from_pandas(df).lazy(), ctx)
        result = s._filter_logic(base_lf, ctx).collect()

        self.assertEqual(set(result["ts_code"].to_list()), {"A", "B"})
        annualized = dict(zip(result["ts_code"].to_list(), result["roe_annualized"].to_list(), strict=True))
        self.assertAlmostEqual(annualized["A"], 16.0)
        self.assertAlmostEqual(annualized["B"], 16.0)  # 4.0 × 4（Q1 年化）
        self.assertNotIn("C", annualized)

    def test_fallback_without_period_column_keeps_legacy_behavior(self):
        """降级：无 fin_end_date 列时注入 roe_annualized = roe 等价列，行为不变。"""
        df = pd.DataFrame([self._row("X", 12.0, datetime.date(2025, 12, 31))]).drop(columns=["fin_end_date"])
        s = GrowthStrategy()
        ctx = {"params": {}}
        out = s._preprocess_lf(pl.from_pandas(df).lazy(), ctx).collect()
        self.assertEqual(out["roe_annualized"].to_list(), [12.0])
        self.assertNotIn("strategy_mixed_report_periods", [getattr(m, "key", None) for m in ctx.get("warnings", [])])

    def test_mixed_report_periods_warning_on_mixed_results(self):
        """结果集跨 2 个报告期时写入 strategy_mixed_report_periods 警告。"""
        df = pd.DataFrame(
            [
                self._row("A", 16.0, datetime.date(2025, 12, 31)),
                self._row("B", 4.0, datetime.date(2026, 3, 31)),
            ]
        )
        s = GrowthStrategy()
        ctx = {"params": {"revenue_growth_min": 0, "profit_growth_min": 0, "roe_min": 15}}
        base_lf = s._preprocess_lf(pl.from_pandas(df).lazy(), ctx)
        s._filter_logic(base_lf, ctx).collect()
        keys = [getattr(m, "key", None) for m in ctx.get("warnings", [])]
        self.assertIn("strategy_mixed_report_periods", keys)

    def test_single_report_period_no_warning(self):
        """结果集仅单一报告期时不提示（避免常态刷屏，保留信号价值）。"""
        df = pd.DataFrame(
            [
                self._row("A", 16.0, datetime.date(2025, 12, 31)),
                self._row("D", 18.0, datetime.date(2025, 12, 31)),
            ]
        )
        s = GrowthStrategy()
        ctx = {"params": {"revenue_growth_min": 0, "profit_growth_min": 0, "roe_min": 15}}
        base_lf = s._preprocess_lf(pl.from_pandas(df).lazy(), ctx)
        s._filter_logic(base_lf, ctx).collect()
        keys = [getattr(m, "key", None) for m in ctx.get("warnings", [])]
        self.assertNotIn("strategy_mixed_report_periods", keys)

    def test_cashflow_annualized_roe(self):
        """CashFlowStrategy 同样按年化口径比较（一季报 4% 年化 16% 过 10% 门槛）。"""
        df = pd.DataFrame(
            [
                {**self._row("E", 4.0, datetime.date(2026, 3, 31)), "debt_to_assets": 30.0},
                {**self._row("F", 2.0, datetime.date(2026, 3, 31)), "debt_to_assets": 30.0},
            ]
        )
        s = CashFlowStrategy()
        ctx = {"params": {"debt_max": 50, "roe_min": 10}}
        base_lf = s._preprocess_lf(pl.from_pandas(df).lazy(), ctx)
        result = s._filter_logic(base_lf, ctx).collect()
        self.assertEqual(result["ts_code"].to_list(), ["E"])  # F 年化 8% < 10%

    def test_same_context_reused_across_strategies_and_reruns(self):
        """D04-02: 同一 context 串跑 Growth→CashFlow→Growth 均注入 roe_annualized。

        修复前幂等标记写入 context，第二次执行跳过注入导致 ``ColumnNotFoundError``。
        """
        df = pd.DataFrame(
            [
                {**self._row("A", 16.0, datetime.date(2025, 12, 31)), "debt_to_assets": 30.0},
                {**self._row("B", 4.0, datetime.date(2026, 3, 31)), "debt_to_assets": 30.0},
            ]
        )
        dp = MagicMock()
        dp._quality_tier = QualityTier.GOLD
        ctx: StrategyContext = {
            "screening_data": df,
            "fundamental_screening_data": df,
            "data_processor": dp,
            "params": {
                "revenue_growth_min": 0,
                "profit_growth_min": 0,
                "roe_min": 10,
                "debt_max": 50,
            },
        }
        growth, cashflow = GrowthStrategy(), CashFlowStrategy()
        growth.enable_ai_analysis = False
        cashflow.enable_ai_analysis = False
        ready = {"status": "ready", "missing_keys": [], "missing_tables": []}

        with (
            patch.object(growth, "check_dependencies", return_value=ready),
            patch.object(cashflow, "check_dependencies", return_value=ready),
        ):
            first = asyncio.run(growth.filter(ctx))
            second = asyncio.run(cashflow.filter(ctx))
            third = asyncio.run(growth.filter(ctx))

        for result in (first, second, third):
            self.assertIn("roe_annualized", result.columns)
        self.assertEqual(set(first["ts_code"].to_list()), {"A", "B"})
        self.assertEqual(set(second["ts_code"].to_list()), {"A", "B"})
        self.assertEqual(set(third["ts_code"].to_list()), {"A", "B"})
        self.assertNotIn("_roe_annualized_injected", ctx)


class TestAiContextReportPeriod:
    """D04-12: Value/Dividend AI 上下文展示年化 ROE 并标注报告期。

    累计 YTD ROE（一季报约为全年 1/4）若不标报告期，易被 AI 误读为盈利能力恶化。
    """

    def test_value_ai_context_annotates_annualized_roe_period(self):
        text = ValueStrategy().get_ai_context(
            {
                "pe_ttm": 6.5,
                "pb": 0.8,
                "dv_ttm": 3.5,
                "roe": 4.0,
                "roe_annualized": 16.0,
                "fin_end_date": datetime.date(2025, 3, 31),
                "debt_to_assets": 40.0,
            }
        )
        assert "年化ROE=16%" in text
        assert "报告期=2025-03-31" in text

    def test_dividend_ai_context_annotates_annualized_roe_period(self):
        text = DividendStrategy().get_ai_context(
            {
                "dv_ttm": 5.5,
                "pe_ttm": 8.0,
                "or_yoy": 10.0,
                "roe": 4.0,
                "roe_annualized": 16.0,
                "fin_end_date": datetime.date(2025, 3, 31),
            }
        )
        assert "年化ROE=16%" in text
        assert "报告期=2025-03-31" in text

    def test_ai_context_without_period_marks_unknown(self):
        """报告期缺失时不静默省略，显式标注 N/A。"""
        text = ValueStrategy().get_ai_context({"roe_annualized": 16.0})
        assert "报告期=N/A" in text


if __name__ == "__main__":
    unittest.main()
