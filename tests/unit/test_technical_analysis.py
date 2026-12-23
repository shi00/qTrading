"""
Tests for TechnicalAnalysis utility class.

验证技术指标计算的正确性，包括 MACD、KDJ、RSI、趋势分析、前复权等。
"""

# pyright: reportOptionalMemberAccess=false, reportOptionalSubscript=false
# 本文件含测试替身/mock/monkey-patch 模式，触发 Optional 成员访问（mock 返回 None）, Optional 下标访问。
# pyright 无法验证替身类与生产类型的兼容性，统一在此文件局部禁用相关告警，
# 测试行为由测试用例本身验证。

import datetime
import inspect
from typing import Any

import numpy as np
import pandas as pd
import pytest

from utils.technical_analysis import TechnicalAnalysis

pytestmark = pytest.mark.unit


def _make_df(rows, with_trade_date=True, with_adj=True):
    data = {
        "close": [r[0] for r in rows],
        "high": [r[1] for r in rows],
        "low": [r[2] for r in rows],
        "open": [r[3] for r in rows],
    }
    if with_adj:
        data["adj_factor"] = [r[4] for r in rows]
    if with_trade_date:
        data["trade_date"] = [r[5] for r in rows]
    return pd.DataFrame(data)


class TestGetQfqDf:
    def test_sorted_ascending(self):
        rows = [
            (10.0, 11.0, 9.0, 10.0, 1.0, datetime.date(2024, 1, 2)),
            (11.0, 12.0, 10.0, 10.5, 1.1, datetime.date(2024, 1, 3)),
            (12.0, 13.0, 11.0, 11.0, 1.2, datetime.date(2024, 1, 4)),
        ]
        df = _make_df(rows)
        result = TechnicalAnalysis._get_qfq_df(df)
        assert result is not None
        assert not result.empty

    def test_sorted_descending_latest_factor_used(self):
        rows = [
            (12.0, 13.0, 11.0, 11.0, 1.2, datetime.date(2024, 1, 4)),
            (11.0, 12.0, 10.0, 10.5, 1.1, datetime.date(2024, 1, 3)),
            (10.0, 11.0, 9.0, 10.0, 1.0, datetime.date(2024, 1, 2)),
        ]
        df = _make_df(rows)
        result = TechnicalAnalysis._get_qfq_df(df)
        assert result is not None
        latest_row = result.iloc[-1]
        assert latest_row["close"] == pytest.approx(12.0, rel=1e-6)

    def test_unsorted_uses_latest_date_factor(self):
        rows = [
            (12.0, 13.0, 11.0, 11.0, 1.2, datetime.date(2024, 1, 4)),
            (10.0, 11.0, 9.0, 10.0, 1.0, datetime.date(2024, 1, 2)),
            (11.0, 12.0, 10.0, 10.5, 1.1, datetime.date(2024, 1, 3)),
        ]
        df = _make_df(rows)
        result = TechnicalAnalysis._get_qfq_df(df)
        sorted_result = result.sort_values("trade_date")
        latest = sorted_result.iloc[-1]
        assert latest["close"] == pytest.approx(12.0, rel=1e-6)
        earliest = sorted_result.iloc[0]
        assert earliest["close"] == pytest.approx(10.0 * 1.0 / 1.2, rel=1e-4)

    def test_no_adj_factor(self):
        rows = [
            (10.0, 11.0, 9.0, 10.0, 1.0, datetime.date(2024, 1, 2)),
        ]
        df = _make_df(rows, with_adj=False)
        result = TechnicalAnalysis._get_qfq_df(df)
        assert isinstance(result, pd.DataFrame)
        pd.testing.assert_frame_equal(result, df)

    def test_empty_df(self):
        df = pd.DataFrame()
        result = TechnicalAnalysis._get_qfq_df(df)
        assert result is not None
        assert result.empty

    def test_none_df(self):
        result = TechnicalAnalysis._get_qfq_df(None)
        assert result is None

    def test_all_same_adj_factor(self):
        rows = [
            (10.0, 11.0, 9.0, 10.0, 1.0, datetime.date(2024, 1, 2)),
            (11.0, 12.0, 10.0, 10.5, 1.0, datetime.date(2024, 1, 3)),
        ]
        df = _make_df(rows)
        result = TechnicalAnalysis._get_qfq_df(df)
        assert result["close"].iloc[0] == pytest.approx(10.0, rel=1e-6)

    def test_zero_latest_factor(self):
        """UIR-X01-105：基准因子为 0（未知）→ 价格显式缺失，不再把未复权价当复权价。"""
        rows = [
            (10.0, 11.0, 9.0, 10.0, 1.0, datetime.date(2024, 1, 2)),
            (11.0, 12.0, 10.0, 10.5, 0.0, datetime.date(2024, 1, 3)),
        ]
        df = _make_df(rows)
        result = TechnicalAnalysis._get_qfq_df(df)
        assert isinstance(result, pd.DataFrame)
        assert result["close"].isna().all()

    def test_no_trade_date_column(self):
        rows = [
            (10.0, 11.0, 9.0, 10.0, 1.0, None),
            (11.0, 12.0, 10.0, 10.5, 1.1, None),
        ]
        df = _make_df(rows, with_trade_date=False)
        result = TechnicalAnalysis._get_qfq_df(df)
        assert result is not None
        assert not result.empty

    def test_qfq_normal(self):
        df = pd.DataFrame(
            [
                {
                    "trade_date": "20240101",
                    "close": 10.0,
                    "high": 10.5,
                    "low": 9.5,
                    "open": 10.0,
                    "adj_factor": 1.0,
                },
                {
                    "trade_date": "20240102",
                    "close": 11.0,
                    "high": 11.5,
                    "low": 10.5,
                    "open": 10.5,
                    "adj_factor": 1.0,
                },
                {
                    "trade_date": "20240103",
                    "close": 10.0,
                    "high": 10.5,
                    "low": 9.5,
                    "open": 10.5,
                    "adj_factor": 2.0,
                },
            ]
        )
        result = TechnicalAnalysis._get_qfq_df(df)
        assert result is not None
        assert len(result) == 3
        assert result["close"].iloc[-1] == pytest.approx(10.0, rel=1e-2)

    def test_qfq_null_adj_factor_leading_unknown_not_backfilled(self):
        """D05-12：前导 NULL 无历史因子可前向填充，显式置缺（NaN），不得用未来因子倒填。"""
        df = pd.DataFrame(
            [
                {
                    "trade_date": "20240101",
                    "close": 10.0,
                    "open": 10.0,
                    "high": 10.5,
                    "low": 9.5,
                    "adj_factor": None,
                },
                {
                    "trade_date": "20240102",
                    "close": 11.0,
                    "open": 11.0,
                    "high": 11.5,
                    "low": 10.5,
                    "adj_factor": 1.1,
                },
                {
                    "trade_date": "20240103",
                    "close": 12.0,
                    "open": 12.0,
                    "high": 12.5,
                    "low": 11.5,
                    "adj_factor": 1.2,
                },
            ]
        )
        result = TechnicalAnalysis._get_qfq_df(df)
        assert pd.isna(result["close"].iloc[0])
        assert result["close"].iloc[1] == pytest.approx(11.0 * 1.1 / 1.2, rel=1e-9)
        assert result["close"].iloc[2] == pytest.approx(12.0, rel=1e-9)

    def test_qfq_all_null_adj_factor(self):
        """UIR-X01-105 / R21：复权因子全空 = 未知，价格显式缺失，不得伪装成未复权价。"""
        df = pd.DataFrame(
            [
                {"trade_date": "20240101", "close": 10.0, "adj_factor": None},
                {"trade_date": "20240102", "close": 11.0, "adj_factor": None},
                {"trade_date": "20240103", "close": 12.0, "adj_factor": None},
            ]
        )
        result = TechnicalAnalysis._get_qfq_df(df)
        assert result["close"].isna().all()

    def test_qfq_unknown_factors_do_not_fabricate_identity(self):
        """未知因子不得按 identity 1.0 复权（价格原样），OHLC 全部显式置缺。"""
        df = pd.DataFrame(
            {
                "trade_date": ["20240101", "20240102"],
                "open": [10.0, 11.0],
                "high": [10.5, 11.5],
                "low": [9.5, 10.5],
                "close": [10.0, 11.0],
                "adj_factor": [None, None],
            }
        )
        result = TechnicalAnalysis._get_qfq_df(df)
        for col in ("open", "high", "low", "close"):
            assert result[col].isna().all(), f"{col} 应显式缺失而非原样（未复权价）"

    def test_qfq_adjusts_volume_consistently(self):
        df = pd.DataFrame(
            [
                {
                    "trade_date": "20240101",
                    "close": 10.0,
                    "open": 10.0,
                    "high": 10.5,
                    "low": 9.5,
                    "vol": 100.0,
                    "adj_factor": 1.0,
                },
                {
                    "trade_date": "20240102",
                    "close": 10.0,
                    "open": 10.0,
                    "high": 10.5,
                    "low": 9.5,
                    "vol": 100.0,
                    "adj_factor": 1.0,
                },
                {
                    "trade_date": "20240103",
                    "close": 10.0,
                    "open": 10.0,
                    "high": 10.5,
                    "low": 9.5,
                    "vol": 200.0,
                    "adj_factor": 2.0,
                },
            ]
        )
        result = TechnicalAnalysis._get_qfq_df(df)
        assert "vol" in result.columns

    def test_qfq_leading_gap_volume_is_nan_not_raw(self):
        """D04-06 / R21：前导 adj_factor 缺口行的量列与价格同口径置 NaN，不回退未复权原值。

        回归：修复前 ``safe_ratio`` 为 NaN 时量列回退未复权 ``vol``，同一标的出现
        「价格已复权、量仍是未复权」的混合口径，均量/量比被污染。
        """
        df = pd.DataFrame(
            {
                "trade_date": ["20240101", "20240102", "20240103"],
                "open": [10.0, 11.0, 12.0],
                "high": [10.5, 11.5, 12.5],
                "low": [9.5, 10.5, 11.5],
                "close": [10.0, 11.0, 12.0],
                "vol": [100.0, 200.0, 300.0],
                "adj_factor": [None, 1.1, 1.2],
            }
        )
        result = TechnicalAnalysis._get_qfq_df(df)
        assert pd.isna(result["close"].iloc[0])
        # 缺口行量列必须是缺失，不得回退原始的 100.0
        assert pd.isna(result["vol"].iloc[0])
        assert result["vol"].iloc[1] == pytest.approx(200.0 * 1.2 / 1.1, rel=1e-9)
        assert result["vol"].iloc[2] == pytest.approx(300.0, rel=1e-9)

    def test_qfq_identity_volume_keeps_raw_values(self):
        """identity 分支（因子全等）量列与未复权等价，语义务必保持不变。"""
        df = pd.DataFrame(
            {
                "trade_date": ["20240101", "20240102"],
                "open": [10.0, 10.5],
                "high": [10.5, 11.5],
                "low": [9.5, 10.5],
                "close": [10.0, 11.0],
                "vol": [100.0, 200.0],
                "adj_factor": [2.0, 2.0],
            }
        )
        result = TechnicalAnalysis._get_qfq_df(df)
        assert result["vol"].tolist() == [100.0, 200.0]
        assert result["close"].tolist() == [10.0, 11.0]


class TestMACD:
    @pytest.fixture(autouse=True)
    def setup(self):
        np.random.seed(42)
        n = 50
        self.df = pd.DataFrame(
            {
                "trade_date": pd.date_range("2024-01-01", periods=n),
                "close": 10 + np.cumsum(np.random.randn(n) * 0.5),
                "high": 10.5 + np.cumsum(np.random.randn(n) * 0.5),
                "low": 9.5 + np.cumsum(np.random.randn(n) * 0.5),
                "open": 10 + np.cumsum(np.random.randn(n) * 0.5),
            }
        )

    def test_macd_calculation(self):
        status, macd_val, hist_val = TechnicalAnalysis.get_macd(self.df)
        assert status in [
            "GOLDEN_CROSS",
            "DEATH_CROSS",
            "BULLISH",
            "BEARISH",
            "NEUTRAL",
        ]
        assert isinstance(macd_val, (int, float))
        assert isinstance(hist_val, (int, float))

    def test_macd_golden_cross(self):
        # D3-13: 35 根起前值可用（34 根仅数值、交叉信号 UNKNOWN）
        df = pd.DataFrame({"close": [10.0] * 20 + [10.0 + i * 0.5 for i in range(1, 16)]})
        status, _, _ = TechnicalAnalysis.get_macd(df)
        assert status in ["GOLDEN_CROSS", "BULLISH"]

    def test_macd_death_cross(self):
        df = pd.DataFrame({"close": [20.0] * 20 + [20.0 - i * 0.5 for i in range(1, 16)]})
        status, _, _ = TechnicalAnalysis.get_macd(df)
        assert status in ["DEATH_CROSS", "BEARISH"]

    def test_macd_insufficient_data(self):
        """D3-13: 预热期数值未知 → None（不再用 0 伪装业务合法值，R21）。"""
        df = pd.DataFrame({"close": [10.0, 11.0, 12.0]})
        status, macd_val, hist_val = TechnicalAnalysis.get_macd(df)
        assert status == "UNKNOWN"
        assert macd_val is None
        assert hist_val is None

    def test_macd_none_input(self):
        status, macd_val, hist_val = TechnicalAnalysis.get_macd(None)
        assert status == "UNKNOWN"
        assert macd_val is None
        assert hist_val is None

    def test_macd_below_min_bars_returns_none(self):
        """D3-13: 33 根 < slow+sign-1=34 → 全 None（含原 28..33 的 None 与 <28 的 0）。"""
        df = pd.DataFrame({"close": np.arange(33, dtype=float) + 10.0})
        assert TechnicalAnalysis.get_macd(df) == ("UNKNOWN", None, None)

    def test_macd_exact_min_bars_values_but_unknown_signal(self):
        """D3-13: 恰好 34 根 curr 有效、前值未知 → 数值可返回但交叉信号必须 UNKNOWN。"""
        df = pd.DataFrame({"close": np.arange(34, dtype=float) + 10.0})
        status, dif_val, macd_val = TechnicalAnalysis.get_macd(df)
        assert status == "UNKNOWN"
        assert isinstance(dif_val, float)
        assert isinstance(macd_val, float)

    def test_macd_above_min_bars_has_signal(self):
        """D3-13: 35 根起前值可用，恢复金叉/死叉/趋势判定。"""
        df = pd.DataFrame({"close": np.arange(36, dtype=float) + 10.0})
        status, _, _ = TechnicalAnalysis.get_macd(df)
        assert status in {"GOLDEN_CROSS", "BULLISH"}

    def test_macd_unknown_adj_factor_returns_unknown(self):
        """UIR-X01-105：复权因子未知 → 指标显式 UNKNOWN，不用未复权价算出「看似正常」的 MACD。"""
        n = 40
        df = pd.DataFrame(
            {
                "trade_date": pd.date_range("2024-01-01", periods=n),
                "close": [10.0 + i * 0.2 for i in range(n)],
                "high": [10.5 + i * 0.2 for i in range(n)],
                "low": [9.5 + i * 0.2 for i in range(n)],
                "open": [10.0 + i * 0.2 for i in range(n)],
                "adj_factor": [None] * n,
            }
        )
        status, dif_val, macd_val = TechnicalAnalysis.get_macd(df)
        assert status == "UNKNOWN"
        assert dif_val is None
        assert macd_val is None


class TestKDJ:
    @pytest.fixture(autouse=True)
    def setup(self):
        np.random.seed(42)
        n = 30
        self.df = pd.DataFrame(
            {
                "trade_date": pd.date_range("2024-01-01", periods=n),
                "close": 10 + np.cumsum(np.random.randn(n) * 0.3),
                "high": 10.5 + np.cumsum(np.random.randn(n) * 0.3),
                "low": 9.5 + np.cumsum(np.random.randn(n) * 0.3),
                "open": 10 + np.cumsum(np.random.randn(n) * 0.3),
            }
        )

    def test_kdj_calculation(self):
        status, k, d, j = TechnicalAnalysis.get_kdj(self.df)
        assert status in ["OVERBOUGHT", "OVERSOLD", "NEUTRAL"]
        assert isinstance(k, (int, float))
        assert isinstance(d, (int, float))
        assert isinstance(j, (int, float))

    def test_kdj_overbought(self):
        df = pd.DataFrame(
            {
                "high": [10.0 + i * 0.5 for i in range(15)],
                "low": [9.5 + i * 0.5 for i in range(15)],
                "close": [10.0 + i * 0.5 for i in range(15)],
            }
        )
        status, k, d, j = TechnicalAnalysis.get_kdj(df)
        assert k is not None and k > 80
        assert status == "OVERBOUGHT"

    def test_kdj_oversold(self):
        df = pd.DataFrame(
            {
                "high": [20.0 - i * 0.5 for i in range(15)],
                "low": [19.5 - i * 0.5 for i in range(15)],
                "close": [20.0 - i * 0.5 for i in range(15)],
            }
        )
        status, k, d, j = TechnicalAnalysis.get_kdj(df)
        assert k is not None and k < 20
        assert status == "OVERSOLD"

    def test_kdj_insufficient_data(self):
        df = pd.DataFrame({"high": [10.5], "low": [9.5], "close": [10.0]})
        status, k, d, j = TechnicalAnalysis.get_kdj(df)
        assert status == "UNKNOWN"
        assert k == 0
        assert d == 0
        assert j == 0

    def test_kdj_none_input(self):
        status, k, d, j = TechnicalAnalysis.get_kdj(None)
        assert status == "UNKNOWN"
        assert k == 0

    def test_kdj_last_window_missing_price_returns_none(self):
        """末窗含缺失价 → 末值为真实未知，接口返回 None（R21）。

        机制：pandas NaN 经 ``pl.from_pandas``（默认 ``nan_to_null=True``）变为
        null，``rolling_min/max(min_samples=n)`` 按**非 null 计数**，故末窗有效价
        < n 时窗口统计为 null → RSV 为 null → 末值为 null，接口显式返回 ``None``，
        不填充 ``0``/``50`` 等业务上合法的值。

        本用例为**防御性（合成）用例**：``high``/``low`` 在 schema 上无 NOT NULL
        约束、取数路径无显式 OHLC 非空过滤（机制可达），但真实数据中是否出现
        末窗缺失未经验证，故不宣称其为生产常见输入。
        """
        n, rows = 9, 20
        df = pd.DataFrame(
            {
                "high": [10.0 + i * 0.1 for i in range(rows)],
                "low": [9.0 + i * 0.1 for i in range(rows)],
                "close": [9.5 + i * 0.1 for i in range(rows)],
            }
        )
        df.loc[rows - 1, "high"] = np.nan

        status, k, d, j = TechnicalAnalysis.get_kdj(df, n=n)
        assert status == "UNKNOWN"
        assert k is None
        assert d is None
        assert j is None


class TestRSIPandas:
    def test_rsi_series_calculation(self):
        close = pd.Series([10.0 + i * 0.3 for i in range(30)])
        rsi = TechnicalAnalysis.calculate_rsi_pandas(close, period=14)
        assert len(rsi) == len(close)
        # 移除 fillna(50) 掩盖后，EMA 预热期（不足 period 个观测）产生 NaN 属正确语义，
        # 值域断言仅针对有效值段。
        valid = rsi.dropna()
        assert (valid >= 0).all()
        assert (valid <= 100).all()

    def test_rsi_direction_is_correct(self):
        """RSI 方向性断言：单调上涨必须接近 100，单调下跌必须接近 0。

        回归防护：修复前（loss = (-delta).clip(upper=0) 的语义反转 + fillna(50)/clip 掩盖）
        该测试对单调上涨返回 0.0、对单调下跌返回 50.0，均会失败。
        """
        up = pd.Series(np.arange(100.0, 130.0))
        down = pd.Series(np.arange(130.0, 100.0, -1.0))
        assert TechnicalAnalysis.calculate_rsi_pandas(up, 14).iloc[-1] == pytest.approx(100.0)
        assert TechnicalAnalysis.calculate_rsi_pandas(down, 14).iloc[-1] == pytest.approx(0.0)

    def test_rsi_pandas_matches_polars(self):
        """跨实现一致性（D3-2 防漂移门禁）。

        get_rsi_expr 与薄委托入口 calculate_rsi_pandas 对同一输入必须给出
        相同的末值（D7 已删除独立的 pandas 末值实现 get_rsi）。
        D3-1 的漂移正是由于多份独立分解实现无法同步演进，
        本测试确保未来任何一份再被改动时立即被捕获。
        """
        import polars as pl

        np.random.seed(42)
        close = pd.Series(100.0 + np.cumsum(np.random.randn(60)))
        period = 14
        df = pd.DataFrame({"close": close})

        polars_last = (
            pl.from_pandas(df)
            .lazy()
            .with_columns(TechnicalAnalysis.get_rsi_expr("close", period=period, alias="rsi"))
            .collect()["rsi"]
            .to_list()[-1]
        )
        pandas_series = TechnicalAnalysis.calculate_rsi_pandas(close, period=period).iloc[-1]

        assert polars_last == pytest.approx(pandas_series, rel=1e-6)

    def test_rsi_series_insufficient_data(self):
        close = pd.Series([10.0, 11.0])
        rsi = TechnicalAnalysis.calculate_rsi_pandas(close, period=14)
        assert rsi.empty

    def test_rsi_series_none_input(self):
        rsi = TechnicalAnalysis.calculate_rsi_pandas(None, period=14)  # type: ignore[arg-type]
        assert rsi.empty


class TestRSIPeriodMustBeExplicit:
    """MINOR-02 契约：同名 RSI 只有一个周期口径，三个入口均不得持隐式默认周期。

    检视 09-24 §3.2：`get_rsi_expr` 曾隐式 period=6，而薄委托入口
    `calculate_rsi_pandas` 与其上层 `analyze_rsi_oversold_features` 曾隐式 period=14
    ——同一 RSI 语义的两个入口不显式传参时，同名 "RSI" 会得到两个不同周期的结果。

    以行为断言为主：缺 period 必须在调用期直接 TypeError（`match="period"` 锁定失败
    原因即「缺 period 参数」，而非实现内部自抛的其它 TypeError）——默认值回潮（含改为
    period=None 后内部兜底）必然使该用例失败；对「period=None 且无兜底」这类实现，
    行为断言可能先被内部运算的 TypeError 命中，此时由结构断言兜住，故两者互补：
    结构断言锁定「无默认值」契约本体，行为断言锁定「缺参必须报错」的可观测后果。
    """

    def test_missing_period_raises_type_error(self):
        close = pd.Series([10.0 + i * 0.3 for i in range(30)])
        # 缺 period 的调用形态：以 dict 承载 kwargs，避免 pyright 编译期拦截
        # （本用例正是要在运行期验证「缺参必须报错」，编译期拦截会看不到断言结果）。
        only_close: dict[str, Any] = {"close": close}
        only_col_name: dict[str, Any] = {"col_name": "close"}

        with pytest.raises(TypeError, match="period"):
            TechnicalAnalysis.calculate_rsi_pandas(**only_close)

        with pytest.raises(TypeError, match="period"):
            TechnicalAnalysis.analyze_rsi_oversold_features(**only_close)

        with pytest.raises(TypeError, match="period"):
            TechnicalAnalysis.get_rsi_expr(**only_col_name)

    def test_period_has_no_default(self):
        entries = (
            TechnicalAnalysis.get_rsi_expr,
            TechnicalAnalysis.calculate_rsi_pandas,
            TechnicalAnalysis.analyze_rsi_oversold_features,
        )
        for entry in entries:
            params = inspect.signature(entry).parameters
            assert params["period"].default is inspect.Parameter.empty, entry.__name__

        # 语法联动：无默认参数不能排在有默认参数之后，故去 period 默认值时
        # get_rsi_expr 的 col_name 必须一并去默认值。
        col_name_param = inspect.signature(TechnicalAnalysis.get_rsi_expr).parameters["col_name"]
        assert col_name_param.default is inspect.Parameter.empty


class TestStrongNumericAssertionsD38:
    """D3-8: 指标函数"已知输入 → 精确期望值"强数值断言。

    仅值域断言是零测试（错误输出被 clip/填充压进合法域也无法捕获），
    本类对核心指标建立单调方向边界 + 固定序列参考值断言，用于捕获
    D3-1 这类"算错但不出域"的计算缺陷。
    """

    @staticmethod
    def _real_ohlc(n: int = 40) -> pd.DataFrame:
        # 确定性序列（不含 adj_factor，走非 QFQ 分支），便于复算。
        close = 100.0 + np.arange(n) * 2.0 + np.sin(np.arange(n)) * 5.0
        return pd.DataFrame({"close": close, "high": close + 3.0, "low": close - 3.0})

    # ---------- RSI ----------
    def test_rsi_boundaries_known_input(self):
        """单调上涨→100、单调下跌→0（固定精确期望）；全平盘→缺失（非中性 50）。

        R21（检视 09-24 §3.5）：无涨无跌时 rs = 0/0，RSI 业务上无定义，必须以
        缺失表示，不得填 50 等业务上合法的中性值。D7 已删独立 pandas 末值实现
        get_rsi：上涨/下跌边界由 test_rsi_direction_is_correct 覆盖
        （calculate_rsi_pandas）。
        """
        up = pd.Series(np.arange(100.0, 130.0))
        down = pd.Series(np.arange(130.0, 100.0, -1.0))
        flat = pd.Series(np.full(30, 100.0))
        assert TechnicalAnalysis.calculate_rsi_pandas(up, 14).iloc[-1] == pytest.approx(100.0)
        assert TechnicalAnalysis.calculate_rsi_pandas(down, 14).iloc[-1] == pytest.approx(0.0)
        flat_rsi = TechnicalAnalysis.calculate_rsi_pandas(flat, 14)
        assert flat_rsi.isna().all()
        assert not bool((flat_rsi == 50.0).any())

    def test_rsi_real_series_exact_value(self):
        """固定序列 → 精确 RSI 末值（D3-1 回归 + D3-8 强断言）。"""
        close = self._real_ohlc()["close"]
        assert TechnicalAnalysis.calculate_rsi_pandas(close, 14).iloc[-1] == pytest.approx(85.108693, abs=1e-4)

    # ---------- MACD ----------
    def test_macd_real_series_exact_value(self):
        """固定序列 → 精确 macd/dif 与 ×2 macd 柱及状态。

        D1+D2+D3 收敛后 get_macd 委托 Polars 正本，第三返回值为 ×2 macd 柱
        （B2 收敛方向），故 hist 期望值从 0.793880 变为 1.495123。
        """
        df = self._real_ohlc()
        status, macd, hist = TechnicalAnalysis.get_macd(df)
        assert status == "BULLISH"
        assert macd == pytest.approx(12.959179, abs=1e-4)
        assert hist == pytest.approx(1.495123, abs=1e-4)

    def test_macd_direction_exact_hist(self):
        """单调上涨/下跌 → ×2 macd 柱精确为 ±0.485680，状态 BULLISH/BEARISH。"""
        # get_macd 仅使用 close，high/low 仅供 get_kdj 使用，此处保持一致以避免混淆。
        up = pd.DataFrame({"close": np.arange(100.0, 140.0)})
        status, _, hist = TechnicalAnalysis.get_macd(up)
        assert status == "BULLISH" and hist == pytest.approx(0.485680, abs=1e-4)
        down = pd.DataFrame({"close": np.arange(140.0, 100.0, -1.0)})
        status2, _, hist2 = TechnicalAnalysis.get_macd(down)
        assert status2 == "BEARISH" and hist2 == pytest.approx(-0.485680, abs=1e-4)

    # ---------- KDJ ----------
    def test_kdj_real_series_exact_value(self):
        """固定序列 → 精确 k/d/j 与状态。

        pin 随预热期语义修正更新（``get_kdj_expr`` 的 ``min_samples`` 由 1 改为 n，
        头部不再以不完整窗口播种）。
        """
        df = self._real_ohlc()
        status, k, d, j = TechnicalAnalysis.get_kdj(df)
        assert status == "OVERBOUGHT"
        assert k == pytest.approx(85.203647, abs=1e-3)
        assert d == pytest.approx(82.564731, abs=1e-3)
        assert j == pytest.approx(90.481479, abs=1e-3)


class TestRSIOversoldFeatures:
    def test_consecutive_oversold_days(self):
        close = pd.Series([20.0 - i * 0.5 for i in range(30)])
        result = TechnicalAnalysis.analyze_rsi_oversold_features(close, period=14)
        assert "consecutive_oversold_days" in result
        assert "days_since_healthy" in result
        assert "stagnation_detected" in result
        assert "feature_text" in result
        assert isinstance(result["consecutive_oversold_days"], int)

    def test_days_since_healthy(self):
        close = pd.Series([10.0] * 10 + [10.0 - i * 0.3 for i in range(20)])
        result = TechnicalAnalysis.analyze_rsi_oversold_features(close, period=14)
        assert "days_since_healthy" in result

    def test_stagnation_detection(self):
        close = pd.Series([10.0] * 10 + [10.0 - i * 0.1 for i in range(20)])
        result = TechnicalAnalysis.analyze_rsi_oversold_features(close, period=14)
        assert "stagnation_detected" in result
        assert result["stagnation_detected"] in [True, False]

    def test_insufficient_data(self):
        close = pd.Series([10.0, 11.0, 12.0])
        result = TechnicalAnalysis.analyze_rsi_oversold_features(close, period=14)
        assert result["consecutive_oversold_days"] == 0
        assert result["days_since_healthy"] is None
        assert "暂不解读超卖形态" in result["feature_text"]

    def test_days_since_healthy_is_capped_by_recent_window(self):
        close = pd.Series([10.0 + i * 0.2 for i in range(80)] + [26.0 - i * 0.25 for i in range(80)])
        result = TechnicalAnalysis.analyze_rsi_oversold_features(close, period=14)
        assert result["days_since_healthy"] is None
        assert "近60日内未回到多头状态" in result["feature_text"]


class TestRSIOversoldRecencyWindowD306:
    """D3-06：完整序列算 RSI 后取最近 60 有效窗、阈值可配置、预热 NaN 不计入。"""

    def test_rsi_computed_on_full_series_then_last_60_window(self):
        # 长序列（200）→ 观察窗截断为最近 60 个有效非空点
        close = pd.Series([100.0 + i * 0.1 for i in range(200)])
        result = TechnicalAnalysis.analyze_rsi_oversold_features(close, period=14)
        assert result["feature_text"].startswith("近60日观察")

    def test_threshold_parameter_controls_oversold_count(self):
        # 缓慢下跌序列：阈值放宽到 40 时连续超卖天数不少于阈值 30
        close = pd.Series([100.0 - i * 0.15 for i in range(120)])
        strict = TechnicalAnalysis.analyze_rsi_oversold_features(close, period=14, threshold=30.0)
        loose = TechnicalAnalysis.analyze_rsi_oversold_features(close, period=14, threshold=40.0)
        assert loose["consecutive_oversold_days"] >= strict["consecutive_oversold_days"]
        assert "(<40)" in loose["feature_text"]

    def test_insufficient_valid_rsi_returns_placeholder(self):
        # 30 根、period=14 → 有效非空 RSI < 20，按数据不足占位
        close = pd.Series([20.0 - i * 0.5 for i in range(30)])
        result = TechnicalAnalysis.analyze_rsi_oversold_features(close, period=14)
        assert "暂不解读超卖形态" in result["feature_text"]


class TestPolarsExpressions:
    def test_rsi_expr(self):
        import polars as pl

        df = pd.DataFrame(
            {
                "ts_code": ["000001.SZ"] * 30,
                "close": [10.0 + i * 0.3 for i in range(30)],
            }
        )
        lf = pl.from_pandas(df).lazy()
        result = lf.with_columns(TechnicalAnalysis.get_rsi_expr("close", period=6, alias="rsi")).collect()
        assert "rsi" in result.columns
        rsi_values = result["rsi"].to_list()
        assert all(0 <= v <= 100 for v in rsi_values if not pd.isna(v))

    def test_rsi_expr_flat_is_missing_not_neutral(self):
        """R21 回归（检视 09-24 §3.5）: 全平盘 → RSI 缺失，不填中性 50。

        阈值取 60（> 50）构造「填中性 50 会被当作超跌放行」的场景：修复前
        fill_nan(50.0) 使全平盘标的以 RSI = 50 通过 `< 60` 被误选；修复后 RSI
        为 null，经显式 is_not_null() 过滤被排除（与 oversold_strategy
        _compute_rsi_filter 的下游语义一致）——既不算超跌也不算中性。
        """
        import polars as pl

        flat = pd.DataFrame({"ts_code": ["000001.SZ"] * 30, "close": [10.0] * 30})
        result = (
            pl.from_pandas(flat)
            .lazy()
            .with_columns(TechnicalAnalysis.get_rsi_expr("close", period=6, alias="rsi").over("ts_code"))
            .collect()
        )
        # 预热期（前 6 根 null）与全平盘段（rs = 0/0）全部为缺失，且无一处被填为 50
        assert result["rsi"].is_null().all()
        assert result["rsi"].to_list().count(50.0) == 0
        # 下游显式缺失语义：无法计算 RSI 的标的不进入候选（即便阈值 60 > 50）
        picked = result.filter(pl.col("rsi").is_not_null() & (pl.col("rsi") < 60.0))
        assert picked.height == 0

    def test_macd_expr(self):
        import polars as pl

        df = pd.DataFrame(
            {
                "ts_code": ["000001.SZ"] * 50,
                "close": [10.0 + i * 0.2 for i in range(50)],
            }
        )
        lf = pl.from_pandas(df).lazy()
        result = lf.with_columns(TechnicalAnalysis.get_macd_expr("close")).collect()
        assert "macd_struct" in result.columns

    def test_kdj_expr(self):
        import polars as pl

        df = pd.DataFrame(
            {
                "ts_code": ["000001.SZ"] * 20,
                "high": [10.5 + i * 0.2 for i in range(20)],
                "low": [9.5 + i * 0.2 for i in range(20)],
                "close": [10.0 + i * 0.2 for i in range(20)],
            }
        )
        lf = pl.from_pandas(df).lazy()
        result = lf.with_columns(TechnicalAnalysis.get_kdj_expr()).collect()
        assert "kdj_struct" in result.columns


class TestNonAscendingInputOrderInvariance:
    """D04-05：`_get_qfq_df` 的「无 adj_factor 列」「identity」分支也必须返回
    按 ``trade_date`` 升序的帧。

    回归背景：排序曾被放在 ``adj_factor`` 判断之后，上述分支返回未排序原帧；
    而 ``get_macd`` / ``get_kdj`` 直接取末值，降序/乱序入参（如 Tushare 原始
    降序帧、新调用方）会使指标倒序失真。本类以升序帧为基准，断言降序与乱序
    入参得到完全一致的指标返回值。
    """

    @staticmethod
    def _ascending_frame(with_adj_factor: bool) -> pd.DataFrame:
        n = 40  # >= get_macd 的 min_bars=34 且 >= get_kdj 的 n=9
        idx = np.arange(n, dtype=float)
        close = 10.0 + 0.3 * idx + 1.5 * np.sin(idx / 3.0)
        data = {
            "trade_date": pd.date_range("2024-01-01", periods=n),
            "open": close,
            "high": close + 0.5,
            "low": close - 0.5,
            "close": close,
        }
        if with_adj_factor:
            data["adj_factor"] = np.ones(n)  # 整段恒定 → identity 分支
        return pd.DataFrame(data)

    @pytest.mark.parametrize(
        "with_adj_factor",
        [True, False],
        ids=["identity_adj_factor", "no_adj_factor_column"],
    )
    def test_macd_kdj_invariant_to_input_order(self, with_adj_factor):
        ascending = self._ascending_frame(with_adj_factor)
        descending = ascending.iloc[::-1].reset_index(drop=True)
        shuffled = ascending.sample(frac=1.0, random_state=7).reset_index(drop=True)

        expected_macd = TechnicalAnalysis.get_macd(ascending)
        expected_kdj = TechnicalAnalysis.get_kdj(ascending)
        # 基准必须为真实数值（非 UNKNOWN 哨兵），否则顺序不变性断言无意义
        assert expected_macd[0] != "UNKNOWN"
        assert expected_macd[1] is not None

        for frame in (descending, shuffled):
            assert TechnicalAnalysis.get_macd(frame) == expected_macd
            assert TechnicalAnalysis.get_kdj(frame) == expected_kdj
