import datetime

import pytest

from strategies.ai_mixin import AIStrategyMixin
from utils.time_utils import get_now

pytestmark = pytest.mark.unit


class TestLookaheadGuard:
    def test_backtest_invalid_trade_date_raises(self):
        with pytest.raises(ValueError, match="Cannot parse trade_date for backtest"):
            AIStrategyMixin.resolve_end_date("not_a_date", is_historical=True)

    def test_non_backtest_invalid_trade_date_falls_through(self):
        result = AIStrategyMixin.resolve_end_date("not_a_date", is_historical=False)
        assert result == get_now().date()

    def test_valid_trade_date_overrides_current_date(self):
        result = AIStrategyMixin.resolve_end_date("20240118", is_historical=True)
        assert result == datetime.date(2024, 1, 18)

    def test_backtest_no_trade_date_raises(self):
        """D04-01 / R24：历史时点缺 trade_date 必须 fail-closed，禁止回退今日取数。"""
        with pytest.raises(ValueError, match="Cannot resolve end_date for historical context"):
            AIStrategyMixin.resolve_end_date(None, is_historical=True)

    def test_live_no_trade_date_uses_current(self):
        """实盘（非历史）缺 trade_date 的既有行为保持不变。"""
        result = AIStrategyMixin.resolve_end_date(None, is_historical=False)
        assert result == get_now().date()


class TestLearningContextCutoff:
    """D3-07 / R24：学习样本 cutoff 按交易日历 T+5 成熟性计算（严格早于决策日）。"""

    PRIOR = [
        datetime.date(2024, 1, 8),
        datetime.date(2024, 1, 9),
        datetime.date(2024, 1, 10),
        datetime.date(2024, 1, 11),
        datetime.date(2024, 1, 12),
        datetime.date(2024, 1, 15),
        datetime.date(2024, 1, 16),
        datetime.date(2024, 1, 17),
    ]

    def test_uses_sixth_previous_trade_day_plus_one_day(self):
        result = AIStrategyMixin.compute_learning_as_of("20240118", prior_trade_dates=self.PRIOR, is_backtest=True)
        # prior[-6] = 2024-01-10，其第 5 个后续交易日 = 2024-01-17（决策日前一交易日）。
        assert result == datetime.date(2024, 1, 11)

    def test_decision_date_filtered_from_prior(self):
        result = AIStrategyMixin.compute_learning_as_of(
            datetime.date(2024, 1, 18),
            prior_trade_dates=[*self.PRIOR, datetime.date(2024, 1, 18)],
        )
        assert result == datetime.date(2024, 1, 11)

    def test_insufficient_prior_trade_days_returns_none(self):
        result = AIStrategyMixin.compute_learning_as_of("20240118", prior_trade_dates=self.PRIOR[:5], is_backtest=True)
        assert result is None

    def test_none_trade_date_backtest_raises(self):
        with pytest.raises(ValueError, match="Cannot compute learning as_of for backtest"):
            AIStrategyMixin.compute_learning_as_of(None, prior_trade_dates=self.PRIOR, is_backtest=True)

    def test_invalid_trade_date_backtest_raises(self):
        with pytest.raises(ValueError, match="Cannot parse trade_date for backtest learning context"):
            AIStrategyMixin.compute_learning_as_of("not_a_date", prior_trade_dates=self.PRIOR, is_backtest=True)

    def test_none_trade_date_non_backtest_returns_none(self):
        assert AIStrategyMixin.compute_learning_as_of(None, prior_trade_dates=self.PRIOR) is None

    def test_invalid_trade_date_non_backtest_returns_none(self):
        assert AIStrategyMixin.compute_learning_as_of("not_a_date", prior_trade_dates=self.PRIOR) is None
