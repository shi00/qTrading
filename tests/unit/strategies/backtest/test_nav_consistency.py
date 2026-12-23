"""NAV 口径一致性测试

验证 BT-P0-3 修复：净值曲线混用 nominal cash + QFQ 市值问题。

核心原则：
1. total_value = cash + qfq_market_value（NAV 使用复权价格，代表复权总收益）
2. pnl = qfq_market_value - qfq_cost_basis（盈亏用复权价格）
3. 除权日 NAV 不跳变（qfq 价格连续）
"""

from datetime import date
from dataclasses import replace

import polars as pl
import pytest

from strategies.backtest.config import BacktestConfig
from strategies.backtest.engine import VectorBacktestEngine
from strategies.backtest.portfolio import PortfolioSimulator
from data.domain_services.transaction_cost import (
    TransactionCostConfig,
    TransactionCostModel,
)

pytestmark = pytest.mark.unit


class TestNavQfqConsistency:
    """total_value 必须使用 qfq 口径"""

    @pytest.fixture
    def config(self) -> BacktestConfig:
        return BacktestConfig(
            start_date=date(2024, 1, 1),
            end_date=date(2024, 1, 31),
            initial_capital=1_000_000.0,
            max_position_count=10,
            cash_reserve_pct=0.1,
            # F3-01: max_single_weight=1.0 隔离 NAV 口径测试与权重约束（单股全仓使 qfq/raw 差异可检测）
            max_single_weight=1.0,
        )

    @pytest.fixture
    def cost_model(self) -> TransactionCostModel:
        return TransactionCostModel(TransactionCostConfig())

    def test_total_value_uses_qfq_market_value(
        self,
        config: BacktestConfig,
        cost_model: TransactionCostModel,
    ) -> None:
        """
        total_value = cash + qfq_market_value，而非 raw_market_value。

        验证持仓记录中 total_value 与 qfq 口径一致。
        """
        simulator = PortfolioSimulator(config, cost_model)

        signals = pl.DataFrame(
            {
                "ts_code": ["000001.SZ"],
                "signal_rank": [1.0],
            }
        )

        quotes = pl.DataFrame(
            {
                "ts_code": ["000001.SZ"],
                "raw_open": [10.0],
                "raw_close": [10.5],
                "qfq_open": [8.0],
                "qfq_close": [8.4],
            }
        )

        simulator.process_day(
            exec_date=date(2024, 1, 2),
            day_signals=signals,
            day_quotes=quotes,
            is_rebalance=True,
        )

        positions_df = simulator.get_results()[1]
        assert not positions_df.is_empty()

        last_record = positions_df.row(-1, named=True)
        total_value = last_record["total_value"]
        cash = last_record["cash"]
        positions_detail = last_record["positions"]

        qfq_mv_sum = sum(p["market_value"] for p in positions_detail.values())
        expected_total = cash + qfq_mv_sum

        assert total_value == pytest.approx(expected_total, rel=1e-6)

    def test_total_value_not_using_raw(
        self,
        config: BacktestConfig,
        cost_model: TransactionCostModel,
    ) -> None:
        """
        total_value 不应等于 cash + 复权单位 × 原始价（混用单位）。

        当 raw != qfq 时，验证 total_value 使用 qfq 口径；UIR-F11-002 后
        名义股数 × raw_close 与复权单位 × qfq_close 等价，故用「复权单位 × raw」
        这一混用单位口径作为反例。
        """
        simulator = PortfolioSimulator(config, cost_model)

        signals = pl.DataFrame(
            {
                "ts_code": ["000001.SZ"],
                "signal_rank": [1.0],
            }
        )

        quotes = pl.DataFrame(
            {
                "ts_code": ["000001.SZ"],
                "raw_open": [20.0],
                "raw_close": [20.5],
                "qfq_open": [10.0],
                "qfq_close": [10.25],
            }
        )

        simulator.process_day(
            exec_date=date(2024, 1, 2),
            day_signals=signals,
            day_quotes=quotes,
            is_rebalance=True,
        )

        positions_df = simulator.get_results()[1]
        last_record = positions_df.row(-1, named=True)
        total_value = last_record["total_value"]
        cash = last_record["cash"]
        positions_detail = last_record["positions"]

        mixed_unit_mv_sum = sum(p["adjusted_units"] * 20.5 for p in positions_detail.values())
        mixed_unit_total = cash + mixed_unit_mv_sum

        assert total_value != pytest.approx(mixed_unit_total, rel=0.1)


class TestExRightNavNoJump:
    """除权日 NAV 不跳变"""

    @pytest.fixture
    def config(self) -> BacktestConfig:
        return BacktestConfig(
            start_date=date(2024, 1, 1),
            end_date=date(2024, 1, 31),
            initial_capital=1_000_000.0,
            max_position_count=10,
            cash_reserve_pct=0.1,
            rebalance_freq="signal",
        )

    def test_nav_continuous_on_ex_right(
        self,
        config: BacktestConfig,
    ) -> None:
        """
        除权日 NAV 连续，无跳变。

        场景：
        - Day 1: 买入，adj_factor=1.0, raw_close=20.0
        - Day 2: 除权日，adj_factor=0.5, raw_close=10.0（10送10）
        - Day 3: 继续持有

        验证：
        - Day 1 NAV ≈ Day 2 NAV（使用 raw 口径盯市）
        - 日收益仅反映价格变动，不含复权跳变
        """
        engine = VectorBacktestEngine.__new__(VectorBacktestEngine)
        engine.config = config
        engine.cost_model = TransactionCostModel(TransactionCostConfig())

        signals = pl.DataFrame(
            {
                "execution_date": [date(2024, 1, 2)],
                "signal_date": [date(2024, 1, 1)],
                "ts_code": ["000001.SZ"],
                "signal_rank": [1.0],
            }
        )

        quotes_df = pl.DataFrame(
            {
                "ts_code": ["000001.SZ", "000001.SZ", "000001.SZ"],
                "trade_date": [date(2024, 1, 2), date(2024, 1, 3), date(2024, 1, 4)],
                "raw_open": [20.0, 10.0, 10.5],
                "raw_close": [20.5, 10.0, 10.8],
                "qfq_open": [20.5, 20.0, 21.6],
                "qfq_close": [20.5, 20.0, 21.6],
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

        assert not positions.is_empty()

        nav_values = positions["total_value"].to_list()

        assert len(nav_values) >= 3

        nav_day1 = nav_values[0]
        nav_day2 = nav_values[1]
        nav_day3 = nav_values[2]

        assert nav_day1 > 0
        assert nav_day2 > 0

        daily_return_day2 = (nav_day2 - nav_day1) / nav_day1
        daily_return_day3 = (nav_day3 - nav_day2) / nav_day2

        assert abs(daily_return_day2) < 0.05
        assert abs(daily_return_day3) < 0.5

    def test_nav_raw_vs_qfq_on_ex_right(
        self,
        config: BacktestConfig,
    ) -> None:
        """
        除权日 raw NAV 与 QFQ NAV 对比。

        raw NAV: 连续，无跳变
        QFQ NAV: 除权日跳变（如果错误使用）

        验证 total_value 使用 raw 口径。
        """
        engine = VectorBacktestEngine.__new__(VectorBacktestEngine)
        engine.config = config
        engine.cost_model = TransactionCostModel(TransactionCostConfig())

        signals = pl.DataFrame(
            {
                "execution_date": [date(2024, 1, 2)],
                "signal_date": [date(2024, 1, 1)],
                "ts_code": ["000001.SZ"],
                "signal_rank": [1.0],
            }
        )

        quotes_df = pl.DataFrame(
            {
                "ts_code": ["000001.SZ", "000001.SZ"],
                "trade_date": [date(2024, 1, 2), date(2024, 1, 3)],
                "raw_open": [20.0, 10.0],
                "raw_close": [20.0, 10.0],
                "qfq_open": [20.0, 20.0],
                "qfq_close": [20.0, 20.0],
                "is_tradable": [True, True],
            }
        )

        trade_dates = [
            date(2024, 1, 1),
            date(2024, 1, 2),
            date(2024, 1, 3),
        ]

        trades, positions, skipped, warnings, _ = engine._simulate_trades(signals, quotes_df, trade_dates)

        nav_values = positions["total_value"].to_list()

        if len(nav_values) >= 2:
            nav_day1 = nav_values[0]
            nav_day2 = nav_values[1]

            raw_change_ratio = abs(nav_day2 - nav_day1) / nav_day1

            assert raw_change_ratio < 0.01


class TestQfqPnlCalculation:
    """positions_detail.pnl 使用 QFQ 口径"""

    @pytest.fixture
    def config(self) -> BacktestConfig:
        return BacktestConfig(
            start_date=date(2024, 1, 1),
            end_date=date(2024, 1, 31),
            initial_capital=1_000_000.0,
            max_position_count=10,
            cash_reserve_pct=0.1,
        )

    @pytest.fixture
    def cost_model(self) -> TransactionCostModel:
        return TransactionCostModel(TransactionCostConfig())

    def test_pnl_uses_qfq_prices(
        self,
        config: BacktestConfig,
        cost_model: TransactionCostModel,
    ) -> None:
        """
        pnl = qfq_market_value - qfq_cost_basis。

        验证 positions_detail 中的 pnl 使用 QFQ 口径。
        """
        simulator = PortfolioSimulator(config, cost_model)

        signals = pl.DataFrame(
            {
                "ts_code": ["000001.SZ"],
                "signal_rank": [1.0],
            }
        )

        quotes = pl.DataFrame(
            {
                "ts_code": ["000001.SZ"],
                "raw_open": [10.0],
                "raw_close": [10.5],
                "qfq_open": [8.0],
                "qfq_close": [8.4],
            }
        )

        simulator.process_day(
            exec_date=date(2024, 1, 2),
            day_signals=signals,
            day_quotes=quotes,
            is_rebalance=True,
        )

        trades_df = simulator.get_results()[0]
        positions_df = simulator.get_results()[1]

        assert not trades_df.is_empty()
        assert not positions_df.is_empty()

        buy_trade = trades_df.row(0, named=True)
        last_position = positions_df.row(-1, named=True)
        positions_detail = last_position["positions"]

        if "000001.SZ" in positions_detail:
            pos_detail = positions_detail["000001.SZ"]
            # UIR-F11-002: trades.volume 是名义股数，成本基价用复权单位（adjusted_units）
            qfq_entry_price = 8.0
            qfq_cost_basis = pos_detail["adjusted_units"] * qfq_entry_price
            expected_pnl = pos_detail["market_value"] - qfq_cost_basis

            assert pos_detail["pnl"] == pytest.approx(expected_pnl, rel=1e-6)
            # 名义股数 × 名义价与复权单位 × 复权价等价
            assert buy_trade["volume"] == pytest.approx(pos_detail["adjusted_units"] * (8.0 / 10.0), rel=1e-9)

    def test_pnl_reflects_real_return(
        self,
        config: BacktestConfig,
        cost_model: TransactionCostModel,
    ) -> None:
        """
        pnl 应反映真实收益（含分红送股）。

        场景：
        - 买入时 qfq_open=10.0
        - 持有期间发生 10 送 10
        - 当前 qfq_close=20.0（复权后翻倍）

        验证 pnl > 0，反映真实收益。
        """
        simulator = PortfolioSimulator(config, cost_model)

        signals = pl.DataFrame(
            {
                "ts_code": ["000001.SZ"],
                "signal_rank": [1.0],
            }
        )

        quotes = pl.DataFrame(
            {
                "ts_code": ["000001.SZ"],
                "raw_open": [10.0],
                "raw_close": [10.0],
                "qfq_open": [10.0],
                "qfq_close": [20.0],
            }
        )

        simulator.process_day(
            exec_date=date(2024, 1, 2),
            day_signals=signals,
            day_quotes=quotes,
            is_rebalance=True,
        )

        positions_df = simulator.get_results()[1]
        last_position = positions_df.row(-1, named=True)
        positions_detail = last_position["positions"]

        if "000001.SZ" in positions_detail:
            pos_detail = positions_detail["000001.SZ"]
            assert pos_detail["pnl"] > 0


class TestDailyReturnConsistency:
    """日收益计算口径一致性"""

    def test_daily_return_from_qfq_nav(self) -> None:
        """
        daily_return 必须基于 raw NAV 计算。

        验证 BacktestMetrics.calc_daily_returns 使用 raw 口径的 nav_curve。
        """
        from strategies.backtest.metrics import BacktestMetrics

        nav_curve = pl.Series([1_000_000.0, 1_010_000.0, 1_005_000.0])

        daily_returns = BacktestMetrics.calc_daily_returns(nav_curve)

        assert len(daily_returns) == 3
        assert daily_returns[0] is None
        assert float(daily_returns[1]) == pytest.approx(0.01, rel=1e-4)
        assert float(daily_returns[2]) == pytest.approx(-0.00495, abs=1e-4)

    def test_monthly_return_calculation(self) -> None:
        """
        月度收益应使用 (1+r).prod()-1 或 (end_nav/start_nav)-1。

        验证 engine._calc_period_stats 使用正确的复利公式。

        注意：简单累加 daily_return 与复利 (end_nav/start_nav)-1 有微小差异，
        当日收益较小时差异不明显，当日收益较大时差异更显著。
        """
        from strategies.backtest.metrics import BacktestMetrics

        nav_curve = pl.Series([100.0, 105.0, 110.25, 115.76])
        daily_returns = BacktestMetrics.calc_daily_returns(nav_curve)

        simple_sum = float(daily_returns.sum())
        compound = (nav_curve[-1] / nav_curve[0]) - 1

        assert simple_sum != pytest.approx(compound, rel=0.01)
        assert compound == pytest.approx(0.1576, rel=1e-3)

        config = BacktestConfig(start_date=date(2024, 1, 1), end_date=date(2024, 1, 31))
        engine = VectorBacktestEngine.__new__(VectorBacktestEngine)
        engine.config = config

        trade_dates = [date(2024, 1, i) for i in range(1, 5)]
        benchmark_returns = pl.Series([0.0, 0.01, 0.01, 0.01])

        result = engine._calc_period_stats(nav_curve, daily_returns, benchmark_returns, trade_dates)

        monthly_ret = float(result["monthly_return"][0])
        assert monthly_ret == pytest.approx(compound, rel=1e-3), (
            f"monthly_return={monthly_ret:.6f} should equal compound={compound:.6f}, not simple_sum={simple_sum:.6f}"
        )


class TestLastKnownPriceValuation:
    """停牌/无行情持仓使用最后已知价估值"""

    @pytest.fixture
    def config(self) -> BacktestConfig:
        return BacktestConfig(
            start_date=date(2024, 1, 1),
            end_date=date(2024, 1, 31),
            initial_capital=1_000_000.0,
            max_position_count=10,
            cash_reserve_pct=0.1,
            rebalance_freq="signal",
        )

    def test_suspended_position_uses_last_known_price(self, config: BacktestConfig) -> None:
        """
        停牌日无行情时，持仓市值使用最后已知 qfq_close 估值。

        场景：
        - Day 1: 买入，qfq_close=10.2
        - Day 2: 无行情（停牌），应使用 Day 1 的 qfq_close=10.2 估值
        - Day 3: 恢复行情，qfq_close=10.5

        验证 Day 2 的 total_value > cash（持仓市值不为 0）。
        """
        engine = VectorBacktestEngine.__new__(VectorBacktestEngine)
        engine.config = config
        engine.cost_model = TransactionCostModel(TransactionCostConfig())

        signals = pl.DataFrame(
            {
                "execution_date": [date(2024, 1, 2)],
                "signal_date": [date(2024, 1, 1)],
                "ts_code": ["000001.SZ"],
                "signal_rank": [1.0],
            }
        )

        # Day 2 无 000001.SZ 的行情
        quotes_df = pl.DataFrame(
            {
                "ts_code": ["000001.SZ", "000001.SZ"],
                "trade_date": [date(2024, 1, 2), date(2024, 1, 4)],
                "raw_open": [10.0, 10.3],
                "raw_close": [10.2, 10.5],
                "qfq_open": [10.0, 10.3],
                "qfq_close": [10.2, 10.5],
                "is_tradable": [True, True],
            }
        )

        trade_dates = [
            date(2024, 1, 1),
            date(2024, 1, 2),
            date(2024, 1, 3),
            date(2024, 1, 4),
        ]

        trades, positions, skipped, warnings, _ = engine._simulate_trades(signals, quotes_df, trade_dates)

        assert not positions.is_empty()

        # Day 3 (index 2) 无行情，持仓市值应使用最后已知价
        day3_pos = positions.filter(pl.col("trade_date") == date(2024, 1, 3))
        if not day3_pos.is_empty():
            total_value = float(day3_pos["total_value"][0])
            cash = float(day3_pos["cash"][0])
            # 持仓市值不为 0（使用最后已知价估值）
            assert total_value > cash

    def test_position_detail_has_estimated_flag(self, config: BacktestConfig) -> None:
        """
        无行情持仓的 positions_detail 应包含 estimated=True 标记。
        """
        simulator = PortfolioSimulator(config, TransactionCostModel(TransactionCostConfig()))

        signals = pl.DataFrame(
            {
                "ts_code": ["000001.SZ"],
                "signal_rank": [1.0],
            }
        )

        quotes_day1 = pl.DataFrame(
            {
                "ts_code": ["000001.SZ"],
                "raw_open": [10.0],
                "raw_close": [10.2],
                "qfq_open": [10.0],
                "qfq_close": [10.2],
            }
        )

        simulator.process_day(
            exec_date=date(2024, 1, 2),
            day_signals=signals,
            day_quotes=quotes_day1,
            is_rebalance=True,
        )

        # Day 2: 无行情
        quotes_day2 = pl.DataFrame(
            {
                "ts_code": ["000002.SZ"],
                "raw_open": [20.0],
                "raw_close": [20.5],
                "qfq_open": [20.0],
                "qfq_close": [20.5],
            }
        )

        simulator.process_day(
            exec_date=date(2024, 1, 3),
            day_signals=pl.DataFrame(),
            day_quotes=quotes_day2,
            is_rebalance=False,
        )

        positions_df = simulator.get_results()[1]
        last_record = positions_df.row(-1, named=True)
        positions_detail = last_record["positions"]

        if "000001.SZ" in positions_detail:
            assert positions_detail["000001.SZ"].get("estimated") is True

    def test_cache_updates_after_resumption(self, config: BacktestConfig) -> None:
        """
        停牌结束后恢复行情，_last_known_prices 应更新为新价。

        场景：
        - Day 1: 买入，qfq_close=10.2
        - Day 2: 无行情（停牌），使用缓存价 10.2 估值
        - Day 3: 恢复行情，qfq_close=10.5

        验证 Day 3 的持仓市值使用 10.5 而非 10.2。
        """
        simulator = PortfolioSimulator(config, TransactionCostModel(TransactionCostConfig()))

        # Day 1: 买入
        signals = pl.DataFrame({"ts_code": ["000001.SZ"], "signal_rank": [1.0]})
        quotes_day1 = pl.DataFrame(
            {
                "ts_code": ["000001.SZ"],
                "raw_open": [10.0],
                "raw_close": [10.2],
                "qfq_open": [10.0],
                "qfq_close": [10.2],
            }
        )
        simulator.process_day(date(2024, 1, 2), signals, quotes_day1, is_rebalance=True)

        # Day 2: 无行情（停牌）
        quotes_day2 = pl.DataFrame(
            {
                "ts_code": ["000002.SZ"],
                "raw_open": [20.0],
                "raw_close": [20.5],
                "qfq_open": [20.0],
                "qfq_close": [20.5],
            }
        )
        simulator.process_day(date(2024, 1, 3), pl.DataFrame(), quotes_day2, is_rebalance=False)

        # Day 3: 恢复行情
        quotes_day3 = pl.DataFrame(
            {
                "ts_code": ["000001.SZ"],
                "raw_open": [10.3],
                "raw_close": [10.5],
                "qfq_open": [10.3],
                "qfq_close": [10.5],
            }
        )
        simulator.process_day(date(2024, 1, 4), pl.DataFrame(), quotes_day3, is_rebalance=False)

        positions_df = simulator.get_results()[1]
        day3_record = positions_df.filter(pl.col("trade_date") == date(2024, 1, 4))
        assert not day3_record.is_empty()

        positions_detail = day3_record.row(0, named=True)["positions"]
        pos = positions_detail["000001.SZ"]
        # 市值应使用新的 qfq_close=10.5，而非缓存价 10.2
        expected_mv = pos["volume"] * 10.5
        assert pos["market_value"] == pytest.approx(expected_mv, rel=1e-6)
        # 恢复行情后不应有 estimated 标记
        assert "estimated" not in pos or pos.get("estimated") is not True

    def test_suspended_position_valuation_uses_exact_last_price(self, config: BacktestConfig) -> None:
        """
        停牌日持仓市值应精确等于 volume × 最后已知 qfq_close。
        """
        simulator = PortfolioSimulator(config, TransactionCostModel(TransactionCostConfig()))

        signals = pl.DataFrame({"ts_code": ["000001.SZ"], "signal_rank": [1.0]})
        quotes_day1 = pl.DataFrame(
            {
                "ts_code": ["000001.SZ"],
                "raw_open": [10.0],
                "raw_close": [10.2],
                "qfq_open": [10.0],
                "qfq_close": [10.2],
            }
        )
        simulator.process_day(date(2024, 1, 2), signals, quotes_day1, is_rebalance=True)

        # 获取买入后的持仓信息
        positions_df = simulator.get_results()[1]
        day1_record = positions_df.row(-1, named=True)
        volume = day1_record["positions"]["000001.SZ"]["volume"]

        # Day 2: 无行情
        quotes_day2 = pl.DataFrame(
            {
                "ts_code": ["000002.SZ"],
                "raw_open": [20.0],
                "raw_close": [20.5],
                "qfq_open": [20.0],
                "qfq_close": [20.5],
            }
        )
        simulator.process_day(date(2024, 1, 3), pl.DataFrame(), quotes_day2, is_rebalance=False)

        positions_df = simulator.get_results()[1]
        day2_record = positions_df.filter(pl.col("trade_date") == date(2024, 1, 3))
        if not day2_record.is_empty():
            positions_detail = day2_record.row(0, named=True)["positions"]
            if "000001.SZ" in positions_detail:
                pos = positions_detail["000001.SZ"]
                expected_mv = volume * 10.2
                assert pos["market_value"] == pytest.approx(expected_mv, rel=1e-6)

    def test_cache_cleared_after_sell(self, config: BacktestConfig) -> None:
        """
        卖出持仓后，_last_known_prices 中对应缓存应被清理。
        """
        simulator = PortfolioSimulator(
            replace(config, on_empty_signal="liquidate"), TransactionCostModel(TransactionCostConfig())
        )

        # Day 1: 买入
        signals = pl.DataFrame({"ts_code": ["000001.SZ"], "signal_rank": [1.0]})
        quotes_day1 = pl.DataFrame(
            {
                "ts_code": ["000001.SZ"],
                "raw_open": [10.0],
                "raw_close": [10.2],
                "qfq_open": [10.0],
                "qfq_close": [10.2],
            }
        )
        simulator.process_day(date(2024, 1, 2), signals, quotes_day1, is_rebalance=True)

        assert "000001.SZ" in simulator._last_known_prices

        # Day 2: 卖出（空信号触发全仓卖出）
        quotes_day2 = pl.DataFrame(
            {
                "ts_code": ["000001.SZ"],
                "raw_open": [10.3],
                "raw_close": [10.5],
                "qfq_open": [10.3],
                "qfq_close": [10.5],
            }
        )
        simulator.process_day(date(2024, 1, 3), pl.DataFrame(), quotes_day2, is_rebalance=True)

        assert "000001.SZ" not in simulator._last_known_prices


class TestNavNoJumpOnEntry:
    """D4-1: 全链路复权计价后，除权标的买入当日净值只下降交易成本，无虚假收益。"""

    @pytest.fixture
    def cost_model(self) -> TransactionCostModel:
        # slippage_bps=0.0 使交易成本精确等于法定费用，便于精确断言
        return TransactionCostModel(TransactionCostConfig(slippage_bps=0.0))

    def test_no_fake_gain_on_entry_for_dividend_stock(
        self,
        cost_model: TransactionCostModel,
    ) -> None:
        """
        回归防护：报告 D4-1 要求「除权标的买入当日的净值变化必须只等于交易成本」。

        场景：raw_close=20.0, qfq_close=22.0（累计除权 10%，qfq > raw）。
        修复前：现金按原始价扣、市值按复权价计，买入日净值虚增约 10%（= 累计除权比例）。
        修复后：买卖现金流统一复权价，买入日 NAV 只下降交易成本。
        """
        config = BacktestConfig(
            start_date=date(2024, 1, 1),
            end_date=date(2024, 1, 31),
            initial_capital=1_000_000.0,
            max_position_count=1,
            max_single_weight=1.0,
            cash_reserve_pct=0.0,
            execution_price="next_close",
        )
        simulator = PortfolioSimulator(config, cost_model)

        signals = pl.DataFrame({"ts_code": ["000001.SZ"], "signal_rank": [1.0]})
        quotes = pl.DataFrame(
            {
                "ts_code": ["000001.SZ"],
                "raw_close": [20.0],
                "qfq_close": [22.0],
                "is_tradable": [True],
            }
        )

        simulator.process_day(date(2024, 1, 2), signals, quotes, is_rebalance=True)

        # UIR-F11-002: 成交按名义价（raw_close=20）× 名义股数计价，
        # 与账面复权单位 × qfq_close 等价；整手按名义价取整。
        trades = simulator.get_results()[0]
        buy_trades = trades.filter(pl.col("action") == "buy")
        assert not buy_trades.is_empty()
        volume = int(buy_trades["volume"][0])
        assert volume > 0
        assert volume % 100 == 0

        cost = cost_model.calculate(
            price=20.0,
            volume=volume,
            is_buy=True,
            trade_date=date(2024, 1, 2),
        )
        expected_transaction_cost = cost.net_amount - cost.gross_amount

        positions = simulator.get_results()[1]
        last = positions.row(-1, named=True)
        nav_after_entry = last["total_value"]

        # 关键断言 1：NAV 只下降交易成本（除法权比例、无虚假收益）
        assert (1_000_000.0 - nav_after_entry) == pytest.approx(expected_transaction_cost, rel=1e-9)
        # 关键断言 2：修复前该值为 1,000,000 + vol*(22-20) - costs，恒大于本金；修复后必小于本金
        assert nav_after_entry < 1_000_000.0

    def test_sell_settles_in_qfq_keeping_cash_consistent(
        self,
        cost_model: TransactionCostModel,
    ) -> None:
        """
        D4-1 卖出侧：平仓现金流与建仓同样按复权价结算，现金保持 qfq 口径一致。

        买 qfq_close=12 再 卖 qfq_close=12（同价），round-trip 后现金 = 本金 - 双边交易成本。
        修复前卖出按原始价结算会与 qfq 现金混用，round-trip 现金不符。
        """
        config = BacktestConfig(
            start_date=date(2024, 1, 1),
            end_date=date(2024, 1, 31),
            initial_capital=1_000_000.0,
            max_position_count=1,
            max_single_weight=1.0,
            cash_reserve_pct=0.0,
            execution_price="next_close",
            rebalance_freq="signal",
            on_empty_signal="liquidate",
        )
        simulator = PortfolioSimulator(config, cost_model)

        buy_signals = pl.DataFrame({"ts_code": ["000001.SZ"], "signal_rank": [1.0]})
        buy_quotes = pl.DataFrame(
            {
                "ts_code": ["000001.SZ"],
                "raw_close": [10.0],
                "qfq_close": [12.0],
                "is_tradable": [True],
            }
        )
        simulator.process_day(date(2024, 1, 2), buy_signals, buy_quotes, is_rebalance=True)

        trades = simulator.get_results()[0]
        buy_trades = trades.filter(pl.col("action") == "buy")
        assert not buy_trades.is_empty()
        buy_net = float(buy_trades["net_amount"][0])
        volume = int(buy_trades["volume"][0])

        sell_quotes = pl.DataFrame(
            {
                "ts_code": ["000001.SZ"],
                "raw_close": [10.0],
                "qfq_close": [12.0],
                "is_tradable": [True],
            }
        )
        simulator.process_day(
            date(2024, 1, 3),
            pl.DataFrame(),
            sell_quotes,
            is_rebalance=True,
        )

        sell_trades = simulator.get_results()[0].filter(pl.col("action") == "sell")
        assert not sell_trades.is_empty()
        sell_net = float(sell_trades["net_amount"][0])

        # UIR-F11-002: 买、卖均按名义价（raw_close=10）× 名义股数结算；
        # 名义价 × 名义股数 = 复权价 × 复权单位，故现金仍保持 qfq 口径。
        expected_buy_net = cost_model.calculate(
            price=10.0, volume=volume, is_buy=True, trade_date=date(2024, 1, 2)
        ).net_amount
        expected_sell_net = cost_model.calculate(
            price=10.0, volume=volume, is_buy=False, trade_date=date(2024, 1, 3)
        ).net_amount

        assert buy_net == pytest.approx(expected_buy_net, rel=1e-9)
        assert sell_net == pytest.approx(expected_sell_net, rel=1e-9)
        # 同价 round-trip 后现金回到本金 - 双边成本
        assert simulator.cash == pytest.approx(1_000_000.0 - expected_buy_net + expected_sell_net, rel=1e-9)


class TestNewPositionValuationFallback:
    """005-D05-01: 建仓当日缺收盘价时持仓不得被排除出 total_value。

    缺陷：``_apply_buy`` 不写 ``_last_known_prices``/``last_ratio``，
    ``_record_daily_positions`` 的无行情分支在缓存为空时整段跳过估值 →
    新建仓（T+1 开盘建仓、清仓后重建仓）当日若 ``qfq_close`` 缺失或为坏值，
    该持仓既不进 ``total_value`` 也无告警，单日 NAV 跌到残余现金，
    最大回撤/波动率/夏普被系统性摧毁（R21：已知不可信不得伪装成无信息）。
    """

    @pytest.fixture
    def cost_model(self) -> TransactionCostModel:
        return TransactionCostModel(TransactionCostConfig(slippage_bps=0.0))

    @pytest.fixture
    def config(self) -> BacktestConfig:
        return BacktestConfig(
            start_date=date(2024, 1, 1),
            end_date=date(2024, 1, 31),
            initial_capital=1_000_000.0,
            max_position_count=1,
            max_single_weight=1.0,
            cash_reserve_pct=0.0,
            execution_price="next_open",
            rebalance_freq="signal",
        )

    @staticmethod
    def _signals() -> pl.DataFrame:
        return pl.DataFrame({"ts_code": ["000001.SZ"], "signal_rank": [1.0]})

    @staticmethod
    def _quote(qfq_open: float = 10.0, qfq_close: float | None = 10.2) -> pl.DataFrame:
        """单标的行情；``qfq_close=None`` 时用 NaN 模拟闭市价缺失（列内不得插 None）。"""
        close = float("nan") if qfq_close is None else qfq_close
        return pl.DataFrame(
            {
                "ts_code": ["000001.SZ"],
                "raw_open": [qfq_open],
                "raw_close": [close],
                "qfq_open": [qfq_open],
                "qfq_close": [close],
                "is_tradable": [True],
            }
        )

    @staticmethod
    def _other_quote() -> pl.DataFrame:
        """其他标的占位行情，用于让目标标的走「当日无行情」分支。"""
        return pl.DataFrame(
            {
                "ts_code": ["000002.SZ"],
                "raw_open": [20.0],
                "raw_close": [20.5],
                "qfq_open": [20.0],
                "qfq_close": [20.5],
                "is_tradable": [True],
            }
        )

    def test_new_position_with_bad_close_valued_at_entry_price(
        self, config: BacktestConfig, cost_model: TransactionCostModel
    ) -> None:
        """T+1 开盘建仓当日 qfq_close 坏值：按建仓价估值，NAV 不塌陷到残余现金。"""
        simulator = PortfolioSimulator(config, cost_model)

        simulator.process_day(date(2024, 1, 2), self._signals(), self._quote(qfq_close=None), is_rebalance=True)

        # 修复点 1：建仓价写入最后已知价缓存
        assert simulator._last_known_prices["000001.SZ"] == pytest.approx(10.0)

        record = simulator.get_results()[1].row(-1, named=True)
        detail = record["positions"]["000001.SZ"]
        volume = detail["adjusted_units"]
        assert volume > 0
        assert detail["estimated"] is True
        assert detail["market_value"] == pytest.approx(volume * 10.0)
        assert record["total_value"] == pytest.approx(record["cash"] + volume * 10.0)
        # 关键反证：修复前 total_value 只剩残余现金（持仓被整段跳过）
        assert record["total_value"] > record["cash"]

    def test_position_without_cached_price_falls_back_to_entry_price(
        self, config: BacktestConfig, cost_model: TransactionCostModel
    ) -> None:
        """缓存缺失但存在有限正数 qfq_entry_price：按建仓价估计值，不排除出 NAV。"""
        simulator = PortfolioSimulator(config, cost_model)
        simulator.positions["000001.SZ"] = {
            "volume": 1000.0,
            "cost_basis": 10_000.0,
            "entry_date": date(2024, 1, 2),
            "entry_price": 10.0,
            "qfq_entry_price": 10.0,
        }

        simulator._record_daily_positions(date(2024, 1, 3), self._other_quote())

        record = simulator.positions_list[-1]
        detail = record["positions"]["000001.SZ"]
        assert detail["estimated"] is True
        assert detail["market_value"] == pytest.approx(10_000.0)
        assert record["total_value"] == pytest.approx(simulator.cash + 10_000.0)
        # 估计值不得写回缓存（退市清算仍须按真实最后已知收盘价口径）
        assert "000001.SZ" not in simulator._last_known_prices

    @pytest.mark.parametrize("bad_cached_price", [float("nan"), float("inf"), 0.0, -1.0])
    def test_unusable_cached_price_falls_back_to_entry_price(
        self, config: BacktestConfig, cost_model: TransactionCostModel, bad_cached_price: float
    ) -> None:
        """缓存价为坏值（NaN/inf/非正）视同缺失：回退建仓价，不得把 NaN 计入 NAV。"""
        simulator = PortfolioSimulator(config, cost_model)
        simulator.positions["000001.SZ"] = {
            "volume": 1000.0,
            "cost_basis": 10_000.0,
            "entry_date": date(2024, 1, 2),
            "entry_price": 10.0,
            "qfq_entry_price": 10.0,
        }
        simulator._last_known_prices["000001.SZ"] = bad_cached_price

        simulator._record_daily_positions(date(2024, 1, 3), self._other_quote())

        record = simulator.positions_list[-1]
        assert record["total_value"] == pytest.approx(simulator.cash + 10_000.0)
        assert record["positions"]["000001.SZ"]["estimated"] is True

    def test_position_without_any_usable_price_warns_instead_of_silent_zero(
        self, config: BacktestConfig, cost_model: TransactionCostModel
    ) -> None:
        """无行情、无缓存、无可用建仓价：不得静默按 0 估值，须产出数据质量告警（R21）。"""
        simulator = PortfolioSimulator(config, cost_model)
        simulator.positions["000001.SZ"] = {
            "volume": 1000.0,
            "cost_basis": 10_000.0,
            "entry_date": date(2024, 1, 2),
            "entry_price": 10.0,
            "qfq_entry_price": float("nan"),
        }

        simulator._record_daily_positions(date(2024, 1, 3), self._other_quote())

        record = simulator.positions_list[-1]
        assert record["total_value"] == pytest.approx(simulator.cash)
        assert "000001.SZ" not in record["positions"]
        warnings = [w for w in simulator.warnings if "000001.SZ" in w]
        assert len(warnings) == 1
        assert "excluded from total_value" in warnings[0]

        # 连续多日同一标的只告警一次，避免 warnings → data_warnings 洪泛
        simulator._record_daily_positions(date(2024, 1, 4), self._other_quote())
        assert len([w for w in simulator.warnings if "000001.SZ" in w]) == 1

    def test_rebuilt_position_after_liquidation_valued_on_reentry_day(
        self, config: BacktestConfig, cost_model: TransactionCostModel
    ) -> None:
        """清仓后重建仓当日缺收盘价：新仓仍计入 NAV（缓存已在卖出时清除）。"""
        simulator = PortfolioSimulator(replace(config, on_empty_signal="liquidate"), cost_model)

        simulator.process_day(date(2024, 1, 2), self._signals(), self._quote(), is_rebalance=True)
        assert "000001.SZ" in simulator.positions

        # 空信号清仓，卖出路径清除最后已知价缓存
        simulator.process_day(date(2024, 1, 3), pl.DataFrame(), self._quote(), is_rebalance=True)
        assert "000001.SZ" not in simulator.positions
        assert "000001.SZ" not in simulator._last_known_prices

        # 重建仓当日 qfq_close 坏值 → 按建仓价 10.5 估值
        simulator.process_day(
            date(2024, 1, 4), self._signals(), self._quote(qfq_open=10.5, qfq_close=None), is_rebalance=True
        )

        record = simulator.get_results()[1].row(-1, named=True)
        detail = record["positions"]["000001.SZ"]
        volume = detail["adjusted_units"]
        assert volume > 0
        assert detail["estimated"] is True
        assert record["total_value"] == pytest.approx(record["cash"] + volume * 10.5)
        assert simulator._last_known_prices["000001.SZ"] == pytest.approx(10.5)

    def test_apply_buy_records_last_ratio_and_price_cache(
        self, config: BacktestConfig, cost_model: TransactionCostModel
    ) -> None:
        """_apply_buy 建仓写 last_ratio 与缓存；加仓更新 ratio 但不覆盖既有真实收盘价。"""
        simulator = PortfolioSimulator(config, cost_model)
        cost = cost_model.calculate(price=10.0, volume=110.0, is_buy=True, trade_date=date(2024, 1, 2))

        simulator._apply_buy(date(2024, 1, 2), "000001.SZ", 10.0, 11.0, 100.0, cost, 110.0)

        pos = simulator.positions["000001.SZ"]
        assert pos["last_ratio"] == pytest.approx(1.1)
        assert simulator._last_known_prices["000001.SZ"] == pytest.approx(11.0)

        # 模拟已有更早的真实收盘价缓存，再加仓
        simulator._last_known_prices["000001.SZ"] = 9.0
        cost2 = cost_model.calculate(price=12.0, volume=60.0, is_buy=True, trade_date=date(2024, 1, 3))
        simulator._apply_buy(date(2024, 1, 3), "000001.SZ", 12.0, 13.2, 50.0, cost2, 60.0)

        pos = simulator.positions["000001.SZ"]
        assert pos["volume"] == pytest.approx(150.0)
        assert pos["last_ratio"] == pytest.approx(1.2)
        assert simulator._last_known_prices["000001.SZ"] == pytest.approx(9.0)

    @pytest.mark.parametrize(
        ("volume", "nominal_shares"),
        [(0.0, 0.0), (100.0, 0.0), (-100.0, -110.0)],
    )
    def test_apply_buy_skips_non_positive_batch_ratio(
        self,
        config: BacktestConfig,
        cost_model: TransactionCostModel,
        volume: float,
        nominal_shares: float,
    ) -> None:
        """成交量/名义股数非正时不得写出非法 last_ratio（不得除零，也不得伪造 0）。"""
        simulator = PortfolioSimulator(config, cost_model)
        cost = cost_model.calculate(price=10.0, volume=100.0, is_buy=True, trade_date=date(2024, 1, 2))

        simulator._apply_buy(date(2024, 1, 2), "000001.SZ", 10.0, 10.0, volume, cost, nominal_shares)

        assert "last_ratio" not in simulator.positions["000001.SZ"]

    @pytest.mark.parametrize("bad_entry_price", [float("nan"), float("inf"), 0.0, -1.0])
    def test_apply_buy_does_not_cache_unusable_entry_price(
        self, config: BacktestConfig, cost_model: TransactionCostModel, bad_entry_price: float
    ) -> None:
        """建仓价非有限/非正：不得写入最后已知价缓存（否则污染后续停牌估值）。"""
        simulator = PortfolioSimulator(config, cost_model)
        cost = cost_model.calculate(price=10.0, volume=100.0, is_buy=True, trade_date=date(2024, 1, 2))

        simulator._apply_buy(date(2024, 1, 2), "000001.SZ", 10.0, bad_entry_price, 100.0, cost, 100.0)

        assert "000001.SZ" not in simulator._last_known_prices


class TestPositionStateResetOnClose:
    """005-D05-01: 持仓关闭时必须复位按标的维护的停牌估值状态。

    持仓关闭只清 ``_last_known_prices`` 会让重建仓继承上一期的
    ``_stale_estimate_days`` 与告警去重集合：计数偏大使「for >=N trading days」
    文案失真；去重集合残留则让新持仓的新一轮停牌不再产生任何告警
    （R21 可见性缺口）。故 ``_sell_position`` / ``_liquidate_delisted_position``
    必须经同一辅助一并复位三者。
    """

    @pytest.fixture
    def cost_model(self) -> TransactionCostModel:
        return TransactionCostModel(TransactionCostConfig(slippage_bps=0.0))

    @pytest.fixture
    def config(self) -> BacktestConfig:
        return BacktestConfig(
            start_date=date(2024, 1, 1),
            end_date=date(2024, 1, 31),
            initial_capital=1_000_000.0,
            max_position_count=1,
            max_single_weight=1.0,
            cash_reserve_pct=0.0,
            execution_price="next_open",
            rebalance_freq="signal",
            on_empty_signal="liquidate",
        )

    @staticmethod
    def _make_simulator(
        config: BacktestConfig,
        cost_model: TransactionCostModel,
        stock_meta: dict[str, dict] | None = None,
    ) -> PortfolioSimulator:
        """suspended_keys 传空集合 = 引擎已提供停牌信息且该股不在停牌名单。

        此时无行情按 data_gap 处理（首日即告警），便于断言文案中的累计天数；
        传 None（历史行为）会让阈值退化为 30 天而不告警。
        """
        return PortfolioSimulator(config, cost_model, stock_meta=stock_meta, suspended_keys=set())

    @staticmethod
    def _signals() -> pl.DataFrame:
        return pl.DataFrame({"ts_code": ["000001.SZ"], "signal_rank": [1.0]})

    @staticmethod
    def _quote(price: float = 10.0) -> pl.DataFrame:
        return pl.DataFrame(
            {
                "ts_code": ["000001.SZ"],
                "raw_open": [price],
                "raw_close": [price],
                "qfq_open": [price],
                "qfq_close": [price],
                "is_tradable": [True],
            }
        )

    @staticmethod
    def _other_quote() -> pl.DataFrame:
        """其他标的占位行情：目标标的当日无行情，走 estimated / 未估值分支。"""
        return pl.DataFrame(
            {
                "ts_code": ["000002.SZ"],
                "raw_open": [20.0],
                "raw_close": [20.5],
                "qfq_open": [20.0],
                "qfq_close": [20.5],
                "is_tradable": [True],
            }
        )

    @staticmethod
    def _position(qfq_entry_price: float = 10.0) -> dict:
        return {
            "volume": 1000.0,
            "cost_basis": 10_000.0,
            "entry_date": date(2024, 1, 2),
            "entry_price": 10.0,
            "qfq_entry_price": qfq_entry_price,
        }

    def test_stale_counter_reset_after_sell_and_rebuild(
        self, config: BacktestConfig, cost_model: TransactionCostModel
    ) -> None:
        """卖出后重建仓：新持仓期停牌天数从 1 重新起算，文案为 >=1 trading days。"""
        simulator = self._make_simulator(config, cost_model)

        # 第 1 期：建仓后连续两日缺行情（data_gap 首日告警，计数累到 2）
        simulator.process_day(date(2024, 1, 2), self._signals(), self._quote(), is_rebalance=True)
        simulator.process_day(date(2024, 1, 3), pl.DataFrame(), self._other_quote(), is_rebalance=False)
        simulator.process_day(date(2024, 1, 4), pl.DataFrame(), self._other_quote(), is_rebalance=False)
        assert simulator._stale_estimate_days["000001.SZ"] == 2
        assert len([w for w in simulator.warnings if "000001.SZ" in w]) == 1

        # 有效行情下清仓：关闭持仓须复位计数与去重集合
        simulator.process_day(date(2024, 1, 5), pl.DataFrame(), self._quote(), is_rebalance=True)
        assert "000001.SZ" not in simulator.positions
        assert "000001.SZ" not in simulator._stale_estimate_days
        assert "000001.SZ" not in simulator._stale_estimate_warned

        # 第 2 期：重建仓后再次缺行情，计数必须从 0 起算并重新告警
        simulator.process_day(date(2024, 1, 8), self._signals(), self._quote(), is_rebalance=True)
        assert "000001.SZ" in simulator.positions
        simulator.process_day(date(2024, 1, 9), pl.DataFrame(), self._other_quote(), is_rebalance=False)

        assert simulator._stale_estimate_days["000001.SZ"] == 1
        warn_lines = [w for w in simulator.warnings if "000001.SZ" in w]
        assert len(warn_lines) == 2
        assert ">=1 trading days" in warn_lines[-1]

        # 第二次缺行情：计数计入 2（去重后不再新增告警）
        simulator.process_day(date(2024, 1, 10), pl.DataFrame(), self._other_quote(), is_rebalance=False)
        assert simulator._stale_estimate_days["000001.SZ"] == 2
        assert len([w for w in simulator.warnings if "000001.SZ" in w]) == 2

    def test_unpriced_warning_not_permanently_deduplicated_after_rebuild(
        self, config: BacktestConfig, cost_model: TransactionCostModel
    ) -> None:
        """上一期已告警后重建仓再次无法估值：仍须再次告警（去重状态不得跨持仓期残留）。"""
        simulator = self._make_simulator(config, cost_model)

        simulator.positions["000001.SZ"] = self._position(qfq_entry_price=float("nan"))
        simulator._record_daily_positions(date(2024, 1, 3), self._other_quote())
        assert len([w for w in simulator.warnings if "excluded from total_value" in w]) == 1
        assert "000001.SZ" in simulator._unpriced_warned

        # 有效行情下清仓 → 去重集合须复位
        simulator.process_day(date(2024, 1, 4), pl.DataFrame(), self._quote(), is_rebalance=True)
        assert "000001.SZ" not in simulator.positions
        assert "000001.SZ" not in simulator._unpriced_warned

        # 重建仓后再次出现「无行情 + 无可用价」：必须再次产出告警
        simulator.positions["000001.SZ"] = self._position(qfq_entry_price=float("nan"))
        simulator._record_daily_positions(date(2024, 1, 5), self._other_quote())
        assert len([w for w in simulator.warnings if "excluded from total_value" in w]) == 2

    def test_stale_state_reset_after_delisted_liquidation(
        self, config: BacktestConfig, cost_model: TransactionCostModel
    ) -> None:
        """退市强制清算后同样复位；重建仓的新一轮停牌可再次告警。"""
        delist_date = date(2024, 1, 10)
        simulator = self._make_simulator(
            config,
            cost_model,
            stock_meta={"000001.SZ": {"delist_date": delist_date}},
        )
        simulator.positions["000001.SZ"] = self._position()
        simulator._last_known_prices["000001.SZ"] = 10.5
        simulator._stale_estimate_days["000001.SZ"] = 5
        simulator._stale_estimate_warned.add("000001.SZ")
        simulator._unpriced_warned.add("000001.SZ")

        simulator.process_day(delist_date, pl.DataFrame(), self._other_quote(), is_rebalance=False)

        assert "000001.SZ" not in simulator.positions
        assert "000001.SZ" not in simulator._last_known_prices
        assert "000001.SZ" not in simulator._stale_estimate_days
        assert "000001.SZ" not in simulator._stale_estimate_warned
        assert "000001.SZ" not in simulator._unpriced_warned

        # 重建仓后缺行情：计数从 1 起算并重新告警
        simulator.positions["000001.SZ"] = self._position()
        simulator._record_daily_positions(date(2024, 1, 11), self._other_quote())

        assert simulator._stale_estimate_days["000001.SZ"] == 1
        warn_lines = [w for w in simulator.warnings if "000001.SZ" in w]
        assert len(warn_lines) == 1
        assert ">=1 trading days" in warn_lines[0]
