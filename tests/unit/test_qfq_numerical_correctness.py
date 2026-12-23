# pyright: reportOptionalSubscript=false
# 本文件含测试替身/mock/monkey-patch 模式，触发 Optional 下标访问。
# pyright 无法验证替身类与生产类型的兼容性，统一在此文件局部禁用相关告警，
# 测试行为由测试用例本身验证。

import unittest

import pandas as pd
import numpy as np

from utils.technical_analysis import TechnicalAnalysis
import pytest


# 分层归属：单组件（TechnicalAnalysis._get_qfq_df）纯逻辑，无 DB 依赖 → 单元层
pytestmark = pytest.mark.unit


class TestQfqNumericalCorrectness(unittest.TestCase):
    def test_qfq_formula_correct(self):
        df = pd.DataFrame(
            {
                "open": [10.0, 11.0, 12.0],
                "high": [10.5, 11.5, 12.5],
                "low": [9.5, 10.5, 11.5],
                "close": [10.0, 11.0, 12.0],
                "adj_factor": [1.0, 1.1, 1.2],
            }
        )
        result = TechnicalAnalysis._get_qfq_df(df)
        latest_factor = 1.2
        np.testing.assert_almost_equal(result["close"].iloc[0], 10.0 * 1.0 / latest_factor)
        np.testing.assert_almost_equal(result["close"].iloc[1], 11.0 * 1.1 / latest_factor)
        np.testing.assert_almost_equal(result["close"].iloc[2], 12.0 * 1.2 / latest_factor)

    def test_qfq_no_adj_factor_returns_original(self):
        df = pd.DataFrame(
            {
                "open": [10.0],
                "high": [10.5],
                "low": [9.5],
                "close": [10.0],
            }
        )
        result = TechnicalAnalysis._get_qfq_df(df)
        self.assertEqual(result["close"].iloc[0], 10.0)

    def test_qfq_single_row_returns_original(self):
        df = pd.DataFrame(
            {
                "open": [10.0],
                "high": [10.5],
                "low": [9.5],
                "close": [10.0],
                "adj_factor": [1.5],
            }
        )
        result = TechnicalAnalysis._get_qfq_df(df)
        self.assertEqual(result["close"].iloc[0], 10.0)

    def test_qfq_nan_adj_factor_forward_filled(self):
        df = pd.DataFrame(
            {
                "open": [10.0, 11.0, 12.0],
                "high": [10.5, 11.5, 12.5],
                "low": [9.5, 10.5, 11.5],
                "close": [10.0, 11.0, 12.0],
                "adj_factor": [1.0, np.nan, 1.2],
            }
        )
        result = TechnicalAnalysis._get_qfq_df(df)
        latest_factor = 1.2
        np.testing.assert_almost_equal(result["close"].iloc[1], 11.0 * 1.0 / latest_factor)

    def test_qfq_zero_latest_factor_marks_unknown(self):
        """UIR-X01-105：基准因子为 0 属未知（除零不可解），价格显式缺失而非原样返回。"""
        df = pd.DataFrame(
            {
                "open": [10.0, 11.0],
                "high": [10.5, 11.5],
                "low": [9.5, 10.5],
                "close": [10.0, 11.0],
                "adj_factor": [1.0, 0.0],
            }
        )
        result = TechnicalAnalysis._get_qfq_df(df)
        self.assertTrue(result["close"].isna().all())

    def test_qfq_dirty_middle_factor_cleaned(self):
        """D05-12：中间日 0 / 负值 / NaN 视为缺失并按前向有效因子延续，不产出 NaN / 负比率。"""
        for dirty in (0.0, -1.0, np.nan):
            df = pd.DataFrame(
                {
                    "open": [10.0, 11.0, 12.0],
                    "high": [10.5, 11.5, 12.5],
                    "low": [9.5, 10.5, 11.5],
                    "close": [10.0, 11.0, 12.0],
                    "adj_factor": [1.0, dirty, 1.2],
                }
            )
            result = TechnicalAnalysis._get_qfq_df(df)
            self.assertFalse(result["close"].isna().any())
            np.testing.assert_almost_equal(result["close"].iloc[1], 11.0 * 1.0 / 1.2)

    def test_qfq_all_same_factor_returns_original(self):
        df = pd.DataFrame(
            {
                "open": [10.0, 11.0],
                "high": [10.5, 11.5],
                "low": [9.5, 10.5],
                "close": [10.0, 11.0],
                "adj_factor": [1.5, 1.5],
            }
        )
        result = TechnicalAnalysis._get_qfq_df(df)
        self.assertEqual(result["close"].iloc[0], 10.0)
        self.assertEqual(result["close"].iloc[1], 11.0)

    def test_qfq_leading_gap_volume_not_raw(self):
        """D04-06 / R21：前导因子缺口行量列缺失，其余行按 1/ratio 同口径缩放。

        修复前缺口行保留未复权 ``vol``，与复权价构成混合口径（均量被高估）。
        """
        df = pd.DataFrame(
            {
                "open": [10.0, 11.0, 12.0],
                "high": [10.5, 11.5, 12.5],
                "low": [9.5, 10.5, 11.5],
                "close": [10.0, 11.0, 12.0],
                "vol": [100.0, 200.0, 300.0],
                "adj_factor": [np.nan, 1.1, 1.2],
            }
        )
        result = TechnicalAnalysis._get_qfq_df(df)
        self.assertTrue(pd.isna(result["vol"].iloc[0]))
        np.testing.assert_almost_equal(result["vol"].iloc[1], 200.0 / (1.1 / 1.2))
        np.testing.assert_almost_equal(result["vol"].iloc[2], 300.0)


if __name__ == "__main__":
    unittest.main()
