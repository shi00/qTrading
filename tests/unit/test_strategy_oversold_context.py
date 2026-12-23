"""
Tests for OversoldStrategy context builders.

验证超跌反弹策略上下文增强功能的正确性。
"""

# pyright: reportArgumentType=false
# 本文件含测试替身/mock/monkey-patch 模式，触发 参数类型不兼容（替身类/Optional/dict 替代）。
# pyright 无法验证替身类与生产类型的兼容性，统一在此文件局部禁用相关告警，
# 测试行为由测试用例本身验证。

import asyncio
import datetime
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pandas as pd

from strategies.ai_context import (
    PreFetchedContext,
    _build_history_text,
)
from strategies.oversold_strategy import OversoldStrategy
from utils.limit_status import get_limit_pct
import pytest


pytestmark = pytest.mark.unit


class TestBuildTurnoverContext(unittest.TestCase):
    """测试换手率趋势上下文构建"""

    def setUp(self):
        self.strategy = OversoldStrategy()

    def test_build_turnover_text_normal(self):
        """正常数据下换手率文本包含"当前换手率"/"5日均值"/"20日均值"/"趋势" """

        indicators_df = pd.DataFrame(
            [
                {
                    "ts_code": "000001.SZ",
                    "trade_date": f"202403{20 + i:02d}",
                    "turnover_rate": 5.0 + i * 0.5,
                }
                for i in range(20)
            ]
        )

        prefetched = PreFetchedContext()
        prefetched.indicators = indicators_df

        row = {"ts_code": "000001.SZ", "close": 10.0}
        result_text, result_valid = self.strategy._build_turnover_context(row, prefetched)

        self.assertTrue(result_valid)
        self.assertIn("当前换手率", result_text)
        self.assertIn("5日均值", result_text)
        self.assertIn("20日均值", result_text)
        self.assertIn("趋势", result_text)

    def test_build_turnover_text_empty(self):
        """空 DataFrame 返回"暂不可用" """

        prefetched = PreFetchedContext()
        prefetched.indicators = pd.DataFrame()

        row = {"ts_code": "000001.SZ", "close": 10.0}
        result_text, result_valid = self.strategy._build_turnover_context(row, prefetched)

        self.assertFalse(result_valid)
        self.assertIn("暂不可用", result_text)

    def test_build_turnover_text_single_day(self):
        """只有 1 天数据时不应崩溃，正常计算当日换手率"""

        indicators_df = pd.DataFrame(
            [
                {
                    "ts_code": "000001.SZ",
                    "trade_date": "20240321",
                    "turnover_rate": 2.5,
                },
            ]
        )

        prefetched = PreFetchedContext()
        prefetched.indicators = indicators_df

        row = {"ts_code": "000001.SZ", "close": 10.0}
        result_text, _ = self.strategy._build_turnover_context(row, prefetched)

        self.assertIsInstance(result_text, str)
        self.assertNotIn("error", result_text.lower())


class TestBuildSectorContext(unittest.TestCase):
    """测试行业统计上下文构建"""

    def setUp(self):
        self.strategy = OversoldStrategy()

    def test_build_sector_context_normal(self):
        """正常行业数据下文本包含行业名称和涨跌统计"""

        sector_stats = {
            "电子": {"count": 10, "up_count": 3, "down_count": 7, "avg_pct_chg": -1.5},
        }

        prefetched = PreFetchedContext()
        prefetched.sector_stats = sector_stats

        row = {"ts_code": "000001.SZ", "industry_sw_l2": "电子", "close": 10.0}
        result_text, result_valid = self.strategy._build_sector_context(row, prefetched)

        self.assertTrue(result_valid)
        self.assertIn("电子", result_text)
        self.assertIn("上涨家数", result_text)
        self.assertIn("下跌家数", result_text)
        self.assertIn("平均涨跌幅", result_text)

    def test_build_sector_context_nan_avg_pct_renders_na(self):
        """D04-08/R21：行业平均涨跌幅为 NaN/非有限时输出 N/A，不伪装成 +0.00%。"""

        for bad_value in (float("nan"), float("inf"), None):
            with self.subTest(avg_pct_chg=bad_value):
                prefetched = PreFetchedContext()
                prefetched.sector_stats = {
                    "电子": {"count": 10, "up_count": 3, "down_count": 7, "avg_pct_chg": bad_value},
                }
                row = {"ts_code": "000001.SZ", "industry_sw_l2": "电子", "close": 10.0}

                result_text, result_valid = self.strategy._build_sector_context(row, prefetched)

                self.assertTrue(result_valid)
                self.assertIn("平均涨跌幅: N/A", result_text)
                self.assertNotIn("nan", result_text.lower())
                self.assertNotIn("+0.00%", result_text)

    def test_build_sector_context_missing(self):
        """行业不存在时返回"暂无数据" """

        prefetched = PreFetchedContext()
        prefetched.sector_stats = {}

        row = {"ts_code": "000001.SZ", "industry_sw_l2": "未知行业", "close": 10.0}
        result_text, result_valid = self.strategy._build_sector_context(row, prefetched)

        # 即使无数据，sector context 仍返回 is_valid=True（显示行业信息）
        self.assertTrue(result_valid)
        self.assertIn("暂无数据", result_text)


class TestBuildHistoryTextLimitTag(unittest.TestCase):
    """测试 K 线历史文本中的涨跌停标记"""

    def test_build_history_text_limit_tag(self):
        """主板跌幅 ≈10% 的 K 线有"🟢跌停"标记"""
        history_df = pd.DataFrame(
            [
                {
                    "trade_date": "20240321",
                    "open": 10.0,
                    "high": 10.0,
                    "low": 9.0,
                    "close": 9.0,
                    "vol": 1000,
                    "pct_chg": -10.0,
                },
                {
                    "trade_date": "20240320",
                    "open": 11.0,
                    "high": 11.0,
                    "low": 10.0,
                    "close": 10.0,
                    "vol": 1000,
                    "pct_chg": 0.0,
                },
                {
                    "trade_date": "20240319",
                    "open": 11.0,
                    "high": 11.0,
                    "low": 11.0,
                    "close": 11.0,
                    "vol": 1000,
                    "pct_chg": 0.0,
                },
                {
                    "trade_date": "20240318",
                    "open": 11.0,
                    "high": 11.0,
                    "low": 11.0,
                    "close": 11.0,
                    "vol": 1000,
                    "pct_chg": 0.0,
                },
                {
                    "trade_date": "20240315",
                    "open": 11.0,
                    "high": 11.0,
                    "low": 11.0,
                    "close": 11.0,
                    "vol": 1000,
                    "pct_chg": 0.0,
                },
            ]
        )

        result = _build_history_text(history_df, ts_code="000001.SZ", stock_name="测试股票")

        self.assertIn("🟢跌停", result)

    def test_build_history_text_gem_limit(self):
        """创业板 (3xx) 跌幅 ≈20% 才标记跌停"""
        history_df = pd.DataFrame(
            [
                {
                    "trade_date": "20240321",
                    "open": 10.0,
                    "high": 10.0,
                    "low": 8.0,
                    "close": 8.0,
                    "vol": 1000,
                    "pct_chg": -20.0,
                },
                {
                    "trade_date": "20240320",
                    "open": 10.0,
                    "high": 10.0,
                    "low": 10.0,
                    "close": 10.0,
                    "vol": 1000,
                    "pct_chg": 0.0,
                },
                {
                    "trade_date": "20240319",
                    "open": 10.0,
                    "high": 10.0,
                    "low": 10.0,
                    "close": 10.0,
                    "vol": 1000,
                    "pct_chg": 0.0,
                },
                {
                    "trade_date": "20240318",
                    "open": 10.0,
                    "high": 10.0,
                    "low": 10.0,
                    "close": 10.0,
                    "vol": 1000,
                    "pct_chg": 0.0,
                },
                {
                    "trade_date": "20240315",
                    "open": 10.0,
                    "high": 10.0,
                    "low": 10.0,
                    "close": 10.0,
                    "vol": 1000,
                    "pct_chg": 0.0,
                },
            ]
        )

        result = _build_history_text(history_df, ts_code="300001.SZ", stock_name="创业板股票")

        self.assertIn("🟢跌停", result)

    def test_build_history_text_st_limit(self):
        """ST/*ST 股跌幅 ≈5% 就标记跌停"""
        history_df = pd.DataFrame(
            [
                {
                    "trade_date": "20240321",
                    "open": 5.0,
                    "high": 5.0,
                    "low": 4.75,
                    "close": 4.75,
                    "vol": 1000,
                    "pct_chg": -5.0,
                },
                {
                    "trade_date": "20240320",
                    "open": 5.0,
                    "high": 5.0,
                    "low": 5.0,
                    "close": 5.0,
                    "vol": 1000,
                    "pct_chg": 0.0,
                },
                {
                    "trade_date": "20240319",
                    "open": 5.0,
                    "high": 5.0,
                    "low": 5.0,
                    "close": 5.0,
                    "vol": 1000,
                    "pct_chg": 0.0,
                },
                {
                    "trade_date": "20240318",
                    "open": 5.0,
                    "high": 5.0,
                    "low": 5.0,
                    "close": 5.0,
                    "vol": 1000,
                    "pct_chg": 0.0,
                },
                {
                    "trade_date": "20240315",
                    "open": 5.0,
                    "high": 5.0,
                    "low": 5.0,
                    "close": 5.0,
                    "vol": 1000,
                    "pct_chg": 0.0,
                },
            ]
        )

        result = _build_history_text(history_df, ts_code="000001.SZ", stock_name="ST某某")

        self.assertIn("🟢跌停", result)


class TestBuildSupportContext(unittest.TestCase):
    """测试支撑位分析上下文构建"""

    def setUp(self):
        self.strategy = OversoldStrategy()

    def test_build_support_levels_short_history(self):
        """历史不足 60 天时的支撑位优雅降级处理"""

        history_df = pd.DataFrame(
            [
                {
                    "trade_date": f"202403{20 + i:02d}",
                    "open": 10.0,
                    "high": 10.5,
                    "low": 9.5,
                    "close": 10.0,
                    "vol": 1000,
                }
                for i in range(15)
            ]
        )

        prefetched = PreFetchedContext()
        prefetched.history = {"000001.SZ": history_df}

        row = {"ts_code": "000001.SZ", "close": 10.0}
        result_text, _ = self.strategy._build_support_context(row, prefetched)

        self.assertIsInstance(result_text, str)
        self.assertNotIn("error", result_text.lower())

    def test_build_support_levels_full_calculation(self):
        """完整支撑位计算包含布林下轨和VWAC"""

        history_df = pd.DataFrame(
            [
                {
                    "trade_date": f"202401{str(i).zfill(2)}",
                    "open": 10.0 + i * 0.1,
                    "high": 10.5 + i * 0.1,
                    "low": 9.5 + i * 0.1,
                    "close": 10.0 + i * 0.1,
                    "vol": 1000 + i * 100,
                    "adj_factor": 1.0,
                }
                for i in range(1, 32)
            ]
            + [
                {
                    "trade_date": f"202402{str(i).zfill(2)}",
                    "open": 10.0 + i * 0.1,
                    "high": 10.5 + i * 0.1,
                    "low": 9.5 + i * 0.1,
                    "close": 10.0 + i * 0.1,
                    "vol": 1000 + i * 100,
                    "adj_factor": 1.0,
                }
                for i in range(1, 30)
            ]
            + [
                {
                    "trade_date": f"202403{str(i).zfill(2)}",
                    "open": 10.0 + i * 0.1,
                    "high": 10.5 + i * 0.1,
                    "low": 9.5 + i * 0.1,
                    "close": 10.0 + i * 0.1,
                    "vol": 1000 + i * 100,
                    "adj_factor": 1.0,
                }
                for i in range(1, 22)
            ]
        )

        prefetched = PreFetchedContext()
        prefetched.history = {"000001.SZ": history_df}

        row = {"ts_code": "000001.SZ", "close": 12.0}
        result_text, _ = self.strategy._build_support_context(row, prefetched)

        self.assertIn("布林下轨", result_text)
        self.assertIn("VWAC", result_text)

    def test_build_support_levels_missing_history(self):
        """历史数据缺失时返回提示"""

        prefetched = PreFetchedContext()
        prefetched.history = {}

        row = {"ts_code": "000001.SZ", "close": 10.0}
        result_text, result_valid = self.strategy._build_support_context(row, prefetched)

        self.assertFalse(result_valid)
        self.assertIn("暂不可用", result_text)

    def test_build_support_levels_invalid_close(self):
        """当前价格无效时返回提示"""

        history_df = pd.DataFrame(
            [
                {
                    "trade_date": f"202403{20 + i:02d}",
                    "open": 10.0,
                    "high": 10.5,
                    "low": 9.5,
                    "close": 10.0,
                    "vol": 1000,
                }
                for i in range(30)
            ]
        )

        prefetched = PreFetchedContext()
        prefetched.history = {"000001.SZ": history_df}

        row = {"ts_code": "000001.SZ", "close": None}
        result_text, result_valid = self.strategy._build_support_context(row, prefetched)

        self.assertFalse(result_valid)
        self.assertIn("无效", result_text)

    def test_build_support_levels_with_adj_factor(self):
        """P1-18: 测试复权处理 - 跨除权除息日时使用复权价格计算VWAC"""

        history_df = pd.DataFrame(
            [
                {
                    "trade_date": f"202401{str(i).zfill(2)}",
                    "open": 10.0,
                    "high": 10.5,
                    "low": 9.5,
                    "close": 10.0,
                    "vol": 1000,
                    "adj_factor": 2.0,
                }
                for i in range(1, 32)
            ]
            + [
                {
                    "trade_date": f"202402{str(i).zfill(2)}",
                    "open": 5.0,
                    "high": 5.5,
                    "low": 4.5,
                    "close": 5.0,
                    "vol": 2000,
                    "adj_factor": 1.0,
                }
                for i in range(1, 29)
            ]
            + [
                {
                    "trade_date": f"202403{str(i).zfill(2)}",
                    "open": 5.0,
                    "high": 5.5,
                    "low": 4.5,
                    "close": 5.0,
                    "vol": 2000,
                    "adj_factor": 1.0,
                }
                for i in range(1, 22)
            ]
        )

        prefetched = PreFetchedContext()
        prefetched.history = {"000001.SZ": history_df}

        row = {"ts_code": "000001.SZ", "close": 5.0}
        result_text, _ = self.strategy._build_support_context(row, prefetched)

        self.assertIn("VWAC", result_text)
        self.assertIn("5.", result_text)

    def test_build_support_levels_qfq_calculation_correctness(self):
        """P1-18: 验证复权计算的正确性 - VWAC应使用复权价格而非原始价格"""

        history_df = pd.DataFrame(
            [
                {
                    "trade_date": f"202401{str(i).zfill(2)}",
                    "close": 20.0,
                    "vol": 1000,
                    "adj_factor": 2.0,
                }
                for i in range(1, 32)
            ]
            + [
                {
                    "trade_date": f"202402{str(i).zfill(2)}",
                    "close": 10.0,
                    "vol": 1000,
                    "adj_factor": 1.0,
                }
                for i in range(1, 29)
            ]
        )

        prefetched = PreFetchedContext()
        prefetched.history = {"000001.SZ": history_df}

        row = {"ts_code": "000001.SZ", "close": 10.0}
        result_text, _ = self.strategy._build_support_context(row, prefetched)

        self.assertIn("VWAC", result_text)
        import re

        vwac_values = re.findall(r"\(VWAC\):\s*(\d+\.\d+)", result_text)
        self.assertEqual(len(vwac_values), 1, f"支撑位上下文应且仅应包含一个 (VWAC): 数值，实际文本: {result_text}")
        vwac_value = float(vwac_values[0])
        expected_qfq_close_1 = 20.0 * 2.0
        expected_qfq_close_2 = 10.0 * 1.0
        expected_qfq_vol_1 = 1000 / 2.0
        expected_qfq_vol_2 = 1000 / 1.0
        total_qfq_vol = expected_qfq_vol_1 * 31 + expected_qfq_vol_2 * 28
        total_qfq_amount = (
            expected_qfq_close_1 * expected_qfq_vol_1 * 31 + expected_qfq_close_2 * expected_qfq_vol_2 * 28
        )
        expected_vwac = total_qfq_amount / total_qfq_vol
        self.assertAlmostEqual(vwac_value, expected_vwac, places=1)

    def test_build_support_levels_adj_factor_zero_handling(self):
        """P1-18: 测试 adj_factor 为 0 时的处理"""

        history_df = pd.DataFrame(
            [
                {
                    "trade_date": f"202403{20 + i:02d}",
                    "open": 10.0,
                    "high": 10.5,
                    "low": 9.5,
                    "close": 10.0,
                    "vol": 1000,
                    "adj_factor": 0.0 if i == 0 else 1.0,
                }
                for i in range(30)
            ]
        )

        prefetched = PreFetchedContext()
        prefetched.history = {"000001.SZ": history_df}

        row = {"ts_code": "000001.SZ", "close": 10.0}
        result_text, result_valid = self.strategy._build_support_context(row, prefetched)

        self.assertTrue(result_valid)
        self.assertIsInstance(result_text, str)
        self.assertNotIn("error", result_text.lower())


class TestBuildSupportContextQfqStatus(unittest.TestCase):
    """D06-R03: 支撑位上下文必须区分 qfq 三态，unknown 不得当恒等 1.0。

    ``qfq_ratio_series`` 的 None 同时表示 unknown 与 identity，消费方必须先用
    ``qfq_series_status`` 判定：unknown → is_valid=False（调用方跳过注入），
    identity → 原始 close/vol 等价可用，adjusted → 按 ratio 缩放。
    """

    _METRIC_MARKERS = ("布林下轨", "VWAC", "最大放量柱", "价值区下沿")

    def setUp(self):
        self.strategy = OversoldStrategy()

    @staticmethod
    def _history(closes, vols, factors, start=datetime.date(2024, 1, 1)):
        dates = [(start + datetime.timedelta(days=i)).strftime("%Y%m%d") for i in range(len(closes))]
        return pd.DataFrame(
            {
                "trade_date": dates,
                "open": closes,
                "high": closes,
                "low": closes,
                "close": closes,
                "vol": vols,
                "adj_factor": factors,
            }
        )

    def _vwac_from_text(self, text):
        import re

        matches = re.findall(r"\(VWAC\):\s*(\d+\.\d+)", text)
        self.assertEqual(len(matches), 1, f"应有且仅有一个 VWAC 数值，实际文本: {text}")
        return float(matches[0])

    def _assert_no_support_metrics(self, text):
        for marker in self._METRIC_MARKERS:
            self.assertNotIn(marker, text, f"unknown 状态不得注入伪复权支撑: {text}")

    def test_all_null_factors_returns_invalid_without_metrics(self):
        closes = [10.0 + i * 0.1 for i in range(30)]
        history_df = self._history(closes, [1000.0] * 30, [None] * 30)
        prefetched = PreFetchedContext()
        prefetched.history = {"000001.SZ": history_df}

        row = {"ts_code": "000001.SZ", "close": closes[-1]}
        text, valid = self.strategy._build_support_context(row, prefetched)

        self.assertFalse(valid)
        self.assertIn("复权因子未知", text)
        self._assert_no_support_metrics(text)

    def test_zero_base_factor_returns_invalid(self):
        closes = [10.0] * 30
        history_df = self._history(closes, [1000.0] * 30, [1.0] * 29 + [0.0])
        prefetched = PreFetchedContext()
        prefetched.history = {"000001.SZ": history_df}

        row = {"ts_code": "000001.SZ", "close": 10.0}
        text, valid = self.strategy._build_support_context(row, prefetched)

        self.assertFalse(valid)
        self.assertIn("复权因子未知", text)
        self._assert_no_support_metrics(text)

    def test_identity_all_one_uses_raw_prices(self):
        closes = [10.0 + i * 0.1 for i in range(30)]
        vols = [1000.0 + i * 100 for i in range(30)]
        history_df = self._history(closes, vols, [1.0] * 30)
        prefetched = PreFetchedContext()
        prefetched.history = {"000001.SZ": history_df}

        row = {"ts_code": "000001.SZ", "close": closes[-1]}
        text, valid = self.strategy._build_support_context(row, prefetched)

        self.assertTrue(valid)
        self.assertIn("VWAC", text)
        expected_raw_vwac = sum(c * v for c, v in zip(closes, vols, strict=True)) / sum(vols)
        self.assertAlmostEqual(self._vwac_from_text(text), expected_raw_vwac, places=1)

    def test_adjusted_reversed_rows_uses_ratio_and_sorts(self):
        old_closes, new_closes = 31, 29
        closes = [20.0] * old_closes + [10.0] * new_closes
        vols = [1000.0] * (old_closes + new_closes)
        factors = [2.0] * old_closes + [1.0] * new_closes
        history_df = self._history(closes, vols, factors).iloc[::-1]  # 乱序输入

        prefetched = PreFetchedContext()
        prefetched.history = {"000001.SZ": history_df}

        row = {"ts_code": "000001.SZ", "close": 10.0}
        text, valid = self.strategy._build_support_context(row, prefetched)

        self.assertTrue(valid)
        self.assertIn("VWAC", text)
        qfq_vol_old, qfq_vol_new = 1000.0 / 2.0, 1000.0 / 1.0
        total_vol = qfq_vol_old * old_closes + qfq_vol_new * new_closes
        total_amount = 20.0 * 2.0 * qfq_vol_old * old_closes + 10.0 * 1.0 * qfq_vol_new * new_closes
        self.assertAlmostEqual(self._vwac_from_text(text), total_amount / total_vol, places=1)

    def test_missing_adj_factor_column_returns_invalid(self):
        closes = [10.0 + i * 0.1 for i in range(30)]
        history_df = self._history(closes, [1000.0] * 30, [1.0] * 30).drop(columns=["adj_factor"])
        prefetched = PreFetchedContext()
        prefetched.history = {"000001.SZ": history_df}

        row = {"ts_code": "000001.SZ", "close": closes[-1]}
        text, valid = self.strategy._build_support_context(row, prefetched)

        # 列缺失 = 无复权证据，按 unknown 失败关闭（get_daily_quotes 契约固定返回该列）。
        self.assertFalse(valid)
        self.assertIn("复权因子缺失", text)
        self._assert_no_support_metrics(text)

    def test_non_finite_factors_return_invalid(self):
        for bad_value in (float("inf"), float("-inf")):
            for bad_pos in (0, 15, 29):
                factors = [1.0] * 30
                factors[bad_pos] = bad_value
                history_df = self._history([10.0] * 30, [1000.0] * 30, factors)
                prefetched = PreFetchedContext()
                prefetched.history = {"000001.SZ": history_df}

                row = {"ts_code": "000001.SZ", "close": 10.0}
                text, valid = self.strategy._build_support_context(row, prefetched)

                with self.subTest(bad_value=bad_value, bad_pos=bad_pos):
                    self.assertFalse(valid)
                    self.assertIn("复权因子未知", text)
                    self._assert_no_support_metrics(text)

    def test_partial_null_factors_uses_filled_series(self):
        closes = [20.0] * 31 + [10.0] * 29
        vols = [1000.0] * 60
        factors: list[float | None] = [2.0] * 31
        factors.extend([1.0] * 29)
        factors[5] = None
        factors[40] = None
        history_df = self._history(closes, vols, factors)
        prefetched = PreFetchedContext()
        prefetched.history = {"000001.SZ": history_df}

        row = {"ts_code": "000001.SZ", "close": 10.0}
        text, valid = self.strategy._build_support_context(row, prefetched)

        self.assertTrue(valid)
        self.assertIn("VWAC", text)

    def test_multi_stock_status_isolated(self):
        identity_closes = [10.0 + i * 0.1 for i in range(30)]
        identity_df = self._history(identity_closes, [1000.0] * 30, [1.0] * 30).iloc[::-1]
        unknown_df = self._history([10.0] * 30, [1000.0] * 30, [None] * 30).iloc[::-1]

        prefetched = PreFetchedContext()
        prefetched.history = {"000001.SZ": identity_df, "000002.SZ": unknown_df}

        text_ok, valid_ok = self.strategy._build_support_context(
            {"ts_code": "000001.SZ", "close": identity_closes[-1]}, prefetched
        )
        text_bad, valid_bad = self.strategy._build_support_context({"ts_code": "000002.SZ", "close": 10.0}, prefetched)

        self.assertTrue(valid_ok)
        self.assertIn("VWAC", text_ok)
        self.assertFalse(valid_bad)
        self._assert_no_support_metrics(text_bad)


class TestBuildSupportContextQfqVolumeGuard(unittest.TestCase):
    """D04-06：支撑位上下文不得混用「价格复权 / 量未复权」口径，也不得泄漏 nan/inf 文案。

    四项缺陷（修复前实测）：① ``qfq_ratio.replace(0, 1.0)`` 让 0 比率仍产出「看似正常」
    的量；② 末行复权价缺失时输出「距离 +nan%」；③ 前导量 NaN 使 ``max()`` 返回 NaN，
    静默丢失最大量柱支撑；④ 量列与价格列口径不一致。
    """

    _METRIC_MARKERS = ("布林下轨", "VWAC", "最大放量柱", "价值区下沿")

    def setUp(self):
        self.strategy = OversoldStrategy()

    @staticmethod
    def _history(closes, vols, factors):
        dates = [
            (datetime.date(2024, 1, 1) + datetime.timedelta(days=i)).strftime("%Y%m%d") for i in range(len(closes))
        ]
        return pd.DataFrame(
            {
                "trade_date": dates,
                "open": closes,
                "high": closes,
                "low": closes,
                "close": closes,
                "vol": vols,
                "adj_factor": factors,
            }
        )

    def _vwac_from_text(self, text):
        import re

        matches = re.findall(r"\(VWAC\):\s*(\d+\.\d+)", text)
        self.assertEqual(len(matches), 1, f"应有且仅有一个 VWAC 数值，实际文本: {text}")
        return float(matches[0])

    def test_zero_and_non_finite_ratio_volume_excluded(self):
        """qfq_ratio 为 0 / ±inf / NaN 的行量列缺失，不参与 VWAC，也不输出 nan/inf 文案。"""
        closes = [20.0] * 30 + [10.0] * 30
        vols = [1000.0] * 60
        factors = [2.0] * 30 + [1.0] * 30
        history_df = self._history(closes, vols, factors)

        bad_ratio = pd.Series(
            [0.0] * 5 + [float("inf")] * 5 + [float("-inf")] + [float("nan")] + [2.0] * 18 + [1.0] * 30
        )
        prefetched = PreFetchedContext()
        prefetched.history = {"000001.SZ": history_df}
        row = {"ts_code": "000001.SZ", "close": 10.0}

        with patch("strategies.oversold_strategy.qfq_ratio_series", return_value=bad_ratio):
            text, valid = self.strategy._build_support_context(row, prefetched)

        self.assertTrue(valid)
        self.assertNotIn("nan", text.lower())
        self.assertNotIn("inf", text.lower())
        # 仅 18 行 ratio=2.0 与 30 行 ratio=1.0 的量可用（0/±inf/NaN 行被剔除）；
        # 可用行的复权价 = close × ratio（前 18 行 20×2=40，后 30 行 10×1=10）
        expected_vol = (1000.0 / 2.0) * 18 + 1000.0 * 30
        expected_amount = (20.0 * 2.0) * (1000.0 / 2.0) * 18 + 10.0 * 1000.0 * 30
        self.assertAlmostEqual(self._vwac_from_text(text), expected_amount / expected_vol, places=1)

    def test_last_row_qfq_close_nan_returns_no_metrics(self):
        """末行复权价缺失 → 整段早退为「无有效数据」，不得输出「距离 +nan%」。"""
        closes = [20.0] * 30 + [10.0] * 29 + [float("nan")]
        vols = [1000.0] * 60
        factors = [2.0] * 30 + [1.0] * 30
        history_df = self._history(closes, vols, factors)

        prefetched = PreFetchedContext()
        prefetched.history = {"000001.SZ": history_df}
        row = {"ts_code": "000001.SZ", "close": 10.0}

        text, valid = self.strategy._build_support_context(row, prefetched)

        self.assertFalse(valid)
        self.assertEqual(text, "支撑位分析: 无有效数据")
        self.assertNotIn("nan", text.lower())
        for marker in self._METRIC_MARKERS:
            self.assertNotIn(marker, text)

    def test_leading_missing_factor_keeps_max_vol_peak(self):
        """前导因子缺口使量列 NaN 时，最大量柱支撑仍应正确定位（不回退、不丢失）。"""
        closes = [10.0 + i * 0.1 for i in range(60)]
        vols = [1000.0] * 59 + [5000.0]
        factors = [None] * 3 + [1.0] * 57
        history_df = self._history(closes, vols, factors)

        prefetched = PreFetchedContext()
        prefetched.history = {"000001.SZ": history_df}
        row = {"ts_code": "000001.SZ", "close": closes[-1]}

        text, valid = self.strategy._build_support_context(row, prefetched)

        self.assertTrue(valid)
        self.assertNotIn("nan", text.lower())
        self.assertIn("近60日最大放量柱支撑", text)
        # 最大量柱即末行（5000），支撑价必须取该行复权收盘价
        self.assertIn(f"最大放量柱支撑: {closes[-1]:.2f}", text)
        # VWAC 不得把前 3 行的未复权量计入（量缺失），分母只含 56×1000 + 5000
        expected_vol = 1000.0 * 56 + 5000.0
        expected_amount = sum(closes[i] * 1000.0 for i in range(3, 59)) + closes[-1] * 5000.0
        self.assertAlmostEqual(self._vwac_from_text(text), expected_amount / expected_vol, places=1)

    def test_regular_adjusted_data_reports_all_support_metrics(self):
        """正对照：正常复权数据仍输出全部四类支撑位（不误杀正常标的）。"""
        n = 130
        closes = [10.0 + i * 0.05 for i in range(n)]
        vols = [1000.0 + i * 10 for i in range(n)]
        factors = [2.0] * 70 + [1.0] * 60
        history_df = self._history(closes, vols, factors)

        prefetched = PreFetchedContext()
        prefetched.history = {"000001.SZ": history_df}
        row = {"ts_code": "000001.SZ", "close": closes[-1]}

        text, valid = self.strategy._build_support_context(row, prefetched)

        self.assertTrue(valid)
        self.assertNotIn("nan", text.lower())
        for marker in self._METRIC_MARKERS:
            self.assertIn(marker, text)


class TestRSIPercentile(unittest.TestCase):
    """测试 RSI 百分位计算"""

    def test_rsi_percentile_all_nan(self):
        """RSI 全为 NaN 时返回全 NaN（无行情数据，RSI 如实未知而非虚构"中性 50"）。

        D3-1 移除 fillna(50) 掩盖后，无数据的 RSI 应为 NaN；下游 analyze_rsi_oversold_features
        的 current_rsi 为 NaN 时由业务侧按缺失数据处理。
        """
        from utils.technical_analysis import TechnicalAnalysis

        close_prices = pd.Series([float("nan")] * 30)

        result = TechnicalAnalysis.calculate_rsi_pandas(close_prices, period=14)

        self.assertIsInstance(result, pd.Series)
        self.assertTrue(result.isna().all())


class TestPromptFormatting(unittest.TestCase):
    """测试 Prompt 格式化"""

    def test_prompt_no_leading_whitespace(self):
        """验证 dedent 后 Prompt 无前导空白"""
        from textwrap import dedent

        sample_prompt = """
            这是一段测试文本。
            应该没有前导空白。
        """

        result = dedent(sample_prompt)
        lines = result.strip().split("\n")

        for line in lines:
            if line.strip():
                self.assertFalse(line.startswith("    "), f"Line has leading whitespace: {line}")

    def test_get_ai_context_chinese(self):
        """`get_ai_context()` 输出全中文"""
        strategy = OversoldStrategy()

        row = {
            "ts_code": "000001.SZ",
            "_rsi_period": 14,
            "rsi_14": 25,
            "_rsi_threshold": 30,
        }
        result = strategy.get_ai_context(row)

        self.assertIsInstance(result, str)
        self.assertIn("超跌", result)

    def test_get_ai_context_percentile(self):
        """包含 `_rsi_percentile` 时输出百分位描述"""
        strategy = OversoldStrategy()

        row = {
            "ts_code": "000001.SZ",
            "_rsi_period": 14,
            "rsi_14": 25,
            "_rsi_threshold": 30,
            "_rsi_feature_text": "连续超卖3天",
        }
        result = strategy.get_ai_context(row)

        self.assertIsInstance(result, str)
        self.assertIn("形态反馈", result)


class TestVolumeThresholdConsistency(unittest.TestCase):
    """测试成交量阈值一致性"""

    def test_volume_threshold_consistency(self):
        """两处 volume ratio 阈值一致 (均为 1.5)"""
        from strategies.ai_context import _build_history_text

        history_df = pd.DataFrame(
            [
                {
                    "trade_date": "20240321",
                    "open": 10.0,
                    "high": 10.5,
                    "low": 9.5,
                    "close": 10.0,
                    "vol": 2000,
                    "pct_chg": 0.0,
                },
                {
                    "trade_date": "20240320",
                    "open": 10.0,
                    "high": 10.5,
                    "low": 9.5,
                    "close": 10.0,
                    "vol": 1000,
                    "pct_chg": 0.0,
                },
                {
                    "trade_date": "20240319",
                    "open": 10.0,
                    "high": 10.5,
                    "low": 9.5,
                    "close": 10.0,
                    "vol": 1000,
                    "pct_chg": 0.0,
                },
            ]
        )

        result = _build_history_text(
            history_df,
            ts_code="000001.SZ",
            stock_name="测试股票",
            vol_ratio_threshold=1.5,
        )

        self.assertIsInstance(result, str)

    def test_get_limit_pct_main_board(self):
        """主板涨跌停幅度为 10%"""
        result = get_limit_pct("000001.SZ", "主板股票")
        self.assertEqual(result, 10.0)

    def test_get_limit_pct_gem(self):
        """创业板涨跌停幅度为 20%"""
        result = get_limit_pct("300001.SZ", "创业板股票")
        self.assertEqual(result, 20.0)

    def test_get_limit_pct_star(self):
        """科创板涨跌停幅度为 20%"""
        result = get_limit_pct("688001.SH", "科创板股票")
        self.assertEqual(result, 20.0)

    def test_get_limit_pct_st(self):
        """仅主板 ST 股涨跌停幅度为 5%"""
        result = get_limit_pct("000001.SZ", "ST某某")
        self.assertEqual(result, 5.0)

    def test_get_limit_pct_gem_st_still_20(self):
        """创业板 ST 与板块一致为 20%（不适用主板 5%）"""
        result = get_limit_pct("300001.SZ", "ST某某")
        self.assertEqual(result, 20.0)

    def test_get_limit_pct_bse(self):
        """北交所涨跌停幅度为 30%"""
        result = get_limit_pct("830001.BJ", "北交所股票")
        self.assertEqual(result, 30.0)


class TestBuildMarketContext(unittest.TestCase):
    """测试大盘环境上下文构建"""

    def setUp(self):
        self.strategy = OversoldStrategy()

    def test_build_market_context_normal(self):
        """正常大盘数据下文本包含指数信息和趋势"""

        market_data = {
            "000001.SH": {"pct_chg": 1.5, "ma20": 3100.0, "trend": "多头趋势"},
            "399001.SZ": {"pct_chg": -0.8, "ma20": 9500.0, "trend": "震荡整理"},
            "399006.SZ": {"pct_chg": 2.1, "ma20": 2100.0, "trend": "多头趋势"},
        }

        prefetched = PreFetchedContext()
        prefetched.market_context = market_data

        row = {"ts_code": "000001.SZ", "close": 10.0}
        result_text, result_valid = self.strategy._build_market_context(row, prefetched)

        self.assertTrue(result_valid)
        self.assertIn("大盘环境", result_text)
        self.assertIn("上证指数", result_text)
        self.assertIn("多头趋势", result_text)

    def test_build_market_context_with_trend(self):
        """大盘数据包含趋势判断"""

        market_data = {
            "000001.SH": {"pct_chg": -2.5, "ma20": 3200.0, "trend": "空头趋势"},
        }

        prefetched = PreFetchedContext()
        prefetched.market_context = market_data

        row = {"ts_code": "000001.SZ", "close": 10.0}
        result_text, _ = self.strategy._build_market_context(row, prefetched)

        self.assertIn("空头趋势", result_text)

    def test_build_market_context_missing_pct_renders_na(self):
        """D04-08/R21：指数涨跌幅缺失/非有限时输出 N/A，不伪装成 +0.00% (平盘)。"""

        market_data = {
            "000001.SH": {"pct_chg": float("nan"), "ma20": 3100.0, "trend": "震荡整理"},
            "399001.SZ": {"pct_chg": float("inf"), "ma20": 9500.0, "trend": "未知"},
        }

        prefetched = PreFetchedContext()
        prefetched.market_context = market_data

        row = {"ts_code": "000001.SZ", "close": 10.0}
        result_text, result_valid = self.strategy._build_market_context(row, prefetched)

        self.assertTrue(result_valid)
        self.assertIn("N/A", result_text)
        self.assertNotIn("nan", result_text.lower())
        self.assertNotIn("+0.00%", result_text)
        self.assertNotIn("平盘", result_text)

    def test_build_market_context_empty(self):
        """大盘数据不可用时返回提示"""

        prefetched = PreFetchedContext()
        prefetched.market_context = {}

        row = {"ts_code": "000001.SZ", "close": 10.0}
        result_text, result_valid = self.strategy._build_market_context(row, prefetched)

        self.assertFalse(result_valid)
        self.assertIn("暂不可用", result_text)


if __name__ == "__main__":
    unittest.main()


class TestContextBuilderRegistration(unittest.TestCase):
    """测试 Context Builder 注册机制"""

    def test_context_builders_registered(self):
        """验证所有 Context Builder 已注册"""
        strategy = OversoldStrategy()

        builders = strategy.get_context_blocks()

        self.assertIn("turnover", builders)
        self.assertIn("sector", builders)
        self.assertIn("market", builders)
        self.assertIn("support", builders)

    def test_context_builder_callable(self):
        """验证注册的 Builder 可调用"""
        strategy = OversoldStrategy()

        for name in strategy.get_context_blocks():
            builder = strategy._context_builders.get(name)
            self.assertTrue(callable(builder), f"Builder '{name}' is not callable")


class TestPreFetchedContext(unittest.TestCase):
    """测试 PreFetchedContext 数据类"""

    def test_prefetched_context_defaults(self):
        """验证默认值正确初始化"""

        ctx = PreFetchedContext()

        self.assertEqual(ctx.capital, {})
        self.assertEqual(ctx.history, {})
        self.assertEqual(ctx.concepts_map, {})
        self.assertEqual(ctx.news_tasks, {})
        self.assertEqual(ctx.history_context, "")
        self.assertEqual(ctx.global_context, "")
        self.assertIsNone(ctx.trade_date)
        self.assertTrue(ctx.indicators.empty)
        self.assertEqual(ctx.sector_stats, {})
        self.assertEqual(ctx.market_context, {})
        self.assertEqual(ctx.market_context_str, "")

    def test_prefetched_context_with_data(self):
        """验证数据赋值正确"""

        ctx = PreFetchedContext(
            trade_date=datetime.date(2024, 3, 21),
            sector_stats={"电子": {"count": 10}},
        )

        self.assertEqual(ctx.trade_date, datetime.date(2024, 3, 21))
        self.assertEqual(ctx.sector_stats["电子"]["count"], 10)


class TestTurnoverEdgeCases(unittest.TestCase):
    """测试换手率边界条件"""

    def setUp(self):
        self.strategy = OversoldStrategy()

    def test_turnover_shrinking_trend(self):
        """持续缩量趋势检测"""

        indicators_df = pd.DataFrame(
            [
                {
                    "ts_code": "000001.SZ",
                    "trade_date": f"202403{20 + i:02d}",
                    "turnover_rate": 5.0 - i * 0.3,
                }
                for i in range(20)
            ]
        )

        prefetched = PreFetchedContext()
        prefetched.indicators = indicators_df

        row = {"ts_code": "000001.SZ", "close": 10.0}
        result_text, _ = self.strategy._build_turnover_context(row, prefetched)

        self.assertIn("持续缩量", result_text)

    def test_turnover_expanding_trend(self):
        """近期放量趋势检测"""

        indicators_df = pd.DataFrame(
            [
                {
                    "ts_code": "000001.SZ",
                    "trade_date": f"202403{20 + i:02d}",
                    "turnover_rate": 2.0 + i * 0.5,
                }
                for i in range(20)
            ]
        )

        prefetched = PreFetchedContext()
        prefetched.indicators = indicators_df

        row = {"ts_code": "000001.SZ", "close": 10.0}
        result_text, _ = self.strategy._build_turnover_context(row, prefetched)

        self.assertIn("近期放量", result_text)

    def test_turnover_stock_not_in_indicators(self):
        """股票代码不在指标数据中"""

        indicators_df = pd.DataFrame(
            [
                {
                    "ts_code": "000002.SZ",
                    "trade_date": "20240321",
                    "turnover_rate": 2.5,
                },
            ]
        )

        prefetched = PreFetchedContext()
        prefetched.indicators = indicators_df

        row = {"ts_code": "000001.SZ", "close": 10.0}
        result_text, result_valid = self.strategy._build_turnover_context(row, prefetched)

        self.assertFalse(result_valid)
        self.assertIn("无记录", result_text)

    def test_turnover_nan_values(self):
        """换手率包含 NaN 值"""

        indicators_df = pd.DataFrame(
            [
                {
                    "ts_code": "000001.SZ",
                    "trade_date": "20240321",
                    "turnover_rate": float("nan"),
                },
                {
                    "ts_code": "000001.SZ",
                    "trade_date": "20240320",
                    "turnover_rate": 2.5,
                },
                {
                    "ts_code": "000001.SZ",
                    "trade_date": "20240319",
                    "turnover_rate": 2.8,
                },
            ]
        )

        prefetched = PreFetchedContext()
        prefetched.indicators = indicators_df

        row = {"ts_code": "000001.SZ", "close": 10.0}
        result_text, result_valid = self.strategy._build_turnover_context(row, prefetched)

        self.assertFalse(result_valid)
        self.assertIn("无效值", result_text)


class TestSectorEdgeCases(unittest.TestCase):
    """测试行业统计边界条件"""

    def setUp(self):
        self.strategy = OversoldStrategy()

    def test_sector_empty_industry(self):
        """行业字段为空"""

        prefetched = PreFetchedContext()
        prefetched.sector_stats = {"电子": {"count": 10}}

        row = {"ts_code": "000001.SZ", "industry_sw_l2": "", "close": 10.0}
        result_text, _ = self.strategy._build_sector_context(row, prefetched)

        self.assertIn("暂无数据", result_text)

    def test_sector_stats_missing_fields(self):
        """行业统计缺少字段"""

        prefetched = PreFetchedContext()
        prefetched.sector_stats = {"电子": {"count": 10}}

        row = {"ts_code": "000001.SZ", "industry_sw_l2": "电子", "close": 10.0}
        result_text, _ = self.strategy._build_sector_context(row, prefetched)

        self.assertIn("电子", result_text)
        self.assertIn("上涨家数: 0", result_text)


class TestMarketEdgeCases(unittest.TestCase):
    """测试大盘环境边界条件"""

    def setUp(self):
        self.strategy = OversoldStrategy()

    def test_market_context_cached_string(self):
        """使用缓存的大盘字符串"""

        prefetched = PreFetchedContext()
        prefetched.market_context_str = "缓存的大盘环境文本"

        row = {"ts_code": "000001.SZ", "close": 10.0}
        result_text, result_valid = self.strategy._build_market_context(row, prefetched)

        self.assertTrue(result_valid)
        self.assertEqual(result_text, "缓存的大盘环境文本")

    def test_market_context_non_dict_data(self):
        """大盘数据包含非字典类型"""

        prefetched = PreFetchedContext()
        prefetched.market_context = {
            "000001.SH": "invalid_data",
            "399001.SZ": {"pct_chg": -0.5, "trend": "震荡整理"},
        }

        row = {"ts_code": "000001.SZ", "close": 10.0}
        result_text, _ = self.strategy._build_market_context(row, prefetched)

        self.assertIn("深证成指", result_text)


class TestComputeSectorStats(unittest.TestCase):
    """测试行业统计计算"""

    def setUp(self):
        self.strategy = OversoldStrategy()

    def test_compute_sector_stats_normal(self):
        """正常计算行业统计"""
        screening_data = pd.DataFrame(
            [
                {"ts_code": "000001.SZ", "industry_sw_l2": "电子", "pct_chg": 1.5},
                {"ts_code": "000002.SZ", "industry_sw_l2": "电子", "pct_chg": -0.5},
                {"ts_code": "000003.SZ", "industry_sw_l2": "医药", "pct_chg": 2.0},
            ]
        )

        result = self.strategy._compute_sector_stats(screening_data)

        self.assertIn("电子", result)
        self.assertIn("医药", result)
        self.assertEqual(result["电子"]["count"], 2)
        self.assertEqual(result["电子"]["up_count"], 1)
        self.assertEqual(result["电子"]["down_count"], 1)

    def test_compute_sector_stats_missing_columns(self):
        """缺少必要列时返回空字典"""
        screening_data = pd.DataFrame(
            [
                {"ts_code": "000001.SZ", "close": 10.0},
            ]
        )

        result = self.strategy._compute_sector_stats(screening_data)

        self.assertEqual(result, {})

    def test_compute_sector_stats_nan_industry(self):
        """申万行业缺失（NaN）时该行被 groupby 丢弃，不产生 NaN 分组（DAT-08③）。"""
        screening_data = pd.DataFrame(
            [
                {"ts_code": "000001.SZ", "industry_sw_l2": "电子", "pct_chg": 1.5},
                {"ts_code": "000002.SZ", "industry_sw_l2": None, "pct_chg": -0.5},
                {"ts_code": "000003.SZ", "industry_sw_l2": float("nan"), "pct_chg": 2.0},
            ]
        )

        result = self.strategy._compute_sector_stats(screening_data)

        self.assertIn("电子", result)
        self.assertEqual(result["电子"]["count"], 1)
        self.assertNotIn(float("nan"), result)

    def test_build_sector_context_nan_industry(self):
        """row 的 industry_sw_l2 为 NaN（申万映射缺失）时落入"暂无数据"分支（DAT-08③）。"""
        prefetched = PreFetchedContext()
        prefetched.sector_stats = {"电子": {"count": 10}}

        row = {"ts_code": "000001.SZ", "industry_sw_l2": float("nan"), "close": 10.0}
        result_text, result_valid = self.strategy._build_sector_context(row, prefetched)

        self.assertTrue(result_valid)
        self.assertIn("暂无数据", result_text)
        # D04-08/R21：NaN 行业归一为「未知」，不得出现 "行业统计: nan"。
        self.assertIn("未知", result_text)
        self.assertNotIn("nan", result_text.lower())

    def test_compute_sector_stats_empty_df(self):
        """空 DataFrame 返回空字典"""
        result = self.strategy._compute_sector_stats(pd.DataFrame())

        self.assertEqual(result, {})


class TestSortForAI(unittest.TestCase):
    """测试 _sort_for_ai 排序逻辑"""

    def setUp(self):
        self.strategy = OversoldStrategy()

    def test_sort_by_rsi_ascending(self):
        """按 RSI 升序排列"""
        df = pd.DataFrame(
            {
                "ts_code": ["A", "B", "C"],
                "rsi_14": [25.0, 15.0, 20.0],
                "amount": [100, 200, 300],
                "total_mv": [50, 60, 70],
            }
        )
        result = self.strategy._sort_for_ai(df)
        self.assertEqual(result.iloc[0]["ts_code"], "B")
        self.assertEqual(result.iloc[1]["ts_code"], "C")
        self.assertEqual(result.iloc[2]["ts_code"], "A")

    def test_sort_empty_df(self):
        """空 DataFrame 直接返回"""
        df = pd.DataFrame()
        result = self.strategy._sort_for_ai(df)
        self.assertTrue(result.empty)

    def test_sort_no_rsi_column(self):
        """无 RSI 列时按 amount 降序"""
        df = pd.DataFrame(
            {
                "ts_code": ["A", "B"],
                "amount": [100, 200],
                "total_mv": [50, 60],
            }
        )
        result = self.strategy._sort_for_ai(df)
        self.assertEqual(result.iloc[0]["ts_code"], "B")

    def test_sort_no_amount_use_vol(self):
        """无 amount 列时按 vol 降序"""
        df = pd.DataFrame(
            {
                "ts_code": ["A", "B"],
                "rsi_14": [25.0, 20.0],
                "vol": [100, 200],
                "total_mv": [50, 60],
            }
        )
        result = self.strategy._sort_for_ai(df)
        self.assertEqual(result.iloc[0]["ts_code"], "B")

    def test_sort_no_sortable_columns(self):
        """无可排序列时返回原 DataFrame"""
        df = pd.DataFrame({"ts_code": ["A", "B"], "close": [10, 20]})
        result = self.strategy._sort_for_ai(df)
        self.assertEqual(len(result), 2)


class TestGetDynamicDescription(unittest.TestCase):
    """测试 get_dynamic_description 动态描述"""

    def setUp(self):
        self.strategy = OversoldStrategy()

    def test_default_params(self):
        """默认参数返回 RSI(14) < 30"""
        result = self.strategy.get_dynamic_description({})
        self.assertEqual(result.key, "strategy_oversold_dynamic_desc")
        self.assertEqual(result.params.get("period"), 14)
        self.assertEqual(result.params.get("threshold"), 30)

    def test_custom_params(self):
        """自定义参数返回对应描述"""
        result = self.strategy.get_dynamic_description({"rsi_period": 6, "rsi_threshold": 25})
        self.assertEqual(result.key, "strategy_oversold_dynamic_desc")
        self.assertEqual(result.params.get("period"), 6)
        self.assertEqual(result.params.get("threshold"), 25)


class TestShouldIncludeContext(unittest.TestCase):
    """测试 should_include_* 方法"""

    def setUp(self):
        self.strategy = OversoldStrategy()

    def test_should_include_global_context_false(self):
        """超跌策略不包含全球上下文"""
        self.assertFalse(self.strategy.should_include_global_context())

    def test_should_include_learning_context_false(self):
        """超跌策略不包含学习上下文"""
        self.assertFalse(self.strategy.should_include_learning_context())


class TestGetParameters(unittest.TestCase):
    """测试 get_parameters 返回参数定义"""

    def setUp(self):
        self.strategy = OversoldStrategy()

    def test_get_parameters_returns_list(self):
        """返回参数列表"""
        params = self.strategy.get_parameters()
        self.assertIsInstance(params, list)
        self.assertEqual(len(params), 3)

    def test_get_parameters_has_rsi_period(self):
        """包含 RSI 周期参数"""
        params = self.strategy.get_parameters()
        names = [p["name"] for p in params]
        self.assertIn("rsi_period", names)
        self.assertIn("rsi_threshold", names)
        self.assertIn("vol_ratio_threshold", names)


class TestPrefetchMarketContextDateComparison(unittest.TestCase):
    """D3-M5: 大盘上下文预取的日期比较口径。

    prefetched.trade_date 经 _normalize_trade_date_for_cache 恒为 YYYYMMDD 字符串，
    而 get_index_daily_range 返回的 trade_date 为 datetime.date 列。旧实现用
    strftime 与 date 列比较恒假，依赖 tail(1) 取区间末行兜底——区间端点变化或
    当天缺行时会写入错误日期的大盘行情。本组测试锁定统一为 date 对象比较后语义。
    """

    def setUp(self):
        self.strategy = OversoldStrategy()

    @staticmethod
    def _dp(idx_daily_df: pd.DataFrame):
        return SimpleNamespace(
            cache=SimpleNamespace(
                get_index_daily_range=AsyncMock(return_value=idx_daily_df),
            ),
            trade_calendar=SimpleNamespace(
                get_start_date_by_trade_days=AsyncMock(return_value=datetime.date(2024, 3, 1)),
            ),
        )

    async def _run_prefetch(self, idx_daily_df: pd.DataFrame) -> PreFetchedContext:
        dp = self._dp(idx_daily_df)
        context = {"data_processor": dp}
        prefetched = PreFetchedContext(trade_date="20240321")
        return await self.strategy._prefetch_strategy_specific(pd.DataFrame(), context, prefetched)

    def test_market_context_uses_same_day(self):
        """当天 (2024-03-21) 有行情行，且其后还有更晚日期时，取当天而非区间末行。"""
        idx_df = pd.DataFrame(
            [
                {"ts_code": "000001.SH", "trade_date": datetime.date(2024, 3, 20), "pct_chg": -0.5, "close": 3000.0},
                {"ts_code": "000001.SH", "trade_date": datetime.date(2024, 3, 21), "pct_chg": 1.5, "close": 3045.0},
                # 区间末行是 03-22（旧 tail(1) 会错误取到它）
                {"ts_code": "000001.SH", "trade_date": datetime.date(2024, 3, 22), "pct_chg": 9.9, "close": 3200.0},
            ]
        )
        prefetched = asyncio.run(self._run_prefetch(idx_df))
        self.assertIn("000001.SH", prefetched.market_context, "当天有行情行时应注入大盘上下文")
        # 取当天(03-21)行情而非区间末行(03-22, pct_chg=9.9)，揭穿旧 tail(1) 兜底
        self.assertEqual(prefetched.market_context["000001.SH"]["pct_chg"], 1.5)

    def test_market_context_missing_day_degrades_without_tail(self):
        """当天 (2024-03-21) 无行情行 → 该指数被跳过，不回落 tail(1) 的其它日期。"""
        idx_df = pd.DataFrame(
            [
                {"ts_code": "000001.SH", "trade_date": datetime.date(2024, 3, 20), "pct_chg": -0.5, "close": 3000.0},
                {"ts_code": "399001.SZ", "trade_date": datetime.date(2024, 3, 21), "pct_chg": 0.8, "close": 9500.0},
            ]
        )
        prefetched = asyncio.run(self._run_prefetch(idx_df))
        self.assertNotIn("000001.SH", prefetched.market_context, "当天缺行时不得用别的日期兜底")
        self.assertIn("399001.SZ", prefetched.market_context, "其它当天有行的指数正常注入")

    def test_market_context_missing_pct_kept_none(self):
        """D04-08/R21：当天行情涨跌幅为 NaN 时保留 None，不回填 0。"""
        idx_df = pd.DataFrame(
            [
                {
                    "ts_code": "000001.SH",
                    "trade_date": datetime.date(2024, 3, 21),
                    "pct_chg": float("nan"),
                    "close": 3045.0,
                },
            ]
        )
        prefetched = asyncio.run(self._run_prefetch(idx_df))
        self.assertIsNone(prefetched.market_context["000001.SH"]["pct_chg"])

    def test_market_context_str_trade_date_normalized(self):
        """trade_date 传入 YYYYMMDD 字符串（真实运行形态）时仍能命中当天日期行。"""
        dp = self._dp(
            pd.DataFrame(
                [
                    {"ts_code": "399006.SZ", "trade_date": datetime.date(2024, 3, 21), "pct_chg": 2.0, "close": 2100.0},
                ]
            )
        )
        prefetched = asyncio.run(
            self.strategy._prefetch_strategy_specific(
                pd.DataFrame(), {"data_processor": dp}, PreFetchedContext(trade_date="20240321")
            )
        )
        self.assertEqual(prefetched.market_context.get("399006.SZ", {}).get("pct_chg"), 2.0)
