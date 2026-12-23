import math
from datetime import date
from unittest.mock import patch

import polars as pl
import pytest

from data.domain_services.transaction_cost import (
    TransactionCost,
    TransactionCostConfig,
    TransactionCostModel,
)
from strategies.backtest.config import BacktestConfig
from strategies.backtest.engine import VectorBacktestEngine
from strategies.backtest.metrics import BacktestMetrics
from strategies.backtest.portfolio import PortfolioSimulator

pytestmark = pytest.mark.unit


class TestRebalanceLogic:
    def _make_engine(self, **kwargs):
        config = BacktestConfig(
            start_date=date(2024, 1, 1),
            end_date=date(2024, 1, 31),
            **kwargs,
        )
        engine = VectorBacktestEngine.__new__(VectorBacktestEngine)
        engine.config = config
        engine.cost_model = TransactionCostModel(TransactionCostConfig())
        return engine

    def test_daily_rebalance_no_unnecessary_turnover(self):
        """D4-4：等权重持仓在后续调仓日仍处于目标区间时，不得被卖出再买回。

        旧实现每次调仓全清全买；差集调仓后，单一持仓保持目标权重时应
        只进行一次建仓，后续调仓日无多余买卖（消除虚假换手）。
        """
        engine = self._make_engine(rebalance_freq="daily", min_rebalance_delta_pct=0.05)
        trade_dates = [date(2024, 1, 2), date(2024, 1, 3)]
        signals = pl.DataFrame(
            {
                "execution_date": [date(2024, 1, 2), date(2024, 1, 3)],
                "ts_code": ["000001.SZ", "000001.SZ"],
                "signal_rank": [1, 1],
            }
        )
        quotes_df = pl.DataFrame(
            {
                "ts_code": ["000001.SZ", "000001.SZ"],
                "trade_date": trade_dates,
                "raw_open": [10.0, 10.5],
                "raw_close": [10.2, 10.7],
                "qfq_open": [10.0, 10.5],
                "qfq_close": [10.2, 10.7],
                "is_tradable": [True, True],
            }
        )
        trades, positions, skipped, warnings, _ = engine._simulate_trades(signals, quotes_df, trade_dates)
        buy_trades = trades.filter(pl.col("action") == "buy") if not trades.is_empty() else pl.DataFrame()
        sell_trades = trades.filter(pl.col("action") == "sell") if not trades.is_empty() else pl.DataFrame()
        assert len(buy_trades) == 1
        assert len(sell_trades) == 0

    def test_signal_rebalance_holds_between_signals(self):
        engine = self._make_engine(rebalance_freq="signal")
        trade_dates = [date(2024, 1, 2), date(2024, 1, 3), date(2024, 1, 4)]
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
                "trade_date": trade_dates,
                "raw_open": [10.0, 10.5, 11.0],
                "raw_close": [10.2, 10.7, 11.2],
                "qfq_open": [10.0, 10.5, 11.0],
                "qfq_close": [10.2, 10.7, 11.2],
                "is_tradable": [True, True, True],
            }
        )
        trades, positions, skipped, warnings, _ = engine._simulate_trades(signals, quotes_df, trade_dates)
        buy_trades = trades.filter(pl.col("action") == "buy") if not trades.is_empty() else pl.DataFrame()
        sell_trades = trades.filter(pl.col("action") == "sell") if not trades.is_empty() else pl.DataFrame()
        assert len(buy_trades) == 1
        assert len(sell_trades) == 0

    def test_weekly_rebalance_no_unnecessary_turnover(self):
        """D4-4：周度调仓边界触发时，若持仓仍处于目标区间则不产生多余交易。

        旧实现每次周度调仓对重叠持仓全清全买；差集调仓后应只在权重漂移
        超过阈值时才调整，目标保持的持仓不产生买卖 → 仅首次建仓 1 笔买入。
        """
        engine = self._make_engine(rebalance_freq="weekly", min_rebalance_delta_pct=0.05)
        trade_dates = [
            date(2024, 1, 8),
            date(2024, 1, 9),
            date(2024, 1, 10),
            date(2024, 1, 15),
        ]
        signals = pl.DataFrame(
            {
                "execution_date": [
                    date(2024, 1, 8),
                    date(2024, 1, 9),
                    date(2024, 1, 10),
                    date(2024, 1, 15),
                ],
                "ts_code": ["000001.SZ", "000001.SZ", "000001.SZ", "000001.SZ"],
                "signal_rank": [1, 1, 1, 1],
            }
        )
        quotes_df = pl.DataFrame(
            {
                "ts_code": ["000001.SZ"] * 4,
                "trade_date": trade_dates,
                "raw_open": [10.0, 10.5, 11.0, 11.5],
                "raw_close": [10.2, 10.7, 11.2, 11.7],
                "qfq_open": [10.0, 10.5, 11.0, 11.5],
                "qfq_close": [10.2, 10.7, 11.2, 11.7],
                "is_tradable": [True, True, True, True],
            }
        )
        trades, positions, skipped, warnings, _ = engine._simulate_trades(signals, quotes_df, trade_dates)
        buy_trades = trades.filter(pl.col("action") == "buy") if not trades.is_empty() else pl.DataFrame()
        sell_trades = trades.filter(pl.col("action") == "sell") if not trades.is_empty() else pl.DataFrame()
        assert len(buy_trades) == 1
        assert len(sell_trades) == 0

    def test_monthly_rebalance_no_unnecessary_turnover(self):
        """D4-4：月度调仓边界触发时，若持仓仍处于目标区间则不产生多余交易。

        与 weekly 同理：单一只在目标权重的持仓，跨月度边界时保持不动，
        仅首次建仓 1 笔买入，无虚假换手。
        """
        engine = self._make_engine(rebalance_freq="monthly", min_rebalance_delta_pct=0.05)
        trade_dates = [
            date(2024, 1, 2),
            date(2024, 1, 15),
            date(2024, 2, 1),
        ]
        signals = pl.DataFrame(
            {
                "execution_date": trade_dates,
                "ts_code": ["000001.SZ", "000001.SZ", "000001.SZ"],
                "signal_rank": [1, 1, 1],
            }
        )
        quotes_df = pl.DataFrame(
            {
                "ts_code": ["000001.SZ"] * 3,
                "trade_date": trade_dates,
                "raw_open": [10.0, 10.5, 11.0],
                "raw_close": [10.2, 10.7, 11.2],
                "qfq_open": [10.0, 10.5, 11.0],
                "qfq_close": [10.2, 10.7, 11.2],
                "is_tradable": [True, True, True],
            }
        )
        trades, positions, skipped, warnings, _ = engine._simulate_trades(signals, quotes_df, trade_dates)
        buy_trades = trades.filter(pl.col("action") == "buy") if not trades.is_empty() else pl.DataFrame()
        sell_trades = trades.filter(pl.col("action") == "sell") if not trades.is_empty() else pl.DataFrame()
        assert len(buy_trades) == 1
        assert len(sell_trades) == 0

    def test_no_signals_no_trades(self):
        engine = self._make_engine(rebalance_freq="signal")
        trade_dates = [date(2024, 1, 2), date(2024, 1, 3)]
        signals = pl.DataFrame(
            {
                "execution_date": [],
                "ts_code": [],
                "signal_rank": [],
            }
        )
        quotes_df = pl.DataFrame(
            {
                "ts_code": ["000001.SZ", "000001.SZ"],
                "trade_date": trade_dates,
                "raw_open": [10.0, 10.5],
                "raw_close": [10.2, 10.7],
                "qfq_open": [10.0, 10.5],
                "qfq_close": [10.2, 10.7],
                "is_tradable": [True, True],
            }
        )
        trades, positions, skipped, warnings, _ = engine._simulate_trades(signals, quotes_df, trade_dates)
        assert trades.is_empty()


class TestNAVCalculation:
    def _make_engine(self, **kwargs):
        config = BacktestConfig(
            start_date=date(2024, 1, 1),
            end_date=date(2024, 1, 31),
            **kwargs,
        )
        engine = VectorBacktestEngine.__new__(VectorBacktestEngine)
        engine.config = config
        engine.cost_model = TransactionCostModel(TransactionCostConfig())
        return engine

    def test_market_value_uses_volume_times_qfq_close(self):
        engine = self._make_engine(rebalance_freq="signal", cash_reserve_pct=0.1)
        trade_dates = [date(2024, 1, 2), date(2024, 1, 3)]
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
                "trade_date": trade_dates,
                "raw_open": [10.0, 10.5],
                "raw_close": [10.2, 10.7],
                "qfq_open": [10.0, 10.5],
                "qfq_close": [10.2, 10.7],
                "is_tradable": [True, True],
            }
        )
        trades, positions, skipped, warnings, _ = engine._simulate_trades(signals, quotes_df, trade_dates)
        assert not trades.is_empty()
        buy_trade = trades.filter(pl.col("action") == "buy")
        assert not buy_trade.is_empty()
        volume = buy_trade["volume"][0]
        day2_pos = positions.filter(pl.col("trade_date") == date(2024, 1, 3))
        assert not day2_pos.is_empty()
        total_value = float(day2_pos["total_value"][0])
        cash = float(day2_pos["cash"][0])
        expected_market_value = volume * 10.7
        assert total_value == pytest.approx(cash + expected_market_value, rel=1e-4)

    def test_market_value_not_amplified_by_fees(self):
        engine = self._make_engine(rebalance_freq="signal", cash_reserve_pct=0.1)
        trade_dates = [date(2024, 1, 2), date(2024, 1, 3)]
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
                "trade_date": trade_dates,
                "raw_open": [10.0, 10.5],
                "raw_close": [10.2, 10.7],
                "qfq_open": [10.0, 10.5],
                "qfq_close": [10.2, 10.7],
                "is_tradable": [True, True],
            }
        )
        trades, positions, skipped, warnings, _ = engine._simulate_trades(signals, quotes_df, trade_dates)
        buy_trade = trades.filter(pl.col("action") == "buy")
        assert not buy_trade.is_empty()
        volume = buy_trade["volume"][0]
        cost_basis = float(buy_trade["net_amount"][0])
        day2_pos = positions.filter(pl.col("trade_date") == date(2024, 1, 3))
        assert not day2_pos.is_empty()
        total_value = float(day2_pos["total_value"][0])
        cash = float(day2_pos["cash"][0])
        market_value = total_value - cash
        buggy_value = cost_basis * (10.7 / 10.2)
        correct_value = volume * 10.7
        assert market_value == pytest.approx(correct_value, rel=1e-4)
        assert market_value != pytest.approx(buggy_value, rel=1e-2)

    def test_market_value_uses_raw_close_after_ex_dividend(self):
        """
        验证除权日市值使用 qfq 口径。

        除权日 raw_close 从 10.2 变为 5.1（10 送 10），
        qfq_close 保持 10.2 不变。

        NAV 使用 qfq_close 计算，市值正确反映除权：
        - Day 2 市值 = volume * 10.2 (qfq_close)
        - 这与 raw 价格计算的市值不同，是正确的行为
        """
        engine = self._make_engine(rebalance_freq="signal", cash_reserve_pct=0.1)
        trade_dates = [date(2024, 1, 2), date(2024, 1, 3)]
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
                "trade_date": trade_dates,
                "raw_open": [10.0, 5.0],
                "raw_close": [10.2, 5.1],
                "qfq_open": [10.0, 10.0],
                "qfq_close": [10.2, 10.2],
                "is_tradable": [True, True],
            }
        )
        trades, positions, skipped, warnings, _ = engine._simulate_trades(signals, quotes_df, trade_dates)
        buy_trade = trades.filter(pl.col("action") == "buy")
        assert not buy_trade.is_empty()
        volume = buy_trade["volume"][0]
        day2_pos = positions.filter(pl.col("trade_date") == date(2024, 1, 3))
        assert not day2_pos.is_empty()
        total_value = float(day2_pos["total_value"][0])
        cash = float(day2_pos["cash"][0])
        market_value = total_value - cash
        expected_qfq_value = volume * 10.2
        assert market_value == pytest.approx(expected_qfq_value, rel=1e-4)


class TestExecutionPrice:
    def _make_engine(self, **kwargs):
        config = BacktestConfig(
            start_date=date(2024, 1, 1),
            end_date=date(2024, 1, 31),
            **kwargs,
        )
        engine = VectorBacktestEngine.__new__(VectorBacktestEngine)
        engine.config = config
        engine.cost_model = TransactionCostModel(TransactionCostConfig(slippage_bps=0.0))
        return engine

    def test_next_open_execution(self):
        engine = self._make_engine(rebalance_freq="signal", execution_price="next_open")
        trade_dates = [date(2024, 1, 2), date(2024, 1, 3)]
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
                "trade_date": trade_dates,
                "raw_open": [10.0, 10.5],
                "raw_close": [10.2, 10.7],
                "qfq_open": [10.0, 10.5],
                "qfq_close": [10.2, 10.7],
                "is_tradable": [True, True],
            }
        )
        trades, positions, skipped, warnings, _ = engine._simulate_trades(signals, quotes_df, trade_dates)
        if not trades.is_empty():
            buy_trades = trades.filter(pl.col("action") == "buy")
            if not buy_trades.is_empty():
                assert buy_trades["price"][0] == 10.0

    def test_next_close_execution(self):
        engine = self._make_engine(rebalance_freq="signal", execution_price="next_close")
        trade_dates = [date(2024, 1, 2), date(2024, 1, 3)]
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
                "trade_date": trade_dates,
                "raw_open": [10.0, 10.5],
                "raw_close": [10.2, 10.7],
                "qfq_open": [10.0, 10.5],
                "qfq_close": [10.2, 10.7],
                "is_tradable": [True, True],
            }
        )
        trades, positions, skipped, warnings, _ = engine._simulate_trades(signals, quotes_df, trade_dates)
        if not trades.is_empty():
            buy_trades = trades.filter(pl.col("action") == "buy")
            if not buy_trades.is_empty():
                assert buy_trades["price"][0] == 10.2


class TestLimitControl:
    def _make_engine(self, **kwargs):
        config = BacktestConfig(
            start_date=date(2024, 1, 1),
            end_date=date(2024, 1, 31),
            **kwargs,
        )
        engine = VectorBacktestEngine.__new__(VectorBacktestEngine)
        engine.config = config
        engine.cost_model = TransactionCostModel(TransactionCostConfig())
        return engine

    def test_default_skip_limit_up_buy(self):
        engine = self._make_engine(rebalance_freq="daily", allow_limit_up_buy=False)
        trade_dates = [date(2024, 1, 2), date(2024, 1, 3)]
        signals = pl.DataFrame(
            {
                "execution_date": [date(2024, 1, 3)],
                "ts_code": ["000001.SZ"],
                "signal_rank": [1],
            }
        )
        quotes_df = pl.DataFrame(
            {
                "ts_code": ["000001.SZ"],
                "trade_date": [date(2024, 1, 3)],
                "raw_open": [10.0],
                "raw_close": [10.5],
                "qfq_open": [10.0],
                "qfq_close": [10.5],
                "is_tradable": [True],
                "limit_up_price": [10.0],
            }
        )
        trades, positions, skipped, warnings, _ = engine._simulate_trades(signals, quotes_df, trade_dates)
        assert len(trades) == 0
        assert len(skipped) >= 1

    def test_allow_limit_up_buy(self):
        engine = self._make_engine(rebalance_freq="daily", allow_limit_up_buy=True)
        trade_dates = [date(2024, 1, 2), date(2024, 1, 3)]
        signals = pl.DataFrame(
            {
                "execution_date": [date(2024, 1, 3)],
                "ts_code": ["000001.SZ"],
                "signal_rank": [1],
            }
        )
        quotes_df = pl.DataFrame(
            {
                "ts_code": ["000001.SZ"],
                "trade_date": [date(2024, 1, 3)],
                "raw_open": [10.0],
                "raw_close": [10.5],
                "qfq_open": [10.0],
                "qfq_close": [10.5],
                "is_tradable": [True],
                "limit_up_price": [10.0],
            }
        )
        trades, positions, skipped, warnings, _ = engine._simulate_trades(signals, quotes_df, trade_dates)
        assert len(trades) >= 1

    def test_default_skip_limit_down_sell(self):
        engine = self._make_engine(rebalance_freq="daily", allow_limit_down_sell=False)
        trade_dates = [date(2024, 1, 2), date(2024, 1, 3), date(2024, 1, 4)]
        signals = pl.DataFrame(
            {
                "execution_date": [date(2024, 1, 3), date(2024, 1, 4)],
                "ts_code": ["000001.SZ", "000002.SZ"],
                "signal_rank": [2, 1],
            }
        )
        quotes_df = pl.DataFrame(
            {
                "ts_code": ["000001.SZ", "000001.SZ", "000002.SZ"],
                "trade_date": [date(2024, 1, 3), date(2024, 1, 4), date(2024, 1, 4)],
                "raw_open": [10.0, 10.5, 20.0],
                "raw_close": [10.5, 10.0, 20.5],
                "qfq_open": [10.0, 10.5, 20.0],
                "qfq_close": [10.5, 10.0, 20.5],
                "is_tradable": [True, True, True],
                "limit_down_price": [None, 10.5, None],
            }
        )
        trades, positions, skipped, warnings, _ = engine._simulate_trades(signals, quotes_df, trade_dates)
        down_limit_skips = (
            skipped.filter(pl.col("reason") == "down_limit") if not skipped.is_empty() else pl.DataFrame()
        )
        assert len(down_limit_skips) >= 1

    def test_allow_limit_down_sell(self):
        engine = self._make_engine(rebalance_freq="daily", allow_limit_down_sell=True, on_empty_signal="liquidate")
        trade_dates = [date(2024, 1, 2), date(2024, 1, 3), date(2024, 1, 4)]
        signals = pl.DataFrame(
            {
                "execution_date": [date(2024, 1, 3)],
                "ts_code": ["000001.SZ"],
                "signal_rank": [1],
            }
        )
        quotes_df = pl.DataFrame(
            {
                "ts_code": ["000001.SZ", "000001.SZ"],
                "trade_date": [date(2024, 1, 3), date(2024, 1, 4)],
                "raw_open": [10.0, 10.5],
                "raw_close": [10.5, 10.0],
                "qfq_open": [10.0, 10.5],
                "qfq_close": [10.5, 10.0],
                "is_tradable": [True, True],
                "limit_down_price": [None, 10.5],
            }
        )
        trades, positions, skipped, warnings, _ = engine._simulate_trades(signals, quotes_df, trade_dates)
        sell_trades = trades.filter(pl.col("action") == "sell") if not trades.is_empty() else pl.DataFrame()
        assert len(sell_trades) >= 1


class TestCashReserve:
    def _make_engine(self, **kwargs):
        config = BacktestConfig(
            start_date=date(2024, 1, 1),
            end_date=date(2024, 1, 31),
            **kwargs,
        )
        engine = VectorBacktestEngine.__new__(VectorBacktestEngine)
        engine.config = config
        engine.cost_model = TransactionCostModel(TransactionCostConfig())
        return engine

    def test_default_cash_reserve(self):
        engine = self._make_engine(rebalance_freq="daily", cash_reserve_pct=0.1)
        trade_dates = [date(2024, 1, 2)]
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
            }
        )
        trades, positions, skipped, warnings, _ = engine._simulate_trades(signals, quotes_df, trade_dates)
        if not positions.is_empty():
            cash = positions["cash"][0]
            assert cash > 0

    def test_zero_cash_reserve(self):
        engine = self._make_engine(rebalance_freq="daily", cash_reserve_pct=0.0)
        trade_dates = [date(2024, 1, 2)]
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
            }
        )
        trades, positions, skipped, warnings, _ = engine._simulate_trades(signals, quotes_df, trade_dates)
        if not positions.is_empty():
            buy_trades = trades.filter(pl.col("action") == "buy") if not trades.is_empty() else pl.DataFrame()
            if not buy_trades.is_empty():
                volume = buy_trades["volume"][0]
                assert volume > 0


class TestNextRebalanceDate:
    def _make_engine(self, **kwargs):
        config = BacktestConfig(
            start_date=date(2024, 1, 1),
            end_date=date(2024, 2, 28),
            **kwargs,
        )
        engine = VectorBacktestEngine.__new__(VectorBacktestEngine)
        engine.config = config
        engine.cost_model = TransactionCostModel(TransactionCostConfig())
        return engine

    def test_weekly_next_rebalance_uses_calendar_not_fixed_offset(self):
        engine = self._make_engine(rebalance_freq="weekly")
        trade_dates = [
            date(2024, 1, 8),
            date(2024, 1, 9),
            date(2024, 1, 10),
            date(2024, 1, 11),
            date(2024, 1, 15),
            date(2024, 1, 16),
        ]
        next_rb = engine._get_next_rebalance_date(date(2024, 1, 9), trade_dates, "weekly")
        assert next_rb == date(2024, 1, 15)

    def test_monthly_next_rebalance_uses_calendar_not_fixed_offset(self):
        engine = self._make_engine(rebalance_freq="monthly")
        trade_dates = [
            date(2024, 1, 29),
            date(2024, 1, 30),
            date(2024, 1, 31),
            date(2024, 2, 1),
            date(2024, 2, 2),
        ]
        next_rb = engine._get_next_rebalance_date(date(2024, 1, 30), trade_dates, "monthly")
        assert next_rb == date(2024, 2, 1)

    def test_daily_next_rebalance_is_next_day(self):
        engine = self._make_engine(rebalance_freq="daily")
        trade_dates = [date(2024, 1, 2), date(2024, 1, 3), date(2024, 1, 4)]
        next_rb = engine._get_next_rebalance_date(date(2024, 1, 2), trade_dates, "daily")
        assert next_rb == date(2024, 1, 3)

    def test_signal_next_rebalance_uses_next_signal_execution_day(self):
        """D12-006: signal 频率只在有信号的执行日调仓，下一调仓日不是次交易日。"""
        engine = self._make_engine(rebalance_freq="signal")
        trade_dates = [date(2024, 1, 2), date(2024, 1, 3), date(2024, 1, 4), date(2024, 1, 5)]
        signals = pl.DataFrame(
            {
                "execution_date": [date(2024, 1, 3), date(2024, 1, 5)],
                "ts_code": ["000001.SZ", "000001.SZ"],
                "signal_rank": [1, 1],
            }
        )
        signals_by_date = dict(signals.partition_by("execution_date", as_dict=True))
        # 1/4 无信号 → 不构成调仓日；下一调仓应为 1/5
        assert engine._get_next_rebalance_date(date(2024, 1, 3), trade_dates, "signal", signals_by_date) == date(
            2024, 1, 5
        )

    def test_signal_next_rebalance_without_signals_returns_none(self):
        """D12-006: 无信号时 signal 频率没有调仓日，不得退化为次交易日。"""
        engine = self._make_engine(rebalance_freq="signal")
        trade_dates = [date(2024, 1, 2), date(2024, 1, 3), date(2024, 1, 4)]

        assert engine._get_next_rebalance_date(date(2024, 1, 2), trade_dates, "signal") is None

    def test_next_rebalance_returns_none_at_end(self):
        engine = self._make_engine(rebalance_freq="daily")
        trade_dates = [date(2024, 1, 2), date(2024, 1, 3)]
        next_rb = engine._get_next_rebalance_date(date(2024, 1, 3), trade_dates, "daily")
        assert next_rb is None


class TestPnlAfterExDividend:
    def _make_engine(self, **kwargs):
        config = BacktestConfig(
            start_date=date(2024, 1, 1),
            end_date=date(2024, 1, 31),
            **kwargs,
        )
        engine = VectorBacktestEngine.__new__(VectorBacktestEngine)
        engine.config = config
        engine.cost_model = TransactionCostModel(TransactionCostConfig())
        return engine

    def test_pnl_uses_qfq_market_value_not_raw_after_ex_dividend(self):
        """
        验证 PnL 使用 qfq_market_value 而非 raw_market_value。

        同时验证 PnL 口径一致性：cost_basis 也使用 qfq 价格计算。
        """
        engine = self._make_engine(rebalance_freq="signal", cash_reserve_pct=0.1)
        trade_dates = [date(2024, 1, 2), date(2024, 1, 3)]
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
                "trade_date": trade_dates,
                "raw_open": [10.0, 5.0],
                "raw_close": [10.2, 5.1],
                "qfq_open": [10.0, 10.0],
                "qfq_close": [10.2, 10.2],
                "is_tradable": [True, True],
            }
        )
        trades, positions, skipped, warnings, _ = engine._simulate_trades(signals, quotes_df, trade_dates)
        day2_pos = positions.filter(pl.col("trade_date") == date(2024, 1, 3))
        assert not day2_pos.is_empty()
        pos_detail = day2_pos["positions"][0]
        assert "000001.SZ" in pos_detail
        stock_pos = pos_detail["000001.SZ"]
        qfq_mv = stock_pos["market_value"]

        adjusted_units = stock_pos["adjusted_units"]
        qfq_entry_price = float(quotes_df.filter(pl.col("trade_date") == date(2024, 1, 2)).select("qfq_open").item())
        qfq_cost_basis = adjusted_units * qfq_entry_price

        expected_pnl = qfq_mv - qfq_cost_basis
        # UIR-F11-002: 「复权单位 × raw 价」是混用单位的错误口径（名义股数 × raw 才与 qfq 等价）
        buggy_raw_pnl = adjusted_units * 5.1 - qfq_cost_basis
        assert stock_pos["pnl"] == pytest.approx(expected_pnl, rel=1e-4)
        assert stock_pos["pnl"] != pytest.approx(buggy_raw_pnl, rel=1e-2)

    def test_pnl_uses_qfq_cost_basis_after_ex_dividend(self):
        """
        验证 PnL 口径一致性：cost_basis 也应使用 qfq 价格计算。

        场景：
        - Day 1: 买入，raw_open=10.0, qfq_open=10.0
        - Day 2: 除权日，raw_open=5.0, qfq_open=10.0（复权价格不变）

        如果 cost_basis 使用 raw 价格计算，PnL 会显示虚假亏损。
        正确做法：cost_basis 也用 qfq 价格计算，PnL = qfq_market_value - qfq_cost_basis。
        """
        engine = self._make_engine(rebalance_freq="signal", cash_reserve_pct=0.1)
        trade_dates = [date(2024, 1, 2), date(2024, 1, 3)]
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
                "trade_date": trade_dates,
                "raw_open": [10.0, 5.0],
                "raw_close": [10.2, 5.1],
                "qfq_open": [10.0, 10.0],
                "qfq_close": [10.2, 10.2],
                "is_tradable": [True, True],
            }
        )
        trades, positions, skipped, warnings, _ = engine._simulate_trades(signals, quotes_df, trade_dates)

        buy_trade = trades.filter(pl.col("action") == "buy")
        assert not buy_trade.is_empty()
        volume = int(buy_trade["volume"][0])

        entry_qfq_price = float(quotes_df.filter(pl.col("trade_date") == date(2024, 1, 2)).select("qfq_open").item())
        qfq_cost_basis = volume * entry_qfq_price

        day2_pos = positions.filter(pl.col("trade_date") == date(2024, 1, 3))
        assert not day2_pos.is_empty()
        pos_detail = day2_pos["positions"][0]
        stock_pos = pos_detail["000001.SZ"]

        qfq_market_value = volume * 10.2
        expected_pnl = qfq_market_value - qfq_cost_basis

        assert stock_pos["pnl"] == pytest.approx(expected_pnl, rel=1e-4), (
            f"PnL should use qfq_cost_basis. "
            f"Got pnl={stock_pos['pnl']}, expected={expected_pnl}, "
            f"qfq_cost_basis={qfq_cost_basis}, qfq_market_value={qfq_market_value}"
        )


class TestICCalculationWithRebalanceFreq:
    """IC 计算与调仓频率对齐的专项测试"""

    def _make_engine(self, **kwargs):
        config = BacktestConfig(
            start_date=date(2024, 1, 1),
            end_date=date(2024, 2, 28),
            **kwargs,
        )
        engine = VectorBacktestEngine.__new__(VectorBacktestEngine)
        engine.config = config
        engine.cost_model = TransactionCostModel(TransactionCostConfig())
        return engine

    @staticmethod
    def _quotes(trade_dates: list[date], codes: list[str]) -> pl.DataFrame:
        """构造全交易日行情：价格为 (交易日序号, signal_rank) 的确定性单调函数。"""
        rows = [
            (code, trade_date, 10.0 + day_idx * 0.5 + rank)
            for day_idx, trade_date in enumerate(trade_dates)
            for rank, code in enumerate(codes, start=1)
        ]
        return pl.DataFrame(
            {
                "ts_code": [r[0] for r in rows],
                "trade_date": [r[1] for r in rows],
                "qfq_open": [r[2] for r in rows],
                "qfq_close": [r[2] for r in rows],
            }
        )

    def test_ic_with_daily_freq_uses_next_day_return(self) -> None:
        """测试 daily 频率下 IC 使用次日收益。

        F3-03: IC 计算需 >=3 只股票（Spearman 相关性要求），使用 3 只股票。
        daily 频率：next_rebalance_date = execution_date 的下一日。
        """
        engine = self._make_engine(rebalance_freq="daily", min_ic_sample_size=3)
        trade_dates = [
            date(2024, 1, 2),
            date(2024, 1, 3),
            date(2024, 1, 4),
        ]
        codes = ["000001.SZ", "000002.SZ", "000003.SZ"]
        signals = pl.DataFrame(
            {
                "signal_date": [date(2024, 1, 2)] * 3,
                "execution_date": [date(2024, 1, 3)] * 3,
                "ts_code": codes,
                "signal_rank": [1, 2, 3],
            }
        )
        # 3 只股票 × 3 个交易日 = 9 行
        quotes_df = pl.DataFrame(
            {
                "ts_code": codes * 3,
                "trade_date": [d for d in trade_dates for _ in range(3)],
                "raw_open": [10.0, 20.0, 30.0, 10.0, 20.0, 30.0, 10.5, 20.8, 31.0],
                "raw_close": [10.0, 20.0, 30.0, 10.2, 20.4, 30.6, 10.8, 21.2, 31.5],
                "qfq_open": [10.0, 20.0, 30.0, 10.0, 20.0, 30.0, 10.5, 20.8, 31.0],
                "qfq_close": [10.0, 20.0, 30.0, 10.2, 20.4, 30.6, 10.8, 21.2, 31.5],
            }
        )
        ic_series, ic_dates, ic_sample_sizes = engine._calc_ic_series(signals, quotes_df, trade_dates)
        # 仅 signal_date=1/2 有信号 → 1 个 IC；signal_date=1/3 无信号 → 跳过
        assert len(ic_series) == 1
        assert not math.isnan(ic_series[0])

    def test_ic_with_weekly_freq_uses_weekly_return(self, monkeypatch) -> None:
        """周频 IC 只在调仓计划内的执行日入场，持有到下个调仓日。

        D4-06：非调仓执行日不发生交易，其「入场」是虚拟样本，不得进入 IC。
        期望窗口由 ``_build_rebalance_plan`` 派生，不硬编码首周/持有期天数。
        """
        engine = self._make_engine(rebalance_freq="weekly", min_ic_sample_size=3)
        trade_dates = [
            date(2024, 1, 8),
            date(2024, 1, 9),
            date(2024, 1, 10),
            date(2024, 1, 11),
            date(2024, 1, 15),
            date(2024, 1, 16),
            date(2024, 1, 17),
            date(2024, 1, 18),
            date(2024, 1, 22),
            date(2024, 1, 23),
        ]
        codes = ["000001.SZ", "000002.SZ", "000003.SZ"]
        plan = engine._build_rebalance_plan(trade_dates, None, "weekly")
        plan_set = set(plan)
        # 计划内且存在后续调仓日的执行日才是可测量窗口的入场日（末个调仓日截尾）
        entries = [d for d in plan if engine._next_rebalance_date_in_plan(plan, d) is not None]
        exec_date = entries[-1]
        exit_date = engine._next_rebalance_date_in_plan(plan, exec_date)
        assert exit_date is not None
        signal_date = trade_dates[trade_dates.index(exec_date) - 1]
        # 非调仓执行日：旧实现按「次交易日」近似为合法入场，新语义应剔除
        non_plan_exec_date = next(d for d in trade_dates[1:] if d not in plan_set)
        non_plan_signal_date = trade_dates[trade_dates.index(non_plan_exec_date) - 1]

        signals = pl.DataFrame(
            {
                "signal_date": [signal_date] * 3 + [non_plan_signal_date] * 3,
                "execution_date": [exec_date] * 3 + [non_plan_exec_date] * 3,
                "ts_code": codes * 2,
                "signal_rank": [1, 2, 3] * 2,
            }
        )
        quotes_df = self._quotes(trade_dates, codes)

        captured: list[pl.DataFrame] = []

        def _fake_calc_ic(signal_rank: pl.Series, forward_return: pl.Series) -> float:
            captured.append(pl.DataFrame({"signal_rank": signal_rank, "forward_return": forward_return}))
            return 1.0

        monkeypatch.setattr(BacktestMetrics, "calc_ic", staticmethod(_fake_calc_ic))

        ic_series, ic_dates, ic_sample_sizes = engine._calc_ic_series(signals, quotes_df, trade_dates)

        assert exec_date in plan_set
        assert non_plan_exec_date not in plan_set
        # 非调仓日入场被剔除；仅调仓日样本保留，且信号日精确对应
        assert ic_dates == [signal_date]
        assert ic_sample_sizes == [len(codes)]
        assert ic_series.to_list() == pytest.approx([1.0])
        # 持有窗口 = 执行日到下个调仓日（周度收益），而非次交易日
        price = {(str(r["ts_code"]), r["trade_date"]): float(r["qfq_open"]) for r in quotes_df.iter_rows(named=True)}
        expected_returns = [(price[(code, exit_date)] / price[(code, exec_date)] - 1) * 100 for code in codes]
        assert len(captured) == 1
        period = captured[0].sort("signal_rank")
        assert period["signal_rank"].to_list() == [1, 2, 3]
        assert period["forward_return"].to_list() == pytest.approx(expected_returns)

    def test_ic_with_monthly_freq_uses_monthly_return(self, monkeypatch) -> None:
        """月频 IC 只在调仓计划内的执行日入场，持有到下个调仓日。

        D4-06：非调仓执行日不发生交易，其「入场」是虚拟样本，不得进入 IC。
        期望窗口由 ``_build_rebalance_plan`` 派生，不硬编码首月/持有期天数。
        """
        engine = self._make_engine(rebalance_freq="monthly", min_ic_sample_size=3)
        trade_dates = [
            date(2024, 1, 29),
            date(2024, 1, 30),
            date(2024, 1, 31),
            date(2024, 2, 1),
            date(2024, 2, 2),
            date(2024, 2, 5),
            date(2024, 3, 1),
            date(2024, 3, 4),
        ]
        codes = ["000001.SZ", "000002.SZ", "000003.SZ"]
        plan = engine._build_rebalance_plan(trade_dates, None, "monthly")
        plan_set = set(plan)
        # 计划内且存在后续调仓日的执行日才是可测量窗口的入场日（末个调仓日截尾）
        entries = [d for d in plan if engine._next_rebalance_date_in_plan(plan, d) is not None]
        exec_date = entries[-1]
        exit_date = engine._next_rebalance_date_in_plan(plan, exec_date)
        assert exit_date is not None
        signal_date = trade_dates[trade_dates.index(exec_date) - 1]
        # 非调仓执行日：旧实现按「次交易日」近似为合法入场，新语义应剔除
        non_plan_exec_date = next(d for d in trade_dates[1:] if d not in plan_set)
        non_plan_signal_date = trade_dates[trade_dates.index(non_plan_exec_date) - 1]

        signals = pl.DataFrame(
            {
                "signal_date": [signal_date] * 3 + [non_plan_signal_date] * 3,
                "execution_date": [exec_date] * 3 + [non_plan_exec_date] * 3,
                "ts_code": codes * 2,
                "signal_rank": [1, 2, 3] * 2,
            }
        )
        quotes_df = self._quotes(trade_dates, codes)

        captured: list[pl.DataFrame] = []

        def _fake_calc_ic(signal_rank: pl.Series, forward_return: pl.Series) -> float:
            captured.append(pl.DataFrame({"signal_rank": signal_rank, "forward_return": forward_return}))
            return 1.0

        monkeypatch.setattr(BacktestMetrics, "calc_ic", staticmethod(_fake_calc_ic))

        ic_series, ic_dates, ic_sample_sizes = engine._calc_ic_series(signals, quotes_df, trade_dates)

        assert exec_date in plan_set
        assert non_plan_exec_date not in plan_set
        # 非调仓日入场被剔除；仅调仓日样本保留，且信号日精确对应
        assert ic_dates == [signal_date]
        assert ic_sample_sizes == [len(codes)]
        assert ic_series.to_list() == pytest.approx([1.0])
        # 持有窗口 = 执行日到下个调仓日（月度收益），而非次交易日
        price = {(str(r["ts_code"]), r["trade_date"]): float(r["qfq_open"]) for r in quotes_df.iter_rows(named=True)}
        expected_returns = [(price[(code, exit_date)] / price[(code, exec_date)] - 1) * 100 for code in codes]
        assert len(captured) == 1
        period = captured[0].sort("signal_rank")
        assert period["signal_rank"].to_list() == [1, 2, 3]
        assert period["forward_return"].to_list() == pytest.approx(expected_returns)

    def test_ic_returns_zero_for_insufficient_data(self) -> None:
        """测试数据不足时 IC 返回空序列。"""
        engine = self._make_engine(rebalance_freq="daily")
        trade_dates = [date(2024, 1, 2), date(2024, 1, 3)]
        signals = pl.DataFrame(
            {
                "signal_date": [],
                "execution_date": [],
                "ts_code": [],
                "signal_rank": [],
            }
        )
        quotes_df = pl.DataFrame(
            {
                "ts_code": ["000001.SZ", "000001.SZ"],
                "trade_date": trade_dates,
                "raw_open": [10.0, 10.5],
                "raw_close": [10.2, 10.7],
                "qfq_open": [10.0, 10.5],
                "qfq_close": [10.2, 10.7],
            }
        )
        ic_series, ic_dates, ic_sample_sizes = engine._calc_ic_series(signals, quotes_df, trade_dates)
        assert len(ic_series) == 0


class TestDiffRebalance:
    """D4-4：差集调仓——只交易集合差与权重差，不做全清全买。"""

    def _make_engine(self, **kwargs) -> VectorBacktestEngine:
        config = BacktestConfig(
            start_date=date(2024, 1, 1),
            end_date=date(2024, 1, 31),
            **kwargs,
        )
        engine = VectorBacktestEngine.__new__(VectorBacktestEngine)
        engine.config = config
        engine.cost_model = TransactionCostModel(TransactionCostConfig(slippage_bps=0.0))
        return engine

    @staticmethod
    def _quote(exec_date: date, price: float = 10.0) -> pl.DataFrame:
        return pl.DataFrame(
            {
                "ts_code": ["000001.SZ"],
                "trade_date": [exec_date],
                "raw_open": [price],
                "raw_close": [price],
                "qfq_open": [price],
                "qfq_close": [price],
                "is_tradable": [True],
                "avg_daily_volume": [5_000_000.0],
            }
        )

    @staticmethod
    def _quote_with_ratio(exec_date: date, price: float, qfq_ratio: float) -> pl.DataFrame:
        """构造带非整数 qfq_ratio 的单标的行情（名义股数 = 复权单位 × ratio）。"""
        return pl.DataFrame(
            {
                "ts_code": ["000001.SZ"],
                "trade_date": [exec_date],
                "raw_open": [price],
                "raw_close": [price],
                "qfq_open": [price * qfq_ratio],
                "qfq_close": [price * qfq_ratio],
                "qfq_ratio": [qfq_ratio],
                "is_tradable": [True],
                "avg_daily_volume": [5_000_000.0],
            }
        )

    def test_dropped_position_sold_and_overlap_kept(self) -> None:
        """目标移除的持仓被清仓，重叠持仓不产生反向买卖。

        场景（weekly，平盘价无漂移）：
        - 1/9（T1，T0 信号的首个可执行日）再平衡：目标 {A, B} → 建仓 A、B
        - 1/15 再平衡：目标 {B} → A 被移除 → 卖出 A；B 保持
        """
        engine = self._make_engine(rebalance_freq="weekly")
        trade_dates = [date(2024, 1, 8), date(2024, 1, 9), date(2024, 1, 15)]
        signals = pl.DataFrame(
            {
                "execution_date": [date(2024, 1, 9), date(2024, 1, 9), date(2024, 1, 15)],
                "ts_code": ["000001.SZ", "000002.SZ", "000002.SZ"],
                "signal_rank": [1, 2, 1],
            }
        )
        quotes_df = pl.DataFrame(
            {
                "ts_code": ["000001.SZ", "000002.SZ", "000001.SZ", "000002.SZ"],
                "trade_date": [date(2024, 1, 9), date(2024, 1, 9), date(2024, 1, 15), date(2024, 1, 15)],
                "raw_open": [10.0, 10.0, 10.0, 10.0],
                "raw_close": [10.0, 10.0, 10.0, 10.0],
                "qfq_open": [10.0, 10.0, 10.0, 10.0],
                "qfq_close": [10.0, 10.0, 10.0, 10.0],
                "is_tradable": [True, True, True, True],
            }
        )
        trades, positions, skipped, warnings, _ = engine._simulate_trades(signals, quotes_df, trade_dates)
        sells = trades.filter(pl.col("action") == "sell") if not trades.is_empty() else pl.DataFrame()
        assert len(sells) == 1
        assert sells["ts_code"][0] == "000001.SZ"
        final_pos = positions.tail(1)["positions"][0]
        # 已清仓标的在持仓记录中被标记为 None（closed）
        assert final_pos["000001.SZ"] is None
        assert final_pos["000002.SZ"] is not None

    def test_new_position_bought_and_overlap_kept(self) -> None:
        """新增目标被买入，重叠持仓被减持但不清仓（不重建）。

        场景（weekly，平盘价无漂移）：
        - 1/9（T1，T0 信号的首个可执行日）再平衡：目标 {A} → 建仓 A
        - 1/15 再平衡：目标 {A, B} → B 新增 → 买入 B；A 减持但保留
        """
        engine = self._make_engine(rebalance_freq="weekly", max_single_weight=1.0)
        trade_dates = [date(2024, 1, 8), date(2024, 1, 9), date(2024, 1, 15)]
        signals = pl.DataFrame(
            {
                "execution_date": [date(2024, 1, 9), date(2024, 1, 15), date(2024, 1, 15)],
                "ts_code": ["000001.SZ", "000001.SZ", "000002.SZ"],
                "signal_rank": [1, 1, 2],
            }
        )
        quotes_df = pl.DataFrame(
            {
                "ts_code": ["000001.SZ", "000002.SZ", "000001.SZ", "000002.SZ"],
                "trade_date": [date(2024, 1, 9), date(2024, 1, 9), date(2024, 1, 15), date(2024, 1, 15)],
                "raw_open": [10.0, 10.0, 10.0, 10.0],
                "raw_close": [10.0, 10.0, 10.0, 10.0],
                "qfq_open": [10.0, 10.0, 10.0, 10.0],
                "qfq_close": [10.0, 10.0, 10.0, 10.0],
                "is_tradable": [True, True, True, True],
            }
        )
        trades, positions, skipped, warnings, _ = engine._simulate_trades(signals, quotes_df, trade_dates)
        buys = trades.filter(pl.col("action") == "buy") if not trades.is_empty() else pl.DataFrame()
        sells = trades.filter(pl.col("action") == "sell") if not trades.is_empty() else pl.DataFrame()
        assert set(buys["ts_code"].to_list()) == {"000001.SZ", "000002.SZ"}
        # A 减持到目标权重但不清仓（不重建）
        assert len(sells) == 1
        assert sells["ts_code"][0] == "000001.SZ"
        assert int(sells["volume"][0]) > 0
        final_pos = positions.tail(1)["positions"][0]
        assert final_pos["000001.SZ"] is not None
        assert final_pos["000002.SZ"] is not None

    def test_partial_sell_amortizes_cost_basis_and_records_trade(self) -> None:
        """部分减持记录 sell 交易并按平均成本摊销剩余 cost_basis（A7/A9）。

        场景：持仓 1000 股@10（成本 10000），减持至目标市值 5000 → 卖出约一半。
        """
        sim, config = self._make_simulator(cash_reserve_pct=0.1)
        sim.cash = 0.0
        sim.positions["000001.SZ"] = {
            "volume": 1000,
            "cost_basis": 10000.0,
            "entry_date": date(2024, 1, 1),
            "entry_price": 10.0,
            "qfq_entry_price": 10.0,
        }
        quote = self._quote(date(2024, 1, 2), price=10.0)
        sim._sell_position_to_value(date(2024, 1, 2), "000001.SZ", quote, target_value=5000.0)

        sells = pl.DataFrame(sim.trades_list).filter(pl.col("action") == "sell") if sim.trades_list else pl.DataFrame()
        assert len(sells) == 1
        assert sells["volume"][0] == 500
        pos = sim.positions["000001.SZ"]
        assert pos["volume"] == 500
        # 平均成本摊销：成本按卖出比例减半
        assert pos["cost_basis"] == pytest.approx(5000.0, abs=1e-6)
        assert sim.cash == pytest.approx(float(sells["net_amount"][0]), abs=1e-6)

    def _make_simulator(
        self,
        cost_config: TransactionCostConfig | None = None,
        **kwargs,
    ) -> tuple[PortfolioSimulator, BacktestConfig]:
        config = BacktestConfig(
            start_date=date(2024, 1, 1),
            end_date=date(2024, 1, 31),
            **kwargs,
        )
        simulator = PortfolioSimulator(
            config,
            TransactionCostModel(cost_config or TransactionCostConfig(slippage_bps=0.0)),
        )
        return simulator, config

    @staticmethod
    def _add_pos(sim: PortfolioSimulator, ts_code: str, volume: int, price: float) -> None:
        sim.positions[ts_code] = {
            "volume": volume,
            "cost_basis": float(volume * price),
            "entry_date": date(2024, 1, 1),
            "entry_price": price,
            "qfq_entry_price": price,
        }

    def test_reset_restores_default_state(self) -> None:
        """reset() 清空交易/持仓/现金回初始资本（覆盖 51-57）。

        用于引擎可能复用一个模拟器实例的路径，保证状态可重建。
        """
        sim, config = self._make_simulator()
        self._add_pos(sim, "000001.SZ", 1000, 10.0)
        sim.cash = 50.0
        sim.trades_list.append({"action": "sell"})
        sim.skipped_list.append({"reason": "no_quote"})
        sim.positions_list.append({"trade_date": date(2024, 1, 1)})
        sim.warnings.append("warn")
        sim._last_known_prices["000001.SZ"] = 10.0

        sim.reset()

        assert sim.cash == config.initial_capital
        assert sim.positions == {}
        assert sim.trades_list == []
        assert sim.skipped_list == []
        assert sim.positions_list == []
        assert sim.warnings == []
        assert sim._last_known_prices == {}

    def test_rebalance_with_invalid_weights_sells_all(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """权重计算无效（空权重）时按全清仓处理，不买入任何新仓（覆盖 100-101）。

        语义：无法确定目标权重属于数据异常，选择 on_empty_signal="liquidate"
        时保守全清仓；该分支与空信号分支共用 _handle_empty_signal。
        """
        sim, _config = self._make_simulator(on_empty_signal="liquidate")
        self._add_pos(sim, "000001.SZ", 1000, 10.0)
        sim.cash = 0.0

        from strategies.backtest import position_sizer as _ps

        class _EmptySizer:
            def compute_weights(self, signals, quotes, config):
                return pl.DataFrame(schema={"ts_code": pl.Utf8, "weight": pl.Float64})

        monkeypatch.setattr(_ps, "get_sizer", lambda sizing: _EmptySizer())

        signals = pl.DataFrame(
            {
                "execution_date": [date(2024, 1, 8)],
                "ts_code": ["000002.SZ"],
                "signal_rank": [1],
            }
        )
        sim._rebalance_diff(date(2024, 1, 8), signals, self._quote(date(2024, 1, 8)))

        assert "000001.SZ" in [t["ts_code"] for t in sim.trades_list if t["action"] == "sell"]
        assert "000002.SZ" not in sim.positions

    def test_rebalance_skips_when_total_assets_non_positive(self) -> None:
        """D05-05: total_assets <= 0 时不得除零、不得开新仓、不得反转阈值符号。

        场景：微额卖出被最低佣金击穿后现金截断为 0 且无持仓——旧实现会以 0 为
        分母计算漂移比例并抛 ZeroDivisionError。
        """
        sim, _config = self._make_simulator(cash_reserve_pct=0.0)
        sim.cash = 0.0

        signals = pl.DataFrame(
            {
                "execution_date": [date(2024, 1, 8)],
                "ts_code": ["000001.SZ"],
                "signal_rank": [1],
            }
        )
        sim._rebalance_diff(date(2024, 1, 8), signals, self._quote(date(2024, 1, 8)))

        assert sim.trades_list == []
        assert sim.positions == {}
        assert sim.cash == 0.0

    def test_empty_signal_hold_keeps_positions(self) -> None:
        """D1-M5：on_empty_signal="hold"（默认）时空信号再平衡日保留持仓、不产生交易。

        场景：周度再平衡，1/8 建仓后，1/15 当日信号为空 → 保持现有持仓，
        卖出表为空、持仓仍存在，空信号天数计入 empty_signal_days（MAJOR-01 起
        不再写 data_warnings，避免「无信号→hold」被误报为数据质量问题）。
        """
        sim, _config = self._make_simulator(rebalance_freq="weekly", on_empty_signal="hold")
        self._add_pos(sim, "000001.SZ", 1000, 10.0)
        sim.cash = 10000.0
        empty_signals = pl.DataFrame(
            {
                "execution_date": [],
                "ts_code": [],
                "signal_rank": [],
            }
        )
        sim._rebalance_diff(date(2024, 1, 15), empty_signals, self._quote(date(2024, 1, 15)))

        assert "000001.SZ" in sim.positions
        assert not [t for t in sim.trades_list if t["action"] == "sell"]
        # MAJOR-01: 空信号不再写 data_warnings，改为 empty_signal_days 计数
        assert sim.empty_signal_days == 1

    def test_empty_signal_liquidate_sells_all(self) -> None:
        """D1-M5：on_empty_signal="liquidate" 时空信号再平衡日全清仓。

        语义：显式选择「全部清仓」时沿用旧行为——清空所有持仓；空信号天数
        同样计入 empty_signal_days（与 hold 分支共用 _handle_empty_signal）。
        """
        sim, _config = self._make_simulator(rebalance_freq="weekly", on_empty_signal="liquidate")
        self._add_pos(sim, "000001.SZ", 1000, 10.0)
        sim.cash = 10000.0
        empty_signals = pl.DataFrame(
            {
                "execution_date": [],
                "ts_code": [],
                "signal_rank": [],
            }
        )
        sim._rebalance_diff(date(2024, 1, 15), empty_signals, self._quote(date(2024, 1, 15)))

        assert "000001.SZ" not in sim.positions
        assert [t for t in sim.trades_list if t["action"] == "sell"]
        # MAJOR-01: 空信号不再写 data_warnings，改为 empty_signal_days 计数
        assert sim.empty_signal_days == 1

    def test_config_validate_rejects_bad_on_empty_signal(self) -> None:
        """D1-M5：on_empty_signal 取值非法时 validate() 报错。"""
        config = BacktestConfig(
            start_date=date(2024, 1, 1),
            end_date=date(2024, 1, 31),
            on_empty_signal="sell_all",  # type: ignore[arg-type]
        )
        errors = config.validate()
        assert any("on_empty_signal" in e for e in errors)

    def test_rebalance_uses_entry_price_when_no_quote_for_held_position(self) -> None:
        """已持仓标的当日无报价时用 entry_price 兜底估算市值（覆盖 115）。

        场景：B 在目标内但当日行情缺失，不影响再平衡计算（用成本兜底）。
        """
        sim, config = self._make_simulator(rebalance_freq="weekly", min_rebalance_delta_pct=0.001)
        sim.cash = 50000.0
        self._add_pos(sim, "000002.SZ", 1000, 10.0)
        signals = pl.DataFrame(
            {
                "execution_date": [date(2024, 1, 8), date(2024, 1, 8)],
                "ts_code": ["000001.SZ", "000002.SZ"],
                "signal_rank": [1, 2],
            }
        )
        # 仅 000001.SZ 有报价（000002.SZ 缺失）
        quotes = self._quote(date(2024, 1, 8))
        sim.stock_meta = {"000002.SZ": {"delist_date": None}}
        sim.process_day(date(2024, 1, 8), signals, quotes, is_rebalance=True)
        # 不应抛异常；000002.SZ 以 entry_price 兜底参与市值，不被误清仓
        assert "000002.SZ" in sim.positions

    def test_sell_position_no_quote_and_not_delisted_skips(self) -> None:
        """卖出时无报价且未退市 → 记 no_quote 跳过（覆盖 202-212）。"""
        sim, _config = self._make_simulator()
        self._add_pos(sim, "000001.SZ", 1000, 10.0)
        sim.stock_meta = {"000001.SZ": {"delist_date": None}}
        sim._sell_position(date(2024, 1, 8), "000001.SZ", sim.positions["000001.SZ"], quote=None)
        assert any(r["reason"] == "no_quote" for r in sim.skipped_list)
        assert "000001.SZ" in sim.positions
        # MAJOR-01: 常规撮合 no_quote skip 仅进 skipped_list（上方已断言），
        # 不再写 data_warnings（避免「卖出被跳过」被误报为数据质量问题）。
        assert not any(w for w in sim.warnings)

    def test_sell_position_to_value_no_quote_and_not_delisted_skips(self) -> None:
        """减持时无报价且未退市 → 记 no_quote 跳过（覆盖 285-298）。"""
        sim, _config = self._make_simulator()
        self._add_pos(sim, "000001.SZ", 1000, 10.0)
        sim.stock_meta = {"000001.SZ": {"delist_date": None}}
        sim._sell_position_to_value(date(2024, 1, 8), "000001.SZ", None, target_value=5000.0)
        assert any(r["reason"] == "no_quote" for r in sim.skipped_list)
        assert "000001.SZ" in sim.positions

    def test_sell_position_suspended_skips(self) -> None:
        """卖出遇停牌 → 记 suspended 跳过（覆盖 202-212 的 suspended 分支）。"""
        sim, _config = self._make_simulator()
        self._add_pos(sim, "000001.SZ", 1000, 10.0)
        q = self._quote(date(2024, 1, 8), 10.0).with_columns(pl.lit(False).alias("is_tradable"))
        sim._sell_position(date(2024, 1, 8), "000001.SZ", sim.positions["000001.SZ"], q)
        assert any(r["reason"] == "suspended" for r in sim.skipped_list)
        assert "000001.SZ" in sim.positions

    def test_sell_position_to_value_suspended_skips(self) -> None:
        """减持遇停牌 → 记 suspended 跳过（覆盖 302-312）。"""
        sim, _config = self._make_simulator()
        self._add_pos(sim, "000001.SZ", 1000, 10.0)
        q = self._quote(date(2024, 1, 8), 10.0).with_columns(pl.lit(False).alias("is_tradable"))
        sim._sell_position_to_value(date(2024, 1, 8), "000001.SZ", q, target_value=5000.0)
        assert any(r["reason"] == "suspended" for r in sim.skipped_list)
        assert "000001.SZ" in sim.positions

    def test_sell_position_to_value_next_close(self) -> None:
        """减持用 next_close 成交价（覆盖 329）并正确摊销成本。"""
        sim, _config = self._make_simulator(execution_price="next_close")
        self._add_pos(sim, "000001.SZ", 1000, 10.0)
        q = self._quote(date(2024, 1, 8), price=10.0)
        sim._sell_position_to_value(date(2024, 1, 8), "000001.SZ", q, target_value=5000.0)
        sells = [t for t in sim.trades_list if t["action"] == "sell"]
        assert len(sells) == 1
        assert sim.positions["000001.SZ"]["volume"] < 1000
        assert sim.positions["000001.SZ"]["cost_basis"] == pytest.approx(5000.0, abs=1e-6)

    def test_sell_position_to_value_full_sell_fallback(self) -> None:
        """减持量无效（>= 现持仓）→ 复用全额清仓（覆盖 337-339）。"""
        sim, _config = self._make_simulator()
        self._add_pos(sim, "000001.SZ", 1000, 10.0)
        q = self._quote(date(2024, 1, 8), price=10.0)
        # target_value 为 0 → sell_value = current_value → volume >= pos.volume → 全额清仓
        sim._sell_position_to_value(date(2024, 1, 8), "000001.SZ", q, target_value=0.0)
        assert "000001.SZ" not in sim.positions
        sells = [t for t in sim.trades_list if t["action"] == "sell"]
        assert len(sells) == 1
        assert sells[0]["volume"] == 1000

    def test_sell_position_to_value_fractional_holding_full_liquidation(self) -> None:
        """D05-04：非整数名义持仓（ratio=1.0325 → 1032.5 股）目标归零须彻底清仓。

        旧实现 int(1032.5)=1032 落到整手部分减持，残留碎股永久占槽位；
        修复后按容差判定全清并复用 _sell_position，按完整名义股数成交。
        """
        sim, _config = self._make_simulator(cash_reserve_pct=0.1)
        sim.cash = 0.0
        sim.positions["000001.SZ"] = {
            "volume": 1000.0,
            "cost_basis": 10000.0,
            "entry_date": date(2024, 1, 1),
            "entry_price": 10.0,
            "qfq_entry_price": 10.0,
        }
        quote = self._quote_with_ratio(date(2024, 1, 2), 10.0, 1.0325)
        sim._sell_position_to_value(date(2024, 1, 2), "000001.SZ", quote, target_value=0.0)

        assert "000001.SZ" not in sim.positions  # 彻底移除，无残留碎股
        sells = [t for t in sim.trades_list if t["action"] == "sell"]
        assert len(sells) == 1
        assert sells[0]["volume"] == pytest.approx(1032.5)
        assert sim.cash == pytest.approx(sells[0]["net_amount"])

    def test_sell_position_to_value_partial_below_one_lot_skips(self) -> None:
        """D4-04②: 主板部分减持须为 100 股整数倍——减持 60 股（不足一手）跳过，不误清仓。

        场景：持仓 1000 股@10（成本 10000），目标市值 9400 → 名义减持 60 股（不足一手），
        按 A 股主板申报规则无法成单，须保持持仓不动，而非 BT-08 旧口径的零股成交。
        """
        sim, _config = self._make_simulator(cash_reserve_pct=0.1)
        sim.cash = 0.0
        sim.positions["000001.SZ"] = {
            "volume": 1000,
            "cost_basis": 10000.0,
            "entry_date": date(2024, 1, 1),
            "entry_price": 10.0,
            "qfq_entry_price": 10.0,
        }
        quote = self._quote(date(2024, 1, 2), price=10.0)
        sim._sell_position_to_value(date(2024, 1, 2), "000001.SZ", quote, target_value=9400.0)

        sells = [t for t in sim.trades_list if t["action"] == "sell"]
        assert sells == []  # 不足一手的部分减持按规则跳过，不成交
        assert sim.positions["000001.SZ"]["volume"] == 1000

    def test_sell_position_to_value_sub_one_share_skips_not_liquidates(self) -> None:
        """BT-08: 减持量不足 1 股市值时跳过减持（不误全额清仓）。

        场景：持仓 1000 股@10（成本 10000），目标市值 9999 → sell_value=1 元 → volume=0
        → 跳过减持（保持持仓），而非旧实现的误清仓全部持仓。
        """
        sim, _config = self._make_simulator()
        self._add_pos(sim, "000001.SZ", 1000, 10.0)
        q = self._quote(date(2024, 1, 8), price=10.0)
        sim._sell_position_to_value(date(2024, 1, 8), "000001.SZ", q, target_value=9999.0)
        assert "000001.SZ" in sim.positions  # 持仓保留，不清仓
        assert sim.positions["000001.SZ"]["volume"] == 1000
        sells = [t for t in sim.trades_list if t["action"] == "sell"]
        assert sells == []  # 无卖出交易

    def test_sell_position_zero_price_skips_invalid_price(self) -> None:
        """卖出名义价 <= 0（数据损坏）时记 invalid_price 跳过，不得以零价清仓。

        若不跳过，持仓会按 0 元成交（净值被静默清零、现金还被费用扣成负数），
        与买入侧 F3-06 的 invalid_price 护栏语义对齐。
        """
        sim, _config = self._make_simulator()
        self._add_pos(sim, "000001.SZ", 1000, 10.0)
        q = self._quote(date(2024, 1, 8), price=0.0)
        sim._sell_position(date(2024, 1, 8), "000001.SZ", sim.positions["000001.SZ"], q)
        assert any(r["reason"] == "invalid_price" for r in sim.skipped_list)
        assert "000001.SZ" in sim.positions
        assert [t for t in sim.trades_list if t["action"] == "sell"] == []
        # 常规撮合 skip 仅入明细，不写 data_warnings
        assert not any(w for w in sim.warnings)

    def test_sell_position_to_value_zero_price_skips_without_division_error(self) -> None:
        """减持遇名义价 0 时先跳过 invalid_price，避免 ``sell_value / exit_price`` 的 0/0。"""
        sim, _config = self._make_simulator()
        self._add_pos(sim, "000001.SZ", 1000, 10.0)
        q = self._quote(date(2024, 1, 8), price=0.0)
        sim._sell_position_to_value(date(2024, 1, 8), "000001.SZ", q, target_value=5000.0)
        assert any(r["reason"] == "invalid_price" for r in sim.skipped_list)
        assert "000001.SZ" in sim.positions
        assert [t for t in sim.trades_list if t["action"] == "sell"] == []

    def test_buy_to_target_scales_when_exceeds_budget(self) -> None:
        """买入总额超预算时按比例缩减（覆盖 386-390）。"""
        sim, _config = self._make_simulator()
        sim.cash = 5000.0
        targets = {"000001.SZ": 3000.0, "000002.SZ": 3000.0}
        base = self._quote(date(2024, 1, 8), 10.0)
        q1 = base
        q2 = base.with_columns(pl.lit("000002.SZ").alias("ts_code"))
        quotes_by_code = {"000001.SZ": q1, "000002.SZ": q2}
        sim._buy_to_target(date(2024, 1, 8), targets, quotes_by_code, budget=4000.0)
        buys = [t for t in sim.trades_list if t["action"] == "buy"]
        assert len(buys) == 2
        # 缩减后总买入额不超过 budget
        total_amount = sum(t["gross_amount"] for t in buys)
        assert total_amount <= 4000.0 + 1e-6

    def test_buy_to_target_insufficient_cash_skips(self) -> None:
        """买入所需现金不足 → 记 insufficient_cash 跳过（覆盖 cash 边界分支）。

        构造 volume>0 但 net_amount 超出 sim.cash 的场景（价格 10 元足够 100 股整手，
        目标 10 万元 → volume=10000 股，成本 10 万 > cash 100 元）。
        """
        sim, _config = self._make_simulator()
        sim.cash = 100.0
        targets = {"000001.SZ": 100000.0}
        quotes_by_code = {"000001.SZ": self._quote(date(2024, 1, 8), 10.0)}
        sim._buy_to_target(date(2024, 1, 8), targets, quotes_by_code, budget=100000.0)
        # 10 元/股 × 10000 股 → net_amount 远超现金 → skipped
        assert any(r["reason"] == "insufficient_cash" for r in sim.skipped_list)
        assert "000001.SZ" not in sim.positions

    def test_buy_to_target_adds_to_existing_position(self) -> None:
        """加仓已存在持仓 → 累加 volume/cost_basis（覆盖 506-519 existing 分支）。"""
        sim, _config = self._make_simulator()
        sim.cash = 50000.0
        self._add_pos(sim, "000001.SZ", 100, 10.0)
        targets = {"000001.SZ": 10000.0}
        quotes_by_code = {"000001.SZ": self._quote(date(2024, 1, 8), 10.0)}
        sim._buy_to_target(date(2024, 1, 8), targets, quotes_by_code, budget=10000.0)
        assert sim.positions["000001.SZ"]["volume"] > 100
        assert sim.positions["000001.SZ"]["cost_basis"] > 1000.0

    def test_buy_to_target_weighted_average_entry_price(self) -> None:
        """M18-F1: 加仓后 entry_price/qfq_entry_price 按量加权平均（非最新批次价覆盖），
        保证 volume × qfq_entry_price 与不含费累计成本一致、持仓 pnl 展示不失真。"""
        sim, _config = self._make_simulator()
        sim.cash = 50000.0
        self._add_pos(sim, "000001.SZ", 100, 10.0)  # 首批：100 股@10
        targets = {"000001.SZ": 10000.0}
        quotes_by_code = {"000001.SZ": self._quote(date(2024, 1, 8), 20.0)}  # 二批：@20
        sim._buy_to_target(date(2024, 1, 8), targets, quotes_by_code, budget=10000.0)
        pos = sim.positions["000001.SZ"]
        assert pos["volume"] > 100
        second_volume = pos["volume"] - 100
        expected = (10.0 * 100 + 20.0 * second_volume) / pos["volume"]
        assert pos["entry_price"] == pytest.approx(expected)
        assert pos["qfq_entry_price"] == pytest.approx(expected)
        # 加权均价必然落在两批次价之间（排除"覆盖为 20"的旧行为）
        assert 10.0 < pos["entry_price"] < 20.0

    def test_buy_to_target_lot_size_indivisible_attribution(self) -> None:
        """BT-05: 单笔预算不足一手 → 归因 lot_size_indivisible（非 insufficient_cash），
        并带 target_value / min_lot_cost 供用户判断差多少。"""
        sim, _config = self._make_simulator()
        sim.cash = 500000.0
        # 股价 10000 元/手=100 万，单笔目标 1.8 万不足一手
        targets = {"000001.SZ": 18000.0}
        quotes_by_code = {"000001.SZ": self._quote(date(2024, 1, 8), 10000.0)}
        sim._buy_to_target(date(2024, 1, 8), targets, quotes_by_code, budget=18000.0)
        assert len(sim.skipped_list) == 1
        skip = sim.skipped_list[0]
        assert skip["reason"] == "lot_size_indivisible"
        assert skip["target_value"] == pytest.approx(18000.0)
        assert skip["min_lot_cost"] == pytest.approx(10000.0 * 100)
        assert "000001.SZ" not in sim.positions

    def test_buy_to_target_insufficient_cash_keeps_attribution_for_real_cash_shortfall(self) -> None:
        """BT-05: 真实现金不足（volume>0 但 net_amount>cash）仍归因 insufficient_cash，
        与 lot_size_indivisible 区分开。"""
        sim, _config = self._make_simulator()
        sim.cash = 100.0
        # 10000 元/股，目标 1000 万股 → volume>0，但 net_amount 远超现金
        targets = {"000001.SZ": 100000.0}
        quotes_by_code = {"000001.SZ": self._quote(date(2024, 1, 8), 10.0)}
        sim._buy_to_target(date(2024, 1, 8), targets, quotes_by_code, budget=100000.0)
        assert any(r["reason"] == "insufficient_cash" for r in sim.skipped_list)
        assert not any(r["reason"] == "lot_size_indivisible" for r in sim.skipped_list)

    def test_buy_to_target_shrink_cost_failure_falls_back_to_cash_attribution(self) -> None:
        """D05-07: 缩量试探各档位费用模型均不可用 → 不中断整轮，按资金不足归因。

        首笔申报 10000 股（净支出 101000）超过现金 2000 → 比例缩放试探 100 股；
        成本模型对这些档位持续拒绝时，循环结束仍以原成本走 insufficient_cash 留痕
        （保留原申报量），而不是抛错或静默跳过。
        """
        sim, _config = self._make_simulator()
        sim.cash = 2000.0
        targets = {"000001.SZ": 100000.0}
        quotes_by_code = {"000001.SZ": self._quote(date(2024, 1, 8), 10.0)}
        first_cost = TransactionCost(
            gross_amount=101000.0,
            commission=0.0,
            stamp_duty=0.0,
            transfer_fee=0.0,
            slippage_cost=0.0,
            net_amount=101000.0,
            slippage_adjusted_price=10.0,
        )
        calls: list[float] = []

        def _fake_calculate(*, price, volume, is_buy, avg_daily_volume, trade_date):
            calls.append(volume)
            if len(calls) == 1:
                return first_cost
            raise ValueError("invalid execution price")

        with patch.object(sim.cost_model, "calculate", side_effect=_fake_calculate):
            sim._buy_to_target(date(2024, 1, 8), targets, quotes_by_code, budget=100000.0)

        # 首笔 10000 股 + 至少一次比例缩量试探
        assert calls[0] == 10000.0
        assert len(calls) > 1
        skips = [r for r in sim.skipped_list if r["ts_code"] == "000001.SZ"]
        assert len(skips) == 1
        assert skips[0]["reason"] == "insufficient_cash"
        assert skips[0]["intended_volume"] == 10000.0
        assert "000001.SZ" not in sim.positions
        assert sim.trades_list == []

    def test_buy_to_target_star_board_shrinks_one_share_instead_of_rejecting(self) -> None:
        """D05-07: 科创板 205 股含费略超现金 → 缩量为 204 股成交，而非整笔拒单。

        旧实现 `volume - 100 = 105` 经 round_buy_volume 归 0（不足 200 股起点），
        把本可减 1 股成交的订单误判为资金不足；新实现按可用额度比例缩放后
        以 1 股步长收敛到可负担档位。
        """
        sim, _config = self._make_simulator()
        sim.cash = 2050.0
        quotes_by_code = {
            "688001.SH": self._quote(date(2024, 1, 8), 10.0).with_columns(pl.lit("688001.SH").alias("ts_code"))
        }
        # 目标 2050 元 @10 → 205 股（科创板 ≥200、1 股递增）
        sim._buy_to_target(date(2024, 1, 8), {"688001.SH": 2050.0}, quotes_by_code, budget=sim.cash)

        buys = [t for t in sim.trades_list if t["action"] == "buy"]
        assert len(buys) == 1
        assert buys[0]["volume"] == 204
        assert sim.positions["688001.SH"]["volume"] == 204
        assert sim.skipped_list == []

    def test_buy_to_target_star_board_below_min_lot_after_shrink_rejects(self) -> None:
        """D05-07: 缩放后不足科创板 200 股起点 → 仍按资金不足拒单并留痕（不伪造申报量）。"""
        sim, _config = self._make_simulator()
        sim.cash = 1000.0
        quotes_by_code = {
            "688001.SH": self._quote(date(2024, 1, 8), 10.0).with_columns(pl.lit("688001.SH").alias("ts_code"))
        }
        sim._buy_to_target(date(2024, 1, 8), {"688001.SH": 2050.0}, quotes_by_code, budget=100000.0)

        assert sim.trades_list == []
        assert "688001.SH" not in sim.positions
        skips = [r for r in sim.skipped_list if r["ts_code"] == "688001.SH"]
        assert len(skips) == 1
        assert skips[0]["reason"] == "insufficient_cash"
        assert skips[0]["intended_volume"] == 205

    def test_buy_to_target_main_board_high_slippage_scales_proportionally(self) -> None:
        """D05-07: 主板高滑点下单次减一手仍超预算 → 按比例缩量多手后成交。

        10% 滑点、申报 10 万股 @1 元：含滑点净支出 110034 超过现金 109000。
        旧实现仅减 100 股（约 110 元）仍超预算 → 整笔拒单；新实现比例缩量到
        99000 股（净支出约 108934）成交。
        """
        cost_config = TransactionCostConfig(slippage_bps=1000.0)
        sim, _config = self._make_simulator(cost_config=cost_config)
        sim.cash = 109000.0
        quotes_by_code = {"000001.SZ": self._quote(date(2024, 1, 8), 1.0)}
        sim._buy_to_target(date(2024, 1, 8), {"000001.SZ": 100000.0}, quotes_by_code, budget=sim.cash)

        buys = [t for t in sim.trades_list if t["action"] == "buy"]
        assert len(buys) == 1
        assert buys[0]["volume"] == 99000
        assert not any(r["reason"] == "insufficient_cash" for r in sim.skipped_list)
        assert sim.cash >= -1e-6

    def test_buy_to_target_reallocate_unfilled_closes_gap(self) -> None:
        """BT-05: reallocate_unfilled=True 时，高价股释放的预算按信号强度降序补分配到
        信号靠前但未满额的标的；默认 False 时行为不变（不产生补分配）。"""
        sim, config = self._make_simulator(reallocate_unfilled=True)
        sim.cash = 100000.0
        # 高价股 A（信号 rank 2，较弱）买不起一手；低价股 B（信号 rank 1，较强）已部分买入。
        # 设置 targets 使 A 释放预算，B 的缺口可被补足。
        high_price = 500.0  # A 一手成本 5 万
        low_price = 10.0  # B 一手成本 1 千
        targets = {"000001.SZ": 30000.0, "000002.SZ": 30000.0}
        q_high = self._quote(date(2024, 1, 8), high_price)
        q_low = self._quote(date(2024, 1, 8), low_price).with_columns(pl.lit("000002.SZ").alias("ts_code"))
        quotes_by_code = {"000001.SZ": q_high, "000002.SZ": q_low}
        signal_order = ["000002.SZ", "000001.SZ"]  # B 信号强
        sim._buy_to_target(
            date(2024, 1, 8),
            targets,
            quotes_by_code,
            budget=60000.0,
            signal_order=signal_order,
        )
        # A 买不起一手 → lot_size_indivisible 跳过
        a_skips = [r for r in sim.skipped_list if r["ts_code"] == "000001.SZ"]
        assert len(a_skips) == 1
        assert a_skips[0]["reason"] == "lot_size_indivisible"
        # B 第一遍满额（3 万目标，10 元/股）→ A 释放的预算无处可补（无缺口），
        # 但不会产生第二笔 B 买入（未超目标金额）
        b_trades = [t for t in sim.trades_list if t["ts_code"] == "000002.SZ"]
        assert len(b_trades) == 1
        # 补分配在 B 有缺口时才执行——B 已满额，故无补分配成交；MAJOR-01 起
        # reallocate 提示只落 engine 日志（配置侧补分配，非数据质量缺陷）。
        assert sim.cash >= -1e-6

    def test_rebalance_reallocate_unfilled_uses_single_stock_headroom(self) -> None:
        """D05-03：经真实 ``_rebalance_diff`` 路径，补分配按单股硬上限余量续投。

        场景：initial_capital=30000、cash_reserve_pct=0、max_single_weight=0.5、
        reallocate_unfilled=True，三只等权（200/10/10 元）。200 元股目标 1 万不足一手
        → 释放 1 万；两只 10 元股第一遍各买 1000 股（1 万），距 1.5 万单股上限各余 5 千，
        补分配各再买 500 股，合计多买 1000 股，单股总持仓恰为硬上限且不突破。

        修复前补分配以第一遍 buy_targets 为上限（每只缺口不足一手），恒为 NO-OP，
        合计仅 2000 股。
        """
        zero_cost = TransactionCostConfig(
            commission_rate=0.0,
            commission_min=0.0,
            transfer_fee_rate=0.0,
            slippage_bps=0.0,
        )
        sim, _config = self._make_simulator(
            cost_config=zero_cost,
            initial_capital=30_000.0,
            cash_reserve_pct=0.0,
            max_single_weight=0.5,
            reallocate_unfilled=True,
        )
        exec_date = date(2024, 1, 8)
        prices = {"600000.SH": 200.0, "000001.SZ": 10.0, "000002.SZ": 10.0}
        signals = pl.DataFrame(
            {
                "execution_date": [exec_date] * 3,
                "ts_code": list(prices),
                "signal_rank": [1, 2, 3],
            }
        )
        quotes = pl.DataFrame(
            {
                "ts_code": list(prices),
                "trade_date": [exec_date] * 3,
                "raw_open": list(prices.values()),
                "raw_close": list(prices.values()),
                "qfq_open": list(prices.values()),
                "qfq_close": list(prices.values()),
                "is_tradable": [True] * 3,
                "avg_daily_volume": [5_000_000.0] * 3,
            }
        )

        sim._rebalance_diff(exec_date, signals, quotes)

        # 高价股买不起一手 → lot_size_indivisible；补分配只投向两只 10 元股
        assert any(r["ts_code"] == "600000.SH" and r["reason"] == "lot_size_indivisible" for r in sim.skipped_list)
        buys = [t for t in sim.trades_list if t["action"] == "buy"]
        assert {t["ts_code"] for t in buys} == {"000001.SZ", "000002.SZ"}
        volumes = {code: sum(t["volume"] for t in buys if t["ts_code"] == code) for code in ("000001.SZ", "000002.SZ")}
        # 第一遍各 1000 股 + 补分配各 500 股 → 合计多买约 1000 股
        assert volumes["000001.SZ"] == 1500
        assert volumes["000002.SZ"] == 1500
        assert sum(volumes.values()) - 2000 == pytest.approx(1000.0, abs=100.0)
        # 单股总持仓市值不超过 investable × max_single_weight（30000 × 0.5 = 15000）
        max_single_value = 30_000.0 * 0.5
        for code in ("000001.SZ", "000002.SZ"):
            pos_value = sim.positions[code]["volume"] * prices[code]
            assert pos_value <= max_single_value + 1e-6

    def test_rebalance_reallocate_unfilled_disabled_keeps_idle_cash(self) -> None:
        """D05-03：reallocate_unfilled=False 时行为不变——释放预算闲置，不产生补分配。"""
        zero_cost = TransactionCostConfig(
            commission_rate=0.0,
            commission_min=0.0,
            transfer_fee_rate=0.0,
            slippage_bps=0.0,
        )
        sim, _config = self._make_simulator(
            cost_config=zero_cost,
            initial_capital=30_000.0,
            cash_reserve_pct=0.0,
            max_single_weight=0.5,
            reallocate_unfilled=False,
        )
        exec_date = date(2024, 1, 8)
        prices = {"600000.SH": 200.0, "000001.SZ": 10.0, "000002.SZ": 10.0}
        signals = pl.DataFrame(
            {
                "execution_date": [exec_date] * 3,
                "ts_code": list(prices),
                "signal_rank": [1, 2, 3],
            }
        )
        quotes = pl.DataFrame(
            {
                "ts_code": list(prices),
                "trade_date": [exec_date] * 3,
                "raw_open": list(prices.values()),
                "raw_close": list(prices.values()),
                "qfq_open": list(prices.values()),
                "qfq_close": list(prices.values()),
                "is_tradable": [True] * 3,
                "avg_daily_volume": [5_000_000.0] * 3,
            }
        )

        sim._rebalance_diff(exec_date, signals, quotes)

        buys = [t for t in sim.trades_list if t["action"] == "buy"]
        assert {t["ts_code"] for t in buys} == {"000001.SZ", "000002.SZ"}
        # 无补分配：每只仅第一遍的 1000 股，高价股释放的 1 万闲置
        assert all(t["volume"] == 1000 for t in buys)
        assert sim.cash == pytest.approx(10_000.0, abs=1e-6)

    @staticmethod
    def _quote_values(ts_code: str, raw: float | None, qfq: float | None) -> pl.DataFrame:
        """构造允许注入 NULL/NaN/±inf/非正执行价的单行行情。"""
        return pl.DataFrame(
            {
                "ts_code": [ts_code],
                "trade_date": [date(2024, 1, 8)],
                "raw_open": [raw],
                "raw_close": [raw],
                "qfq_open": [qfq],
                "qfq_close": [qfq],
                "is_tradable": [True],
                "avg_daily_volume": [5_000_000.0],
            }
        )

    @pytest.mark.parametrize("bad_value", [float("nan"), float("inf"), float("-inf"), 0.0, -1.0, None])
    @pytest.mark.parametrize("bad_field", ["raw", "qfq"])
    def test_buy_to_target_invalid_exec_price_skips_bad_stock_only(self, bad_field: str, bad_value) -> None:
        """PORTFOLIO-01: 买入执行价 NULL/NaN/±inf/非正时只跳过坏标的，好标的照常成交。"""
        sim, _config = self._make_simulator()
        sim.cash = 200_000.0
        exec_date = date(2024, 1, 8)
        raw = bad_value if bad_field == "raw" else 10.0
        qfq = bad_value if bad_field == "qfq" else 10.0
        quotes_by_code = {
            "000002.SZ": self._quote_values("000002.SZ", raw, qfq),
            "000001.SZ": self._quote(exec_date, 10.0),
        }
        targets = {"000002.SZ": 10_000.0, "000001.SZ": 10_000.0}

        sim._buy_to_target(
            exec_date,
            targets,
            quotes_by_code,
            budget=200_000.0,
            signal_order=["000002.SZ", "000001.SZ"],
        )

        invalid = [r for r in sim.skipped_list if r["reason"] == "invalid_price"]
        assert len(invalid) == 1
        assert invalid[0]["ts_code"] == "000002.SZ"
        assert "000002.SZ" not in sim.positions
        assert "000001.SZ" in sim.positions
        assert math.isfinite(sim.cash) and sim.cash >= 0.0

    def test_buy_to_target_bad_stock_keeps_good_stock_valid_ratio(self) -> None:
        """PORTFOLIO-01: 坏报价股票存在时，好股票的有效 qfq_ratio 仍按名义股数正常成交。"""
        sim, _config = self._make_simulator()
        sim.cash = 200_000.0
        exec_date = date(2024, 1, 8)
        bad = self._quote_values("000002.SZ", float("nan"), float("nan"))
        good = pl.DataFrame(
            {
                "ts_code": ["000001.SZ"],
                "trade_date": [exec_date],
                "raw_open": [10.0],
                "raw_close": [10.0],
                "qfq_open": [20.0],
                "qfq_close": [20.0],
                "qfq_ratio": [2.0],
                "is_tradable": [True],
                "avg_daily_volume": [5_000_000.0],
            }
        )
        targets = {"000002.SZ": 10_000.0, "000001.SZ": 1_500.0}

        sim._buy_to_target(
            exec_date,
            targets,
            {"000002.SZ": bad, "000001.SZ": good},
            budget=200_000.0,
            signal_order=["000002.SZ", "000001.SZ"],
        )

        assert any(r["ts_code"] == "000002.SZ" and r["reason"] == "invalid_price" for r in sim.skipped_list)
        buys = [t for t in sim.trades_list if t["ts_code"] == "000001.SZ" and t["action"] == "buy"]
        assert len(buys) == 1
        assert buys[0]["volume"] == 100  # 名义股数 100（raw=10，目标 1500 不足一手 → 100）
        assert sim.positions["000001.SZ"]["volume"] == pytest.approx(50.0)  # ratio=2 → 50 复权单位
        assert math.isfinite(sim.cash) and sim.cash >= 0.0

    def test_buy_to_target_bad_stock_and_missing_ratio_both_skip_without_abort(self) -> None:
        """PORTFOLIO-01: 坏报价记 invalid_price；缺 ratio 的好股票记 missing_qfq_ratio，均不中断。"""
        sim, _config = self._make_simulator()
        sim.cash = 200_000.0
        exec_date = date(2024, 1, 8)
        bad = self._quote_values("000002.SZ", None, None)
        good_missing_ratio = pl.DataFrame(
            {
                "ts_code": ["000001.SZ"],
                "trade_date": [exec_date],
                "raw_open": [10.0],
                "raw_close": [10.0],
                "qfq_open": [10.0],
                "qfq_close": [10.0],
                "qfq_ratio": [None],
                "is_tradable": [True],
            }
        )
        targets = {"000002.SZ": 10_000.0, "000001.SZ": 10_000.0}

        sim._buy_to_target(
            exec_date,
            targets,
            {"000002.SZ": bad, "000001.SZ": good_missing_ratio},
            budget=200_000.0,
            signal_order=["000002.SZ", "000001.SZ"],
        )

        reasons = {(r["ts_code"], r["reason"]) for r in sim.skipped_list}
        assert ("000002.SZ", "invalid_price") in reasons
        assert ("000001.SZ", "missing_qfq_ratio") in reasons
        assert sim.positions == {}
        assert sim.trades_list == []
        assert math.isfinite(sim.cash) and sim.cash >= 0.0

    def test_buy_to_target_reallocate_skips_invalid_price_and_still_fills(self) -> None:
        """PORTFOLIO-01: 补分配遇 NaN 报价直接跳过（不重复记账、不抛异常），
        释放预算仍能续投到好标的。"""
        sim, _config = self._make_simulator(reallocate_unfilled=True)
        sim.cash = 45_000.0
        exec_date = date(2024, 1, 8)
        targets = {"000001.SZ": 30_000.0, "000002.SZ": 50_000.0, "000003.SZ": 5_000.0}
        quotes_by_code = {
            "000001.SZ": self._quote(exec_date, 500.0),  # 一手 5 万 > 目标 3 万 → 释放预算
            "000002.SZ": self._quote(exec_date, 10.0).with_columns(pl.lit("000002.SZ").alias("ts_code")),
            "000003.SZ": self._quote_values("000003.SZ", float("nan"), float("nan")),
        }
        # 000003.SZ 排在补分配前列：补分配遍历到它时必须跳过而非抛 ValueError。
        signal_order = ["000003.SZ", "000002.SZ", "000001.SZ"]

        sim._buy_to_target(
            exec_date,
            targets,
            quotes_by_code,
            budget=85_000.0,
            signal_order=signal_order,
        )

        # 坏股仅在主遍记录一次 invalid_price（补分配不重复记录）
        invalid = [r for r in sim.skipped_list if r["reason"] == "invalid_price"]
        assert len(invalid) == 1
        assert invalid[0]["ts_code"] == "000003.SZ"
        # 释放预算续投给好标的（主遍现金不足 → 补分配成交）
        good_buys = [t for t in sim.trades_list if t["ts_code"] == "000002.SZ" and t["action"] == "buy"]
        assert len(good_buys) == 1
        assert good_buys[0]["net_amount"] <= 50_000.0 + 1e-6
        assert "000003.SZ" not in sim.positions
        assert math.isfinite(sim.cash) and sim.cash >= 0.0

    def test_buy_to_target_lot_indivisible_over_threshold_hints(self) -> None:
        """BT-05: lot_size_indivisible 笔数超过候选 10% 时追加可执行建议（调参方向）。"""
        sim, _config = self._make_simulator()
        sim.cash = 1_000_000.0
        high_price = 200.0  # 一手 2 万
        targets = {"000001.SZ": 18000.0, "000002.SZ": 18000.0, "000003.SZ": 18000.0}
        q1 = self._quote(date(2024, 1, 8), high_price)
        q2 = self._quote(date(2024, 1, 8), high_price).with_columns(pl.lit("000002.SZ").alias("ts_code"))
        q3 = self._quote(date(2024, 1, 8), 10.0).with_columns(pl.lit("000003.SZ").alias("ts_code"))
        quotes_by_code = {"000001.SZ": q1, "000002.SZ": q2, "000003.SZ": q3}
        sim._buy_to_target(
            date(2024, 1, 8),
            targets,
            quotes_by_code,
            budget=sum(targets.values()),
        )
        # 2/3 候选（>10%）被 lot_size_indivisible 跳过 → 落到结构化 skipped_list；
        # MAJOR-01 起「candidates skipped」可执行建议仅落 engine 日志，不再写 data_warnings
        lot_skips = [r for r in sim.skipped_list if r["reason"] == "lot_size_indivisible"]
        assert len(lot_skips) == 2
        assert {r["ts_code"] for r in lot_skips} == {"000001.SZ", "000002.SZ"}
        # 提示不影响成交（低价股仍买入）
        assert any(t["ts_code"] == "000003.SZ" for t in sim.trades_list)

    def test_rebalance_buy_budget_respects_cash_when_insufficient(self) -> None:
        """item1：买入预算受真实可用现金钳制（触发等比缩放分支）。

        构造 investable 目标超过手头 cash 的场景，验证 budget 取
        min(investable, cash) 后，多标的买单被等比缩放到现金内，
        买入总额不超 cash，且现金不出现负值。此用例走通「总额超预算」
        缩放分支，确保预算语义确实落到 _buy_to_target 的缩放逻辑上。
        """
        sim, _config = self._make_simulator()
        sim.cash = 5000.0
        # 各标的目标金额远大于预算 → 触发等比缩放（scale=4000/6000≈0.667）
        targets = {"000001.SZ": 2000.0, "000002.SZ": 2000.0, "000003.SZ": 2000.0}
        base = self._quote(date(2024, 1, 8), 10.0)
        q1 = base
        q2 = base.with_columns(pl.lit("000002.SZ").alias("ts_code"))
        q3 = base.with_columns(pl.lit("000003.SZ").alias("ts_code"))
        quotes_by_code = {"000001.SZ": q1, "000002.SZ": q2, "000003.SZ": q3}
        sim._buy_to_target(date(2024, 1, 8), targets, quotes_by_code, budget=4000.0)
        buys = [t for t in sim.trades_list if t["action"] == "buy"]
        total_buy = sum(t["net_amount"] for t in buys)
        # 缩放后买入总额不超过预算（4000）
        assert total_buy <= 4000.0 + 1e-6
        assert sim.cash >= -1e-6

    def test_rebalance_buy_order_independent_of_dict_insertion(self) -> None:
        """item1：现金不足（逐单现金边界截断）时，成交取舍与 dict 插入顺序无关。

        _buy_to_target 直测：预算充足但现金不足——缩放不足以让全部买单成交，
        逐单按 net_amount 累计消耗 cash，最后一个标的会因 cash 不足被跳过。
        该「谁被跳过」不应依赖调用方传入 buy_targets 的插入顺序（已按 ts_code 排序）。
        断言：以正序/乱序两种插入顺序传入，最终成交的标的集合与 volume 完全一致。
        """

        def run(order: dict[str, float]) -> tuple[frozenset, tuple]:
            sim, _ = self._make_simulator()
            # 预算充足（不触发缩放），但现金只够前两笔
            sim.cash = 2500.0
            base = self._quote(date(2024, 1, 8), 10.0)
            quotes_by_code = {c: base.with_columns(pl.lit(c).alias("ts_code")) for c in order}
            sim._buy_to_target(date(2024, 1, 8), order, quotes_by_code, budget=1_000_000.0)
            buys = [t for t in sim.trades_list if t["action"] == "buy"]
            held = frozenset(v["ts_code"] for v in buys)
            vols = tuple(sorted((v["ts_code"], v["volume"]) for v in buys))
            return held, vols

        # 每只目标 2000 元/10元 → 200 股（2手）；现金 2500 只够买 1 笔整手 + 部分次笔，
        # 落在「整手+残差」的现金边界处 → 最后一笔因现金不足被跳过
        a = {"000001.SZ": 2000.0, "000002.SZ": 2000.0, "000003.SZ": 2000.0}
        b = dict(reversed(a.items()))
        held_a, vols_a = run(a)
        held_b, vols_b = run(b)
        assert held_a == held_b
        assert vols_a == vols_b

    def test_buy_to_target_eliminates_low_target_when_cash_exhausted(self) -> None:
        """BT-06: 兜底遍历按「目标金额降序」——现金耗尽时淘汰目标金额最小而非
        ts_code 字母序靠后的标的（消除上海/科创板/北交所被系统性先淘汰的板块偏好）。

        构造：高目标(5000)的 600000.SH（字母序靠后）先买，低目标(1000)的
        000001.SZ（字母序靠前）在现金耗尽后成为被淘汰者。
        若仍按旧 ts_code 序，被淘汰的将是 600000.SH（同额排序下字母序靠后者）。
        """
        sim, _config = self._make_simulator()
        sim.cash = 5500.0  # 只够高目标（约 5k）整单买入
        targets = {"000001.SZ": 1000.0, "600000.SH": 5000.0}
        q_sz = self._quote(date(2024, 1, 8), 10.0)
        q_sh = self._quote(date(2024, 1, 8), 10.0).with_columns(pl.lit("600000.SH").alias("ts_code"))
        quotes_by_code = {"000001.SZ": q_sz, "600000.SH": q_sh}
        sim._buy_to_target(date(2024, 1, 8), targets, quotes_by_code, budget=6000.0)

        # 高目标优先成交（目标金额降序），低目标因现金不足被淘汰
        held = {t["ts_code"] for t in sim.trades_list if t["action"] == "buy"}
        assert held == {"600000.SH"}
        skipped = [r for r in sim.skipped_list if r["direction"] == "buy"]
        assert any(r["ts_code"] == "000001.SZ" and r["reason"] == "insufficient_cash" for r in skipped)
        assert not any(r["ts_code"] == "600000.SH" and r["reason"] == "insufficient_cash" for r in skipped)

    def test_buy_to_target_elimination_deterministic_across_dict_order(self) -> None:
        """BT-06: 目标金额降序兜底仍是确定性排序——传入 dict 插入顺序不影响淘汰集合。"""
        targets_a = {"000001.SZ": 1000.0, "600000.SH": 5000.0}
        targets_b = dict(reversed(targets_a.items()))

        outcome = []
        for targets in (targets_a, targets_b):
            sim, _config = self._make_simulator()
            sim.cash = 5500.0
            q_sz = self._quote(date(2024, 1, 8), 10.0)
            q_sh = self._quote(date(2024, 1, 8), 10.0).with_columns(pl.lit("600000.SH").alias("ts_code"))
            sim._buy_to_target(date(2024, 1, 8), targets, {"000001.SZ": q_sz, "600000.SH": q_sh}, budget=6000.0)
            held = frozenset(t["ts_code"] for t in sim.trades_list if t["action"] == "buy")
            skipped = frozenset(r["ts_code"] for r in sim.skipped_list if r["direction"] == "buy")
            outcome.append((held, skipped))

        assert outcome[0] == outcome[1]

    def test_rebalance_cash_ratio_respects_reserve_floor(self) -> None:
        """现金预留语义：先扣预留，再在可投资金内分配；实际现金比例 >= 预留比例（D4-10）。

        零成本模型下，investable = total_assets * (1 - cash_reserve_pct)；
        整手取整产生的余数计入现金，故回测后现金占比不低于 cash_reserve_pct。
        非整手价格（10.5）确保取整余数落入现金，精确验证下界。
        """
        config = BacktestConfig(
            start_date=date(2024, 1, 1),
            end_date=date(2024, 1, 31),
            cash_reserve_pct=0.3,
        )
        sim = PortfolioSimulator(
            config,
            TransactionCostModel(
                TransactionCostConfig(
                    commission_rate=0.0,
                    commission_min=0.0,
                    stamp_duty_rate=0.0,
                    transfer_fee_rate=0.0,
                    slippage_bps=0.0,
                )
            ),
        )
        signals = pl.DataFrame(
            {
                "execution_date": [date(2024, 1, 8)],
                "ts_code": ["000001.SZ"],
                "signal_rank": [1],
            }
        )
        sim._rebalance_diff(date(2024, 1, 8), signals, self._quote(date(2024, 1, 8), price=10.5))

        total_assets = sim.cash + sum(p["volume"] * p["qfq_entry_price"] for p in sim.positions.values())
        assert total_assets == pytest.approx(config.initial_capital, abs=1e-6)
        # 整手取整余数累积，实际现金占比不低于预留比例
        assert sim.cash / total_assets >= config.cash_reserve_pct - 1e-9
        # 且预留比例被真正扣除（investable 已按 1 - reserve 缩小，现金不可能是满仓结算）
        assert sim.cash / total_assets < 1.0 - 0.01

    @staticmethod
    def _multi_quote(rows: list[tuple[str, bool]]) -> pl.DataFrame:
        """构造多标的单日行情（报价平盘 10 元，可指定是否可交易）。"""
        return pl.DataFrame(
            {
                "ts_code": [r[0] for r in rows],
                "trade_date": [date(2024, 1, 8)] * len(rows),
                "raw_open": [10.0] * len(rows),
                "raw_close": [10.0] * len(rows),
                "qfq_open": [10.0] * len(rows),
                "qfq_close": [10.0] * len(rows),
                "is_tradable": [r[1] for r in rows],
                "avg_daily_volume": [5_000_000.0] * len(rows),
            }
        )

    def test_frozen_positions_do_not_spend_cash_reserve(self) -> None:
        """D4-03：旧仓全部停牌无法卖出且现金恰等于预留垫时，不得发生任何新买入。

        期初现金 10,000 恰为总资产 100,000 的 10% 预留垫；两只旧仓各 45,000 元
        全部停牌（无法卖出回收现金），但市值仍计入 total_assets，使 investable
        高达 90,000。旧实现 budget=min(investable, cash)=10,000 会把预留垫花掉；
        修复后可动用现金 spendable=0，新仓一笔都不能买。
        """
        config = BacktestConfig(
            start_date=date(2024, 1, 1),
            end_date=date(2024, 1, 31),
            initial_capital=100_000.0,
            cash_reserve_pct=0.1,
            max_position_count=2,
            max_single_weight=1.0,
            min_rebalance_delta_pct=0.0,
            rebalance_freq="weekly",
        )
        sim = PortfolioSimulator(
            config,
            TransactionCostModel(
                TransactionCostConfig(
                    commission_rate=0.0,
                    commission_min=0.0,
                    stamp_duty_rate=0.0,
                    transfer_fee_rate=0.0,
                    slippage_bps=0.0,
                )
            ),
        )
        sim.cash = 10_000.0
        for code in ("000001.SZ", "000002.SZ"):
            self._add_pos(sim, code, 4_500, 10.0)

        signals = pl.DataFrame(
            {
                "execution_date": [date(2024, 1, 8), date(2024, 1, 8)],
                "ts_code": ["000003.SZ", "000004.SZ"],
                "signal_rank": [2, 1],
            }
        )
        quotes = self._multi_quote(
            [("000001.SZ", False), ("000002.SZ", False), ("000003.SZ", True), ("000004.SZ", True)]
        )
        sim._rebalance_diff(date(2024, 1, 8), signals, quotes)

        # 预留垫不可动用：新仓一笔都不能买，现金原样保留
        assert [t for t in sim.trades_list if t["action"] == "buy"] == []
        assert sim.cash == pytest.approx(10_000.0)
        reserve_skips = [r for r in sim.skipped_list if r["reason"] == "cash_reserve_floor"]
        assert {r["ts_code"] for r in reserve_skips} == {"000003.SZ", "000004.SZ"}
        total_assets = sim.cash + sum(p["volume"] * p["qfq_entry_price"] for p in sim.positions.values())
        assert sim.cash / total_assets >= config.cash_reserve_pct - 1e-9

    def test_frozen_position_occupies_slot_and_caps_new_positions(self) -> None:
        """D4-03：停牌旧仓冻结时仍占用持仓槽位，新开仓不得突破 max_position_count。

        旧仓 A 停牌无法卖出（继续占用 1 个槽位），B 正常卖出回收 45,000 现金。
        max_position_count=2 → 剩余可开新仓槽位仅 1 个；目标两只新标的只有一只
        可成交，另一只必须记 position_slots_exhausted 跳过，且现金比例不低于
        预留线。
        """
        config = BacktestConfig(
            start_date=date(2024, 1, 1),
            end_date=date(2024, 1, 31),
            initial_capital=100_000.0,
            cash_reserve_pct=0.1,
            max_position_count=2,
            max_single_weight=1.0,
            min_rebalance_delta_pct=0.0,
            rebalance_freq="weekly",
        )
        sim = PortfolioSimulator(
            config,
            TransactionCostModel(
                TransactionCostConfig(
                    commission_rate=0.0,
                    commission_min=0.0,
                    stamp_duty_rate=0.0,
                    transfer_fee_rate=0.0,
                    slippage_bps=0.0,
                )
            ),
        )
        sim.cash = 10_000.0
        for code in ("000001.SZ", "000002.SZ"):
            self._add_pos(sim, code, 4_500, 10.0)

        signals = pl.DataFrame(
            {
                "execution_date": [date(2024, 1, 8), date(2024, 1, 8)],
                "ts_code": ["000003.SZ", "000004.SZ"],
                "signal_rank": [2, 1],
            }
        )
        quotes = self._multi_quote(
            [("000001.SZ", False), ("000002.SZ", True), ("000003.SZ", True), ("000004.SZ", True)]
        )
        sim._rebalance_diff(date(2024, 1, 8), signals, quotes)

        # B 卖出回收现金；A 停牌继续占用槽位
        assert {t["ts_code"] for t in sim.trades_list if t["action"] == "sell"} == {"000002.SZ"}
        buys = {t["ts_code"] for t in sim.trades_list if t["action"] == "buy"}
        assert len(buys) == 1
        assert buys <= {"000003.SZ", "000004.SZ"}
        # 持仓股票数（含冻结旧仓）不超过上限
        assert len(sim.positions) == config.max_position_count
        assert "000001.SZ" in sim.positions
        slot_skips = [r for r in sim.skipped_list if r["reason"] == "position_slots_exhausted"]
        assert {r["ts_code"] for r in slot_skips} == {"000003.SZ", "000004.SZ"} - buys
        total_assets = sim.cash + sum(p["volume"] * p["qfq_entry_price"] for p in sim.positions.values())
        assert sim.cash / total_assets >= config.cash_reserve_pct - 1e-9

    def test_frozen_slots_do_not_shrink_executable_buy_budget(self) -> None:
        """D05-02：8 只冻结旧仓只剩 2 槽时，缩放分母不含超槽位新信号。

        期初 100 万、现金 20 万、8 只旧仓各 10 万（停牌冻结），10 只新信号等权 10%
        （目标各 10 万）。可用槽位 2、可动用预算 20 万：修复后前 2 只各约 10 万建仓；
        修复前 10 只全部计入分母（scale=0.2），每只仅 2 万、大量现金闲置。
        """
        config = BacktestConfig(
            start_date=date(2024, 1, 1),
            end_date=date(2024, 1, 31),
            initial_capital=1_000_000.0,
            cash_reserve_pct=0.0,
            max_position_count=10,
            max_single_weight=0.1,
            min_rebalance_delta_pct=0.0,
            rebalance_freq="weekly",
        )
        sim = PortfolioSimulator(
            config,
            TransactionCostModel(
                TransactionCostConfig(
                    commission_rate=0.0,
                    commission_min=0.0,
                    stamp_duty_rate=0.0,
                    transfer_fee_rate=0.0,
                    slippage_bps=0.0,
                )
            ),
        )
        sim.cash = 200_000.0
        old_codes = [f"0000{i:02d}.SZ" for i in range(1, 9)]
        for code in old_codes:
            self._add_pos(sim, code, 10_000, 10.0)  # 每只 10 万

        new_codes = [f"6001{i:02d}.SH" for i in range(10)]
        signals = pl.DataFrame(
            {
                "execution_date": [date(2024, 1, 8)] * 10,
                "ts_code": new_codes,
                "signal_rank": list(range(10, 0, -1)),
            }
        )
        quotes = self._multi_quote([(c, False) for c in old_codes] + [(c, True) for c in new_codes])
        sim._rebalance_diff(date(2024, 1, 8), signals, quotes)

        buys = [t for t in sim.trades_list if t["action"] == "buy"]
        assert len(buys) == 2
        # 每只约 10 万（而非修复前的 2 万），预算充分投出
        assert all(t["gross_amount"] > 80_000.0 for t in buys)
        assert sum(t["gross_amount"] for t in buys) > 180_000.0
        # 冻结旧仓因停牌未卖出，仍占槽位
        assert set(old_codes).issubset(sim.positions)
        assert len(sim.positions) == 10
        # 预算用满后，剩余新信号仍按槽位耗尽被拒，且不突破上限
        slot_skips = {r["ts_code"] for r in sim.skipped_list if r["reason"] == "position_slots_exhausted"}
        assert slot_skips == set(new_codes) - {t["ts_code"] for t in buys}

    def test_sparse_signal_cap_appends_warning(self) -> None:
        """D1-M3：候选数 N < 1/max_single_weight 时向 warnings 注入仓位上限告警。"""
        sim, _config = self._make_simulator(rebalance_freq="weekly", max_single_weight=0.1)
        sim.cash = 100000.0
        signals = pl.DataFrame(
            {
                "execution_date": [date(2024, 1, 8)] * 3,
                "ts_code": ["000001.SZ", "000002.SZ", "000003.SZ"],
                "signal_rank": [3, 2, 1],
            }
        )
        quotes = pl.DataFrame(
            {
                "ts_code": ["000001.SZ", "000002.SZ", "000003.SZ"],
                "trade_date": [date(2024, 1, 8)] * 3,
                "raw_open": [10.0] * 3,
                "raw_close": [10.0] * 3,
                "qfq_open": [10.0] * 3,
                "qfq_close": [10.0] * 3,
                "is_tradable": [True] * 3,
                "avg_daily_volume": [5_000_000.0] * 3,
            }
        )
        sim._rebalance_diff(date(2024, 1, 8), signals, quotes)

        # MAJOR-01: sparse-signal 提示仅落 engine 日志（信号稀疏是配置导致的特征，非数据
        # 质量缺陷）。数据层面断言仓位上限生效：单票不超 max_single_weight（10%），且因
        # 候选稀疏（3 < 1/0.1=10）现金大量留存（未满仓）。
        total_invested = sum(p["volume"] * p["qfq_entry_price"] for p in sim.positions.values())
        total_assets = sim.cash + total_invested
        for p in sim.positions.values():
            assert p["volume"] * p["qfq_entry_price"] <= 0.1 * total_assets + 1e-6
        assert total_invested < 0.5 * total_assets

    @pytest.mark.parametrize("bad_value", [float("nan"), float("inf"), float("-inf"), 0.0, -1.0, None])
    def test_sell_position_invalid_price_skips_before_limit_down_compare(self, bad_value) -> None:
        """PORTFOLIO-01: 卖出价 NULL/NaN/±inf/非正时先记 invalid_price 跳过，不得在跌停
        比较处 float(None) 抛错中断回测，也不得以非法价成交。"""
        sim, _config = self._make_simulator()
        self._add_pos(sim, "000001.SZ", 1000, 10.0)
        q = self._quote_values("000001.SZ", bad_value, bad_value).with_columns(pl.lit(11.0).alias("limit_down_price"))
        sim._sell_position(date(2024, 1, 8), "000001.SZ", sim.positions["000001.SZ"], q)

        assert any(r["reason"] == "invalid_price" for r in sim.skipped_list)
        assert "000001.SZ" in sim.positions
        assert [t for t in sim.trades_list if t["action"] == "sell"] == []
        assert math.isfinite(sim.cash)

    @pytest.mark.parametrize("bad_value", [float("nan"), float("inf"), float("-inf"), 0.0, -1.0, None])
    def test_sell_position_to_value_invalid_price_skips_before_limit_down_compare(self, bad_value) -> None:
        """PORTFOLIO-01: 减持路径同样先校验执行价，避免 float(None) 与 0/0 中断回测。"""
        sim, _config = self._make_simulator()
        self._add_pos(sim, "000001.SZ", 1000, 10.0)
        q = self._quote_values("000001.SZ", bad_value, bad_value).with_columns(pl.lit(11.0).alias("limit_down_price"))
        sim._sell_position_to_value(date(2024, 1, 8), "000001.SZ", q, target_value=5000.0)

        assert any(r["reason"] == "invalid_price" for r in sim.skipped_list)
        assert "000001.SZ" in sim.positions
        assert [t for t in sim.trades_list if t["action"] == "sell"] == []
        assert math.isfinite(sim.cash)

    def test_sell_position_valid_price_still_sells_despite_limit_down_field(self) -> None:
        """PORTFOLIO-01: 调整守卫顺序后，正常报价（高于跌停价）仍照常卖出。"""
        sim, _config = self._make_simulator()
        self._add_pos(sim, "000001.SZ", 1000, 10.0)
        q = self._quote(date(2024, 1, 8), price=10.0).with_columns(pl.lit(9.0).alias("limit_down_price"))
        sim._sell_position(date(2024, 1, 8), "000001.SZ", sim.positions["000001.SZ"], q)

        sells = [t for t in sim.trades_list if t["action"] == "sell"]
        assert len(sells) == 1
        assert "000001.SZ" not in sim.positions
        assert not any(r["reason"] == "invalid_price" for r in sim.skipped_list)

    def test_sell_position_at_limit_down_price_is_blocked(self) -> None:
        """卖出价 == 跌停价应触发 down_limit 拦截（守卫前移不得吞掉跌停判据）。

        守卫前移后 exit_price 复用同一变量参与跌停比较，等于价落入 ``<= down + 1e-6``
        容差内 → 记 down_limit 跳过、持仓保留、无成交。
        """
        sim, _config = self._make_simulator()
        self._add_pos(sim, "000001.SZ", 1000, 10.0)
        q = self._quote_values("000001.SZ", 11.0, 11.0).with_columns(pl.lit(11.0).alias("limit_down_price"))

        sim._sell_position(date(2024, 1, 8), "000001.SZ", sim.positions["000001.SZ"], q)

        assert any(r["reason"] == "down_limit" for r in sim.skipped_list)
        assert "000001.SZ" in sim.positions
        assert [t for t in sim.trades_list if t["action"] == "sell"] == []
        assert math.isfinite(sim.cash)

    @pytest.mark.parametrize("slippage_bps", [10_000.0, 10_001.0])
    def test_sell_position_non_positive_slippage_price_skips_not_booked(self, slippage_bps: float) -> None:
        """D12-004: 滑点使卖出调整价非正时记 invalid_price 跳过。

        修复前：trades.price 回退原价 10 元，但 net_amount 按模型负数入账，
        成交价与账务不一致（10000bps 时 gross≈0、净额被费用扣成负数）。
        """
        sim, _ = self._make_simulator(cost_config=TransactionCostConfig(slippage_bps=slippage_bps))
        self._add_pos(sim, "000001.SZ", 1000, 10.0)
        cash_before = sim.cash
        q = self._quote(date(2024, 1, 8), price=10.0)

        sim._sell_position(date(2024, 1, 8), "000001.SZ", sim.positions["000001.SZ"], q)

        assert any(r["reason"] == "invalid_price" for r in sim.skipped_list)
        assert "000001.SZ" in sim.positions
        assert [t for t in sim.trades_list if t["action"] == "sell"] == []
        assert sim.cash == cash_before

    @pytest.mark.parametrize("slippage_bps", [10_000.0, 10_001.0])
    def test_sell_position_to_value_non_positive_slippage_price_skips(self, slippage_bps: float) -> None:
        """D12-004: 减持路径与全额卖出同一护栏，非法滑点不改动持仓与账务。"""
        sim, _ = self._make_simulator(cost_config=TransactionCostConfig(slippage_bps=slippage_bps))
        self._add_pos(sim, "000001.SZ", 1000, 10.0)
        cash_before = sim.cash
        q = self._quote(date(2024, 1, 8), price=10.0)

        sim._sell_position_to_value(date(2024, 1, 8), "000001.SZ", q, target_value=5000.0)

        assert any(r["reason"] == "invalid_price" for r in sim.skipped_list)
        assert sim.positions["000001.SZ"]["volume"] == 1000
        assert sim.cash == cash_before

    def test_sell_all_positions_non_positive_slippage_price_keeps_positions(self) -> None:
        """D12-004: 期末/无信号全清仓路径（_sell_all_positions）同样跳过非法成交。"""
        sim, _ = self._make_simulator(cost_config=TransactionCostConfig(slippage_bps=10_000.0))
        self._add_pos(sim, "000001.SZ", 1000, 10.0)
        q = self._quote(date(2024, 1, 8), price=10.0)

        sim._sell_all_positions(date(2024, 1, 8), q)

        assert any(r["reason"] == "invalid_price" for r in sim.skipped_list)
        assert "000001.SZ" in sim.positions
        assert sim.trades_list == []

    def test_sell_trade_price_matches_booked_slippage_price(self) -> None:
        """D12-004: trades.price 与 gross/net 使用同一滑点调整价（不再回退原价）。"""
        sim, _ = self._make_simulator(
            cost_config=TransactionCostConfig(
                slippage_bps=50.0,
                commission_rate=0.0,
                commission_min=0.0,
                stamp_duty_rate=0.0,
            )
        )
        self._add_pos(sim, "000001.SZ", 1000, 10.0)
        q = self._quote(date(2024, 1, 8), price=10.0)

        sim._sell_position(date(2024, 1, 8), "000001.SZ", sim.positions["000001.SZ"], q)

        trade = sim.trades_list[0]
        expected_price = 10.0 * (1 - 50.0 / 10000)
        expected_gross = expected_price * 1000
        assert trade["price"] == pytest.approx(expected_price)
        assert trade["gross_amount"] == pytest.approx(expected_gross)
        # commission_min/stamp_duty=0，仅过户费（默认 1e-5）
        assert trade["net_amount"] == pytest.approx(expected_gross * (1 - 1e-5))

    @pytest.mark.parametrize("bad_last_price", [0.0, -1.0, float("nan")])
    def test_liquidate_delisted_position_invalid_last_price_skips(self, bad_last_price: float) -> None:
        """D12-004: 最后已知价非正/非有限时退市清算跳过，不按非法价注销。"""
        sim, _ = self._make_simulator()
        self._add_pos(sim, "000001.SZ", 1000, 10.0)
        sim._last_known_prices["000001.SZ"] = bad_last_price
        cash_before = sim.cash

        sim._liquidate_delisted_position("000001.SZ", sim.positions["000001.SZ"], date(2024, 1, 8))

        assert any(r["reason"] == "invalid_price" for r in sim.skipped_list)
        assert "000001.SZ" in sim.positions
        assert sim.cash == cash_before
        assert sim.delist_liquidation_count == 0

    def test_liquidate_delisted_position_records_slippage_price(self) -> None:
        """D12-004: 退市清算记录价与账务同为滑点调整价（原记录未调整的 recover_price）。"""
        sim, _ = self._make_simulator(cost_config=TransactionCostConfig(slippage_bps=50.0))
        self._add_pos(sim, "000001.SZ", 1000, 10.0)
        sim._last_known_prices["000001.SZ"] = 10.0

        sim._liquidate_delisted_position("000001.SZ", sim.positions["000001.SZ"], date(2024, 1, 8))

        trade = sim.trades_list[0]
        recover_price = 10.0 * sim.config.delist_recovery_rate
        expected_price = recover_price * (1 - 50.0 / 10000)
        assert trade["exit_reason"] == "DELISTED"
        assert trade["price"] == pytest.approx(expected_price)
        assert trade["gross_amount"] == pytest.approx(expected_price * 1000)
        assert sim.delist_liquidation_count == 1


class TestRebalanceValuationExecPrice:
    """BT-01：_rebalance_diff 估值口径与 execution_price 对齐（防未来函数/系统性失真）。

    制作 bug 场景：持有标的 A 当日 qfq_open=10、qfq_close=20（日内 +100%）。
    rank_weighted 下 A 目标权重 = rank_A / (rank_A + rank_B) = 2/3。
    - next_open（默认）时成交按 open，估值也必须按 open 计算当前市值：
      修复前硬编码 qfq_close(20) → 高估 A → 误判超配而减持；
      修复后用 qfq_open(10) → A 目标权重高于现值 → 不减持。
    """

    def _make_simulator(self, **kwargs):
        config = BacktestConfig(
            start_date=date(2024, 1, 1),
            end_date=date(2024, 1, 31),
            **kwargs,
        )
        return PortfolioSimulator(
            config,
            TransactionCostModel(TransactionCostConfig(slippage_bps=0.0)),
        ), config

    def _rebalance_rank_weighted(self, execution_price: str) -> PortfolioSimulator:
        """构造 rank_weighted 再平衡：A 持仓(open10/close20)，B 无仓(10/10)。"""
        sim, _ = self._make_simulator(
            position_sizing="rank_weighted",
            min_rebalance_delta_pct=0.001,
            cash_reserve_pct=0.0,
            max_single_weight=0.9,
            execution_price=execution_price,
        )
        sim.cash = 7000.0
        sim.positions["000001.SZ"] = {
            "volume": 1000,
            "cost_basis": 10000.0,
            "entry_date": date(2024, 1, 1),
            "entry_price": 10.0,
            "qfq_entry_price": 10.0,
        }
        signals = pl.DataFrame(
            {
                "execution_date": [date(2024, 1, 8), date(2024, 1, 8)],
                "ts_code": ["000001.SZ", "000002.SZ"],
                "signal_rank": [2, 1],
            }
        )
        quotes = pl.DataFrame(
            {
                "ts_code": ["000001.SZ", "000002.SZ"],
                "trade_date": [date(2024, 1, 8), date(2024, 1, 8)],
                "raw_open": [10.0, 10.0],
                "raw_close": [20.0, 10.0],
                "qfq_open": [10.0, 10.0],
                "qfq_close": [20.0, 10.0],
                "is_tradable": [True, True],
                "avg_daily_volume": [5_000_000.0, 5_000_000.0],
            }
        )
        sim._rebalance_diff(date(2024, 1, 8), signals, quotes)
        return sim

    def test_rebalance_values_holding_by_open_when_next_open(self) -> None:
        """BT-01 核心：next_open 时估值按 qfq_open，日内上涨股不被误判超配而减配。

        修复前估值用 qfq_close(20) → current_value=20000 > target_A=18000 → 误触发减持；
        修复后估值用 qfq_open(10) → current_value=10000 < target_A=(2/3)*17000 → 保持不卖。
        """
        sim = self._rebalance_rank_weighted(execution_price="next_open")
        a_sells = [t for t in sim.trades_list if t["action"] == "sell" and t["ts_code"] == "000001.SZ"]
        assert a_sells == [], f"A 被误以为超配而减持(应保持)：{a_sells}"

    def test_rebalance_values_holding_by_close_when_next_close(self) -> None:
        """BT-01 防回归：next_close 时估值仍用 qfq_close（与执行价一致）。

        next_close 下成交在 close(20)，估值用 close 使 A 的目标(2/3)低于现值 → 减持到目标。
        断言 A 发生部分减持；若误用 open(10) 估值则 A 目标高于现值 → 不会减持 → 测试失败。
        """
        sim = self._rebalance_rank_weighted(execution_price="next_close")
        a_sells = [t for t in sim.trades_list if t["action"] == "sell" and t["ts_code"] == "000001.SZ"]
        assert len(a_sells) == 1, f"A 应依 next_close 减持到目标：{a_sells}"
        assert a_sells[0]["volume"] == 100  # 部分减持 100 股（从 1000 减到目标市值 18000/20=900 股）


class TestValuationPathInvalidPrice:
    """PORTFOLIO-01：估值/记录路径的坏报价护栏（与买卖护栏同源）。

    行情存在但 qfq_close/raw_close 为 NULL/NaN/±inf 时：
    - 每日估值与调仓估值支路不得抛 TypeError 中断回测；
    - _last_known_prices 不得被坏价污染（否则停牌估值/退市清算全线变 NaN）；
    - 视同无有效行情，走「最后已知价估值」分支（estimated=True，fail-closed）。
    """

    def _make_sim(self, **kwargs) -> PortfolioSimulator:
        config = BacktestConfig(start_date=date(2024, 1, 1), end_date=date(2024, 1, 31), **kwargs)
        return PortfolioSimulator(config, TransactionCostModel(TransactionCostConfig(slippage_bps=0.0)))

    @staticmethod
    def _pos() -> dict:
        return {
            "volume": 1000,
            "cost_basis": 10000.0,
            "entry_date": date(2024, 1, 1),
            "entry_price": 10.0,
            "qfq_entry_price": 10.0,
        }

    @staticmethod
    def _quote(qfq_close: float | None, raw_close: float | None) -> pl.DataFrame:
        return pl.DataFrame(
            {
                "ts_code": ["000001.SZ"],
                "trade_date": [date(2024, 1, 8)],
                "raw_open": [raw_close],
                "raw_close": [raw_close],
                "qfq_open": [qfq_close],
                "qfq_close": [qfq_close],
                "is_tradable": [True],
                "avg_daily_volume": [5_000_000.0],
            }
        )

    @pytest.mark.parametrize("bad_value", [float("nan"), float("inf"), float("-inf"), None])
    def test_record_bad_close_estimates_from_last_known_price(self, bad_value) -> None:
        """坏 qfq_close/raw_close：走最后已知价估值分支，不把坏价写入 _last_known_prices。"""
        sim = self._make_sim()
        sim.positions["000001.SZ"] = self._pos()
        sim._last_known_prices["000001.SZ"] = 10.0

        sim._record_daily_positions(date(2024, 1, 8), self._quote(bad_value, bad_value))

        assert sim._last_known_prices["000001.SZ"] == 10.0
        record = sim.positions_list[-1]
        detail = record["positions"]["000001.SZ"]
        assert detail["estimated"] is True
        assert record["total_value"] == pytest.approx(sim.cash + 1000 * 10.0)

    def test_record_nan_raw_close_with_valid_qfq_close_still_estimates(self) -> None:
        """qfq_close 合法但 raw_close NaN：同样视同无有效行情，不抛 TypeError。"""
        sim = self._make_sim()
        sim.positions["000001.SZ"] = self._pos()
        sim._last_known_prices["000001.SZ"] = 10.0

        sim._record_daily_positions(date(2024, 1, 8), self._quote(10.0, float("nan")))

        assert sim._last_known_prices["000001.SZ"] == 10.0
        assert sim.positions_list[-1]["positions"]["000001.SZ"]["estimated"] is True

    def test_record_valid_prices_still_records_exact_valuation(self) -> None:
        """正常报价不被新护栏误伤：按当日 qfq_close 精确估值并更新最后已知价。"""
        sim = self._make_sim()
        sim.positions["000001.SZ"] = self._pos()

        sim._record_daily_positions(date(2024, 1, 8), self._quote(11.0, 11.0))

        assert sim._last_known_prices["000001.SZ"] == 11.0
        record = sim.positions_list[-1]
        detail = record["positions"]["000001.SZ"]
        assert "estimated" not in detail
        assert detail["market_value"] == pytest.approx(11_000.0)

    def test_rebalance_estimation_falls_back_on_null_exec_price(self) -> None:
        """调仓估值支路：执行价 NULL → 退回最后已知价，不抛 TypeError 中断调仓。"""
        sim = self._make_sim(min_rebalance_delta_pct=0.001)
        sim.cash = 7000.0
        sim.positions["000001.SZ"] = self._pos()
        sim._last_known_prices["000001.SZ"] = 10.0
        signals = pl.DataFrame(
            {
                "execution_date": [date(2024, 1, 8)],
                "ts_code": ["000001.SZ"],
                "signal_rank": [1],
            }
        )

        sim._rebalance_diff(date(2024, 1, 8), signals, self._quote(None, None))

        # 估值兜底按最后已知价 10.0 → 触发增持尝试；买入护栏对 NULL 执行价记
        # invalid_price 跳过，持仓保留、现金不动、无成交。
        assert any(r["reason"] == "invalid_price" for r in sim.skipped_list)
        assert [t for t in sim.trades_list if t["action"] == "buy"] == []
        assert "000001.SZ" in sim.positions
        assert sim.cash == pytest.approx(7000.0)


class TestRebalanceExitPositionNotResold:
    """005-D05-06：退出标的卖出未成交后，步骤 2 不得再卖出并重复记跳单。

    ``_rebalance_diff`` 步骤 1 已对 ``exit_codes``（不在目标中的持仓）尝试全额清仓；
    因跌停/停牌/坏报价而未成交的标的仍留在 ``self.positions``，旧实现步骤 2 遍历
    剩余持仓时按 ``target_weights.get(ts_code, 0.0) == 0`` 又调用
    ``_sell_position_to_value(target_value=0)``，对同一标的同一调仓日写入第二条跳过
    记录，使 ``skipped_orders`` 双倍虚增（审计统计与 UI 跳单归因失真，R21）。
    """

    def _make_simulator(self, **kwargs) -> PortfolioSimulator:
        config = BacktestConfig(start_date=date(2024, 1, 1), end_date=date(2024, 1, 31), **kwargs)
        return PortfolioSimulator(config, TransactionCostModel(TransactionCostConfig(slippage_bps=0.0)))

    @staticmethod
    def _add_pos(sim: PortfolioSimulator, ts_code: str, volume: int = 1000, price: float = 10.0) -> None:
        sim.positions[ts_code] = {
            "volume": volume,
            "cost_basis": float(volume * price),
            "entry_date": date(2024, 1, 1),
            "entry_price": price,
            "qfq_entry_price": price,
        }

    @staticmethod
    def _signals(exec_date: date, ts_codes: list[str]) -> pl.DataFrame:
        return pl.DataFrame(
            {
                "execution_date": [exec_date] * len(ts_codes),
                "ts_code": ts_codes,
                "signal_rank": list(range(1, len(ts_codes) + 1)),
            }
        )

    @staticmethod
    def _exit_quote(exec_date: date, extra: dict) -> pl.DataFrame:
        """构造退出标的的单行行情（base 价 10，可注入 limit_down_price / is_tradable / 坏价）。"""
        row: dict[str, list] = {
            "ts_code": ["000001.SZ"],
            "trade_date": [exec_date],
            "raw_open": [10.0],
            "raw_close": [10.0],
            "qfq_open": [10.0],
            "qfq_close": [10.0],
            "is_tradable": [True],
            "avg_daily_volume": [5_000_000.0],
        }
        row.update(extra)
        return pl.DataFrame(row)

    @staticmethod
    def _sell_skips(sim: PortfolioSimulator, ts_code: str) -> list[dict]:
        return [r for r in sim.skipped_list if r["ts_code"] == ts_code and r["direction"] == "sell"]

    def test_down_limit_exit_position_records_single_skip(self) -> None:
        """跌停导致退出标的清仓未成交：只记 1 条 down_limit，不再被步骤 2 重复记一次。"""
        sim = self._make_simulator()
        sim.cash = 0.0
        self._add_pos(sim, "000001.SZ")
        exec_date = date(2024, 1, 8)
        quotes = self._exit_quote(exec_date, {"limit_down_price": [10.0]})

        sim._rebalance_diff(exec_date, self._signals(exec_date, ["000002.SZ"]), quotes)

        skips = self._sell_skips(sim, "000001.SZ")
        assert len(skips) == 1
        assert skips[0]["reason"] == "down_limit"
        assert "000001.SZ" in sim.positions
        assert [t for t in sim.trades_list if t["action"] == "sell"] == []
        assert sim.cash == pytest.approx(0.0)

    def test_suspended_exit_position_records_single_skip(self) -> None:
        """停牌导致退出标的清仓未成交：只记 1 条 suspended。"""
        sim = self._make_simulator()
        sim.cash = 0.0
        self._add_pos(sim, "000001.SZ")
        exec_date = date(2024, 1, 8)
        quotes = self._exit_quote(exec_date, {"is_tradable": [False]})

        sim._rebalance_diff(exec_date, self._signals(exec_date, ["000002.SZ"]), quotes)

        skips = self._sell_skips(sim, "000001.SZ")
        assert len(skips) == 1
        assert skips[0]["reason"] == "suspended"
        assert "000001.SZ" in sim.positions
        assert [t for t in sim.trades_list if t["action"] == "sell"] == []

    def test_invalid_price_exit_position_records_single_skip(self) -> None:
        """坏报价（名义执行价 NULL）导致清仓未成交：只记 1 条 invalid_price。"""
        sim = self._make_simulator()
        sim.cash = 0.0
        self._add_pos(sim, "000001.SZ")
        exec_date = date(2024, 1, 8)
        quotes = self._exit_quote(exec_date, {"raw_open": [None], "raw_close": [None]})

        sim._rebalance_diff(exec_date, self._signals(exec_date, ["000002.SZ"]), quotes)

        skips = self._sell_skips(sim, "000001.SZ")
        assert len(skips) == 1
        assert skips[0]["reason"] == "invalid_price"
        assert "000001.SZ" in sim.positions

    def test_tradable_exit_position_still_liquidated_once(self) -> None:
        """新增判断不得误伤正常退出：可成交的退出标的照常清仓，且不产生卖出跳单。"""
        sim = self._make_simulator()
        sim.cash = 0.0
        self._add_pos(sim, "000001.SZ")
        exec_date = date(2024, 1, 8)
        quotes = self._exit_quote(exec_date, {})

        sim._rebalance_diff(exec_date, self._signals(exec_date, ["000002.SZ"]), quotes)

        sells = [t for t in sim.trades_list if t["action"] == "sell"]
        assert len(sells) == 1
        assert sells[0]["ts_code"] == "000001.SZ"
        assert "000001.SZ" not in sim.positions
        assert self._sell_skips(sim, "000001.SZ") == []

    def test_target_holding_reduction_not_blocked(self) -> None:
        """判断只针对 ``exit_codes``：仍在目标中的持仓减持（含跌停跳过）照常记录。

        ``exit_codes`` 定义为 ``{c for c in self.positions if c not in target_weights}``，
        同一 ``ts_code`` 不可能同时出现在 ``exit_codes`` 与 ``target_weights``；本用例
        反向验证新增判断不会误吞「目标内超配减持」这条职责。
        """
        sim = self._make_simulator(cash_reserve_pct=0.0, max_single_weight=1.0)
        sim.cash = 9000.0
        self._add_pos(sim, "000001.SZ")
        exec_date = date(2024, 1, 8)
        # A 仍在目标中（两只等权，A 目标市值 9500 < 当前 10000）→ 步骤 2 减持；
        # 跌停拦截后应恰好留下 1 条 down_limit 记录。
        quotes = self._exit_quote(exec_date, {"limit_down_price": [10.0]})

        sim._rebalance_diff(exec_date, self._signals(exec_date, ["000001.SZ", "000002.SZ"]), quotes)

        skips = self._sell_skips(sim, "000001.SZ")
        assert len(skips) == 1
        assert skips[0]["reason"] == "down_limit"
        assert "000001.SZ" in sim.positions


class TestPartialSellCashGuard:
    """005-D05-07: 部分减持的现金入账必须与全额卖出同走负现金守卫。

    旧实现 ``_sell_position_to_value`` 部分减持分支直接 ``self.cash += net_amount``，
    绕过了 ``_apply_sell_proceeds`` 的「现金不得为负」下限：现金接近 0 时微额减持
    （成交额低于最低佣金 5 元 → ``net_amount < 0``）会把现金击穿为负数，负现金
    僵尸组合会让 ``total_assets`` 非正，进而使再平衡除零或净值指标符号反转。
    """

    @staticmethod
    def _make_simulator() -> PortfolioSimulator:
        config = BacktestConfig(
            start_date=date(2024, 1, 1),
            end_date=date(2024, 1, 31),
        )
        return PortfolioSimulator(
            config,
            TransactionCostModel(TransactionCostConfig(slippage_bps=0.0)),
        )

    @staticmethod
    def _quote(exec_date: date, price: float) -> pl.DataFrame:
        return pl.DataFrame(
            {
                "ts_code": ["000001.SZ"],
                "trade_date": [exec_date],
                "raw_open": [price],
                "raw_close": [price],
                "qfq_open": [price],
                "qfq_close": [price],
                "is_tradable": [True],
                "avg_daily_volume": [5_000_000.0],
            }
        )

    @staticmethod
    def _add_pos(sim: PortfolioSimulator, volume: int, price: float) -> None:
        sim.positions["000001.SZ"] = {
            "volume": volume,
            "cost_basis": float(volume) * price,
            "entry_date": date(2024, 1, 1),
            "entry_price": price,
            "qfq_entry_price": price,
        }

    def test_micro_partial_sell_at_zero_cash_keeps_cash_non_negative(self) -> None:
        """现金 0 时微额部分减持（净额被最低佣金打负）不得把现金击穿为负。

        场景：持仓 1000 股@0.01（成本 10 元），目标市值 9 元 → 减持 100 股（一手），
        成交额 1 元 < 最低佣金 5 元 → net_amount ≈ -4.0005。旧实现 cash 变为负数。
        """
        sim = self._make_simulator()
        sim.cash = 0.0
        self._add_pos(sim, 1000, 0.01)

        sim._sell_position_to_value(date(2024, 1, 2), "000001.SZ", self._quote(date(2024, 1, 2), 0.01), 9.0)

        sells = [t for t in sim.trades_list if t["action"] == "sell"]
        assert len(sells) == 1
        assert sells[0]["volume"] == 100
        assert sells[0]["net_amount"] < 0  # 最低佣金使微额卖出净额为负
        assert sim.cash == 0.0
        # 减持后仍持仓，按比例摊销成本
        assert sim.positions["000001.SZ"]["volume"] == pytest.approx(900.0)
        assert sim.positions["000001.SZ"]["cost_basis"] == pytest.approx(9.0)

    def test_micro_partial_sell_deducts_cash_when_balance_sufficient(self) -> None:
        """现金充足时负净额照常扣减，不得被当成击穿而误截断为 0。"""
        sim = self._make_simulator()
        sim.cash = 100.0
        self._add_pos(sim, 1000, 0.01)

        sim._sell_position_to_value(date(2024, 1, 2), "000001.SZ", self._quote(date(2024, 1, 2), 0.01), 9.0)

        net_amount = [t for t in sim.trades_list if t["action"] == "sell"][0]["net_amount"]
        assert net_amount < 0
        assert sim.cash == pytest.approx(100.0 + net_amount, abs=1e-9)

    def test_repeated_micro_partial_sells_never_accumulate_negative_cash(self) -> None:
        """同日连续两次微额减持：每次都在 0 处截断，不累积成更深的负现金。"""
        sim = self._make_simulator()
        sim.cash = 0.0
        self._add_pos(sim, 1000, 0.01)
        exec_date = date(2024, 1, 2)

        sim._sell_position_to_value(exec_date, "000001.SZ", self._quote(exec_date, 0.01), 9.0)
        sim._sell_position_to_value(exec_date, "000001.SZ", self._quote(exec_date, 0.01), 8.0)

        sells = [t for t in sim.trades_list if t["action"] == "sell"]
        assert len(sells) == 2
        assert all(t["net_amount"] < 0 for t in sells)
        assert sim.cash == 0.0
        assert sim.positions["000001.SZ"]["volume"] == pytest.approx(800.0)
