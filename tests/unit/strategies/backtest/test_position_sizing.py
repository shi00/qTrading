"""仓位分配器测试

TDD RED 阶段：先编写失败的测试，再实现功能。
"""

import math
from datetime import date
from typing import Literal

import polars as pl

from strategies.backtest.config import BacktestConfig
from strategies.backtest.position_sizer import PARTIAL_MARKET_CAP_FALLBACK_REASON
import pytest


pytestmark = pytest.mark.unit


class TestPositionSizerFactory:
    """测试仓位分配器工厂函数"""

    def test_get_equal_weight_sizer(self):
        """测试获取等权重分配器"""
        from strategies.backtest.position_sizer import get_sizer, EqualWeightSizer

        sizer = get_sizer("equal_weight")
        assert isinstance(sizer, EqualWeightSizer)

    def test_get_market_cap_weight_sizer(self):
        """测试获取市值加权分配器"""
        from strategies.backtest.position_sizer import get_sizer, MarketCapWeightSizer

        sizer = get_sizer("market_cap_weight")
        assert isinstance(sizer, MarketCapWeightSizer)

    def test_get_rank_weighted_sizer(self):
        """测试获取按信号排名加权分配器"""
        from strategies.backtest.position_sizer import get_sizer, RankWeightedSizer

        sizer = get_sizer("rank_weighted")
        assert isinstance(sizer, RankWeightedSizer)

    def test_get_unknown_sizer_fallback(self):
        """测试未知类型回退到等权重"""
        from strategies.backtest.position_sizer import get_sizer, EqualWeightSizer

        sizer = get_sizer("unknown_type")
        assert isinstance(sizer, EqualWeightSizer)


class TestEqualWeightSizer:
    """测试等权重分配器"""

    def test_equal_weight_distribution(self):
        """测试等权重分配：每只股票权重相等"""
        from strategies.backtest.position_sizer import EqualWeightSizer

        signals = pl.DataFrame(
            {
                "ts_code": ["000001.SZ", "000002.SZ", "000003.SZ"],
                "signal_rank": [3, 2, 1],
            }
        )
        quotes = pl.DataFrame(
            {
                "ts_code": ["000001.SZ", "000002.SZ", "000003.SZ"],
                "total_mv": [100, 200, 300],
            }
        )
        config = BacktestConfig(
            start_date=date(2024, 1, 1),
            end_date=date(2024, 1, 31),
            max_position_count=10,
        )

        sizer = EqualWeightSizer()
        result = sizer.compute_weights(signals, quotes, config)

        assert len(result) == 3
        assert "ts_code" in result.columns
        assert "weight" in result.columns
        weights = result["weight"].to_list()
        assert all(abs(w - 1 / 3) < 1e-6 for w in weights), f"Expected equal weights, got {weights}"

    def test_equal_weight_single_stock(self):
        """测试单只股票权重为 1.0"""
        from strategies.backtest.position_sizer import EqualWeightSizer

        signals = pl.DataFrame(
            {
                "ts_code": ["000001.SZ"],
                "signal_rank": [1],
            }
        )
        quotes = pl.DataFrame(
            {
                "ts_code": ["000001.SZ"],
                "total_mv": [100],
            }
        )
        config = BacktestConfig(
            start_date=date(2024, 1, 1),
            end_date=date(2024, 1, 31),
        )

        sizer = EqualWeightSizer()
        result = sizer.compute_weights(signals, quotes, config)

        assert len(result) == 1
        assert abs(result["weight"][0] - 1.0) < 1e-6

    def test_equal_weight_empty_signals_returns_zero_weight(self):
        """测试空信号 DataFrame 返回权重为 0"""
        from strategies.backtest.position_sizer import EqualWeightSizer

        signals = pl.DataFrame(
            {
                "ts_code": [],
            }
        )
        quotes = pl.DataFrame(
            {
                "ts_code": ["000001.SZ"],
                "total_mv": [100],
            }
        )
        config = BacktestConfig(
            start_date=date(2024, 1, 1),
            end_date=date(2024, 1, 31),
        )

        sizer = EqualWeightSizer()
        result = sizer.compute_weights(signals, quotes, config)

        assert len(result) == 0
        assert "weight" in result.columns

    def test_equal_weight_without_signal_rank(self):
        """测试无 signal_rank 列时只返回 ts_code 和 weight"""
        from strategies.backtest.position_sizer import EqualWeightSizer

        signals = pl.DataFrame(
            {
                "ts_code": ["000001.SZ", "000002.SZ"],
            }
        )
        quotes = pl.DataFrame(
            {
                "ts_code": ["000001.SZ", "000002.SZ"],
            }
        )
        config = BacktestConfig(
            start_date=date(2024, 1, 1),
            end_date=date(2024, 1, 31),
        )

        sizer = EqualWeightSizer()
        result = sizer.compute_weights(signals, quotes, config)

        assert len(result) == 2
        assert "ts_code" in result.columns
        assert "weight" in result.columns
        assert "signal_rank" not in result.columns


class TestMarketCapWeightSizer:
    """测试市值加权分配器"""

    def test_market_cap_weight_distribution(self):
        """D4-07/R24：权重与**信号日**总市值成正比（不使用执行日行情市值）。"""
        from strategies.backtest.position_sizer import MarketCapWeightSizer

        signals = pl.DataFrame(
            {
                "ts_code": ["000001.SZ", "000002.SZ", "000003.SZ"],
                "signal_rank": [3, 2, 1],
                "total_mv": [100.0, 200.0, 300.0],
            }
        )
        # 执行日行情不含 total_mv：市值必须完全来自信号日快照
        quotes = pl.DataFrame(
            {
                "ts_code": ["000001.SZ", "000002.SZ", "000003.SZ"],
            }
        )
        config = BacktestConfig(
            start_date=date(2024, 1, 1),
            end_date=date(2024, 1, 31),
        )

        sizer = MarketCapWeightSizer()
        result = sizer.compute_weights(signals, quotes, config)

        total_mv = 100 + 200 + 300
        w1 = float(result.filter(pl.col("ts_code") == "000001.SZ").select("weight").item())
        w2 = float(result.filter(pl.col("ts_code") == "000002.SZ").select("weight").item())
        w3 = float(result.filter(pl.col("ts_code") == "000003.SZ").select("weight").item())
        assert abs(w1 - 100 / total_mv) < 1e-6
        assert abs(w2 - 200 / total_mv) < 1e-6
        assert abs(w3 - 300 / total_mv) < 1e-6
        # 市值加权成功：不得标记降级
        assert sizer.degraded_reason is None

    def test_market_cap_weight_sum_to_one(self):
        """测试权重总和为 1"""
        from strategies.backtest.position_sizer import MarketCapWeightSizer

        signals = pl.DataFrame(
            {
                "ts_code": ["000001.SZ", "000002.SZ", "000003.SZ", "000004.SZ"],
                "signal_rank": [4, 3, 2, 1],
                "total_mv": [500.0, 300.0, 150.0, 50.0],
            }
        )
        quotes = pl.DataFrame(
            {
                "ts_code": ["000001.SZ", "000002.SZ", "000003.SZ", "000004.SZ"],
            }
        )
        config = BacktestConfig(
            start_date=date(2024, 1, 1),
            end_date=date(2024, 1, 31),
        )

        sizer = MarketCapWeightSizer()
        result = sizer.compute_weights(signals, quotes, config)

        weight_sum = float(result["weight"].sum())
        assert abs(weight_sum - 1.0) < 1e-6

    def test_market_cap_zero_fallback(self):
        """测试总市值为零时回退到等权重，并记录降级原因（R21）"""
        from strategies.backtest.position_sizer import MarketCapWeightSizer

        signals = pl.DataFrame(
            {
                "ts_code": ["000001.SZ", "000002.SZ"],
                "signal_rank": [2, 1],
                "total_mv": [0.0, 0.0],
            }
        )
        quotes = pl.DataFrame(
            {
                "ts_code": ["000001.SZ", "000002.SZ"],
            }
        )
        config = BacktestConfig(
            start_date=date(2024, 1, 1),
            end_date=date(2024, 1, 31),
        )

        sizer = MarketCapWeightSizer()
        result = sizer.compute_weights(signals, quotes, config)

        weights = result["weight"].to_list()
        assert all(abs(w - 0.5) < 1e-6 for w in weights)
        assert sizer.degraded_reason == "no_valid_signal_date_total_mv"

    def test_market_cap_missing_column_fallback(self):
        """测试缺失 total_mv 列时回退到等权重，并记录降级原因（R21）"""
        from strategies.backtest.position_sizer import MarketCapWeightSizer

        signals = pl.DataFrame(
            {
                "ts_code": ["000001.SZ", "000002.SZ"],
                "signal_rank": [2, 1],
            }
        )
        quotes = pl.DataFrame(
            {
                "ts_code": ["000001.SZ", "000002.SZ"],
            }
        )
        config = BacktestConfig(
            start_date=date(2024, 1, 1),
            end_date=date(2024, 1, 31),
        )

        sizer = MarketCapWeightSizer()
        result = sizer.compute_weights(signals, quotes, config)

        weights = result["weight"].to_list()
        assert all(abs(w - 0.5) < 1e-6 for w in weights)
        assert sizer.degraded_reason == "signal_date_total_mv_missing"

    def test_market_cap_does_not_use_execution_day_quotes_mv(self):
        """D4-07/R24：信号侧无市值时，禁止回退执行日行情 total_mv（前视）。

        行情侧 total_mv 是 T+1 收盘后信息；若被用于 T 日权重即前视偏差。
        本用例要求：仍按等权执行，且显式记录降级原因。
        """
        from strategies.backtest.position_sizer import MarketCapWeightSizer

        signals = pl.DataFrame(
            {
                "ts_code": ["000001.SZ", "000002.SZ"],
                "signal_rank": [2, 1],
            }
        )
        quotes = pl.DataFrame(
            {
                "ts_code": ["000001.SZ", "000002.SZ"],
                # 执行日市值：若被误用会得到 1/3、2/3
                "total_mv": [100.0, 200.0],
            }
        )
        config = BacktestConfig(
            start_date=date(2024, 1, 1),
            end_date=date(2024, 1, 31),
        )

        sizer = MarketCapWeightSizer()
        result = sizer.compute_weights(signals, quotes, config)

        weights = result["weight"].to_list()
        # 必须是等权（不得出现 1/3、2/3 这类执行日市值权重）
        assert all(abs(w - 0.5) < 1e-6 for w in weights)
        assert sizer.degraded_reason == "signal_date_total_mv_missing"

    def test_market_cap_with_signal_rank(self):
        """测试市值加权保留 signal_rank 列"""
        from strategies.backtest.position_sizer import MarketCapWeightSizer

        signals = pl.DataFrame(
            {
                "ts_code": ["000001.SZ", "000002.SZ"],
                "signal_rank": [2, 1],
                "total_mv": [100.0, 200.0],
            }
        )
        quotes = pl.DataFrame(
            {
                "ts_code": ["000001.SZ", "000002.SZ"],
            }
        )
        config = BacktestConfig(
            start_date=date(2024, 1, 1),
            end_date=date(2024, 1, 31),
        )

        sizer = MarketCapWeightSizer()
        result = sizer.compute_weights(signals, quotes, config)

        assert "signal_rank" in result.columns
        assert "total_mv" not in result.columns

    def test_market_cap_negative_mv_bucketed_to_mean(self):
        """D1-M2：负市值记录不再被静默丢弃，以候选等权均值市值兜底参与分配。"""
        from strategies.backtest.position_sizer import MarketCapWeightSizer

        signals = pl.DataFrame(
            {
                "ts_code": ["000001.SZ", "000002.SZ", "000003.SZ"],
                "signal_rank": [3, 2, 1],
                "total_mv": [100.0, -50.0, 300.0],
            }
        )
        quotes = pl.DataFrame(
            {
                "ts_code": ["000001.SZ", "000002.SZ", "000003.SZ"],
            }
        )
        config = BacktestConfig(
            start_date=date(2024, 1, 1),
            end_date=date(2024, 1, 31),
        )

        sizer = MarketCapWeightSizer()
        result = sizer.compute_weights(signals, quotes, config)

        # 负市值 000002 被兜底为候选等权均值 (100+300)/2=200，仍参与分配（不消失）
        assert len(result) == 3
        assert "000002.SZ" in result["ts_code"].to_list()
        # 权重基于兜底后总和 100+200+300=600
        w1 = float(result.filter(pl.col("ts_code") == "000001.SZ").select("weight").item())
        w2 = float(result.filter(pl.col("ts_code") == "000002.SZ").select("weight").item())
        w3 = float(result.filter(pl.col("ts_code") == "000003.SZ").select("weight").item())
        assert abs(w1 - 100 / 600) < 1e-6
        assert abs(w2 - 200 / 600) < 1e-6
        assert abs(w3 - 300 / 600) < 1e-6

    def test_market_cap_all_negative_mv_fallback(self):
        """测试全部市值为负时回退到等权重"""
        from strategies.backtest.position_sizer import MarketCapWeightSizer

        signals = pl.DataFrame(
            {
                "ts_code": ["000001.SZ", "000002.SZ"],
                "signal_rank": [2, 1],
                "total_mv": [-100.0, -200.0],
            }
        )
        quotes = pl.DataFrame(
            {
                "ts_code": ["000001.SZ", "000002.SZ"],
            }
        )
        config = BacktestConfig(
            start_date=date(2024, 1, 1),
            end_date=date(2024, 1, 31),
        )

        sizer = MarketCapWeightSizer()
        result = sizer.compute_weights(signals, quotes, config)

        # 全部过滤后为空，fallback 到等权重
        weights = result["weight"].to_list()
        assert all(abs(w - 0.5) < 1e-6 for w in weights)
        assert sizer.degraded_reason == "no_valid_signal_date_total_mv"

    def test_market_cap_prefers_signal_mv_over_quotes(self):
        """D1-M2：signals 自带 total_mv 时优先用信号日快照，不用执行日行情（防前视）。"""
        from strategies.backtest.position_sizer import MarketCapWeightSizer

        # 信号日（T）快照市值：A=100、B=200 → 期望权重 1/3、2/3
        signals = pl.DataFrame(
            {
                "ts_code": ["000001.SZ", "000002.SZ"],
                "signal_rank": [2, 1],
                "total_mv": [100, 200],
            }
        )
        # 执行日（T+1）行情市值反向且非等比例：误用行情侧会得到 A=0.8、B=0.2
        quotes = pl.DataFrame(
            {
                "ts_code": ["000001.SZ", "000002.SZ"],
                "total_mv": [400, 100],
            }
        )
        config = BacktestConfig(
            start_date=date(2024, 1, 1),
            end_date=date(2024, 1, 31),
        )

        sizer = MarketCapWeightSizer()
        result = sizer.compute_weights(signals, quotes, config)

        # 必须基于信号侧 100/300、200/300，而非行情侧 400/500、100/500（0.8/0.2）
        w1 = float(result.filter(pl.col("ts_code") == "000001.SZ").select("weight").item())
        w2 = float(result.filter(pl.col("ts_code") == "000002.SZ").select("weight").item())
        assert abs(w1 - 1 / 3) < 1e-6
        assert abs(w2 - 2 / 3) < 1e-6

    def test_market_cap_weights_independent_of_exec_date_quotes(self):
        """D1-M2：同一信号日快照配不同执行日行情，权重不随 T+1 市值漂移。"""
        from strategies.backtest.position_sizer import MarketCapWeightSizer

        signals = pl.DataFrame(
            {
                "ts_code": ["000001.SZ", "000002.SZ"],
                "signal_rank": [2, 1],
                "total_mv": [100, 200],
            }
        )
        config = BacktestConfig(
            start_date=date(2024, 1, 1),
            end_date=date(2024, 1, 31),
        )
        sizer = MarketCapWeightSizer()

        # 两组执行日市值：一组与信号日反向，一组与信号日同向但比例不同
        quotes_reversed = pl.DataFrame(
            {
                "ts_code": ["000001.SZ", "000002.SZ"],
                "total_mv": [400, 100],
            }
        )
        quotes_shifted = pl.DataFrame(
            {
                "ts_code": ["000001.SZ", "000002.SZ"],
                "total_mv": [50, 500],
            }
        )

        weights_by_quotes = []
        for quotes in (quotes_reversed, quotes_shifted):
            result = sizer.compute_weights(signals, quotes, config)
            w1 = float(result.filter(pl.col("ts_code") == "000001.SZ").select("weight").item())
            w2 = float(result.filter(pl.col("ts_code") == "000002.SZ").select("weight").item())
            assert abs(w1 - 1 / 3) < 1e-6
            assert abs(w2 - 2 / 3) < 1e-6
            weights_by_quotes.append((w1, w2))

        # 两组执行日行情得到的权重一致（差异仅来自浮点容差，不应随行情改变）
        for w_reversed, w_shifted in zip(weights_by_quotes[0], weights_by_quotes[1], strict=True):
            assert abs(w_reversed - w_shifted) < 1e-12

    def test_market_cap_missing_mv_keeps_signal(self):
        """D1-M2：信号日市值缺失的标的不丢股，以候选等权均值市值兜底。"""
        from strategies.backtest.position_sizer import MarketCapWeightSizer

        signals = pl.DataFrame(
            {
                "ts_code": ["000001.SZ", "000002.SZ", "000003.SZ"],
                "signal_rank": [3, 2, 1],
                # 000001 信号日市值缺失（新股/未同步）→ null
                "total_mv": [None, 200.0, 300.0],
            }
        )
        quotes = pl.DataFrame(
            {
                "ts_code": ["000001.SZ", "000002.SZ", "000003.SZ"],
            }
        )
        config = BacktestConfig(
            start_date=date(2024, 1, 1),
            end_date=date(2024, 1, 31),
        )

        sizer = MarketCapWeightSizer()
        result = sizer.compute_weights(signals, quotes, config)

        # 缺失市值股必须仍在结果中
        assert len(result) == 3
        assert "000001.SZ" in result["ts_code"].to_list()
        # 兜底均值 = (200+300)/2 = 250；总和 = 250+200+300 = 750
        w1 = float(result.filter(pl.col("ts_code") == "000001.SZ").select("weight").item())
        assert abs(w1 - 250 / 750) < 1e-6
        # 部分缺失仍按市值加权（未整体降级为等权），但「合成市值」属已知不可信输入，
        # 必须留下可披露原因与兜底只数（005-D05-09 / R21 BT-03）
        assert sizer.degraded_reason == PARTIAL_MARKET_CAP_FALLBACK_REASON
        assert sizer.partial_fallback_count == 1


class TestRankWeightedSizer:
    """测试按信号排名加权分配器"""

    def test_rank_weighted_distribution(self):
        """测试按信号排名加权分配：权重与 signal_rank 成正比（rank 大=信号强=权重大）"""
        from strategies.backtest.position_sizer import RankWeightedSizer

        signals = pl.DataFrame(
            {
                "ts_code": ["000001.SZ", "000002.SZ", "000003.SZ"],
                "signal_rank": [3, 2, 1],
            }
        )
        quotes = pl.DataFrame(
            {
                "ts_code": ["000001.SZ", "000002.SZ", "000003.SZ"],
            }
        )
        config = BacktestConfig(
            start_date=date(2024, 1, 1),
            end_date=date(2024, 1, 31),
        )

        sizer = RankWeightedSizer()
        result = sizer.compute_weights(signals, quotes, config)

        rank_sum = 3 + 2 + 1
        w1 = float(result.filter(pl.col("ts_code") == "000001.SZ").select("weight").item())
        w2 = float(result.filter(pl.col("ts_code") == "000002.SZ").select("weight").item())
        w3 = float(result.filter(pl.col("ts_code") == "000003.SZ").select("weight").item())
        assert abs(w1 - 3 / rank_sum) < 1e-6
        assert abs(w2 - 2 / rank_sum) < 1e-6
        assert abs(w3 - 1 / rank_sum) < 1e-6

    def test_rank_weighted_higher_rank_higher_weight(self):
        """M10-001 修复：signal_rank 数值越大（信号越强），权重越高"""
        from strategies.backtest.position_sizer import RankWeightedSizer

        signals = pl.DataFrame(
            {
                "ts_code": ["000001.SZ", "000002.SZ", "000003.SZ"],
                "signal_rank": [5, 3, 1],
            }
        )
        quotes = pl.DataFrame(
            {
                "ts_code": ["000001.SZ", "000002.SZ", "000003.SZ"],
            }
        )
        config = BacktestConfig(
            start_date=date(2024, 1, 1),
            end_date=date(2024, 1, 31),
        )

        sizer = RankWeightedSizer()
        result = sizer.compute_weights(signals, quotes, config)

        weights = result["weight"].to_list()
        # signal_rank: [5, 3, 1] -> weights: [5/9, 3/9, 1/9]
        # M10-001 统一语义：rank 大=信号强=权重大
        assert weights[0] > weights[1] > weights[2]

    def test_rank_weighted_missing_signal_rank_fallback(self):
        """测试缺失 signal_rank 列时回退到等权重"""
        from strategies.backtest.position_sizer import RankWeightedSizer

        signals = pl.DataFrame(
            {
                "ts_code": ["000001.SZ", "000002.SZ"],
            }
        )
        quotes = pl.DataFrame(
            {
                "ts_code": ["000001.SZ", "000002.SZ"],
            }
        )
        config = BacktestConfig(
            start_date=date(2024, 1, 1),
            end_date=date(2024, 1, 31),
        )

        sizer = RankWeightedSizer()
        result = sizer.compute_weights(signals, quotes, config)

        weights = result["weight"].to_list()
        assert all(abs(w - 0.5) < 1e-6 for w in weights)

    def test_rank_weighted_zero_signal_rank_filtered(self):
        """测试 signal_rank=0 的记录被过滤，只使用有效记录计算权重"""
        from strategies.backtest.position_sizer import RankWeightedSizer

        signals = pl.DataFrame(
            {
                "ts_code": ["000001.SZ", "000002.SZ"],
                "signal_rank": [0, 1],
            }
        )
        quotes = pl.DataFrame(
            {
                "ts_code": ["000001.SZ", "000002.SZ"],
            }
        )
        config = BacktestConfig(
            start_date=date(2024, 1, 1),
            end_date=date(2024, 1, 31),
        )

        sizer = RankWeightedSizer()
        result = sizer.compute_weights(signals, quotes, config)

        # signal_rank=0 被过滤，只剩 1 条记录，权重为 1.0
        assert len(result) == 1
        assert result["ts_code"][0] == "000002.SZ"
        assert abs(float(result["weight"][0]) - 1.0) < 1e-6

    def test_rank_weighted_all_invalid_ranks_fallback(self):
        """测试全部 signal_rank <= 0 时回退到等权重"""
        from strategies.backtest.position_sizer import RankWeightedSizer

        signals = pl.DataFrame(
            {
                "ts_code": ["000001.SZ", "000002.SZ"],
                "signal_rank": [0, -1],
            }
        )
        quotes = pl.DataFrame(
            {
                "ts_code": ["000001.SZ", "000002.SZ"],
            }
        )
        config = BacktestConfig(
            start_date=date(2024, 1, 1),
            end_date=date(2024, 1, 31),
        )

        sizer = RankWeightedSizer()
        result = sizer.compute_weights(signals, quotes, config)

        # 全部过滤后为空，fallback 到等权重
        weights = result["weight"].to_list()
        assert all(abs(w - 0.5) < 1e-6 for w in weights)

    def test_rank_weighted_null_signal_rank_filtered(self):
        """测试 signal_rank=null 的记录被过滤"""
        from strategies.backtest.position_sizer import RankWeightedSizer

        signals = pl.DataFrame(
            {
                "ts_code": ["000001.SZ", "000002.SZ", "000003.SZ"],
                "signal_rank": [None, 2, 1],
            }
        )
        quotes = pl.DataFrame(
            {
                "ts_code": ["000001.SZ", "000002.SZ", "000003.SZ"],
            }
        )
        config = BacktestConfig(
            start_date=date(2024, 1, 1),
            end_date=date(2024, 1, 31),
        )

        sizer = RankWeightedSizer()
        result = sizer.compute_weights(signals, quotes, config)

        # null 被过滤，只剩 2 条记录
        assert len(result) == 2
        assert "000001.SZ" not in result["ts_code"].to_list()


class TestMaxSingleWeightConstraint:
    """测试单股权重上限约束"""

    def test_weight_capped_and_renormalized(self):
        """测试权重截断后迭代归一化收敛（F3-01: max(weight) <= max_weight + tolerance）。"""
        from strategies.backtest.position_sizer import apply_max_weight_constraint

        weights_df = pl.DataFrame(
            {
                "ts_code": ["000001.SZ", "000002.SZ", "000003.SZ"],
                "weight": [0.5, 0.3, 0.2],
            }
        )
        max_weight = 0.35

        result = apply_max_weight_constraint(weights_df, max_weight)

        weight_sum = float(result["weight"].sum())
        assert abs(weight_sum - 1.0) < 1e-6
        # F3-01: 迭代收敛保证 max(weight) <= max_weight + tolerance
        assert float(result["weight"].max()) <= max_weight + 1e-6

    def test_docstring_example_converges(self):
        """F3-01: docstring 示例 [0.5,0.3,0.2] max=0.4 迭代收敛验证。"""
        from strategies.backtest.position_sizer import apply_max_weight_constraint

        weights_df = pl.DataFrame(
            {
                "ts_code": ["A", "B", "C"],
                "weight": [0.5, 0.3, 0.2],
            }
        )
        result = apply_max_weight_constraint(weights_df, 0.4)
        assert abs(float(result["weight"].sum()) - 1.0) < 1e-6
        assert float(result["weight"].max()) <= 0.4 + 1e-6

    def test_weight_capped_when_n_times_max_lt_one(self):
        """F3-01: n * max_weight < 1 时全取 max_weight（剩余留现金）。"""
        from strategies.backtest.position_sizer import apply_max_weight_constraint

        weights_df = pl.DataFrame(
            {
                "ts_code": ["A", "B", "C", "D", "E"],
                "weight": [0.3, 0.25, 0.2, 0.15, 0.1],
            }
        )
        # n=5, max_weight=0.1 → n*max=0.5 < 1：D1-M3 保留相对形状，等比缩放到触顶 0.1
        result = apply_max_weight_constraint(weights_df, 0.1)
        ws = result["weight"].to_list()
        # 不再退化为 [0.1]*5 等权：相对形状保留（0.3>0.25>0.2>0.15>0.1）
        assert ws[0] > ws[1] > ws[2] > ws[3] > ws[4]
        assert abs(ws[0] - 0.1) < 1e-6  # 峰值触顶 max_weight
        # 相对形状等比缩放（scale=0.1/0.3），剩余留现金（sum≈0.3333）
        assert abs(float(sum(ws)) - 1.0 / 3.0) < 1e-6

    def test_renormalize_after_cap_fills_cash_when_n_times_max_lt_one(self):
        """BT-03: renormalize=True 时 n*max_weight < 1 放宽单票上限、等比放大到满仓。"""
        from strategies.backtest.position_sizer import apply_max_weight_constraint

        weights_df = pl.DataFrame(
            {
                "ts_code": ["A", "B", "C", "D", "E"],
                "weight": [0.3, 0.25, 0.2, 0.15, 0.1],
            }
        )
        # n=5, max_weight=0.1 → n*max=0.5 < 1；D1-M3 renormalize 后等比归一化：保留相对形状 + 满仓
        result = apply_max_weight_constraint(weights_df, 0.1, renormalize=True)
        ws = result["weight"].to_list()
        assert abs(float(result["weight"].sum()) - 1.0) < 1e-6  # 满仓，无现金闲置
        assert ws[0] > ws[1] > ws[2] > ws[3] > ws[4]  # 保留相对形状（不再退化为 0.2 常数）
        # 未启用 renormalize 时保持「留现金」行为（相对形状缩放，不再等权 0.5）
        kept = apply_max_weight_constraint(weights_df, 0.1)
        assert abs(float(sum(kept["weight"].to_list())) - 1.0 / 3.0) < 1e-6

    def test_weight_renormalized_after_cap(self):
        """测试截断后权重重新归一化"""
        from strategies.backtest.position_sizer import apply_max_weight_constraint

        weights_df = pl.DataFrame(
            {
                "ts_code": ["000001.SZ", "000002.SZ", "000003.SZ"],
                "weight": [0.4, 0.35, 0.25],
            }
        )
        max_weight = 0.4

        result = apply_max_weight_constraint(weights_df, max_weight)

        weight_sum = float(result["weight"].sum())
        assert abs(weight_sum - 1.0) < 1e-6

    def test_weight_below_max_unchanged(self):
        """测试权重低于上限时不变"""
        from strategies.backtest.position_sizer import apply_max_weight_constraint

        weights_df = pl.DataFrame(
            {
                "ts_code": ["000001.SZ", "000002.SZ", "000003.SZ"],
                "weight": [0.35, 0.35, 0.30],
            }
        )
        max_weight = 0.5

        result = apply_max_weight_constraint(weights_df, max_weight)

        assert result["weight"].to_list() == [0.35, 0.35, 0.30]

    def test_zero_total_weight_sparse_branch_caps_all_to_max(self):
        """D1-M3 稀疏分支：权重全 0 时峰值无效，全部触顶 max_weight（剩余留现金）。"""
        from strategies.backtest.position_sizer import apply_max_weight_constraint

        weights_df = pl.DataFrame({"ts_code": ["A", "B"], "weight": [0.0, 0.0]})
        result = apply_max_weight_constraint(weights_df, 0.4)

        assert result["weight"].to_list() == [0.4, 0.4]

    def test_non_positive_total_weight_returns_input(self):
        """异常输入（权重和为负）时迭代归一化无法成立，原样返回而不放大错误权重。"""
        from strategies.backtest.position_sizer import apply_max_weight_constraint

        weights_df = pl.DataFrame({"ts_code": ["A", "B", "C"], "weight": [-0.1, -0.2, -0.3]})
        result = apply_max_weight_constraint(weights_df, 0.4)

        assert result["weight"].to_list() == [-0.1, -0.2, -0.3]


class TestSlippageWithAvgDailyVolume:
    """测试滑点模型与平均成交量集成"""

    def test_avg_daily_volume_computed(self):
        """测试平均成交量被正确计算"""
        from strategies.backtest.engine import VectorBacktestEngine

        quotes_df = pl.DataFrame(
            {
                "ts_code": ["000001.SZ"] * 10,
                "trade_date": [date(2024, 1, i) for i in range(1, 11)],
                "open": [10.0] * 10,
                "high": [10.5] * 10,
                "low": [9.5] * 10,
                "close": [10.2] * 10,
                "vol": [1000000 + i * 10000 for i in range(10)],
                "adj_factor": [1.0] * 10,
            }
        )

        engine = VectorBacktestEngine.__new__(VectorBacktestEngine)
        result = engine._compute_avg_daily_volume(quotes_df)

        assert "avg_daily_volume" in result.columns
        assert result["avg_daily_volume"].is_null().sum() < len(result)

    def test_avg_daily_volume_excludes_current_bar(self):
        """验证 avg_daily_volume 不包含当前 bar 的 vol（无前视偏差）。

        shift(1) 后，第 N 行的 avg_daily_volume = mean(vol[max(0, N-20)..N])
        其中 vol 序列已 shift，即原 vol[0..N-1]。前 5 行因 min_samples=5 不足为 null。
        """
        from strategies.backtest.engine import VectorBacktestEngine

        # vol = [1, 2, 3, 4, 5, 6, 7, 8, 9, 10]
        quotes_df = pl.DataFrame(
            {
                "ts_code": ["000001.SZ"] * 10,
                "trade_date": [date(2024, 1, i) for i in range(1, 11)],
                "open": [10.0] * 10,
                "high": [10.5] * 10,
                "low": [9.5] * 10,
                "close": [10.2] * 10,
                "vol": list(range(1, 11)),
                "adj_factor": [1.0] * 10,
            }
        )

        engine = VectorBacktestEngine.__new__(VectorBacktestEngine)
        result = engine._compute_avg_daily_volume(quotes_df)

        avg = result["avg_daily_volume"].to_list()
        vol = result["vol"].to_list()
        # 前 5 行（index 0-4）为 null：shift(1) 后 min_samples=5 无法满足
        assert avg[:5] == [None] * 5
        # index 5（第 6 行）的 avg = mean(vol[0:5]) = mean(1,2,3,4,5) = 3.0；BT-06 换算股后 ×100 = 300.0
        # （vol 单位「手」→「股」，avg_daily_volume 与订单股数口径一致）
        assert avg[5] == 300.0
        # 关键断言：每个非 null 行的 avg_daily_volume 不等于当前 bar 的 vol（无前视偏差）
        for i in range(5, 10):
            assert avg[i] != vol[i]

    def test_avg_daily_volume_null_vol_filled(self):
        """测试 vol 列 null 值被填 0 后计算，不污染窗口均值"""
        from strategies.backtest.engine import VectorBacktestEngine

        quotes_df = pl.DataFrame(
            {
                "ts_code": ["000001.SZ"] * 10,
                "trade_date": [date(2024, 1, i) for i in range(1, 11)],
                "open": [10.0] * 10,
                "high": [10.5] * 10,
                "low": [9.5] * 10,
                "close": [10.2] * 10,
                "vol": [100.0, None, 200.0, 300.0, 400.0, 500.0, 600.0, 700.0, 800.0, 900.0],
                "adj_factor": [1.0] * 10,
            }
        )

        engine = VectorBacktestEngine.__new__(VectorBacktestEngine)
        result = engine._compute_avg_daily_volume(quotes_df)

        avg = result["avg_daily_volume"].to_list()
        # 前 5 行为 null（min_samples=5 不足）
        assert avg[:5] == [None] * 5
        # index 5: mean(shifted vol[0:5]) = mean(100, 0, 200, 300, 400) = 200.0（null 被填 0）；
        # BT-06 换算「手」→「股」后 ×100 = 20000.0
        assert avg[5] == 20000.0

    def test_avg_daily_volume_nan_vol_filled(self):
        """测试 vol 列 NaN 值被填 0 后计算，不污染窗口均值"""
        from strategies.backtest.engine import VectorBacktestEngine

        quotes_df = pl.DataFrame(
            {
                "ts_code": ["000001.SZ"] * 10,
                "trade_date": [date(2024, 1, i) for i in range(1, 11)],
                "open": [10.0] * 10,
                "high": [10.5] * 10,
                "low": [9.5] * 10,
                "close": [10.2] * 10,
                "vol": [100.0, float("nan"), 200.0, 300.0, 400.0, 500.0, 600.0, 700.0, 800.0, 900.0],
                "adj_factor": [1.0] * 10,
            }
        )

        engine = VectorBacktestEngine.__new__(VectorBacktestEngine)
        result = engine._compute_avg_daily_volume(quotes_df)

        avg = result["avg_daily_volume"].to_list()
        # 前 5 行为 null（min_samples=5 不足）
        assert avg[:5] == [None] * 5
        # index 5: mean(shifted vol[0:5]) = mean(100, 0, 200, 300, 400) = 200.0（NaN 被填 0）；
        # BT-06 换算「手」→「股」后 ×100 = 20000.0
        assert avg[5] == 20000.0

    def test_slippage_uses_avg_daily_volume(self):
        """测试滑点计算使用平均成交量"""
        from data.domain_services.transaction_cost import (
            TransactionCostModel,
            TransactionCostConfig,
        )

        config = TransactionCostConfig(
            slippage_model="volume_ratio",
            slippage_bps=10.0,
        )
        model = TransactionCostModel(config)

        price = 10.0
        volume = 100000
        avg_daily_volume = 1000000.0

        cost = model.calculate(price, volume, is_buy=True, avg_daily_volume=avg_daily_volume)

        participation = volume / avg_daily_volume
        expected_slippage_pct = 10.0 / 10000 * (1 + participation * 10)
        # slippage_cost 基于原始价格计算
        expected_slippage_cost = price * volume * expected_slippage_pct

        assert abs(cost.slippage_cost - expected_slippage_cost) < 1e-2


class TestPortfolioPositionSizingDisclosure:
    """D4-07：仓位分配降级必须在 portfolio 层可观测（告警 + 统计）。"""

    @staticmethod
    def _make_simulator(
        position_sizing: Literal["market_cap_weight", "equal_weight"] = "market_cap_weight",
    ):
        from data.domain_services.transaction_cost import TransactionCostModel
        from strategies.backtest.portfolio import PortfolioSimulator

        config = BacktestConfig(
            start_date=date(2024, 1, 1),
            end_date=date(2024, 1, 31),
            initial_capital=1_000_000.0,
            max_position_count=10,
            position_sizing=position_sizing,
        )
        return PortfolioSimulator(config, TransactionCostModel(config.get_cost_config()))

    @staticmethod
    def _quotes() -> pl.DataFrame:
        return pl.DataFrame(
            {
                "ts_code": ["000001.SZ"],
                "trade_date": [date(2024, 1, 2)],
                "raw_open": [10.0],
                "raw_close": [10.0],
                "qfq_open": [10.0],
                "qfq_close": [10.0],
                "is_tradable": [True],
            }
        )

    def test_market_cap_degradation_emits_warning_and_counts(self):
        sim = self._make_simulator()
        # 信号不含信号日 total_mv → 市值加权无法执行
        signals = pl.DataFrame(
            {
                "execution_date": [date(2024, 1, 2)],
                "ts_code": ["000001.SZ"],
                "signal_rank": [1],
            }
        )

        sim._rebalance_diff(date(2024, 1, 2), signals, self._quotes())

        assert sim.position_sizing_attempts == 1
        assert sim.position_sizing_degraded_attempts == 1
        degraded = [w for w in sim.warnings if w.startswith("[position_sizing_degraded]")]
        assert len(degraded) == 1
        assert "signal_date_total_mv_missing" in degraded[0]

    def test_market_cap_with_signal_date_mv_not_degraded(self):
        sim = self._make_simulator()
        signals = pl.DataFrame(
            {
                "execution_date": [date(2024, 1, 2)],
                "ts_code": ["000001.SZ"],
                "signal_rank": [1],
                "total_mv": [100.0],
            }
        )

        sim._rebalance_diff(date(2024, 1, 2), signals, self._quotes())

        assert sim.position_sizing_attempts == 1
        assert sim.position_sizing_degraded_attempts == 0
        assert not any(w.startswith("[position_sizing_degraded]") for w in sim.warnings)


class TestMarketCapNonFiniteMv:
    """005-D05-09 / R21：`total_mv` 的 NaN/±inf 不是可用市值，不得进入加权分母。

    修复前 `valid_mv = is_not_null() & (total_mv > 0)` 放行 `+inf` → `total_mv_sum = inf`
    → `weight = inf / inf = NaN`、其余候选 `x / inf = 0.0`。该 DataFrame 流入
    `portfolio._rebalance_diff` 后：`renormalize_after_cap=True` 的稀疏分支按 NaN 总额
    归一化，NaN 权重直达 `round_buy_volume` 的 `int(NaN)` 抛 `ValueError` 中断整次回测；
    非稀疏分支则经 `apply_max_weight_constraint` 被压成 `max_single_weight`（Polars 中
    NaN 比较恒为「最大」）——005-D05-09 实测两种形态：个别标的分母为 inf 时只有该标的
    被买入 `max_single_weight`、其余为 0（资金集中到该股且大量闲置），全部标的非有限时
    每只都被压成 `max_single_weight`（等额铺满）；且 `degraded_reason` 为空、无任何告警。
    """

    @staticmethod
    def _config(**overrides) -> BacktestConfig:
        return BacktestConfig(
            start_date=date(2024, 1, 1),
            end_date=date(2024, 1, 31),
            **overrides,
        )

    @staticmethod
    def _quotes(codes: list[str]) -> pl.DataFrame:
        return pl.DataFrame({"ts_code": codes})

    def test_positive_inf_mv_bucketed_to_candidate_mean(self):
        """+inf 市值不参与分母（不产生 NaN 权重），按候选等权均值市值兜底。"""
        from strategies.backtest.position_sizer import MarketCapWeightSizer

        codes = ["000001.SZ", "000002.SZ"]
        signals = pl.DataFrame(
            {
                "ts_code": codes,
                "signal_rank": [2, 1],
                "total_mv": [float("inf"), 100.0],
            }
        )
        sizer = MarketCapWeightSizer()

        result = sizer.compute_weights(signals, self._quotes(codes), self._config())

        weights = result["weight"].to_list()
        assert all(math.isfinite(w) for w in weights)
        assert [round(w, 6) for w in weights] == [0.5, 0.5]
        # 005-D05-09：部分兜底不是「按市值加权成功」，必须留下可披露原因与兜底只数
        assert sizer.degraded_reason == PARTIAL_MARKET_CAP_FALLBACK_REASON
        assert sizer.partial_fallback_count == 1

    def test_all_positive_inf_mv_fallback_to_equal_weight(self):
        """全部为 +inf 时无可用市值 → 等权并显式记录降级原因。"""
        from strategies.backtest.position_sizer import MarketCapWeightSizer

        codes = ["000001.SZ", "000002.SZ"]
        signals = pl.DataFrame(
            {
                "ts_code": codes,
                "signal_rank": [2, 1],
                "total_mv": [float("inf"), float("inf")],
            }
        )
        sizer = MarketCapWeightSizer()

        result = sizer.compute_weights(signals, self._quotes(codes), self._config())

        assert [round(w, 6) for w in result["weight"].to_list()] == [0.5, 0.5]
        assert sizer.degraded_reason == "no_valid_signal_date_total_mv"

    def test_nan_mv_bucketed_to_candidate_mean(self):
        """Polars NaN 市值（非 null）同样不得进入分母，权重保持有限。"""
        from strategies.backtest.position_sizer import MarketCapWeightSizer

        codes = ["000001.SZ", "000002.SZ"]
        signals = pl.DataFrame(
            {
                "ts_code": codes,
                "signal_rank": [2, 1],
                "total_mv": [float("nan"), 300.0],
            }
        )
        sizer = MarketCapWeightSizer()

        result = sizer.compute_weights(signals, self._quotes(codes), self._config())

        weights = result["weight"].to_list()
        assert all(math.isfinite(w) for w in weights)
        assert [round(w, 6) for w in weights] == [0.5, 0.5]
        assert sizer.degraded_reason == PARTIAL_MARKET_CAP_FALLBACK_REASON
        assert sizer.partial_fallback_count == 1

    def test_sum_overflow_falls_back_to_equal_weight(self):
        """逐行有限但求和溢出为 inf 时同样降级（否则权重全为 0，静默不开仓）。"""
        from strategies.backtest.position_sizer import MarketCapWeightSizer

        codes = ["000001.SZ", "000002.SZ"]
        signals = pl.DataFrame(
            {
                "ts_code": codes,
                "signal_rank": [2, 1],
                "total_mv": [1e308, 1e308],
            }
        )
        sizer = MarketCapWeightSizer()

        result = sizer.compute_weights(signals, self._quotes(codes), self._config())

        assert [round(w, 6) for w in result["weight"].to_list()] == [0.5, 0.5]
        assert sizer.degraded_reason == "total_market_cap_invalid"

    def test_rebalance_with_inf_mv_not_aborted(self):
        """端到端：+inf 市值经 `renormalize_after_cap` 分支不得让 `int(NaN)` 中断回测。"""
        from data.domain_services.transaction_cost import TransactionCostModel
        from strategies.backtest.portfolio import PortfolioSimulator

        codes = ["000001.SZ", "000002.SZ"]
        config = self._config(
            initial_capital=1_000_000.0,
            max_position_count=10,
            position_sizing="market_cap_weight",
            renormalize_after_cap=True,
        )
        sim = PortfolioSimulator(config, TransactionCostModel(config.get_cost_config()))
        signals = pl.DataFrame(
            {
                "execution_date": [date(2024, 1, 2)] * 2,
                "ts_code": codes,
                "signal_rank": [2, 1],
                "total_mv": [float("inf"), 100.0],
            }
        )
        quotes = pl.DataFrame(
            {
                "ts_code": codes,
                "trade_date": [date(2024, 1, 2)] * 2,
                "raw_open": [10.0, 20.0],
                "raw_close": [10.0, 20.0],
                "qfq_open": [10.0, 20.0],
                "qfq_close": [10.0, 20.0],
                "is_tradable": [True, True],
            }
        )

        sim._rebalance_diff(date(2024, 1, 2), signals, quotes)

        # 两只标的均按兜底后的等市值权重成交（修复前 int(NaN) 直接抛 ValueError）
        assert sorted(sim.positions) == codes


class TestMarketCapPartialFallbackDisclosure:
    """005-D05-09 / R21 BT-03：部分标的缺可用市值时必须披露，不能只落日志。

    sizer 对缺失/非正的 `total_mv` 以「候选均值市值」兜底（不填 0 伪装合法市值），但
    「合成市值」本身是已知不可信输入：若只留 `logger.warning` 而不写入 `degraded_reason`，
    `portfolio._rebalance_diff` 不会产出 `[position_sizing_degraded]`，`data_warnings` /
    `quality_json` 里没有任何痕迹，UI/报告会把「已知不可信」渲染成「无问题」。

    披露链：`degraded_reason = partial_market_cap_fallback`（+ `partial_fallback_count`）
    → portfolio 写 `[position_sizing_degraded]` 前缀告警 → engine 按该前缀建
    `DataWarning(warning_type="position_sizing_degraded", category=DATA_QUALITY)` →
    `BacktestResult.data_warnings` → `quality_json["data_warnings"]`。
    """

    @staticmethod
    def _config(**overrides) -> BacktestConfig:
        return BacktestConfig(
            start_date=date(2024, 1, 1),
            end_date=date(2024, 1, 31),
            **overrides,
        )

    @staticmethod
    def _signals(total_mv: list) -> pl.DataFrame:
        return pl.DataFrame(
            {
                "ts_code": [f"00000{i}.SZ" for i in range(1, len(total_mv) + 1)],
                "signal_rank": list(range(len(total_mv), 0, -1)),
                "total_mv": total_mv,
            }
        )

    @staticmethod
    def _quotes(codes: list[str], trade_date: date = date(2024, 1, 2)) -> pl.DataFrame:
        n = len(codes)
        return pl.DataFrame(
            {
                "ts_code": codes,
                "trade_date": [trade_date] * n,
                "raw_open": [10.0] * n,
                "raw_close": [10.0] * n,
                "qfq_open": [10.0] * n,
                "qfq_close": [10.0] * n,
                "is_tradable": [True] * n,
            }
        )

    @staticmethod
    def _simulator(**overrides):
        from data.domain_services.transaction_cost import TransactionCostModel
        from strategies.backtest.portfolio import PortfolioSimulator

        config = BacktestConfig(
            start_date=date(2024, 1, 1),
            end_date=date(2024, 1, 31),
            initial_capital=1_000_000.0,
            max_position_count=10,
            position_sizing="market_cap_weight",
            **overrides,
        )
        return PortfolioSimulator(config, TransactionCostModel(config.get_cost_config()))

    def test_partial_fallback_sets_reason_and_count(self):
        """部分兜底必须留下原因与兜底只数（权重仍按市值加权）。"""
        from strategies.backtest.position_sizer import MarketCapWeightSizer

        signals = self._signals([100.0, None, 300.0])
        sizer = MarketCapWeightSizer()

        result = sizer.compute_weights(signals, self._quotes(signals["ts_code"].to_list()), self._config())

        assert len(result) == 3
        assert sizer.degraded_reason == PARTIAL_MARKET_CAP_FALLBACK_REASON
        assert sizer.partial_fallback_count == 1

    def test_no_invalid_mv_keeps_reason_none(self):
        """全部市值可用时不标记降级（不得给正常路径凭空挂告警）。"""
        from strategies.backtest.position_sizer import MarketCapWeightSizer

        signals = self._signals([100.0, 300.0])
        sizer = MarketCapWeightSizer()

        sizer.compute_weights(signals, self._quotes(signals["ts_code"].to_list()), self._config())

        assert sizer.degraded_reason is None
        assert sizer.partial_fallback_count == 0

    def test_reason_and_count_reset_between_calls(self):
        """单例 sizer 复用：上一次的兜底只数不得泄漏到下一次调仓。"""
        from strategies.backtest.position_sizer import MarketCapWeightSizer

        sizer = MarketCapWeightSizer()
        partial = self._signals([100.0, None])
        sizer.compute_weights(partial, self._quotes(partial["ts_code"].to_list()), self._config())
        assert sizer.partial_fallback_count == 1

        clean = self._signals([100.0, 300.0])
        sizer.compute_weights(clean, self._quotes(clean["ts_code"].to_list()), self._config())

        assert sizer.degraded_reason is None
        assert sizer.partial_fallback_count == 0

    def test_full_degradation_takes_priority_over_partial(self):
        """部分兜底后又判总额非有限 → 优先披露更严重的「等权降级」原因。"""
        from strategies.backtest.position_sizer import MarketCapWeightSizer

        signals = self._signals([1e308, 1e308, None])
        sizer = MarketCapWeightSizer()

        result = sizer.compute_weights(signals, self._quotes(signals["ts_code"].to_list()), self._config())

        assert [round(w, 6) for w in result["weight"].to_list()] == [round(1 / 3, 6)] * 3
        assert sizer.degraded_reason == "total_market_cap_invalid"
        assert sizer.partial_fallback_count == 0

    def test_partial_fallback_reaches_data_warnings_channel(self):
        """部分兜底须沿 `[position_sizing_degraded]` 前缀进入 data_warnings 通道。

        engine 组装 `data_warnings` 的唯一 join 条件是
        `w.startswith("[position_sizing_degraded]")`，命中即建
        `DataWarning(warning_type="position_sizing_degraded", category=DATA_QUALITY)` 并随
        `quality_json["data_warnings"]` 落库回读（该映射由 test_engine 的降级用例覆盖）。
        本用例断言写入侧满足该条件、携带兜底只数，且不得谎称「降级为等权」。
        """
        sim = self._simulator()
        signals = self._signals([100.0, None])

        sim._rebalance_diff(date(2024, 1, 2), signals, self._quotes(signals["ts_code"].to_list()))

        degraded = [w for w in sim.warnings if w.startswith("[position_sizing_degraded]")]
        assert len(degraded) == 1
        assert PARTIAL_MARKET_CAP_FALLBACK_REASON in degraded[0]
        assert "1 只" in degraded[0]
        assert "降级为等权" not in degraded[0]
        # 权重仍按市值加权：不得计入 equal-weight 降级计数（否则 effective_position_sizing
        # 会被误标为 equal_weight，把「近似市值加权」说成「配置未生效」）。
        assert sim.position_sizing_attempts == 1
        assert sim.position_sizing_degraded_attempts == 0

    def test_partial_fallback_warning_deduped_across_rebalance_days(self):
        """同一原因跨多个调仓日只产出一条告警（避免 data_warnings 被逐日刷屏）。"""
        sim = self._simulator()
        codes = ["000001.SZ", "000002.SZ"]

        for exec_date in (date(2024, 1, 2), date(2024, 1, 3)):
            signals = self._signals([100.0, None])
            sim._rebalance_diff(exec_date, signals, self._quotes(codes, trade_date=exec_date))

        degraded = [w for w in sim.warnings if w.startswith("[position_sizing_degraded]")]
        assert len(degraded) == 1
        assert sim.position_sizing_attempts == 2
        assert sim.position_sizing_degraded_attempts == 0

    def test_full_degradation_still_counted_as_degraded_attempt(self):
        """既有契约不回归：整体等权降级仍计入 degraded 计数并声明「降级为等权」。"""
        sim = self._simulator()
        signals = pl.DataFrame(
            {
                "ts_code": ["000001.SZ", "000002.SZ"],
                "signal_rank": [2, 1],
            }
        )

        sim._rebalance_diff(date(2024, 1, 2), signals, self._quotes(signals["ts_code"].to_list()))

        degraded = [w for w in sim.warnings if w.startswith("[position_sizing_degraded]")]
        assert len(degraded) == 1
        assert "signal_date_total_mv_missing" in degraded[0]
        assert "降级为等权" in degraded[0]
        assert sim.position_sizing_degraded_attempts == 1
