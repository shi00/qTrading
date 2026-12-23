"""交易模拟测试（涨跌停/停牌处理）"""

import logging
import math
from datetime import date
from dataclasses import replace

import polars as pl
import pytest

from data.domain_services.transaction_cost import (
    TransactionCostConfig,
    TransactionCostModel,
)
from strategies.backtest.config import BacktestConfig
from strategies.backtest.engine import VectorBacktestEngine
from strategies.backtest.portfolio import PortfolioSimulator

pytestmark = pytest.mark.unit


class TestTradeSimulation:
    @pytest.fixture
    def config(self) -> BacktestConfig:
        return BacktestConfig(
            start_date=date(2024, 1, 1),
            end_date=date(2024, 1, 31),
            initial_capital=1_000_000.0,
            max_position_count=10,
        )

    def test_skip_buy_on_up_limit(self, config: BacktestConfig) -> None:
        engine = VectorBacktestEngine.__new__(VectorBacktestEngine)
        engine.config = config

        from data.domain_services.transaction_cost import (
            TransactionCostConfig,
            TransactionCostModel,
        )

        engine.cost_model = TransactionCostModel(TransactionCostConfig())

        signals = pl.DataFrame(
            {
                "execution_date": [date(2024, 1, 2)],
                "ts_code": ["000001.SZ"],
                "signal_rank": [1],
            }
        )

        quotes_df = pl.DataFrame(
            {
                "ts_code": ["000001.SZ"],
                "trade_date": [date(2024, 1, 2)],
                "raw_open": [10.0],
                "raw_close": [10.5],
                "qfq_open": [10.0],
                "qfq_close": [10.5],
                "is_tradable": [True],
                "limit_up_price": [10.0],
            }
        )

        trade_dates = [date(2024, 1, 1), date(2024, 1, 2), date(2024, 1, 3)]

        trades, positions, skipped, warnings, _ = engine._simulate_trades(signals, quotes_df, trade_dates)

        assert len(trades) == 0
        assert len(skipped) == 1
        assert skipped["reason"][0] == "up_limit"
        assert skipped["direction"][0] == "buy"

    def test_skip_sell_on_down_limit(self, config: BacktestConfig) -> None:
        engine = VectorBacktestEngine.__new__(VectorBacktestEngine)
        engine.config = config

        from data.domain_services.transaction_cost import (
            TransactionCostConfig,
            TransactionCostModel,
        )

        engine.cost_model = TransactionCostModel(TransactionCostConfig())

        signals = pl.DataFrame(
            {
                "execution_date": [date(2024, 1, 2), date(2024, 1, 3)],
                "ts_code": ["000001.SZ", "000002.SZ"],
                "signal_rank": [2, 1],
            }
        )

        quotes_df = pl.DataFrame(
            {
                "ts_code": ["000001.SZ", "000001.SZ", "000002.SZ"],
                "trade_date": [date(2024, 1, 2), date(2024, 1, 3), date(2024, 1, 3)],
                "raw_open": [10.0, 10.5, 20.0],
                "raw_close": [10.5, 10.0, 20.5],
                "qfq_open": [10.0, 10.5, 20.0],
                "qfq_close": [10.5, 10.0, 20.5],
                "is_tradable": [True, True, True],
                "limit_down_price": [None, 10.5, None],
            }
        )

        trade_dates = [
            date(2024, 1, 1),
            date(2024, 1, 2),
            date(2024, 1, 3),
            date(2024, 1, 4),
        ]

        trades, positions, skipped, warnings, _ = engine._simulate_trades(signals, quotes_df, trade_dates)

        down_limit_skips = skipped.filter(pl.col("reason") == "down_limit")
        assert len(down_limit_skips) >= 1

    def test_skip_suspended_stock(self, config: BacktestConfig) -> None:
        engine = VectorBacktestEngine.__new__(VectorBacktestEngine)
        engine.config = config

        from data.domain_services.transaction_cost import (
            TransactionCostConfig,
            TransactionCostModel,
        )

        engine.cost_model = TransactionCostModel(TransactionCostConfig())

        signals = pl.DataFrame(
            {
                "execution_date": [date(2024, 1, 2)],
                "ts_code": ["000001.SZ"],
                "signal_rank": [1],
            }
        )

        quotes_df = pl.DataFrame(
            {
                "ts_code": ["000001.SZ"],
                "trade_date": [date(2024, 1, 2)],
                "raw_open": [10.0],
                "raw_close": [10.5],
                "qfq_open": [10.0],
                "qfq_close": [10.5],
                "is_tradable": [False],
            }
        )

        trade_dates = [date(2024, 1, 1), date(2024, 1, 2), date(2024, 1, 3)]

        trades, positions, skipped, warnings, _ = engine._simulate_trades(signals, quotes_df, trade_dates)

        assert len(trades) == 0
        suspended_skips = skipped.filter(pl.col("reason") == "suspended")
        assert len(suspended_skips) == 1

    def test_skip_no_quote_data(self, config: BacktestConfig) -> None:
        engine = VectorBacktestEngine.__new__(VectorBacktestEngine)
        engine.config = config

        from data.domain_services.transaction_cost import (
            TransactionCostConfig,
            TransactionCostModel,
        )

        engine.cost_model = TransactionCostModel(TransactionCostConfig())

        signals = pl.DataFrame(
            {
                "execution_date": [date(2024, 1, 2)],
                "ts_code": ["999999.SZ"],
                "signal_rank": [1],
            }
        )

        quotes_df = pl.DataFrame(
            {
                "ts_code": ["000001.SZ"],
                "trade_date": [date(2024, 1, 2)],
                "raw_open": [10.0],
                "raw_close": [10.5],
                "qfq_open": [10.0],
                "qfq_close": [10.5],
                "is_tradable": [True],
            }
        )

        trade_dates = [date(2024, 1, 1), date(2024, 1, 2), date(2024, 1, 3)]

        trades, positions, skipped, warnings, _ = engine._simulate_trades(signals, quotes_df, trade_dates)

        assert len(trades) == 0
        no_quote_skips = skipped.filter(pl.col("reason") == "no_quote")
        assert len(no_quote_skips) == 1

    def test_skip_buy_on_zero_entry_price(self, config: BacktestConfig) -> None:
        """F3-06: entry_price <= 0 数据损坏时跳过买入，避免 ZeroDivisionError 及 pnl 虚高。"""
        engine = VectorBacktestEngine.__new__(VectorBacktestEngine)
        engine.config = config

        from data.domain_services.transaction_cost import (
            TransactionCostConfig,
            TransactionCostModel,
        )

        engine.cost_model = TransactionCostModel(TransactionCostConfig())

        signals = pl.DataFrame(
            {
                "execution_date": [date(2024, 1, 2)],
                "ts_code": ["000001.SZ"],
                "signal_rank": [1],
            }
        )

        quotes_df = pl.DataFrame(
            {
                "ts_code": ["000001.SZ"],
                "trade_date": [date(2024, 1, 2)],
                "raw_open": [0.0],
                "raw_close": [0.0],
                "qfq_open": [0.0],
                "qfq_close": [0.0],
                "is_tradable": [True],
            }
        )

        trade_dates = [date(2024, 1, 1), date(2024, 1, 2), date(2024, 1, 3)]

        trades, positions, skipped, warnings, _ = engine._simulate_trades(signals, quotes_df, trade_dates)

        assert len(trades) == 0
        invalid_price_skips = skipped.filter(pl.col("reason") == "invalid_price")
        assert len(invalid_price_skips) == 1
        # MAJOR-01: 常规撮合 invalid-price skip 仅进 skipped_list（上方已断言），
        # 不再写入 warnings（避免常规撮合事件被误报为数据质量问题）。
        assert not any("invalid_price" in w for w in warnings)

    def test_normal_trade_without_limit_status(self, config: BacktestConfig) -> None:
        engine = VectorBacktestEngine.__new__(VectorBacktestEngine)
        engine.config = config

        from data.domain_services.transaction_cost import (
            TransactionCostConfig,
            TransactionCostModel,
        )

        engine.cost_model = TransactionCostModel(TransactionCostConfig())

        signals = pl.DataFrame(
            {
                "execution_date": [date(2024, 1, 2)],
                "ts_code": ["000001.SZ"],
                "signal_rank": [1],
            }
        )

        quotes_df = pl.DataFrame(
            {
                "ts_code": ["000001.SZ", "000001.SZ"],
                "trade_date": [date(2024, 1, 2), date(2024, 1, 3)],
                "raw_open": [10.0, 10.5],
                "raw_close": [10.5, 11.0],
                "qfq_open": [10.0, 10.5],
                "qfq_close": [10.5, 11.0],
                "is_tradable": [True, True],
            }
        )

        trade_dates = [date(2024, 1, 1), date(2024, 1, 2), date(2024, 1, 3)]

        trades, positions, skipped, warnings, _ = engine._simulate_trades(signals, quotes_df, trade_dates)

        assert len(trades) >= 1
        buy_trades = trades.filter(pl.col("action") == "buy")
        assert len(buy_trades) == 1
        assert buy_trades["ts_code"][0] == "000001.SZ"


class TestLotSizeRounding:
    def test_volume_rounded_to_100_shares(self) -> None:
        config = BacktestConfig(
            start_date=date(2024, 1, 1),
            end_date=date(2024, 1, 31),
            initial_capital=1_000_000.0,
            max_position_count=10,
            cash_reserve_pct=0.1,
        )
        engine = VectorBacktestEngine.__new__(VectorBacktestEngine)
        engine.config = config

        from data.domain_services.transaction_cost import (
            TransactionCostConfig,
            TransactionCostModel,
        )

        engine.cost_model = TransactionCostModel(TransactionCostConfig())

        signals = pl.DataFrame(
            {
                "execution_date": [date(2024, 1, 2)],
                "ts_code": ["000001.SZ"],
                "signal_rank": [1],
            }
        )

        quotes_df = pl.DataFrame(
            {
                "ts_code": ["000001.SZ", "000001.SZ"],
                "trade_date": [date(2024, 1, 2), date(2024, 1, 3)],
                "raw_open": [33.33, 34.0],
                "raw_close": [33.5, 34.5],
                "qfq_open": [33.33, 34.0],
                "qfq_close": [33.5, 34.5],
                "is_tradable": [True, True],
            }
        )

        trade_dates = [date(2024, 1, 1), date(2024, 1, 2), date(2024, 1, 3)]

        trades, positions, skipped, warnings, _ = engine._simulate_trades(signals, quotes_df, trade_dates)

        buy_trades = trades.filter(pl.col("action") == "buy")
        assert not buy_trades.is_empty()
        volume = buy_trades["volume"][0]
        assert volume % 100 == 0
        assert volume > 0

    def test_volume_not_fractional(self) -> None:
        config = BacktestConfig(
            start_date=date(2024, 1, 1),
            end_date=date(2024, 1, 31),
            initial_capital=1_000_000.0,
            max_position_count=10,
            cash_reserve_pct=0.1,
        )
        engine = VectorBacktestEngine.__new__(VectorBacktestEngine)
        engine.config = config

        from data.domain_services.transaction_cost import (
            TransactionCostConfig,
            TransactionCostModel,
        )

        engine.cost_model = TransactionCostModel(TransactionCostConfig())

        signals = pl.DataFrame(
            {
                "execution_date": [date(2024, 1, 2)],
                "ts_code": ["000001.SZ"],
                "signal_rank": [1],
            }
        )

        quotes_df = pl.DataFrame(
            {
                "ts_code": ["000001.SZ", "000001.SZ"],
                "trade_date": [date(2024, 1, 2), date(2024, 1, 3)],
                "raw_open": [7.77, 8.0],
                "raw_close": [7.9, 8.2],
                "qfq_open": [7.77, 8.0],
                "qfq_close": [7.9, 8.2],
                "is_tradable": [True, True],
            }
        )

        trade_dates = [date(2024, 1, 1), date(2024, 1, 2), date(2024, 1, 3)]

        trades, positions, skipped, warnings, _ = engine._simulate_trades(signals, quotes_df, trade_dates)

        buy_trades = trades.filter(pl.col("action") == "buy")
        assert not buy_trades.is_empty()
        volume = buy_trades["volume"][0]
        assert volume % 100 == 0


class TestRealizedPnl:
    def test_realized_pnl_on_sell(self) -> None:
        config = BacktestConfig(
            start_date=date(2024, 1, 1),
            end_date=date(2024, 1, 31),
            initial_capital=1_000_000.0,
            max_position_count=10,
            cash_reserve_pct=0.1,
            rebalance_freq="signal",
        )
        engine = VectorBacktestEngine.__new__(VectorBacktestEngine)
        engine.config = config

        from data.domain_services.transaction_cost import (
            TransactionCostConfig,
            TransactionCostModel,
        )

        engine.cost_model = TransactionCostModel(TransactionCostConfig(slippage_bps=0.0))

        signals = pl.DataFrame(
            {
                "execution_date": [date(2024, 1, 2)],
                "ts_code": ["000001.SZ"],
                "signal_rank": [1],
            }
        )

        quotes_df = pl.DataFrame(
            {
                "ts_code": ["000001.SZ", "000001.SZ", "000001.SZ"],
                "trade_date": [date(2024, 1, 2), date(2024, 1, 3), date(2024, 1, 4)],
                "raw_open": [10.0, 10.5, 11.0],
                "raw_close": [10.2, 10.8, 11.5],
                "qfq_open": [10.0, 10.5, 11.0],
                "qfq_close": [10.2, 10.8, 11.5],
                "is_tradable": [True, True, True],
            }
        )

        trade_dates = [
            date(2024, 1, 1),
            date(2024, 1, 2),
            date(2024, 1, 3),
            date(2024, 1, 4),
        ]

        trades, positions, skipped, warnings, _ = engine._simulate_trades(signals, quotes_df, trade_dates)

        buy_trades = trades.filter(pl.col("action") == "buy")
        assert not buy_trades.is_empty()
        buy_volume = int(buy_trades["volume"][0])
        buy_price = float(buy_trades["price"][0])
        assert buy_volume % 100 == 0
        assert buy_price == 10.0


class TestCashScaling:
    """BT-003: 快照+按比例缩减逻辑测试"""

    @pytest.fixture
    def config(self) -> BacktestConfig:
        return BacktestConfig(
            start_date=date(2024, 1, 1),
            end_date=date(2024, 1, 31),
            initial_capital=1_000_000.0,
            max_position_count=10,
            cash_reserve_pct=0.0,
            rebalance_freq="signal",
        )

    @staticmethod
    def _make_quotes(ts_codes: list[str], prices: list[float]) -> pl.DataFrame:
        """构造行情 DataFrame（无 is_tradable/limit_status 列，默认可交易）。"""
        return pl.DataFrame(
            {
                "ts_code": ts_codes,
                "raw_open": prices,
                "raw_close": prices,
                "qfq_open": prices,
                "qfq_close": prices,
            }
        )

    def test_no_scaling_when_cash_sufficient(self, config: BacktestConfig) -> None:
        """现金充足时，多只股票按等权分配，不触发缩减"""
        simulator = PortfolioSimulator(config, TransactionCostModel(TransactionCostConfig()))

        signals = pl.DataFrame(
            {
                "ts_code": ["000001.SZ", "000002.SZ"],
                "signal_rank": [1.0, 2.0],
            }
        )
        quotes = self._make_quotes(["000001.SZ", "000002.SZ"], [10.0, 20.0])

        simulator.process_day(date(2024, 1, 2), signals, quotes, is_rebalance=True)

        trades = simulator.get_results()[0]
        buy_trades = trades.filter(pl.col("action") == "buy")
        # 两只股票都应成功买入
        assert len(buy_trades) == 2

    def test_scaling_when_cash_insufficient(self, config: BacktestConfig) -> None:
        """现金紧张时，按比例缩减各股票的目标金额。

        通过 mock sizer 使权重总和 > 1，从而触发缩减逻辑。
        """
        from unittest.mock import patch

        small_config = BacktestConfig(
            start_date=date(2024, 1, 1),
            end_date=date(2024, 1, 31),
            initial_capital=20_000.0,  # 确保缩减后每只股票 volume >= 100
            max_position_count=10,
            max_single_weight=1.0,  # 关闭单股上限约束，避免被截断到 0.1 后归一化
            cash_reserve_pct=0.0,
            rebalance_freq="signal",
        )
        simulator = PortfolioSimulator(small_config, TransactionCostModel(TransactionCostConfig()))

        # mock sizer 返回权重总和 > 1 的结果，强制触发缩减
        # 使用 0.4 避免超过 max_single_weight=1.0
        oversized_weights = pl.DataFrame(
            {
                "ts_code": ["000001.SZ", "000002.SZ", "000003.SZ"],
                "signal_rank": [1.0, 2.0, 3.0],
                "weight": [0.4, 0.4, 0.4],  # 总和 1.2 > 1，必然触发缩减
            }
        )

        with patch("strategies.backtest.position_sizer.get_sizer") as mock_get_sizer:
            mock_get_sizer.return_value.compute_weights.return_value = oversized_weights
            with patch(
                "strategies.backtest.position_sizer.apply_max_weight_constraint",
                return_value=oversized_weights,
            ):
                signals = pl.DataFrame(
                    {
                        "ts_code": ["000001.SZ", "000002.SZ", "000003.SZ"],
                        "signal_rank": [1.0, 2.0, 3.0],
                    }
                )
                # 使用较低价格，确保缩减后每只股票的 volume >= 100
                quotes = self._make_quotes(["000001.SZ", "000002.SZ", "000003.SZ"], [10.0, 12.0, 14.0])

                simulator.process_day(date(2024, 1, 2), signals, quotes, is_rebalance=True)

        trades = simulator.get_results()[0]
        buy_trades = trades.filter(pl.col("action") == "buy")
        # 所有股票都应买入（缩减后）
        assert len(buy_trades) == 3
        # 每只股票的买入金额应大致相等（等权缩减后）
        amounts = buy_trades["net_amount"].to_list()
        max_amount = max(amounts)
        min_amount = min(amounts)
        # 允许 25% 偏差（取整导致）
        assert max_amount / min_amount < 1.25

    def test_scaled_volume_is_lot_size_multiple(self, config: BacktestConfig) -> None:
        """缩减后的股数必须是 100 的整数倍"""
        from unittest.mock import patch

        small_config = BacktestConfig(
            start_date=date(2024, 1, 1),
            end_date=date(2024, 1, 31),
            initial_capital=15_000.0,
            max_position_count=10,
            max_single_weight=1.0,
            cash_reserve_pct=0.0,
            rebalance_freq="signal",
        )
        simulator = PortfolioSimulator(small_config, TransactionCostModel(TransactionCostConfig()))

        oversized_weights = pl.DataFrame(
            {
                "ts_code": ["000001.SZ", "000002.SZ"],
                "signal_rank": [1.0, 2.0],
                "weight": [0.6, 0.6],  # 总和 1.2 > 1
            }
        )

        with patch("strategies.backtest.position_sizer.get_sizer") as mock_get_sizer:
            mock_get_sizer.return_value.compute_weights.return_value = oversized_weights
            with patch(
                "strategies.backtest.position_sizer.apply_max_weight_constraint",
                return_value=oversized_weights,
            ):
                signals = pl.DataFrame(
                    {
                        "ts_code": ["000001.SZ", "000002.SZ"],
                        "signal_rank": [1.0, 2.0],
                    }
                )
                quotes = self._make_quotes(["000001.SZ", "000002.SZ"], [33.0, 47.0])

                simulator.process_day(date(2024, 1, 2), signals, quotes, is_rebalance=True)

        trades = simulator.get_results()[0]
        buy_trades = trades.filter(pl.col("action") == "buy")
        for volume in buy_trades["volume"].to_list():
            assert volume % 100 == 0
            assert volume > 0

    def test_scaled_total_not_exceed_available_cash(self, config: BacktestConfig) -> None:
        """缩减后所有买单的总金额不超过可用现金"""
        from unittest.mock import patch

        small_config = BacktestConfig(
            start_date=date(2024, 1, 1),
            end_date=date(2024, 1, 31),
            initial_capital=10_000.0,
            max_position_count=10,
            max_single_weight=1.0,
            cash_reserve_pct=0.1,
            rebalance_freq="signal",
        )
        simulator = PortfolioSimulator(small_config, TransactionCostModel(TransactionCostConfig()))

        oversized_weights = pl.DataFrame(
            {
                "ts_code": ["000001.SZ", "000002.SZ", "000003.SZ"],
                "signal_rank": [1.0, 2.0, 3.0],
                "weight": [0.4, 0.4, 0.4],  # 总和 1.2 > 1
            }
        )

        with patch("strategies.backtest.position_sizer.get_sizer") as mock_get_sizer:
            mock_get_sizer.return_value.compute_weights.return_value = oversized_weights
            with patch(
                "strategies.backtest.position_sizer.apply_max_weight_constraint",
                return_value=oversized_weights,
            ):
                signals = pl.DataFrame(
                    {
                        "ts_code": ["000001.SZ", "000002.SZ", "000003.SZ"],
                        "signal_rank": [1.0, 2.0, 3.0],
                    }
                )
                # 使用较低价格，确保缩减后每只股票的 volume >= 100
                quotes = self._make_quotes(["000001.SZ", "000002.SZ", "000003.SZ"], [8.0, 9.0, 10.0])

                simulator.process_day(date(2024, 1, 2), signals, quotes, is_rebalance=True)

        trades = simulator.get_results()[0]
        buy_trades = trades.filter(pl.col("action") == "buy")
        assert not buy_trades.is_empty()
        total_cost = float(buy_trades["net_amount"].sum())
        # 不超过初始资金（含佣金/滑点可能略超 available_cash 但不超过初始本金）
        assert total_cost <= 10_000.0

    def test_single_stock_not_scaled(self, config: BacktestConfig) -> None:
        """单只股票买入时不受缩减影响（权重为 1.0，total_target == available_cash）"""
        simulator = PortfolioSimulator(config, TransactionCostModel(TransactionCostConfig()))

        signals = pl.DataFrame({"ts_code": ["000001.SZ"], "signal_rank": [1.0]})
        quotes = self._make_quotes(["000001.SZ"], [10.0])

        simulator.process_day(date(2024, 1, 2), signals, quotes, is_rebalance=True)

        trades = simulator.get_results()[0]
        buy_trades = trades.filter(pl.col("action") == "buy")
        assert len(buy_trades) == 1
        # 单只股票应买入接近 available_cash 的金额
        volume = int(buy_trades["volume"][0])
        price = float(buy_trades["price"][0])
        expected_max_volume = int(1_000_000.0 / price / 100) * 100
        assert volume <= expected_max_volume
        assert volume > 0


class TestDelistedLiquidation:
    """BT-002: 退市标的清算测试"""

    @pytest.fixture
    def config(self) -> BacktestConfig:
        return BacktestConfig(
            start_date=date(2024, 1, 1),
            end_date=date(2024, 1, 31),
            initial_capital=1_000_000.0,
            max_position_count=10,
            cash_reserve_pct=0.0,
            rebalance_freq="signal",
        )

    def _make_simulator(
        self,
        config: BacktestConfig,
        stock_meta: dict[str, dict] | None = None,
    ) -> PortfolioSimulator:
        return PortfolioSimulator(
            config,
            TransactionCostModel(TransactionCostConfig()),
            stock_meta=stock_meta,
        )

    def test_delisted_position_liquidated_at_last_known_price(self, config: BacktestConfig) -> None:
        """退市标的按「最后已知价 × 回收率」强制清算，并计交易成本（BT-02）。"""
        delist_date = date(2024, 1, 15)
        stock_meta = {"000001.SZ": {"delist_date": delist_date}}
        simulator = self._make_simulator(config, stock_meta=stock_meta)

        # 模拟已建仓的持仓
        last_known_price = 10.5
        volume = 1000
        cost_basis = 10_000.0
        simulator.positions["000001.SZ"] = {
            "volume": volume,
            "cost_basis": cost_basis,
            "entry_date": date(2024, 1, 2),
            "entry_price": 10.0,
            "qfq_entry_price": 10.0,
        }
        simulator._last_known_prices["000001.SZ"] = last_known_price

        initial_cash = simulator.cash

        # exec_date >= delist_date，且当日无行情（退市后无数据）
        exec_date = date(2024, 1, 16)
        day_quotes = pl.DataFrame(
            {
                "ts_code": ["other.SZ"],
                "raw_open": [5.0],
                "raw_close": [5.0],
                "qfq_open": [5.0],
                "qfq_close": [5.0],
                "is_tradable": [True],
            }
        )

        simulator._sell_all_positions(exec_date, day_quotes)

        # 断言：持仓被移除
        assert "000001.SZ" not in simulator.positions

        # 断言：清算价 = 最后已知价 × 回收率（0.3），且按扣费后的净收入入账
        recover_price = last_known_price * config.delist_recovery_rate
        assert recover_price == pytest.approx(3.15)
        # 手工计算期望净额：fixed_bps 5bps、佣金下限 5、印花税 0.05%、过户费 0.001%
        gross_amount = 3.15 * 1000 * (1 - 5e-4)
        expected_net = gross_amount - 5 - gross_amount * 5e-4 - gross_amount * 1e-5
        assert simulator.cash == pytest.approx(initial_cash + expected_net)

        # 断言：记录了 sell 交易（D12-004: price=滑点调整后成交价，与 gross/net 同一价格）
        trades = simulator.get_results()[0]
        sell_trades = trades.filter(pl.col("action") == "sell")
        assert len(sell_trades) == 1
        assert sell_trades["ts_code"][0] == "000001.SZ"
        assert float(sell_trades["price"][0]) == pytest.approx(recover_price * (1 - 5e-4))
        assert int(sell_trades["volume"][0]) == volume
        assert float(sell_trades["net_amount"][0]) == pytest.approx(expected_net)
        assert float(sell_trades["total_cost"][0]) > 0

        # 断言：退市清算分项统计（BT-02）
        assert simulator.delist_liquidation_count == 1
        assert simulator.delist_loss_amount == pytest.approx(10.5 * volume - expected_net)

        # 断言：退市清算以结构化通道记录（MAJOR-01 起常规撮合提示不写 warnings，
        # 避免「退市清算」被误报为数据质量问题；以 exit_reason=DELISTED 的成交承载）
        assert sell_trades["exit_reason"][0] == "DELISTED"

    def test_micro_liquidation_does_not_drive_cash_negative(self, caplog) -> None:
        """D05-05: 退市强平 gross_amount=3.0 < 最低佣金 5.0 且现金为 0 时，

        净收入为负不得把现金击穿为负（否则 total_assets<=0 会让再平衡除零、
        净值指标符号反转）；现金截断到 0.0 并记录清算亏损，交易账务仍如实记录
        负净额与亏损。
        """
        config = BacktestConfig(
            start_date=date(2024, 1, 1),
            end_date=date(2024, 1, 31),
            initial_capital=1.0,
            delist_recovery_rate=1.0,
        )
        simulator = PortfolioSimulator(
            config,
            TransactionCostModel(TransactionCostConfig(slippage_bps=0.0)),
        )
        simulator.cash = 0.0
        simulator.positions["000001.SZ"] = {
            "volume": 1,
            "cost_basis": 100.0,
            "entry_date": date(2024, 1, 2),
            "entry_price": 3.0,
            "qfq_entry_price": 3.0,
            "last_ratio": 1.0,
        }
        simulator._last_known_prices["000001.SZ"] = 3.0
        assert simulator.cash == 0.0

        with caplog.at_level(logging.WARNING):
            simulator._liquidate_delisted_position("000001.SZ", simulator.positions["000001.SZ"], date(2024, 1, 16))

        assert simulator.cash == 0.0
        assert "000001.SZ" not in simulator.positions
        trades = simulator.get_results()[0]
        sell = trades.filter(pl.col("action") == "sell")
        assert len(sell) == 1
        assert float(sell["gross_amount"][0]) == pytest.approx(3.0)
        assert float(sell["net_amount"][0]) < 0.0
        assert "击穿现金下限" in caplog.text

    def test_liquidation_applies_recovery_and_cost(self) -> None:
        """BT-02: 退市清算应用可配置回收率、计交易成本，并累计分项统计。"""
        config = BacktestConfig(
            start_date=date(2024, 1, 1),
            end_date=date(2024, 1, 31),
            initial_capital=1_000_000.0,
            delist_recovery_rate=0.5,
        )
        simulator = PortfolioSimulator(config, TransactionCostModel(TransactionCostConfig()))
        last_known_price = 20.0
        volume = 100
        simulator.positions["000001.SZ"] = {
            "volume": volume,
            "cost_basis": 1_500.0,
            "entry_date": date(2024, 1, 2),
            "entry_price": 20.0,
            "qfq_entry_price": 20.0,
        }
        simulator._last_known_prices["000001.SZ"] = last_known_price

        initial_cash = simulator.cash
        simulator._liquidate_delisted_position("000001.SZ", simulator.positions["000001.SZ"], date(2024, 1, 16))

        # 清算价 = 最后已知价 × 配置回收率(0.5)
        recover_price = last_known_price * config.delist_recovery_rate
        assert recover_price == pytest.approx(10.0)
        # 成本非零（滑点+佣金+印花+过户），净额严格低于回收前的名义金额
        gross_amount = recover_price * volume * (1 - 5e-4)
        expected_net = gross_amount - 5 - gross_amount * 5e-4 - gross_amount * 1e-5
        assert simulator.cash == pytest.approx(initial_cash + expected_net)

        trades = simulator.get_results()[0]
        sell_trades = trades.filter(pl.col("action") == "sell")
        assert len(sell_trades) == 1
        assert float(sell_trades["total_cost"][0]) > 0
        # D12-004: 记录价与账务一致，均为滑点调整后成交价
        assert float(sell_trades["price"][0]) == pytest.approx(recover_price * (1 - 5e-4))
        assert float(sell_trades["gross_amount"][0]) == pytest.approx(gross_amount)

        # 分项统计
        assert simulator.delist_liquidation_count == 1
        assert simulator.delist_loss_amount == pytest.approx(last_known_price * volume - expected_net)

    def test_delisted_liquidation_uses_qfq_last_known_price(self, config: BacktestConfig) -> None:
        """清算价格使用 qfq_close（复权价）作为最后已知价，与 NAV 口径一致"""
        stock_meta = {"000002.SZ": {"delist_date": date(2024, 1, 10)}}
        simulator = self._make_simulator(config, stock_meta=stock_meta)

        # 第一天：有行情，建立最后已知价
        day1_quotes = pl.DataFrame(
            {
                "ts_code": ["000002.SZ"],
                "raw_open": [10.0],
                "raw_close": [10.2],
                "qfq_open": [10.0],
                "qfq_close": [10.5],  # qfq_close 与 raw_close 不同
                "is_tradable": [True],
            }
        )
        simulator.positions["000002.SZ"] = {
            "volume": 500,
            "cost_basis": 5_000.0,
            "entry_date": date(2024, 1, 2),
            "entry_price": 10.0,
            "qfq_entry_price": 10.0,
        }
        # 通过 _record_daily_positions 建立 _last_known_prices
        simulator._record_daily_positions(date(2024, 1, 8), day1_quotes)
        assert simulator._last_known_prices["000002.SZ"] == 10.5

        initial_cash = simulator.cash

        # 退市日：无该标的行情（用其他标的占位以保持列结构）
        delist_day_quotes = pl.DataFrame(
            {
                "ts_code": ["other.SZ"],
                "raw_open": [5.0],
                "raw_close": [5.0],
                "qfq_open": [5.0],
                "qfq_close": [5.0],
                "is_tradable": [True],
            }
        )
        simulator._sell_all_positions(date(2024, 1, 10), delist_day_quotes)

        # 断言：清算价格 = qfq_close × 回收率 = 10.5 × 0.3，且按扣费净额入账（BT-02）
        assert "000002.SZ" not in simulator.positions
        gross_amount = 10.5 * 0.3 * 500 * (1 - 5e-4)
        expected_net = gross_amount - 5 - gross_amount * 5e-4 - gross_amount * 1e-5
        assert simulator.cash == pytest.approx(initial_cash + expected_net)

    def test_delisted_no_last_known_price_falls_back_to_skip(self, config: BacktestConfig) -> None:
        """退市但无最后已知价时，兜底按临时停牌处理（保留持仓）"""
        stock_meta = {"000003.SZ": {"delist_date": date(2024, 1, 10)}}
        simulator = self._make_simulator(config, stock_meta=stock_meta)

        simulator.positions["000003.SZ"] = {
            "volume": 200,
            "cost_basis": 2_000.0,
            "entry_date": date(2024, 1, 2),
            "entry_price": 10.0,
            "qfq_entry_price": 10.0,
        }
        # 不设置 _last_known_prices

        # 用其他标的占位以保持列结构
        day_quotes = pl.DataFrame(
            {
                "ts_code": ["other.SZ"],
                "raw_open": [5.0],
                "raw_close": [5.0],
                "qfq_open": [5.0],
                "qfq_close": [5.0],
                "is_tradable": [True],
            }
        )
        simulator._sell_all_positions(date(2024, 1, 10), day_quotes)

        # 断言：持仓保留（兜底处理）
        assert "000003.SZ" in simulator.positions
        skipped = simulator.get_results()[2]
        no_quote_skips = skipped.filter(pl.col("reason") == "no_quote")
        assert len(no_quote_skips) == 1

    def test_non_delisted_stock_not_liquidated(self, config: BacktestConfig) -> None:
        """delist_date 在未来时，不触发清算（按临时停牌处理）"""
        stock_meta = {"000004.SZ": {"delist_date": date(2024, 2, 28)}}
        simulator = self._make_simulator(config, stock_meta=stock_meta)

        simulator.positions["000004.SZ"] = {
            "volume": 300,
            "cost_basis": 3_000.0,
            "entry_date": date(2024, 1, 2),
            "entry_price": 10.0,
            "qfq_entry_price": 10.0,
        }
        simulator._last_known_prices["000004.SZ"] = 10.5

        initial_cash = simulator.cash

        # exec_date < delist_date，临时停牌；用其他标的占位以保持列结构
        day_quotes = pl.DataFrame(
            {
                "ts_code": ["other.SZ"],
                "raw_open": [5.0],
                "raw_close": [5.0],
                "qfq_open": [5.0],
                "qfq_close": [5.0],
                "is_tradable": [True],
            }
        )
        simulator._sell_all_positions(date(2024, 1, 16), day_quotes)

        # 断言：持仓保留，现金不变
        assert "000004.SZ" in simulator.positions
        assert simulator.cash == initial_cash
        skipped = simulator.get_results()[2]
        assert len(skipped.filter(pl.col("reason") == "no_quote")) == 1

    def test_stock_without_meta_treated_as_suspended(self, config: BacktestConfig) -> None:
        """stock_meta 中无该标的记录时，按临时停牌处理（不影响现有行为）"""
        simulator = self._make_simulator(config, stock_meta={})

        simulator.positions["000005.SZ"] = {
            "volume": 100,
            "cost_basis": 1_000.0,
            "entry_date": date(2024, 1, 2),
            "entry_price": 10.0,
            "qfq_entry_price": 10.0,
        }
        simulator._last_known_prices["000005.SZ"] = 10.5

        initial_cash = simulator.cash
        # 用其他标的占位以保持列结构
        day_quotes = pl.DataFrame(
            {
                "ts_code": ["other.SZ"],
                "raw_open": [5.0],
                "raw_close": [5.0],
                "qfq_open": [5.0],
                "qfq_close": [5.0],
                "is_tradable": [True],
            }
        )
        simulator._sell_all_positions(date(2024, 1, 16), day_quotes)

        # 断言：持仓保留，现金不变（与原有 no_quote 行为一致）
        assert "000005.SZ" in simulator.positions
        assert simulator.cash == initial_cash

    def test_c1_delisted_liquidated_on_non_rebalance_day(self, config: BacktestConfig) -> None:
        """D1-C1: 退市清算不依赖再平衡节奏——非再平衡日（rebalance_freq=signal 的空信号日）也清算。

        修复前 process_day 只在 is_rebalance 时触发调仓，退市持仓会按最后已知价长期计入 NAV；
        修复后每个交易日先 _liquidate_delisted_on 结清已退市无报价持仓。
        """
        delist_date = date(2024, 1, 15)
        stock_meta = {"000001.SZ": {"delist_date": delist_date}}
        simulator = self._make_simulator(config, stock_meta=stock_meta)

        last_known_price = 10.5
        volume = 1000
        simulator.positions["000001.SZ"] = {
            "volume": volume,
            "cost_basis": 10_000.0,
            "entry_date": date(2024, 1, 2),
            "entry_price": 10.0,
            "qfq_entry_price": 10.0,
        }
        simulator._last_known_prices["000001.SZ"] = last_known_price

        initial_cash = simulator.cash
        # 退市当日无报价（用其他标的占位），空信号且非再平衡：_liquidate_delisted_on 当日即清算
        no_quote_day = pl.DataFrame(
            {
                "ts_code": ["other.SZ"],
                "raw_open": [5.0],
                "raw_close": [5.0],
                "qfq_open": [5.0],
                "qfq_close": [5.0],
                "is_tradable": [True],
            }
        )
        simulator.process_day(delist_date, pl.DataFrame(), no_quote_day, is_rebalance=False)

        # 持仓当日即被清算移除
        assert "000001.SZ" not in simulator.positions
        trades = simulator.get_results()[0]
        delist_trades = trades.filter(pl.col("exit_reason") == "DELISTED")
        assert len(delist_trades) == 1
        assert delist_trades["ts_code"][0] == "000001.SZ"

        # 清算价 = 最后已知价 × 回收率，按扣费净额入账
        recover_price = last_known_price * config.delist_recovery_rate
        gross_amount = recover_price * volume * (1 - 5e-4)
        expected_net = gross_amount - 5 - gross_amount * 5e-4 - gross_amount * 1e-5
        assert simulator.cash == pytest.approx(initial_cash + expected_net)
        # 分项统计
        assert simulator.delist_liquidation_count == 1
        assert simulator.delist_loss_amount == pytest.approx(last_known_price * volume - expected_net)

        # T+1..T+n 后续交易日 positions 均不含该标的，且不重复清算
        for d in (date(2024, 1, 16), date(2024, 1, 17), date(2024, 1, 18)):
            simulator.process_day(d, pl.DataFrame(), no_quote_day, is_rebalance=False)
        assert simulator.delist_liquidation_count == 1
        for row in simulator.get_results()[1].iter_rows(named=True):
            assert "000001.SZ" not in row["positions"]

    def test_c1_delisted_with_quote_during_processing_not_forced(self, config: BacktestConfig) -> None:
        """D1-C1 对照：退市整理期仍有报价时不强制清算，持仓走正常路径保留。"""
        delist_date = date(2024, 1, 15)
        stock_meta = {"000002.SZ": {"delist_date": delist_date}}
        simulator = self._make_simulator(config, stock_meta=stock_meta)

        simulator.positions["000002.SZ"] = {
            "volume": 500,
            "cost_basis": 5_000.0,
            "entry_date": date(2024, 1, 2),
            "entry_price": 10.0,
            "qfq_entry_price": 10.0,
        }
        simulator._last_known_prices["000002.SZ"] = 10.5

        # 退市整理期该标的仍有报价（is_tradable=True）：_liquidate_delisted_on 跳过，持仓保留
        trading_day = pl.DataFrame(
            {
                "ts_code": ["000002.SZ"],
                "raw_open": [10.0],
                "raw_close": [10.2],
                "qfq_open": [10.0],
                "qfq_close": [10.5],
                "is_tradable": [True],
            }
        )
        simulator.process_day(delist_date, pl.DataFrame(), trading_day, is_rebalance=False)

        assert "000002.SZ" in simulator.positions
        assert simulator.delist_liquidation_count == 0
        # 未触发 DELISTED 强制清算交易（非再平衡日无任何成交）
        trades = simulator.get_results()[0]
        assert trades.is_empty()


class TestSuspendedMarketValueEstimation:
    """BT-002: 临时停牌标的市值估算测试"""

    @pytest.fixture
    def config(self) -> BacktestConfig:
        return BacktestConfig(
            start_date=date(2024, 1, 1),
            end_date=date(2024, 1, 31),
            initial_capital=1_000_000.0,
            max_position_count=10,
            cash_reserve_pct=0.0,
            rebalance_freq="signal",
        )

    def test_suspended_position_kept_and_valued_at_last_known_price(self, config: BacktestConfig) -> None:
        """临时停牌标的保留持仓，市值用最后已知价估算，不触发卖出"""
        # delist_date 为 None（未退市）
        stock_meta = {"000001.SZ": {"delist_date": None}}
        simulator = PortfolioSimulator(
            replace(config, on_empty_signal="liquidate"),
            TransactionCostModel(TransactionCostConfig()),
            stock_meta=stock_meta,
        )

        last_known_price = 12.0
        volume = 800
        cost_basis = 8_000.0
        simulator.positions["000001.SZ"] = {
            "volume": volume,
            "cost_basis": cost_basis,
            "entry_date": date(2024, 1, 2),
            "entry_price": 10.0,
            "qfq_entry_price": 10.0,
        }
        simulator._last_known_prices["000001.SZ"] = last_known_price

        initial_cash = simulator.cash

        # 当日无该标的行情（临时停牌）；用其他标的占位以保持列结构
        day_quotes = pl.DataFrame(
            {
                "ts_code": ["other.SZ"],
                "raw_open": [5.0],
                "raw_close": [5.0],
                "qfq_open": [5.0],
                "qfq_close": [5.0],
                "is_tradable": [True],
            }
        )

        # 调用 process_day（is_rebalance=True 触发卖出尝试）
        simulator.process_day(date(2024, 1, 16), pl.DataFrame(), day_quotes, is_rebalance=True)

        # 断言：持仓保留
        assert "000001.SZ" in simulator.positions

        # 断言：现金不变（未触发卖出）
        assert simulator.cash == initial_cash

        # 断言：记录了 no_quote skip
        skipped = simulator.get_results()[2]
        no_quote_skips = skipped.filter(pl.col("reason") == "no_quote")
        assert len(no_quote_skips) == 1
        assert no_quote_skips["direction"][0] == "sell"

        # 断言：_record_daily_positions 用最后已知价估算市值
        positions_history = simulator.get_results()[1]
        last_day = positions_history.row(-1, named=True)
        assert last_day["trade_date"] == date(2024, 1, 16)
        pos_detail = last_day["positions"]["000001.SZ"]
        assert pos_detail["estimated"] is True
        assert pos_detail["market_value"] == volume * last_known_price

        # 断言：total_value 包含估算市值
        expected_total = initial_cash + volume * last_known_price
        assert last_day["total_value"] == expected_total

    @pytest.mark.parametrize("bad_qfq_close", [0.0, -1.0])
    def test_non_positive_qfq_close_treated_as_missing(self, config: BacktestConfig, bad_qfq_close: float) -> None:
        """D12-004: 0/负 qfq_close 不得写入最后已知价，按缺失估值（防止负市值）。"""
        simulator = PortfolioSimulator(config, TransactionCostModel(TransactionCostConfig()))
        simulator.positions["000001.SZ"] = {
            "volume": 800,
            "cost_basis": 8_000.0,
            "entry_date": date(2024, 1, 2),
            "entry_price": 10.0,
            "qfq_entry_price": 10.0,
        }
        simulator._last_known_prices["000001.SZ"] = 12.0
        day_quotes = pl.DataFrame(
            {
                "ts_code": ["000001.SZ"],
                "raw_close": [10.0],
                "qfq_close": [bad_qfq_close],
                "qfq_open": [10.0],
                "raw_open": [10.0],
                "is_tradable": [True],
            }
        )

        simulator._record_daily_positions(date(2024, 1, 16), day_quotes)

        assert simulator._last_known_prices["000001.SZ"] == 12.0
        last_day = simulator.positions_list[-1]
        assert last_day["positions"]["000001.SZ"]["estimated"] is True
        assert last_day["positions"]["000001.SZ"]["market_value"] == 800 * 12.0
        assert last_day["total_value"] == simulator.cash + 800 * 12.0

    def test_c1_long_suspension_guard_warns_after_threshold(self, config: BacktestConfig) -> None:
        """D1-C1: 长停（临时停牌）可见性护栏——连续 estimated 估值超阈值追加 warning。"""
        stock_meta = {"000001.SZ": {"delist_date": None}}  # 未退市，属长期停牌
        simulator = PortfolioSimulator(
            config,
            TransactionCostModel(TransactionCostConfig()),
            stock_meta=stock_meta,
        )
        simulator.positions["000001.SZ"] = {
            "volume": 800,
            "cost_basis": 8_000.0,
            "entry_date": date(2024, 1, 2),
            "entry_price": 10.0,
            "qfq_entry_price": 10.0,
        }
        simulator._last_known_prices["000001.SZ"] = 12.0
        # 预置 29 天连续估值，模拟已按最后已知价估值的停牌天数（阈值 30 边界前）
        simulator._stale_estimate_days["000001.SZ"] = 29
        assert not any("suspension" in w for w in simulator.warnings)

        day_quotes = pl.DataFrame(
            {
                "ts_code": ["other.SZ"],
                "raw_open": [5.0],
                "raw_close": [5.0],
                "qfq_open": [5.0],
                "qfq_close": [5.0],
                "is_tradable": [True],
            }
        )
        # 第 30 个交易日 → 触发告警
        simulator.process_day(date(2024, 1, 30), pl.DataFrame(), day_quotes, is_rebalance=False)
        assert simulator._stale_estimate_days["000001.SZ"] == 30
        assert any("suspension" in w for w in simulator.warnings)
        # 持仓保留（长停不清算）
        assert "000001.SZ" in simulator.positions

        # 再次调用不复发重复告警（每标的仅一次）
        simulator.process_day(date(2024, 1, 31), pl.DataFrame(), day_quotes, is_rebalance=False)
        suspension_count = sum(1 for w in simulator.warnings if "suspension" in w)
        assert suspension_count == 1

    def test_bt03_major02_data_gap_warns_first_day_not_suspension(self, config: BacktestConfig) -> None:
        """BT-03 MAJOR-02: 持仓股不在 suspend_d 且无当日行情 → 数据缺口，首日即告警（非停牌）。

        修复前无行情一律按停牌处理并等待 30 天才告警，本地数据缺口被伪装成合法停牌（R21）。
        修复后提供 suspended_keys 时，未命中且无当日行情 → data_gap，首日（阈值 1）即告警。
        """
        simulator = PortfolioSimulator(
            config,
            TransactionCostModel(TransactionCostConfig()),
            # 该股当日不在停牌集合（集合内是另一只标的）
            suspended_keys={("000002.SZ", date(2024, 1, 30))},
        )
        simulator.positions["000001.SZ"] = {
            "volume": 800,
            "cost_basis": 8_000.0,
            "entry_date": date(2024, 1, 2),
            "entry_price": 10.0,
            "qfq_entry_price": 10.0,
        }
        simulator._last_known_prices["000001.SZ"] = 12.0

        # day_quotes 不含 000001.SZ → 无当日行情
        simulator.process_day(date(2024, 1, 30), pl.DataFrame(), pl.DataFrame(), is_rebalance=False)

        assert simulator._stale_estimate_days["000001.SZ"] == 1
        assert any("data_gap" in w and "000001.SZ" in w for w in simulator.warnings)
        assert not any("suspension" in w for w in simulator.warnings)

    def test_bt03_major02_suspended_day_keeps_threshold(self, config: BacktestConfig) -> None:
        """BT-03 MAJOR-02: 持仓股当日在 suspend_d 中 → 正常停牌，首日不告警（维持 30 天阈值）。"""
        sim_date = date(2024, 1, 30)
        simulator = PortfolioSimulator(
            config,
            TransactionCostModel(TransactionCostConfig()),
            suspended_keys={("000001.SZ", sim_date)},
        )
        simulator.positions["000001.SZ"] = {
            "volume": 800,
            "cost_basis": 8_000.0,
            "entry_date": date(2024, 1, 2),
            "entry_price": 10.0,
            "qfq_entry_price": 10.0,
        }
        simulator._last_known_prices["000001.SZ"] = 12.0

        simulator.process_day(sim_date, pl.DataFrame(), pl.DataFrame(), is_rebalance=False)

        assert simulator._stale_estimate_days["000001.SZ"] == 1
        assert simulator.warnings == []

    def test_suspended_position_does_not_record_sell_trade(self, config: BacktestConfig) -> None:
        """临时停牌标的不会记录 sell 交易"""
        stock_meta = {"000002.SZ": {"delist_date": None}}
        simulator = PortfolioSimulator(
            config,
            TransactionCostModel(TransactionCostConfig()),
            stock_meta=stock_meta,
        )

        simulator.positions["000002.SZ"] = {
            "volume": 500,
            "cost_basis": 5_000.0,
            "entry_date": date(2024, 1, 2),
            "entry_price": 10.0,
            "qfq_entry_price": 10.0,
        }
        simulator._last_known_prices["000002.SZ"] = 11.0

        # 用其他标的占位以保持列结构
        day_quotes = pl.DataFrame(
            {
                "ts_code": ["other.SZ"],
                "raw_open": [5.0],
                "raw_close": [5.0],
                "qfq_open": [5.0],
                "qfq_close": [5.0],
                "is_tradable": [True],
            }
        )
        simulator.process_day(date(2024, 1, 16), pl.DataFrame(), day_quotes, is_rebalance=True)

        trades = simulator.get_results()[0]
        # 不应产生任何 sell 交易
        if not trades.is_empty():
            sell_trades = trades.filter(pl.col("action") == "sell")
            assert len(sell_trades) == 0


class TestPartitionByLookupEquivalence:
    """Verify partition_by-based quotes_by_code lookup (PERF-C3) produces identical
    results to the original per-ts_code filter in PortfolioSimulator methods."""

    @pytest.fixture
    def config(self) -> BacktestConfig:
        return BacktestConfig(
            start_date=date(2024, 1, 1),
            end_date=date(2024, 1, 31),
            initial_capital=1_000_000.0,
            max_position_count=10,
            cash_reserve_pct=0.0,
            rebalance_freq="signal",
        )

    def _make_quotes(self, ts_codes: list[str], prices: list[float]) -> pl.DataFrame:
        return pl.DataFrame(
            {
                "ts_code": ts_codes,
                "raw_open": prices,
                "raw_close": prices,
                "qfq_open": prices,
                "qfq_close": prices,
                "is_tradable": [True] * len(ts_codes),
            }
        )

    def test_sell_all_positions_with_missing_ts_code(self, config: BacktestConfig) -> None:
        """_sell_all_positions handles a position whose ts_code is not in day_quotes.
        The partition_by lookup returns None, which is handled like an empty filter result.
        """
        simulator = PortfolioSimulator(config, TransactionCostModel(TransactionCostConfig()))
        simulator.positions["MISSING.SZ"] = {
            "volume": 100,
            "cost_basis": 1_000.0,
            "entry_date": date(2024, 1, 2),
            "entry_price": 10.0,
            "qfq_entry_price": 10.0,
        }
        # day_quotes has a different ts_code, so MISSING.SZ is absent
        day_quotes = self._make_quotes(["OTHER.SZ"], [5.0])

        simulator._sell_all_positions(date(2024, 1, 10), day_quotes)

        # Position retained (no_quote skip, not delisted)
        assert "MISSING.SZ" in simulator.positions
        skipped = simulator.get_results()[2]
        no_quote_skips = skipped.filter(pl.col("reason") == "no_quote")
        assert len(no_quote_skips) == 1
        assert no_quote_skips["direction"][0] == "sell"

    def test_sell_all_positions_with_present_ts_code(self, config: BacktestConfig) -> None:
        """_sell_all_positions sells a position whose ts_code IS in day_quotes."""
        simulator = PortfolioSimulator(config, TransactionCostModel(TransactionCostConfig()))
        simulator.positions["000001.SZ"] = {
            "volume": 100,
            "cost_basis": 1_000.0,
            "entry_date": date(2024, 1, 2),
            "entry_price": 10.0,
            "qfq_entry_price": 10.0,
        }
        day_quotes = self._make_quotes(["000001.SZ"], [12.0])

        simulator._sell_all_positions(date(2024, 1, 10), day_quotes)

        assert "000001.SZ" not in simulator.positions
        trades = simulator.get_results()[0]
        sell_trades = trades.filter(pl.col("action") == "sell")
        assert len(sell_trades) == 1
        assert sell_trades["ts_code"][0] == "000001.SZ"

    def test_record_daily_positions_with_missing_ts_code(self, config: BacktestConfig) -> None:
        """_record_daily_positions uses last_known_price for a position whose ts_code
        is absent from day_quotes (None from partition_by lookup -> else branch)."""
        simulator = PortfolioSimulator(config, TransactionCostModel(TransactionCostConfig()))
        simulator.positions["MISSING.SZ"] = {
            "volume": 100,
            "cost_basis": 1_000.0,
            "entry_date": date(2024, 1, 2),
            "entry_price": 10.0,
            "qfq_entry_price": 10.0,
        }
        simulator._last_known_prices["MISSING.SZ"] = 11.0
        day_quotes = self._make_quotes(["OTHER.SZ"], [5.0])

        simulator._record_daily_positions(date(2024, 1, 10), day_quotes)

        positions_history = simulator.get_results()[1]
        last_day = positions_history.row(-1, named=True)
        pos_detail = last_day["positions"]["MISSING.SZ"]
        assert pos_detail["estimated"] is True
        assert pos_detail["market_value"] == 100 * 11.0

    def test_record_daily_positions_with_present_ts_code(self, config: BacktestConfig) -> None:
        """_record_daily_positions uses qfq_close from day_quotes when ts_code is present."""
        simulator = PortfolioSimulator(config, TransactionCostModel(TransactionCostConfig()))
        simulator.positions["000001.SZ"] = {
            "volume": 100,
            "cost_basis": 1_000.0,
            "entry_date": date(2024, 1, 2),
            "entry_price": 10.0,
            "qfq_entry_price": 10.0,
        }
        day_quotes = self._make_quotes(["000001.SZ"], [12.0])

        simulator._record_daily_positions(date(2024, 1, 10), day_quotes)

        positions_history = simulator.get_results()[1]
        last_day = positions_history.row(-1, named=True)
        pos_detail = last_day["positions"]["000001.SZ"]
        assert "estimated" not in pos_detail
        assert pos_detail["market_value"] == 100 * 12.0
        assert simulator._last_known_prices["000001.SZ"] == 12.0

    def test_empty_day_quotes_does_not_crash(self, config: BacktestConfig) -> None:
        """An empty day_quotes DataFrame should not crash any of the three methods."""
        simulator = PortfolioSimulator(config, TransactionCostModel(TransactionCostConfig()))
        simulator.positions["000001.SZ"] = {
            "volume": 100,
            "cost_basis": 1_000.0,
            "entry_date": date(2024, 1, 2),
            "entry_price": 10.0,
            "qfq_entry_price": 10.0,
        }
        simulator._last_known_prices["000001.SZ"] = 10.5
        empty_quotes = pl.DataFrame()

        # All three methods should handle empty day_quotes gracefully
        simulator._sell_all_positions(date(2024, 1, 10), empty_quotes)
        simulator._record_daily_positions(date(2024, 1, 10), empty_quotes)

        # Position retained (no_quote skip)
        assert "000001.SZ" in simulator.positions
        skipped = simulator.get_results()[2]
        assert len(skipped.filter(pl.col("reason") == "no_quote")) == 1

    def test_partition_by_lookup_matches_filter_for_ts_code(self) -> None:
        """Directly verify partition_by ts_code lookup returns same DataFrame as filter."""
        df = pl.DataFrame(
            {
                "ts_code": ["A", "B", "A", "B"],
                "val": [1, 2, 3, 4],
            }
        )

        by_code = {k[0]: v for k, v in df.partition_by("ts_code", as_dict=True).items()}

        for code in ["A", "B"]:
            filter_result = df.filter(pl.col("ts_code") == code)
            partition_result = by_code.get(code)
            assert partition_result is not None
            assert filter_result.equals(partition_result)

        # Missing code: filter returns empty with schema, get returns None
        assert by_code.get("MISSING") is None
        missing_filter = df.filter(pl.col("ts_code") == "MISSING")
        assert missing_filter.is_empty()


class TestAdjustedUnitsContract:
    """UIR-F11-002：复权单位（账面）与名义股数（真实成交）的换算契约。

    复权价不是真实成交价——整手、费用、参与率必须用名义价 × 名义股数；
    账面持仓/NAV 仍以复权单位 × 复权价计价，二者靠 qfq_ratio 互换。
    """

    @staticmethod
    def _make_simulator(
        *,
        initial_capital: float = 1_000_000.0,
        cash_reserve_pct: float = 0.0,
        cost_config: TransactionCostConfig | None = None,
    ) -> PortfolioSimulator:
        config = BacktestConfig(
            start_date=date(2024, 1, 1),
            end_date=date(2024, 1, 31),
            initial_capital=initial_capital,
            max_position_count=1,
            cash_reserve_pct=cash_reserve_pct,
            max_single_weight=1.0,
        )
        return PortfolioSimulator(config, TransactionCostModel(cost_config or TransactionCostConfig(slippage_bps=0.0)))

    @staticmethod
    def _quote(raw_price: float, qfq_ratio: float | None, *, avg_daily_volume: float | None = None) -> pl.DataFrame:
        columns: dict = {
            "ts_code": ["000001.SZ"],
            "raw_open": [raw_price],
            "raw_close": [raw_price],
            "qfq_open": [raw_price * (qfq_ratio or 1.0)],
            "qfq_close": [raw_price * (qfq_ratio or 1.0)],
            "qfq_ratio": [qfq_ratio],
            "is_tradable": [True],
        }
        if avg_daily_volume is not None:
            columns["avg_daily_volume"] = [avg_daily_volume]
        return pl.DataFrame(columns)

    def test_lot_rounding_uses_raw_price_and_nominal_shares(self) -> None:
        """GWT：raw=10、ratio=2、目标 1500 → 成交 100 名义股、gross=1000。

        旧实现按 qfq 价 20 取整得 0 股（lot_size_indivisible），把可成交的 100 股误判为买不起。
        """
        simulator = self._make_simulator(initial_capital=1_500.0)
        signals = pl.DataFrame({"ts_code": ["000001.SZ"], "signal_rank": [1.0]})

        simulator.process_day(date(2024, 1, 2), signals, self._quote(10.0, 2.0), is_rebalance=True)

        trades = simulator.get_results()[0]
        buy = trades.filter(pl.col("action") == "buy")
        assert not buy.is_empty()
        assert buy["volume"][0] == 100
        assert buy["price"][0] == pytest.approx(10.0)
        assert buy["gross_amount"][0] == pytest.approx(1_000.0)
        # 口径标记：新结果的 volume 是名义股数；历史结果无该列（复权单位）
        assert buy["volume_unit"][0] == "nominal_shares"

        skipped = simulator.get_results()[2]
        assert skipped.is_empty()

        # 账面仍是复权单位：100 名义股 / ratio 2 = 50 复权单位，市值 50×20=1000
        pos = simulator.positions["000001.SZ"]
        assert pos["volume"] == pytest.approx(50.0)
        detail = simulator.get_results()[1].row(-1, named=True)["positions"]["000001.SZ"]
        assert detail["adjusted_units"] == pytest.approx(50.0)
        assert detail["volume"] == pytest.approx(100.0)
        assert detail["market_value"] == pytest.approx(1_000.0)

    def test_nominal_shares_and_cashflow_invariant_to_normalization_base(
        self,
    ) -> None:
        """相同 raw 路径、不同归一化基准（ratio 1 vs 2）→ 名义股数与人民币现金流一致。"""
        signals = pl.DataFrame({"ts_code": ["000001.SZ"], "signal_rank": [1.0]})

        ratio_one = self._make_simulator(cash_reserve_pct=0.1)
        ratio_one.process_day(date(2024, 1, 2), signals, self._quote(10.0, 1.0), is_rebalance=True)

        ratio_two = self._make_simulator(cash_reserve_pct=0.1)
        ratio_two.process_day(date(2024, 1, 2), signals, self._quote(10.0, 2.0), is_rebalance=True)

        buy_one = ratio_one.get_results()[0].filter(pl.col("action") == "buy").row(0, named=True)
        buy_two = ratio_two.get_results()[0].filter(pl.col("action") == "buy").row(0, named=True)

        assert buy_one["volume"] == buy_two["volume"]
        assert buy_one["price"] == pytest.approx(buy_two["price"])
        assert buy_one["gross_amount"] == pytest.approx(buy_two["gross_amount"])
        assert buy_one["net_amount"] == pytest.approx(buy_two["net_amount"])
        assert ratio_one.cash == pytest.approx(ratio_two.cash)

        # 复权单位随基准不同，但市值（真实金额）一致
        pos_one = ratio_one.get_results()[1].row(-1, named=True)["positions"]["000001.SZ"]
        pos_two = ratio_two.get_results()[1].row(-1, named=True)["positions"]["000001.SZ"]
        assert pos_one["adjusted_units"] == pytest.approx(pos_two["adjusted_units"] * 2)
        assert pos_one["market_value"] == pytest.approx(pos_two["market_value"])

    def test_slippage_participation_uses_nominal_shares(self) -> None:
        """参与率分母是名义股数：名义均量 10000、成交 100 股 → participation=0.01。

        volume_ratio 模型下 slippage = 5bps × (1 + 0.01×10) = 55bps。
        若误用复权单位（ratio=2 → 50），参与率减半，滑点会被系统性低估。
        """
        cost_config = TransactionCostConfig(slippage_model="volume_ratio", slippage_bps=5.0)
        simulator = self._make_simulator(initial_capital=1_500.0, cost_config=cost_config)
        signals = pl.DataFrame({"ts_code": ["000001.SZ"], "signal_rank": [1.0]})

        simulator.process_day(
            date(2024, 1, 2),
            signals,
            self._quote(10.0, 2.0, avg_daily_volume=10_000.0),
            is_rebalance=True,
        )

        buy = simulator.get_results()[0].filter(pl.col("action") == "buy")
        assert not buy.is_empty()
        assert buy["volume"][0] == 100
        expected_price = 10.0 * (1 + 5.0 / 10000 * (1 + (100 / 10_000) * 10))
        assert buy["price"][0] == pytest.approx(expected_price, rel=1e-9)

    def test_missing_ratio_skips_instead_of_faking_one(self) -> None:
        """ratio 缺失时跳过撮合（reason=missing_qfq_ratio），不伪造 ratio=1 成交（R21）。"""
        simulator = self._make_simulator(cash_reserve_pct=0.1)
        signals = pl.DataFrame({"ts_code": ["000001.SZ"], "signal_rank": [1.0]})
        initial_cash = simulator.cash

        simulator.process_day(date(2024, 1, 2), signals, self._quote(10.0, None), is_rebalance=True)

        assert simulator.positions == {}
        assert simulator.cash == initial_cash
        skipped = simulator.get_results()[2]
        missing = skipped.filter(pl.col("reason") == "missing_qfq_ratio")
        assert len(missing) == 1
        assert missing["direction"][0] == "buy"

    def test_partial_sell_after_buy_uses_nominal_shares_and_min_commission(self) -> None:
        """买入 200 名义股（ratio=2）后部分减持 100 股：成交与费用按真实人民币金额。

        最低佣金以名义成交额判定；若误用 qfq 价或复权单位，费用基准会失真。
        """
        cost_config = TransactionCostConfig(slippage_bps=0.0)
        cost_model = TransactionCostModel(cost_config)
        simulator = self._make_simulator(cost_config=cost_config)

        buy_quote = self._quote(10.0, 2.0)
        # D4-03：budget 是「含费用支出的可动用现金上限」，现金充足时传现金余额，
        # 避免把目标金额当作硬上限而让最低佣金把 200 股挤成 100 股。
        simulator._buy_to_target(date(2024, 1, 2), {"000001.SZ": 2_000.0}, {"000001.SZ": buy_quote}, simulator.cash)

        buy = simulator.get_results()[0].filter(pl.col("action") == "buy")
        assert buy["volume"][0] == 200
        assert buy["price"][0] == pytest.approx(10.0)
        buy_cost = cost_model.calculate(price=10.0, volume=200, is_buy=True, trade_date=date(2024, 1, 2))
        assert buy["net_amount"][0] == pytest.approx(buy_cost.net_amount)
        assert buy_cost.commission == pytest.approx(5.0)  # 2000 元成交额触发最低佣金
        cash_after_buy = simulator.cash

        simulator._sell_position_to_value(date(2024, 1, 3), "000001.SZ", self._quote(10.0, 2.0), 1_000.0)

        sell = simulator.get_results()[0].filter(pl.col("action") == "sell")
        assert sell["volume"][0] == 100  # 名义股数（真实可卖股数）
        assert sell["price"][0] == pytest.approx(10.0)  # 成交价用名义价（raw）
        sell_cost = cost_model.calculate(price=10.0, volume=100, is_buy=False, trade_date=date(2024, 1, 3))
        assert sell["net_amount"][0] == pytest.approx(sell_cost.net_amount)
        assert sell_cost.commission == pytest.approx(5.0)

        # 现金为真实人民币口径：与复权归一化基准无关
        assert simulator.cash == pytest.approx(cash_after_buy + sell_cost.net_amount)
        # 剩余 100 名义股 = 50 复权单位（ratio=2）
        assert simulator.positions["000001.SZ"]["volume"] == pytest.approx(50.0)

    def test_fractional_nominal_holding_full_liquidation_no_residual(self) -> None:
        """D05-04：ratio=1.0325 时名义持仓 1032.5，目标归零须全清、不留碎股。

        旧实现 int(1032.5)=1032 与整手取整只卖出 1000（或 1032）股，永久残留
        0.5~32.5 股碎股占槽位。修复后按容差判定全清并复用 _sell_position，
        交易量取完整名义股数 1032.5。
        """
        simulator = self._make_simulator(cash_reserve_pct=0.1)
        simulator.cash = 0.0
        simulator.positions["000001.SZ"] = {
            "volume": 1000.0,
            "cost_basis": 10000.0,
            "entry_date": date(2024, 1, 1),
            "entry_price": 10.0,
            "qfq_entry_price": 10.0,
        }

        simulator._sell_position_to_value(date(2024, 1, 2), "000001.SZ", self._quote(10.0, 1.0325), 0.0)

        assert "000001.SZ" not in simulator.positions  # 彻底移除，无残留碎股
        sells = [t for t in simulator.trades_list if t["action"] == "sell"]
        assert len(sells) == 1
        assert sells[0]["volume"] == pytest.approx(1032.5)  # 完整名义股数
        assert sells[0]["price"] == pytest.approx(10.0)
        assert sells[0]["realized_pnl"] == pytest.approx(sells[0]["net_amount"] - 10000.0)
        assert simulator.cash == pytest.approx(sells[0]["net_amount"])

    def test_fractional_nominal_holding_partial_sell_keeps_lot_rule(self) -> None:
        """D05-04：非整数持仓上的正常部分减持仍按主板 100 股整手，不清仓。"""
        simulator = self._make_simulator(cash_reserve_pct=0.1)
        simulator.cash = 0.0
        simulator.positions["000001.SZ"] = {
            "volume": 1000.0,
            "cost_basis": 10000.0,
            "entry_date": date(2024, 1, 1),
            "entry_price": 10.0,
            "qfq_entry_price": 10.0,
        }

        # 名义市值 1032.5×10=10325，目标 5325 → 减持 500 名义股（整手）
        simulator._sell_position_to_value(date(2024, 1, 2), "000001.SZ", self._quote(10.0, 1.0325), 5325.0)

        sells = [t for t in simulator.trades_list if t["action"] == "sell"]
        assert len(sells) == 1
        assert sells[0]["volume"] == 500
        pos = simulator.positions["000001.SZ"]
        remaining_fraction = 1.0 - 500 / 1032.5
        assert pos["volume"] == pytest.approx(1000.0 * remaining_fraction)
        assert pos["cost_basis"] == pytest.approx(10000.0 * remaining_fraction)

    def test_fractional_nominal_holding_star_board_full_liquidation(self) -> None:
        """D05-04：科创板非整数名义持仓目标归零同样全清（零股一次性卖出）。"""
        simulator = self._make_simulator(cash_reserve_pct=0.1)
        simulator.cash = 0.0
        simulator.positions["688001.SH"] = {
            "volume": 1000.0,
            "cost_basis": 10000.0,
            "entry_date": date(2024, 1, 1),
            "entry_price": 10.0,
            "qfq_entry_price": 10.0,
        }
        quote = self._quote(10.0, 1.0325).with_columns(pl.lit("688001.SH").alias("ts_code"))

        simulator._sell_position_to_value(date(2024, 1, 2), "688001.SH", quote, 0.0)

        assert "688001.SH" not in simulator.positions
        sells = [t for t in simulator.trades_list if t["action"] == "sell"]
        assert len(sells) == 1
        assert sells[0]["volume"] == pytest.approx(1032.5)


class TestBoardLotRules:
    """D4-04②：主板 100 股整手 / 科创板 200 股起、1 股递增的申报股数规则。"""

    @pytest.mark.parametrize(
        ("ts_code", "raw", "expected"),
        [
            ("000001.SZ", 99, 0),
            ("000001.SZ", 150, 100),
            ("000001.SZ", 199, 100),
            ("000001.SZ", 200, 200),
            ("600000.SH", 250, 200),
            ("688001.SH", 199, 0),
            ("688001.SH", 200, 200),
            ("688001.SH", 250, 250),
            ("689009.SH", 1_000_000, 1_000_000),
            ("688001.SH", 1_000_001, 1_000_000),
        ],
    )
    def test_round_buy_volume(self, ts_code: str, raw: int, expected: int) -> None:
        from strategies.backtest.portfolio import round_buy_volume

        assert round_buy_volume(ts_code, raw) == expected

    @pytest.mark.parametrize(
        ("ts_code", "desired", "holding", "expected"),
        [
            # 主板：整手
            ("000001.SZ", 60, 1000, 0),
            ("000001.SZ", 150, 1000, 100),
            ("000001.SZ", 260, 1000, 200),
            ("000001.SZ", 499, 1000, 400),
            ("000001.SZ", 1000, 1000, 1000),
            # 主板：持仓纯零股，无法部分减持
            ("000001.SZ", 60, 80, 0),
            ("000001.SZ", 80, 80, 80),
            # 主板：非整数名义持仓（qfq 换算产生碎股）
            # D05-04：目标减持量覆盖全部持仓 → 返回 int(holding)，调用方路由到
            # _sell_position 按完整名义股数全清；容差内（1e-9）同样视为全清。
            ("000001.SZ", 1032.5, 1032.5, 1032),
            ("000001.SZ", 1032.4999999995, 1032.5, 1032),
            # 明显低于持仓 → 仍按 100 股整数倍部分减持
            ("000001.SZ", 1032.4, 1032.5, 1000),
            # 科创板：1 股递增
            ("688001.SH", 60, 500, 0),
            ("688001.SH", 260, 500, 260),
            ("688001.SH", 500, 500, 500),
            # 科创板：非整数名义持仓全清 → 调用方路由到 _sell_position
            ("688001.SH", 1032.5, 1032.5, 1032),
            # 科创板：非整数持仓上的部分减持仍按 1 股递增
            ("688001.SH", 250.7, 1032.5, 250),
            # 科创板：持仓不足 200 股，无法部分减持
            ("688001.SH", 60, 150, 0),
            ("688001.SH", 150, 150, 150),
        ],
    )
    def test_round_partial_sell_volume(self, ts_code: str, desired: float, holding: float, expected: int) -> None:
        from strategies.backtest.portfolio import round_partial_sell_volume

        assert round_partial_sell_volume(ts_code, desired, holding) == expected

    @staticmethod
    def _simulator() -> PortfolioSimulator:
        config = BacktestConfig(
            start_date=date(2024, 1, 1),
            end_date=date(2024, 1, 31),
            initial_capital=100_000.0,
            max_position_count=1,
            cash_reserve_pct=0.0,
            max_single_weight=1.0,
        )
        return PortfolioSimulator(config, TransactionCostModel(TransactionCostConfig(slippage_bps=0.0)))

    @staticmethod
    def _quote(ts_code: str, price: float = 10.0) -> pl.DataFrame:
        return pl.DataFrame(
            {
                "ts_code": [ts_code],
                "raw_open": [price],
                "raw_close": [price],
                "qfq_open": [price],
                "qfq_close": [price],
                "qfq_ratio": [1.0],
                "is_tradable": [True],
            }
        )

    def test_star_board_buy_allows_one_share_increment(self) -> None:
        """科创板目标 2500 元 @10 → 250 股（≥200、1 股递增，非 100 整数倍）。"""
        sim = self._simulator()
        # D4-03：budget 是含费用支出的可动用现金上限；现金充足时传现金余额。
        sim._buy_to_target(
            date(2024, 1, 2),
            {"688001.SH": 2500.0},
            {"688001.SH": self._quote("688001.SH")},
            sim.cash,
        )
        buy = sim.get_results()[0].filter(pl.col("action") == "buy")
        assert not buy.is_empty()
        assert buy["volume"][0] == 250

    def test_star_board_buy_shrinks_to_affordable_increment(self) -> None:
        """D05-07: 科创板 205 股含费略超现金 → 缩量 204 股成交（1 股步长，不归零拒单）。

        旧实现 `205 - 100 = 105` 经 round_buy_volume 归 0（不足 200 股起点）→ 整笔拒单；
        新实现按可用额度比例缩放并以 1 股步长收敛到可负担档位。
        """
        sim = self._simulator()
        sim.cash = 2050.0
        sim._buy_to_target(
            date(2024, 1, 2),
            {"688001.SH": 2050.0},
            {"688001.SH": self._quote("688001.SH")},
            sim.cash,
        )
        buy = sim.get_results()[0].filter(pl.col("action") == "buy")
        assert not buy.is_empty()
        assert buy["volume"][0] == 204
        assert sim.get_results()[2].is_empty()

    def test_star_board_buy_below_minimum_skipped(self) -> None:
        """科创板目标 1500 元 @10 → 150 股 < 200 → 不申报，min_lot_cost=2000。"""
        sim = self._simulator()
        sim._buy_to_target(
            date(2024, 1, 2),
            {"688001.SH": 1500.0},
            {"688001.SH": self._quote("688001.SH")},
            1500.0,
        )
        assert sim.positions == {}
        skipped = sim.get_results()[2]
        lot = skipped.filter(pl.col("reason") == "lot_size_indivisible")
        assert len(lot) == 1
        assert lot["min_lot_cost"][0] == pytest.approx(2000.0)

    def test_star_board_partial_sell_not_rounded_to_lot(self) -> None:
        """科创板持仓 500 股，减持至目标 → 卖出 260 股（1 股递增，不取整到 100）。"""
        sim = self._simulator()
        sim.positions["688001.SH"] = {
            "volume": 500,
            "cost_basis": 5000.0,
            "entry_date": date(2024, 1, 1),
            "entry_price": 10.0,
            "qfq_entry_price": 10.0,
        }
        sim._sell_position_to_value(date(2024, 1, 2), "688001.SH", self._quote("688001.SH"), target_value=2400.0)
        sell = sim.get_results()[0].filter(pl.col("action") == "sell")
        assert not sell.is_empty()
        assert sell["volume"][0] == 260
        assert sim.positions["688001.SH"]["volume"] == pytest.approx(240.0)


class TestBuyInvalidPriceParity:
    """PORTFOLIO-01: 买入侧 NULL/NaN/±inf 执行价不得中断整次调仓。

    修复前涨停比较先于价格校验调用 ``_exec_nominal_price``（NULL → TypeError），
    且 NaN 能绕过 ``<= 0`` 校验后在 ``int(target / NaN / 100)`` 抛 ValueError，
    使一只坏报价拖垮同批次其余标的的买入。
    """

    @staticmethod
    def _make_engine() -> VectorBacktestEngine:
        config = BacktestConfig(
            start_date=date(2024, 1, 1),
            end_date=date(2024, 1, 31),
            initial_capital=1_000_000.0,
            max_position_count=10,
            cash_reserve_pct=0.0,
        )
        engine = VectorBacktestEngine.__new__(VectorBacktestEngine)
        engine.config = config
        engine.cost_model = TransactionCostModel(TransactionCostConfig(slippage_bps=0.0))
        return engine

    @pytest.mark.parametrize("bad_price", [float("nan"), float("inf"), float("-inf"), None])
    def test_bad_quote_does_not_abort_multi_stock_rebalance(self, bad_price: float | None) -> None:
        """一只坏报价 → invalid_price 跳过；另一只正常成交，现金有限非负。"""
        engine = self._make_engine()
        exec_date = date(2024, 1, 2)
        signals = pl.DataFrame(
            {
                "execution_date": [exec_date, exec_date],
                "ts_code": ["000001.SZ", "000002.SZ"],
                "signal_rank": [2, 1],
            }
        )
        quotes = pl.DataFrame(
            {
                "ts_code": ["000001.SZ", "000002.SZ"],
                "trade_date": [exec_date, exec_date],
                "raw_open": [10.0, bad_price],
                "raw_close": [10.0, bad_price],
                "qfq_open": [10.0, bad_price],
                "qfq_close": [10.0, bad_price],
                "is_tradable": [True, True],
            }
        )

        trades, positions, skipped, _warnings, _ = engine._simulate_trades(signals, quotes, [exec_date])

        buys = trades.filter(pl.col("action") == "buy")
        assert len(buys) == 1
        assert buys["ts_code"][0] == "000001.SZ"
        invalid = skipped.filter(pl.col("reason") == "invalid_price")
        assert len(invalid) == 1
        assert invalid["ts_code"][0] == "000002.SZ"
        last_cash = float(positions.row(-1, named=True)["cash"])
        assert math.isfinite(last_cash)
        assert last_cash >= 0.0


class TestCashReserveAndSlotGuard:
    """D4-03：可动用现金（已扣现金预留垫）与持仓槽位（含冻结旧仓）双重约束。

    旧行为：买入预算只按 self.cash 钳制，停牌/跌停冻结旧仓未回收现金时会把
    预留垫一并花掉；且未卖出的冻结旧仓未扣减槽位，可继续买入超过
    max_position_count。本类固定这些不变量。
    """

    @staticmethod
    def _simulator(**kwargs) -> PortfolioSimulator:
        config = BacktestConfig(
            start_date=date(2024, 1, 1),
            end_date=date(2024, 1, 31),
            initial_capital=100_000.0,
            cash_reserve_pct=0.1,
            **kwargs,
        )
        return PortfolioSimulator(config, TransactionCostModel(TransactionCostConfig(slippage_bps=0.0)))

    @staticmethod
    def _quote(ts_code: str, price: float = 10.0) -> pl.DataFrame:
        return pl.DataFrame(
            {
                "ts_code": [ts_code],
                "trade_date": [date(2024, 1, 8)],
                "raw_open": [price],
                "raw_close": [price],
                "qfq_open": [price],
                "qfq_close": [price],
                "qfq_ratio": [1.0],
                "is_tradable": [True],
                "avg_daily_volume": [5_000_000.0],
            }
        )

    @staticmethod
    def _add_pos(sim: PortfolioSimulator, ts_code: str, volume: int, price: float) -> None:
        sim.positions[ts_code] = {
            "volume": volume,
            "cost_basis": float(volume * price),
            "entry_date": date(2024, 1, 1),
            "entry_price": price,
            "qfq_entry_price": price,
        }

    def test_zero_spendable_budget_blocks_all_buys(self) -> None:
        """可动用现金为 0（现金已低于预留线）时不发生任何买入，且逐笔留痕。"""
        sim = self._simulator(max_position_count=10)
        sim.cash = 20_000.0
        targets = {"000001.SZ": 10_000.0, "000002.SZ": 10_000.0}
        quotes = {code: self._quote(code) for code in targets}

        sim._buy_to_target(date(2024, 1, 8), targets, quotes, budget=0.0)

        assert sim.trades_list == []
        assert sim.positions == {}
        assert sim.cash == pytest.approx(20_000.0)
        skips = [r for r in sim.skipped_list if r["reason"] == "cash_reserve_floor"]
        assert {r["ts_code"] for r in skips} == set(targets)
        assert all(r["target_value"] == pytest.approx(10_000.0) for r in skips)

    def test_total_spend_including_fees_never_exceeds_spendable(self) -> None:
        """主买入累计含佣金/过户费/滑点的支出不超过可动用现金上限。"""
        sim = self._simulator(max_position_count=10)
        sim.cash = 20_000.0
        spendable = 12_000.0
        targets = {"000001.SZ": 8_000.0, "000002.SZ": 8_000.0, "000003.SZ": 8_000.0}
        quotes = {code: self._quote(code) for code in targets}

        sim._buy_to_target(date(2024, 1, 8), targets, quotes, budget=spendable)

        buys = [t for t in sim.trades_list if t["action"] == "buy"]
        assert buys
        total = sum(t["net_amount"] for t in buys)
        assert total <= spendable + 1e-6
        # net_amount 含费用：支出严格大于名义成交额（否则约束未覆盖费用）
        assert total > sum(t["gross_amount"] for t in buys)

    def test_reallocate_unfilled_respects_spendable_and_slots(self) -> None:
        """补分配与主买入共享可动用现金与槽位约束，不得击穿预留垫。"""
        sim = self._simulator(max_position_count=10, reallocate_unfilled=True)
        sim.cash = 100_000.0
        quotes = {"000002.SZ": self._quote("000002.SZ", 10.0)}
        buy_targets = {"000002.SZ": 50_000.0}
        spent_by_code = {"000002.SZ": 0.0}

        # 可动用现金仅剩 5,000：一手 5,000 + 费用超限 → 按整手缩量到可负担档位成交。
        # 005-D05-12：含费用支出不得超过可动用现金（修复前按 500 股成交、越过现金上限）。
        sim._reallocate_unfilled_budget(
            date(2024, 1, 8),
            buy_targets,
            quotes,
            ["000002.SZ"],
            30_000.0,
            spent_by_code,
            spendable_remaining=5_000.0,
            available_slots=10,
            slot_blocked=set(),
        )
        first_buys = [t for t in sim.trades_list if t["action"] == "buy"]
        assert first_buys
        assert sum(t["net_amount"] for t in first_buys) <= 5_000.0 + 1e-9
        assert sim.cash >= 0.0
        # 后续两个子场景独立校验：清空本子场景的成交/持仓并复原现金与已投入额。
        sim.trades_list.clear()
        sim.positions.clear()
        sim.cash = 100_000.0
        spent_by_code["000002.SZ"] = 0.0

        # 新开仓但剩余槽位为 0 → 不成交
        sim._reallocate_unfilled_budget(
            date(2024, 1, 8),
            buy_targets,
            quotes,
            ["000002.SZ"],
            30_000.0,
            spent_by_code,
            spendable_remaining=40_000.0,
            available_slots=0,
            slot_blocked=set(),
        )
        assert sim.trades_list == []

        # 槽位与预算均充足 → 成交且含费用支出不超过可动用现金
        sim._reallocate_unfilled_budget(
            date(2024, 1, 8),
            buy_targets,
            quotes,
            ["000002.SZ"],
            30_000.0,
            spent_by_code,
            spendable_remaining=40_000.0,
            available_slots=10,
            slot_blocked=set(),
        )
        buys = [t for t in sim.trades_list if t["action"] == "buy"]
        assert len(buys) == 1
        assert sum(t["net_amount"] for t in buys) <= 40_000.0 + 1e-6

    def test_reallocate_unfilled_headroom_bounded_by_single_stock_cap(self) -> None:
        """D05-03: 补分配按单股硬上限余量续投；硬上限已满时不再越界买入。"""
        sim = self._simulator(max_position_count=10, reallocate_unfilled=True)
        sim.cash = 100_000.0
        quotes = {"000002.SZ": self._quote("000002.SZ", 10.0)}
        buy_targets = {"000002.SZ": 50_000.0}
        spent_by_code = {"000002.SZ": 20_000.0}
        exec_date = date(2024, 1, 8)

        # 硬上限 3 万、已投入 2 万 → 余量 1 万 → 补 1000 股（10 元）
        sim._reallocate_unfilled_budget(
            exec_date,
            buy_targets,
            quotes,
            ["000002.SZ"],
            30_000.0,
            spent_by_code,
            spendable_remaining=50_000.0,
            available_slots=10,
            slot_blocked=set(),
            current_values={"000002.SZ": 0.0},
            max_single_value=30_000.0,
        )
        # 005-D05-12：单股上限余量 1 万，含最低佣金的实际支出不得超过它；缩量后固定落在
        # 900 股档位（1000 股净支出 10005 元越限 → 按整手回退一档），修复前按 1000 股成交。
        buys = [t for t in sim.trades_list if t["action"] == "buy"]
        assert len(buys) == 1
        assert sim.positions["000002.SZ"]["volume"] == 900
        assert 9_000.0 < buys[0]["net_amount"] <= 10_000.0 + 1e-9
        assert sim.positions["000002.SZ"]["volume"] * 10.0 <= 30_000.0 + 1e-6

        # 已有持仓 2.5 万 + 已投入 1 万已超硬上限 → 余量 <= 0，不再成交
        buys_before = [t for t in sim.trades_list if t["action"] == "buy"]
        sim._reallocate_unfilled_budget(
            exec_date,
            buy_targets,
            quotes,
            ["000002.SZ"],
            30_000.0,
            spent_by_code,
            spendable_remaining=50_000.0,
            available_slots=10,
            slot_blocked=set(),
            current_values={"000002.SZ": 25_000.0},
            max_single_value=30_000.0,
        )
        assert [t for t in sim.trades_list if t["action"] == "buy"] == buys_before

    def test_new_positions_respect_remaining_slots(self) -> None:
        """槽位耗尽后跳过新标的并留痕；已有持仓加仓不消耗新槽位。"""
        sim = self._simulator(max_position_count=1)
        self._add_pos(sim, "000001.SZ", 100, 10.0)
        sim.cash = 100_000.0
        targets = {"000001.SZ": 10_000.0, "000002.SZ": 10_000.0}
        quotes = {code: self._quote(code) for code in targets}

        sim._buy_to_target(
            date(2024, 1, 8),
            targets,
            quotes,
            budget=100_000.0,
            signal_order=["000001.SZ", "000002.SZ"],
        )

        # 已有持仓 A 的加仓正常成交（不占新槽位）
        buys = {t["ts_code"] for t in sim.trades_list if t["action"] == "buy"}
        assert buys == {"000001.SZ"}
        assert sim.positions["000001.SZ"]["volume"] > 100
        # 新标的 B 因槽位为 0 被跳过，持仓股票数不超过上限
        assert "000002.SZ" not in sim.positions
        assert len(sim.positions) == 1
        assert any(r["ts_code"] == "000002.SZ" and r["reason"] == "position_slots_exhausted" for r in sim.skipped_list)

    def test_frozen_positions_exhaust_all_slots(self) -> None:
        """冻结旧仓占满槽位时，任何新标的都不得买入（不突破 max_position_count）。"""
        sim = self._simulator(max_position_count=2)
        for code in ("000001.SZ", "000002.SZ"):
            self._add_pos(sim, code, 100, 10.0)
        sim.cash = 100_000.0
        targets = {"000003.SZ": 10_000.0, "000004.SZ": 10_000.0}
        quotes = {code: self._quote(code) for code in targets}

        sim._buy_to_target(date(2024, 1, 8), targets, quotes, budget=100_000.0)

        assert sim.trades_list == []
        assert len(sim.positions) == 2
        assert {r["ts_code"] for r in sim.skipped_list if r["reason"] == "position_slots_exhausted"} == set(targets)

    def test_slot_pruning_excludes_unfillable_targets_from_scale(self) -> None:
        """D05-02：旧仓冻结只剩 2 槽时，缩放分母不含必然超槽位的候选。

        max_position_count=10、8 只冻结旧仓、10 只新信号（各 9 万）、预算 18 万：
        修复前把 10 只都计入分母（90 万）→ scale=0.2，每只仅 1.8 万；
        修复后分母只取前 2 只可新开仓标的（18 万）→ scale=1.0，前 2 只各约 9 万建仓。
        """
        sim = self._simulator(max_position_count=10)
        sim.cash = 180_000.0
        for i in range(1, 9):
            self._add_pos(sim, f"0000{i:02d}.SZ", 100, 10.0)
        targets = {f"6001{i:02d}.SH": 90_000.0 for i in range(10)}
        quotes = {code: self._quote(code) for code in targets}
        signal_order = list(targets)

        sim._buy_to_target(date(2024, 1, 8), targets, quotes, budget=180_000.0, signal_order=signal_order)

        buys = [t for t in sim.trades_list if t["action"] == "buy"]
        assert {t["ts_code"] for t in buys} == set(signal_order[:2])
        # 每只接近 9 万（而非修复前的 1.8 万）；含费用时第二只可能少买一手
        assert all(t["gross_amount"] > 80_000.0 for t in buys)
        assert sum(t["gross_amount"] for t in buys) > 170_000.0
        # 超槽位的后 8 只仍留痕
        exhausted = {r["ts_code"] for r in sim.skipped_list if r["reason"] == "position_slots_exhausted"}
        assert exhausted == set(signal_order[2:])
        assert len(sim.positions) == 10

    def test_up_limit_candidate_slot_is_backfilled_from_executable_set(self) -> None:
        """D05-02：首只新信号涨停跳过时，第 3 只仍可顺延占用槽位并按满额建仓。

        8 只冻结旧仓 + 2 槽位 + 10 只新信号、预算 18 万；第 1 只涨停。预筛把它排除出
        分母后，取第 2、3 只可执行标的（18 万）→ scale=1.0；主遍跳过第 1 只后，
        第 2、3 只各约 9 万成交（顺延语义未被静态裁剪破坏）。
        """
        sim = self._simulator(max_position_count=10)
        sim.cash = 180_000.0
        for i in range(1, 9):
            self._add_pos(sim, f"0000{i:02d}.SZ", 100, 10.0)
        targets = {f"6001{i:02d}.SH": 90_000.0 for i in range(10)}
        quotes = {code: self._quote(code) for code in targets}
        signal_order = list(targets)
        limit_code = signal_order[0]
        quotes[limit_code] = quotes[limit_code].with_columns(pl.lit(10.0).alias("limit_up_price"))

        sim._buy_to_target(date(2024, 1, 8), targets, quotes, budget=180_000.0, signal_order=signal_order)

        assert any(r["ts_code"] == limit_code and r["reason"] == "up_limit" for r in sim.skipped_list)
        buys = {t["ts_code"]: t for t in sim.trades_list if t["action"] == "buy"}
        assert set(buys) == set(signal_order[1:3])
        assert all(t["gross_amount"] > 80_000.0 for t in buys.values())

    def test_malformed_limit_price_on_over_slot_candidate_does_not_abort(self) -> None:
        """D05-02 / 005-D05-04：预筛检查全部候选；超槽位候选的畸形 limit_up_price 不得
        中断整轮调仓。

        修复前超槽位候选在读取涨跌停价前就被槽位判定跳过；预筛提前读取后必须
        容错（畸形限价按「未知」放行，不再归因 invalid_price），不能因一只坏元数据
        拖垮正常标的的买入。
        """
        sim = self._simulator(max_position_count=3)
        self._add_pos(sim, "000001.SZ", 100, 10.0)
        self._add_pos(sim, "000002.SZ", 100, 10.0)  # 2 只旧仓 → 仅剩 1 槽
        sim.cash = 100_000.0
        targets = {"000003.SZ": 10_000.0, "000004.SZ": 10_000.0}
        quotes = {code: self._quote(code) for code in targets}
        quotes["000004.SZ"] = quotes["000004.SZ"].with_columns(pl.lit("bad").alias("limit_up_price"))

        sim._buy_to_target(
            date(2024, 1, 8),
            targets,
            quotes,
            budget=100_000.0,
            signal_order=["000003.SZ", "000004.SZ"],
        )

        # 000003 正常成交；000004 超槽位被跳过；全程不抛异常
        assert {t["ts_code"] for t in sim.trades_list if t["action"] == "buy"} == {"000003.SZ"}
        assert any(r["ts_code"] == "000004.SZ" and r["reason"] == "position_slots_exhausted" for r in sim.skipped_list)


class TestLimitStatusRobustness:
    """005-D05-04：涨跌停单边判定、半分容差与 NaN/占位/畸形限价防御。

    修复前：``NaN`` 限价比较恒为 False，被静默当作「未封板」成交且不告警；占位 ``0``
    被当成真实限价误杀正常买单；``1e-6`` 容差小于半分（0.005 元）导致舍入差漏判；
    非数值限价在 ``float()`` 处抛异常中断整轮回测。
    修复后：仅「确定封板」拦截；无法判定（未知）按既有「放行 + 覆盖率不可信由引擎
    告警」语义处理，容差统一为 ``utils.limit_status.PRICE_TOLERANCE``。
    """

    @staticmethod
    def _simulator(**kwargs) -> PortfolioSimulator:
        config = BacktestConfig(
            start_date=date(2024, 1, 1),
            end_date=date(2024, 1, 31),
            initial_capital=100_000.0,
            cash_reserve_pct=0.0,
            max_position_count=10,
            **kwargs,
        )
        return PortfolioSimulator(config, TransactionCostModel(TransactionCostConfig(slippage_bps=0.0)))

    @staticmethod
    def _quote(ts_code: str = "000001.SZ", price: float = 10.0, **limit_values) -> pl.DataFrame:
        quote = pl.DataFrame(
            {
                "ts_code": [ts_code],
                "trade_date": [date(2024, 1, 8)],
                "raw_open": [price],
                "raw_close": [price],
                "qfq_open": [price],
                "qfq_close": [price],
                "qfq_ratio": [1.0],
                "is_tradable": [True],
                "avg_daily_volume": [5_000_000.0],
            }
        )
        if limit_values:
            quote = quote.with_columns(
                [pl.lit(value, dtype=pl.Float64).alias(name) for name, value in limit_values.items()]
            )
        return quote

    @staticmethod
    def _add_pos(sim: PortfolioSimulator, ts_code: str, volume: int, price: float) -> None:
        sim.positions[ts_code] = {
            "volume": volume,
            "cost_basis": float(volume * price),
            "entry_date": date(2024, 1, 1),
            "entry_price": price,
            "qfq_entry_price": price,
        }

    def _buy(self, quote: pl.DataFrame) -> PortfolioSimulator:
        sim = self._simulator()
        sim.cash = 100_000.0
        sim._buy_to_target(date(2024, 1, 8), {"000001.SZ": 10_000.0}, {"000001.SZ": quote}, budget=10_000.0)
        return sim

    def _sell(self, quote: pl.DataFrame) -> PortfolioSimulator:
        sim = self._simulator()
        self._add_pos(sim, "000001.SZ", 1000, 10.0)
        sim._sell_position(date(2024, 1, 8), "000001.SZ", sim.positions["000001.SZ"], quote)
        return sim

    @pytest.mark.parametrize("bad_limit", [float("nan"), float("inf"), float("-inf")])
    def test_non_finite_up_limit_is_unknown_and_does_not_block_buy(self, bad_limit) -> None:
        """非有限涨停价属「未知」：不得静默按 NaN 比较放行，但也不得中断回测。"""
        sim = self._buy(self._quote(limit_up_price=bad_limit))

        buys = [t for t in sim.trades_list if t["action"] == "buy"]
        assert len(buys) == 1
        assert all(r["reason"] != "up_limit" for r in sim.skipped_list)

    @pytest.mark.parametrize("bad_limit", [0.0, -1.0, -0.01])
    def test_non_positive_up_limit_placeholder_does_not_block_buy(self, bad_limit) -> None:
        """占位/负值涨停价不是真实限价，不得把正常买单误判为涨停。"""
        sim = self._buy(self._quote(limit_up_price=bad_limit))

        buys = [t for t in sim.trades_list if t["action"] == "buy"]
        assert len(buys) == 1
        assert all(r["reason"] != "up_limit" for r in sim.skipped_list)

    def test_unparseable_up_limit_does_not_abort_buy(self) -> None:
        """非数值涨停价不得抛异常中断整轮调仓（未知 → 放行）。"""
        quote = self._quote().with_columns(pl.lit("abc").alias("limit_up_price"))
        sim = self._buy(quote)

        assert len([t for t in sim.trades_list if t["action"] == "buy"]) == 1

    def test_up_limit_within_half_cent_blocks_buy(self) -> None:
        """开票价距涨停价 0.004 元（半分以内）→ 判涨停，旧 1e-6 容差会漏判。"""
        sim = self._buy(self._quote(price=10.0, limit_up_price=10.004))

        assert [t for t in sim.trades_list if t["action"] == "buy"] == []
        assert any(r["reason"] == "up_limit" for r in sim.skipped_list)

    def test_up_limit_beyond_half_cent_does_not_block_buy(self) -> None:
        """开票价距涨停价 0.006 元（超出半分）→ 未封板，正常成交。"""
        sim = self._buy(self._quote(price=10.0, limit_up_price=10.006))

        assert len([t for t in sim.trades_list if t["action"] == "buy"]) == 1
        assert all(r["reason"] != "up_limit" for r in sim.skipped_list)

    @pytest.mark.parametrize("bad_limit", [float("nan"), float("inf"), 0.0, -1.0])
    def test_non_finite_or_non_positive_down_limit_does_not_block_sell(self, bad_limit) -> None:
        """非有限/占位跌停价属「未知」：不得按 NaN 比较放行成交，也不得误杀正常卖出。"""
        sim = self._sell(self._quote(price=10.0, limit_down_price=bad_limit))

        assert len([t for t in sim.trades_list if t["action"] == "sell"]) == 1
        assert all(r["reason"] != "down_limit" for r in sim.skipped_list)

    def test_unparseable_down_limit_does_not_abort_sell(self) -> None:
        quote = self._quote(price=10.0).with_columns(pl.lit("abc").alias("limit_down_price"))
        sim = self._sell(quote)

        assert len([t for t in sim.trades_list if t["action"] == "sell"]) == 1

    def test_down_limit_within_half_cent_blocks_sell(self) -> None:
        """卖出价距跌停价 0.004 元（半分以内）→ 判跌停，跳过卖出。"""
        sim = self._sell(self._quote(price=10.0, limit_down_price=10.004))

        assert [t for t in sim.trades_list if t["action"] == "sell"] == []
        assert any(r["reason"] == "down_limit" for r in sim.skipped_list)
        assert "000001.SZ" in sim.positions

    def test_reallocate_up_limit_blocks_and_malformed_does_not_abort(self) -> None:
        """补分配路径同样走单边判定：封板跳过，畸形限价不中断补分配。"""
        sim = self._simulator()
        sim.cash = 100_000.0
        sim._reallocate_unfilled_budget(
            date(2024, 1, 8),
            {"000002.SZ": 50_000.0, "000003.SZ": 50_000.0},
            {
                "000002.SZ": self._quote("000002.SZ", price=10.0, limit_up_price=10.004),
                "000003.SZ": self._quote("000003.SZ", price=10.0).with_columns(pl.lit("abc").alias("limit_up_price")),
            },
            ["000002.SZ", "000003.SZ"],
            50_000.0,
            {"000002.SZ": 0.0, "000003.SZ": 0.0},
            spendable_remaining=100_000.0,
            available_slots=10,
            slot_blocked=set(),
        )

        bought = {t["ts_code"] for t in sim.trades_list if t["action"] == "buy"}
        assert bought == {"000003.SZ"}

    def test_unexpected_conversion_error_is_treated_as_unknown(self, monkeypatch) -> None:
        """判定 helper 抛 TypeError/ValueError 时按「未知」放行，不得中断整轮回测。"""
        from strategies.backtest import portfolio as portfolio_module

        def _boom(price, limit_price):
            raise TypeError("boom")

        monkeypatch.setitem(vars(portfolio_module)["_LIMIT_SIDE_CHECKS"], "limit_up_price", _boom)
        sim = self._buy(self._quote(price=10.0, limit_up_price=10.0))

        assert len([t for t in sim.trades_list if t["action"] == "buy"]) == 1
        assert all(r["reason"] != "up_limit" for r in sim.skipped_list)


class TestReallocateUnfilledNoOverdraft:
    """005-D05-12：补分配成交前须校验「含费用实际成交额 <= min(释放预算, 单股上限余量, 现金)」。

    修复前按 ``min(headroom, released_budget, remaining_cash) / price`` 定量后直接成交，
    滑点与最低佣金使 ``net_amount`` 越过预算/单股上限 → 隐性透支（单股上限与预算记账
    双双被击穿，且补分配无任何可见明细）。
    """

    @staticmethod
    def _simulator(cost_config: TransactionCostConfig | None = None) -> PortfolioSimulator:
        config = BacktestConfig(
            start_date=date(2024, 1, 1),
            end_date=date(2024, 1, 31),
            initial_capital=100_000.0,
            cash_reserve_pct=0.0,
            max_position_count=10,
            reallocate_unfilled=True,
        )
        return PortfolioSimulator(
            config,
            TransactionCostModel(cost_config or TransactionCostConfig(slippage_bps=0.0)),
        )

    @staticmethod
    def _quote(ts_code: str, price: float = 10.0) -> pl.DataFrame:
        return pl.DataFrame(
            {
                "ts_code": [ts_code],
                "trade_date": [date(2024, 1, 8)],
                "raw_open": [price],
                "raw_close": [price],
                "qfq_open": [price],
                "qfq_close": [price],
                "qfq_ratio": [1.0],
                "is_tradable": [True],
                "avg_daily_volume": [5_000_000.0],
            }
        )

    @staticmethod
    def _buy_spend(sim: PortfolioSimulator) -> float:
        return sum(t["net_amount"] for t in sim.trades_list if t["action"] == "buy")

    def test_slippage_overrun_shrinks_instead_of_exceeding_released_budget(self) -> None:
        """5% 滑点使名义成交额超释放预算 → 按整手缩量成交，不得越过预算。"""
        sim = self._simulator(TransactionCostConfig(slippage_bps=500.0))
        sim.cash = 100_000.0
        released = 10_000.0

        sim._reallocate_unfilled_budget(
            date(2024, 1, 8),
            {"000002.SZ": 50_000.0},
            {"000002.SZ": self._quote("000002.SZ")},
            ["000002.SZ"],
            released,
            {"000002.SZ": 0.0},
            spendable_remaining=100_000.0,
            available_slots=10,
            slot_blocked=set(),
        )

        assert sim.trades_list, "滑点使含费支出超预算时应缩量成交，而非静默超支"
        assert self._buy_spend(sim) <= released + 1e-9
        assert sim.cash >= 0.0

    def test_fees_do_not_pierce_single_stock_headroom(self) -> None:
        """单股上限余量 1 万：含费用支出不得超过它（最低佣金不得被「白送」出头寸）。"""
        sim = self._simulator()
        sim.cash = 100_000.0
        spent_by_code = {"000002.SZ": 20_000.0}
        headroom = 30_000.0 - spent_by_code["000002.SZ"]

        sim._reallocate_unfilled_budget(
            date(2024, 1, 8),
            {"000002.SZ": 50_000.0},
            {"000002.SZ": self._quote("000002.SZ")},
            ["000002.SZ"],
            30_000.0,
            spent_by_code,
            spendable_remaining=50_000.0,
            available_slots=10,
            slot_blocked=set(),
            current_values={"000002.SZ": 0.0},
            max_single_value=30_000.0,
        )

        assert sim.trades_list
        assert self._buy_spend(sim) <= headroom + 1e-9

    def test_released_budget_below_one_lot_buys_nothing(self) -> None:
        """释放预算不足一手成本 → 不成交且现金不变。"""
        sim = self._simulator()
        sim.cash = 100_000.0

        sim._reallocate_unfilled_budget(
            date(2024, 1, 8),
            {"000002.SZ": 50_000.0},
            {"000002.SZ": self._quote("000002.SZ")},
            ["000002.SZ"],
            500.0,
            {"000002.SZ": 0.0},
            spendable_remaining=100_000.0,
            available_slots=10,
            slot_blocked=set(),
        )

        assert sim.trades_list == []
        assert sim.cash == pytest.approx(100_000.0)

    def test_min_commission_overrun_on_last_lot_skips_without_negative_cash(self) -> None:
        """预算恰等于一手名义额：含 5 元最低佣金必然超限 → 缩到 0 手跳过，现金不变。"""
        sim = self._simulator()
        sim.cash = 100_000.0

        sim._reallocate_unfilled_budget(
            date(2024, 1, 8),
            {"000002.SZ": 50_000.0},
            {"000002.SZ": self._quote("000002.SZ")},
            ["000002.SZ"],
            1_000.0,
            {"000002.SZ": 0.0},
            spendable_remaining=100_000.0,
            available_slots=10,
            slot_blocked=set(),
        )

        assert sim.trades_list == []
        assert sim.cash == pytest.approx(100_000.0)

    @pytest.mark.parametrize("allowed", [1_000.0, 1_500.0, 2_000.0, 5_000.0])
    def test_star_board_shrink_never_emits_undeclarable_volume(self, allowed: float) -> None:
        """D1：科创板缩量结果必须过 ``round_buy_volume`` 归一，不得成交 199 股等不可申报数量。

        科创板最小申报 200 股、1 股递增；``allowed`` 恰等于整手名义额时含最低佣金必然超限，
        缩量只能落在「不成交」或「≥200 股的可申报整股数量」两种结果上。
        """
        sim = self._simulator()
        sim.cash = 100_000.0

        sim._reallocate_unfilled_budget(
            date(2024, 1, 8),
            {"688001.SH": 50_000.0},
            {"688001.SH": self._quote("688001.SH")},
            ["688001.SH"],
            allowed,
            {"688001.SH": 0.0},
            spendable_remaining=100_000.0,
            available_slots=10,
            slot_blocked=set(),
        )

        buys = [t for t in sim.trades_list if t["action"] == "buy"]
        for trade in buys:
            # 科创板最小申报 200 股：任何成交数量必须 >= 200 且为整股。
            volume = trade["volume"]
            assert volume >= 200
            assert volume == int(volume)
        assert sum(t["net_amount"] for t in buys) <= allowed + 1e-9
        if allowed < 5_000.0:
            # 一手 200 股 = 2,000 元名义额 + 最低佣金已超限 → 不得成交。
            assert buys == []
