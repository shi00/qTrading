# pyright: reportArgumentType=false
# 本文件含测试替身/mock/monkey-patch 模式，触发 参数类型不兼容（替身类/Optional/dict 替代）。
# pyright 无法验证替身类与生产类型的兼容性，统一在此文件局部禁用相关告警，
# 测试行为由测试用例本身验证。

import math

import pandas as pd
import pytest

from ui.components.chart_utils import KlineChartData, generate_kline_chart_data
from ui.theme import AppColors

pytestmark = pytest.mark.unit


def _make_ohlcv_df(n=30):
    dates = pd.bdate_range("2024-01-02", periods=n)
    df = pd.DataFrame(
        {
            "trade_date": dates,
            "open": [10.0 + i * 0.1 for i in range(n)],
            "high": [10.5 + i * 0.1 for i in range(n)],
            "low": [9.5 + i * 0.1 for i in range(n)],
            "close": [10.2 + i * 0.1 for i in range(n)],
            "vol": [1000 + i * 10 for i in range(n)],
        },
    )
    return df


class TestGenerateKlineChartData:
    """Unit tests for generate_kline_chart_data → flet-charts native data."""

    def test_valid_df_returns_kline_chart_data(self):
        df = _make_ohlcv_df()
        result = generate_kline_chart_data(df, title="Test")
        assert isinstance(result, KlineChartData)

    def test_empty_df_raises(self):
        with pytest.raises(ValueError, match="Empty"):
            generate_kline_chart_data(pd.DataFrame(), title="Empty")

    def test_none_df_raises(self):
        with pytest.raises(ValueError, match="Empty"):
            generate_kline_chart_data(None, title="None")

    def test_missing_trade_date_raises(self):
        df = pd.DataFrame({"open": [10.0], "high": [11.0], "low": [9.0], "close": [10.5]})
        with pytest.raises(ValueError, match="trade_date"):
            generate_kline_chart_data(df)

    def test_missing_open_column_raises(self):
        df = pd.DataFrame(
            {
                "trade_date": pd.bdate_range("2024-01-02", periods=3),
                "high": [11.0, 12.0, 13.0],
                "low": [9.0, 10.0, 11.0],
                "close": [10.5, 11.5, 12.5],
            }
        )
        with pytest.raises(ValueError, match="Open"):
            generate_kline_chart_data(df)

    def test_spots_count_matches_df_rows(self):
        df = _make_ohlcv_df(n=10)
        result = generate_kline_chart_data(df)
        assert len(result.spots) == 10

    def test_spot_properties_correct(self):
        df = _make_ohlcv_df(n=3)
        result = generate_kline_chart_data(df)
        spot = result.spots[0]
        assert spot.x == 0.0
        assert spot.open == 10.0
        assert spot.high == 10.5
        assert spot.low == 9.5
        assert spot.close == 10.2

    def test_spot_tooltip_contains_ohlc(self):
        df = _make_ohlcv_df(n=3)
        result = generate_kline_chart_data(df)
        tooltip = result.spots[0].tooltip
        assert isinstance(tooltip, str)
        assert "O:" in tooltip
        assert "H:" in tooltip
        assert "L:" in tooltip
        assert "C:" in tooltip

    def test_spot_tooltip_contains_volume(self):
        df = _make_ohlcv_df(n=3)
        result = generate_kline_chart_data(df)
        assert "Vol:" in str(result.spots[0].tooltip)

    def test_spot_tooltip_contains_ma5(self):
        df = _make_ohlcv_df(n=20)
        result = generate_kline_chart_data(df)
        # MA5 available from index 4 onwards
        assert "MA5:" in str(result.spots[5].tooltip)

    def test_spot_tooltip_contains_ma10(self):
        df = _make_ohlcv_df(n=20)
        result = generate_kline_chart_data(df)
        # MA10 available from index 9 onwards
        assert "MA10:" in str(result.spots[10].tooltip)

    def test_spot_tooltip_contains_ma20(self):
        df = _make_ohlcv_df(n=20)
        result = generate_kline_chart_data(df)
        # MA20 available from index 19 onwards
        assert "MA20:" in str(result.spots[19].tooltip)

    def test_spot_tooltip_no_ma_for_insufficient_data(self):
        df = _make_ohlcv_df(n=3)
        result = generate_kline_chart_data(df)
        tooltip = str(result.spots[0].tooltip)
        assert "MA5:" not in tooltip
        assert "MA10:" not in tooltip
        assert "MA20:" not in tooltip

    def test_volume_groups_count_matches_df_rows(self):
        df = _make_ohlcv_df(n=10)
        result = generate_kline_chart_data(df)
        assert len(result.volume_groups) == 10

    def test_volume_group_x_position(self):
        df = _make_ohlcv_df(n=5)
        result = generate_kline_chart_data(df)
        for i, group in enumerate(result.volume_groups):
            assert group.x == i

    def test_volume_rod_rise_color(self):
        """Rise (close >= open) should use AppColors.UP_RED."""
        df = _make_ohlcv_df(n=1)
        result = generate_kline_chart_data(df)
        # close (10.2) > open (10.0) → rise
        rod = result.volume_groups[0].rods[0]
        assert rod.color == AppColors.UP_RED

    def test_volume_rod_fall_color(self):
        """Fall (close < open) should use AppColors.DOWN_GREEN."""
        dates = pd.bdate_range("2024-01-02", periods=1)
        df = pd.DataFrame(
            {
                "trade_date": dates,
                "open": [10.5],
                "high": [11.0],
                "low": [9.0],
                "close": [10.0],
                "vol": [1000],
            }
        )
        result = generate_kline_chart_data(df)
        rod = result.volume_groups[0].rods[0]
        assert rod.color == AppColors.DOWN_GREEN

    def test_no_volume_column_empty_groups(self):
        df = _make_ohlcv_df()
        df = df.drop(columns=["vol"])
        result = generate_kline_chart_data(df)
        assert len(result.volume_groups) == 0
        assert result.max_volume == 0.0

    def test_all_zero_volume_treated_as_no_volume(self):
        """vol 列存在但全 0 → has_volume=False（Volume.sum()>0 判定）。"""
        df = _make_ohlcv_df()
        df["vol"] = 0
        result = generate_kline_chart_data(df)
        assert len(result.volume_groups) == 0
        assert result.max_volume == 0.0
        assert "Vol:" not in str(result.spots[0].tooltip)

    def test_date_labels_generated(self):
        df = _make_ohlcv_df(n=30)
        result = generate_kline_chart_data(df)
        assert len(result.date_labels) > 0
        assert result.date_labels[0].value == 0.0
        assert result.date_labels[-1].value == 29.0

    def test_x_axis_range(self):
        df = _make_ohlcv_df(n=10)
        result = generate_kline_chart_data(df)
        assert result.min_x == 0.0
        assert result.max_x == 9.0

    def test_y_axis_range_with_padding(self):
        df = _make_ohlcv_df(n=10)
        result = generate_kline_chart_data(df)
        # min_y should be below the minimum low (9.5)
        assert result.min_y < 9.5
        # max_y should be above the maximum high (11.4)
        assert result.max_y > 11.4

    def test_max_volume(self):
        df = _make_ohlcv_df(n=10)
        result = generate_kline_chart_data(df)
        # vol: 1000 + i*10, max at i=9: 1090
        assert result.max_volume == 1090.0

    def test_uppercase_column_names(self):
        """Uppercase column names (Open/High/Low/Close) should be handled."""
        dates = pd.bdate_range("2024-01-02", periods=3)
        df = pd.DataFrame(
            {
                "trade_date": dates,
                "Open": [10.0, 11.0, 12.0],
                "High": [10.5, 11.5, 12.5],
                "Low": [9.5, 10.5, 11.5],
                "Close": [10.2, 11.2, 12.2],
                "vol": [1000, 2000, 3000],
            }
        )
        result = generate_kline_chart_data(df)
        assert len(result.spots) == 3
        assert result.spots[0].open == 10.0

    def test_sorts_by_date(self):
        """Data should be sorted chronologically."""
        dates = pd.to_datetime(["2024-01-10", "2024-01-02", "2024-01-06"])
        df = pd.DataFrame(
            {
                "trade_date": dates,
                "open": [30.0, 10.0, 20.0],
                "high": [31.0, 11.0, 21.0],
                "low": [29.0, 9.0, 19.0],
                "close": [30.5, 10.5, 20.5],
                "vol": [3000, 1000, 2000],
            }
        )
        result = generate_kline_chart_data(df)
        # After sorting: 01-02 (open=10), 01-06 (open=20), 01-10 (open=30)
        assert result.spots[0].open == 10.0
        assert result.spots[1].open == 20.0
        assert result.spots[2].open == 30.0


class TestKlineChartDataAdjustment:
    """D5-01: adj_factor 有效时按窗口最新因子前复权；缺失/异常时显式标注未复权（R21）。"""

    def _make_df_with_adj(self, adj_factors):
        df = _make_ohlcv_df(n=len(adj_factors))
        df["adj_factor"] = adj_factors
        return df

    def test_qfq_applied_when_adj_factor_all_valid(self):
        """adj_factor 全部有限且 >0 → 以最新因子为基准缩放 OHLC 并标记 qfq。"""
        df = self._make_df_with_adj([1.0, 2.0, 4.0])
        result = generate_kline_chart_data(df)
        assert result.adjustment == "qfq"
        # 最新因子 4.0 → ratio = [0.25, 0.5, 1.0]
        assert result.spots[0].open == pytest.approx(10.0 * 0.25)
        assert result.spots[0].high == pytest.approx(10.5 * 0.25)
        assert result.spots[0].low == pytest.approx(9.5 * 0.25)
        assert result.spots[0].close == pytest.approx(10.2 * 0.25)
        # 最新交易日 ratio=1，保持原值
        assert result.spots[-1].close == pytest.approx(10.2 + 0.2)

    def test_qfq_removes_ex_dividend_gap(self):
        """除权日复权后收盘价连续，不出现虚假跳空。"""
        df = pd.DataFrame(
            {
                "trade_date": pd.bdate_range("2024-01-02", periods=2),
                "open": [10.0, 5.0],
                "high": [10.0, 5.0],
                "low": [10.0, 5.0],
                "close": [10.0, 5.0],
                "vol": [1000, 1000],
                "adj_factor": [1.0, 2.0],
            }
        )
        result = generate_kline_chart_data(df)
        assert result.adjustment == "qfq"
        assert result.spots[0].close == pytest.approx(result.spots[1].close)

    def test_qfq_ma_computed_on_adjusted_close(self):
        """MA 基于复权后收盘价计算。"""
        closes = [10.0 + i for i in range(5)]
        df = pd.DataFrame(
            {
                "trade_date": pd.bdate_range("2024-01-02", periods=5),
                "open": closes,
                "high": [c + 0.5 for c in closes],
                "low": [c - 0.5 for c in closes],
                "close": closes,
                "vol": [1000] * 5,
                "adj_factor": [1.0, 1.0, 2.0, 2.0, 2.0],
            }
        )
        result = generate_kline_chart_data(df)
        adjusted = [10.0 * 0.5, 11.0 * 0.5, 12.0, 13.0, 14.0]
        expected_ma5 = sum(adjusted) / 5
        tooltip = str(result.spots[-1].tooltip)
        assert f"MA5:{expected_ma5:.2f}" in tooltip

    def test_missing_adj_factor_marks_unadjusted(self):
        """无 adj_factor 列 → 原始价 + 显式未复权标记（不得冒充前复权）。"""
        df = _make_ohlcv_df(n=3)
        result = generate_kline_chart_data(df)
        assert result.adjustment == "none"
        assert result.spots[0].close == pytest.approx(df["close"].iloc[0])

    def test_partial_nan_adj_factor_marks_unadjusted(self):
        """部分 adj_factor 缺失 → 不缩放，显式未复权。"""
        df = self._make_df_with_adj([1.0, float("nan"), 4.0])
        result = generate_kline_chart_data(df)
        assert result.adjustment == "none"
        assert result.spots[0].close == pytest.approx(10.2)

    def test_zero_adj_factor_marks_unadjusted(self):
        """存在 0 因子 → 不缩放，显式未复权。"""
        df = self._make_df_with_adj([1.0, 0.0, 4.0])
        result = generate_kline_chart_data(df)
        assert result.adjustment == "none"
        assert result.spots[0].close == pytest.approx(10.2)

    def test_negative_adj_factor_marks_unadjusted(self):
        """存在负因子 → 不缩放，显式未复权。"""
        df = self._make_df_with_adj([1.0, -2.0, 4.0])
        result = generate_kline_chart_data(df)
        assert result.adjustment == "none"
        assert result.spots[0].close == pytest.approx(10.2)

    def test_non_finite_adj_factor_marks_unadjusted(self):
        """存在 inf 因子 → 不缩放，显式未复权。"""
        df = self._make_df_with_adj([1.0, float("inf"), 4.0])
        result = generate_kline_chart_data(df)
        assert result.adjustment == "none"
        assert result.spots[0].close == pytest.approx(10.2)

    def test_all_nan_adj_factor_marks_unadjusted(self):
        """adj_factor 全 NaN → 不缩放，显式未复权。"""
        df = self._make_df_with_adj([float("nan")] * 3)
        result = generate_kline_chart_data(df)
        assert result.adjustment == "none"
        assert result.spots[0].close == pytest.approx(10.2)


class TestKlineChartDataNanBoundary:
    """NaN 边界防护 (M-UI-03): OHLC/Volume 含 NaN 的行整行剔除, 不污染 spots 与轴范围。"""

    def test_partial_nan_ohlc_row_dropped(self):
        """单行 low 为 NaN → 该行剔除, spots 数量减少且轴范围不含 NaN。"""
        df = _make_ohlcv_df(n=5)
        df.loc[2, "low"] = float("nan")
        result = generate_kline_chart_data(df)
        assert len(result.spots) == 4
        assert not math.isnan(result.min_y)
        assert not math.isnan(result.max_y)

    def test_all_nan_ohlc_raises(self):
        """OHLC 全 NaN → 无可绘制行, 显式拒绝渲染 (与空表同口径)。"""
        df = _make_ohlcv_df(n=3)
        df["low"] = float("nan")
        with pytest.raises(ValueError, match="valid OHLC"):
            generate_kline_chart_data(df)

    def test_nan_volume_row_dropped_keeps_groups_aligned(self):
        """Volume NaN 的行整行剔除, spots 与 volume_groups 保持一一对应。"""
        df = _make_ohlcv_df(n=5)
        df.loc[1, "vol"] = float("nan")
        result = generate_kline_chart_data(df)
        assert len(result.spots) == 4
        assert len(result.volume_groups) == 4
        assert not math.isnan(result.max_volume)

    def test_flat_prices_y_range_still_positive(self):
        """单行一字板 (OHLC 全等) → Y 轴范围经 padding 撑开, 不退化为零范围。"""
        dates = pd.bdate_range("2024-01-02", periods=1)
        df = pd.DataFrame(
            {
                "trade_date": dates,
                "open": [10.0],
                "high": [10.0],
                "low": [10.0],
                "close": [10.0],
                "vol": [1000],
            }
        )
        result = generate_kline_chart_data(df)
        assert result.max_y > result.min_y
        assert not math.isnan(result.min_y)
        assert not math.isnan(result.max_y)
