"""strategies/backtest/engine.py 测试 - 覆盖 _is_rebalance_day、_calc_ic_series、_apply_qfq 等"""
# pyright: reportAttributeAccessIssue=false

import asyncio
import math
from dataclasses import replace
from datetime import date, datetime
from typing import Literal
from unittest.mock import AsyncMock, MagicMock, patch

import pandas as pd
import polars as pl
import pytest

from data.domain_services.offline_calendar import OfflineCalendar
from data.domain_services.transaction_cost import TransactionCostConfig, TransactionCostModel
from strategies.backtest.adapter import BacktestRequiredDataError, BacktestStrategyAdapter
from strategies.backtest.config import BacktestConfig, BacktestStatus, DataWarning, WarningCategory
from strategies.backtest.engine import VectorBacktestEngine, _compute_real_score_ratio
from strategies.backtest.metrics import BacktestMetrics
from strategies.base_strategy import BaseStrategy


class TestComputeRealScoreRatio:
    """MINOR-02: 独立打分占比 real_score_ratio 的三态判定（含部分日缺失打分列）。"""

    @staticmethod
    def _signals(rows: list[tuple[date, bool]]) -> pl.DataFrame:
        return pl.DataFrame(
            {
                "signal_date": [r[0] for r in rows],
                "has_real_score": [r[1] for r in rows],
            }
        )

    def test_all_real_score_returns_one(self):
        d1, d2 = date(2024, 1, 2), date(2024, 1, 3)
        signals = self._signals([(d1, True), (d1, True), (d2, True)])
        assert _compute_real_score_ratio(signals, [d1, d2]) == 1.0

    def test_no_real_score_returns_zero(self):
        d1, d2 = date(2024, 1, 2), date(2024, 1, 3)
        signals = self._signals([(d1, False), (d2, False)])
        assert _compute_real_score_ratio(signals, [d1, d2]) == 0.0

    def test_partial_days_missing_score_returns_ratio(self):
        """部分交易日降级缺打分列 → 占比介于 0~1（不得判为纯真实口径）。"""
        d1, d2, d3, d4 = date(2024, 1, 2), date(2024, 1, 3), date(2024, 1, 4), date(2024, 1, 5)
        signals = self._signals([(d1, True), (d2, False), (d3, True), (d4, False)])
        assert _compute_real_score_ratio(signals, [d1, d2, d3, d4]) == 0.5

    def test_ratio_restricted_to_ic_dates(self):
        """分母为 IC 观测日：未产出 IC 的信号日不纳入统计。"""
        d1, d2, d3 = date(2024, 1, 2), date(2024, 1, 3), date(2024, 1, 4)
        signals = self._signals([(d1, True), (d2, False), (d3, True)])
        assert _compute_real_score_ratio(signals, [d2, d3]) == 0.5

    def test_empty_signals_returns_zero(self):
        assert _compute_real_score_ratio(pl.DataFrame(), []) == 0.0

    def test_missing_column_returns_zero(self):
        signals = pl.DataFrame({"signal_date": [date(2024, 1, 2)], "signal_rank": [1]})
        assert _compute_real_score_ratio(signals, [date(2024, 1, 2)]) == 0.0

    def test_empty_ic_dates_falls_back_to_signal_dates(self):
        """无 IC 观测时按全部信号日统计（不因缺 IC 观测而误判为 0）。"""
        d1, d2 = date(2024, 1, 2), date(2024, 1, 3)
        signals = self._signals([(d1, True), (d2, True)])
        assert _compute_real_score_ratio(signals, []) == 1.0


class TestIsRebalanceDay:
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

    def test_daily_first_day_not_rebalance_then_every_day(self):
        """D4-02: daily 下 T0 不可成交（不调仓、不计数），T1 起每日调仓（行为等价）。"""
        engine = self._make_engine(rebalance_freq="daily")
        trade_dates = [date(2024, 1, 2), date(2024, 1, 3), date(2024, 1, 4)]
        signals_by_date: dict[tuple[date, ...], pl.DataFrame] = {}

        assert engine._is_rebalance_day(trade_dates[0], trade_dates, signals_by_date, "daily") is False
        for d in trade_dates[1:]:
            assert engine._is_rebalance_day(d, trade_dates, signals_by_date, "daily") is True

    def test_signal_with_signals_returns_true(self):
        engine = self._make_engine(rebalance_freq="signal")
        trade_dates = [date(2024, 1, 2), date(2024, 1, 3), date(2024, 1, 4)]
        signals = pl.DataFrame(
            {
                "execution_date": [date(2024, 1, 3)],
                "ts_code": ["000001.SZ"],
                "signal_rank": [1],
            }
        )
        signals_by_date = dict(signals.partition_by("execution_date", as_dict=True))

        assert engine._is_rebalance_day(date(2024, 1, 2), trade_dates, signals_by_date, "signal") is False
        assert engine._is_rebalance_day(date(2024, 1, 3), trade_dates, signals_by_date, "signal") is True
        assert engine._is_rebalance_day(date(2024, 1, 4), trade_dates, signals_by_date, "signal") is False

    def test_signal_empty_signals_returns_false(self):
        engine = self._make_engine(rebalance_freq="signal")
        trade_dates = [date(2024, 1, 2), date(2024, 1, 3)]

        assert engine._is_rebalance_day(date(2024, 1, 2), trade_dates, {}, "signal") is False

    def test_weekly_boundary_detection(self):
        """D4-02: T0 只产信号；T1 为首个可执行建仓日；其后按周边界调仓。"""
        engine = self._make_engine(rebalance_freq="weekly")
        trade_dates = [
            date(2024, 1, 8),
            date(2024, 1, 9),
            date(2024, 1, 10),
            date(2024, 1, 11),
            date(2024, 1, 12),
            date(2024, 1, 15),
        ]
        signals_by_date: dict[tuple[date, ...], pl.DataFrame] = {}

        assert engine._is_rebalance_day(date(2024, 1, 8), trade_dates, signals_by_date, "weekly") is False
        assert engine._is_rebalance_day(date(2024, 1, 9), trade_dates, signals_by_date, "weekly") is True
        assert engine._is_rebalance_day(date(2024, 1, 10), trade_dates, signals_by_date, "weekly") is False
        assert engine._is_rebalance_day(date(2024, 1, 12), trade_dates, signals_by_date, "weekly") is False
        assert engine._is_rebalance_day(date(2024, 1, 15), trade_dates, signals_by_date, "weekly") is True

    def test_monthly_boundary_detection(self):
        """D4-02: T0 只产信号；T1 为首个可执行建仓日；其后按月份边界调仓。"""
        engine = self._make_engine(rebalance_freq="monthly")
        trade_dates = [
            date(2024, 1, 29),
            date(2024, 1, 30),
            date(2024, 1, 31),
            date(2024, 2, 1),
            date(2024, 2, 2),
        ]
        signals_by_date: dict[tuple[date, ...], pl.DataFrame] = {}

        assert engine._is_rebalance_day(date(2024, 1, 29), trade_dates, signals_by_date, "monthly") is False
        assert engine._is_rebalance_day(date(2024, 1, 30), trade_dates, signals_by_date, "monthly") is True
        assert engine._is_rebalance_day(date(2024, 1, 31), trade_dates, signals_by_date, "monthly") is False
        assert engine._is_rebalance_day(date(2024, 2, 1), trade_dates, signals_by_date, "monthly") is True
        assert engine._is_rebalance_day(date(2024, 2, 2), trade_dates, signals_by_date, "monthly") is False

    def test_weekly_first_trading_day_of_same_week_still_rebalances(self):
        """D4-02 回归：T0 与 T1 同周时，首批信号必须在 T1 执行（不得整周踏空）。"""
        engine = self._make_engine(rebalance_freq="weekly")
        trade_dates = [date(2024, 1, 8), date(2024, 1, 9)]
        signals_by_date: dict[tuple[date, ...], pl.DataFrame] = {}

        assert engine._is_rebalance_day(date(2024, 1, 8), trade_dates, signals_by_date, "weekly") is False
        assert engine._is_rebalance_day(date(2024, 1, 9), trade_dates, signals_by_date, "weekly") is True

    def test_monthly_first_trading_day_of_same_month_still_rebalances(self):
        """D4-02 回归：T0 与 T1 同月时，首批信号必须在 T1 执行（不得整月踏空）。"""
        engine = self._make_engine(rebalance_freq="monthly")
        trade_dates = [date(2024, 1, 30), date(2024, 1, 31)]
        signals_by_date: dict[tuple[date, ...], pl.DataFrame] = {}

        assert engine._is_rebalance_day(trade_dates[0], trade_dates, signals_by_date, "monthly") is False
        assert engine._is_rebalance_day(trade_dates[1], trade_dates, signals_by_date, "monthly") is True

    def test_date_not_in_trade_dates_returns_false(self):
        engine = self._make_engine(rebalance_freq="weekly")
        trade_dates = [date(2024, 1, 8), date(2024, 1, 9)]
        signals_by_date: dict[tuple[date, ...], pl.DataFrame] = {}

        assert engine._is_rebalance_day(date(2024, 1, 10), trade_dates, signals_by_date, "weekly") is False

    def test_unknown_freq_returns_true(self):
        engine = self._make_engine(rebalance_freq="unknown")
        trade_dates = [date(2024, 1, 2), date(2024, 1, 3)]
        signals_by_date: dict[tuple[date, ...], pl.DataFrame] = {}

        assert engine._is_rebalance_day(date(2024, 1, 2), trade_dates, signals_by_date, "unknown") is True


class TestRebalancePlanConsistency:
    """D12-006: 调仓日由同一调仓计划推导（日/周/月/signal），IC 退出日不再取「次交易日」。"""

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

    def test_daily_plan_covers_every_executable_trade_date(self):
        """D4-02: T0 不可成交，日频计划从 T1（首个可执行日）覆盖每个交易日。"""
        engine = self._make_engine(rebalance_freq="daily")
        trade_dates = [date(2024, 1, 2), date(2024, 1, 3), date(2024, 1, 4)]

        plan = engine._build_rebalance_plan(trade_dates, {}, "daily")

        assert plan == trade_dates[1:]
        assert engine._next_rebalance_date_in_plan(plan, trade_dates[1]) == trade_dates[2]
        assert engine._next_rebalance_date_in_plan(plan, trade_dates[-1]) is None

    def test_weekly_plan_skips_holiday_gap(self):
        """节假日不产生合成交易日：下一调仓日取日历中实际存在的交易日。"""
        engine = self._make_engine(rebalance_freq="weekly")
        trade_dates = [
            date(2024, 1, 8),
            date(2024, 1, 9),
            date(2024, 1, 10),
            date(2024, 1, 11),
            date(2024, 1, 15),
            date(2024, 1, 16),
        ]

        plan = engine._build_rebalance_plan(trade_dates, {}, "weekly")

        assert plan == [date(2024, 1, 9), date(2024, 1, 15)]
        assert engine._next_rebalance_date_in_plan(plan, date(2024, 1, 9)) == date(2024, 1, 15)

    def test_monthly_plan_across_year_boundary(self):
        """跨年月份边界取新月份首个交易日（1/1 休市 → 1/2）。"""
        engine = self._make_engine(rebalance_freq="monthly")
        trade_dates = [date(2023, 12, 28), date(2023, 12, 29), date(2024, 1, 2), date(2024, 1, 3)]

        plan = engine._build_rebalance_plan(trade_dates, {}, "monthly")

        assert plan == [date(2023, 12, 29), date(2024, 1, 2)]
        assert engine._next_rebalance_date_in_plan(plan, date(2023, 12, 29)) == date(2024, 1, 2)

    def test_weekly_last_incomplete_period_has_no_next_rebalance(self):
        """区间末尾不足一个完整周期 → 无下一调仓日（截尾，不合成区间外日期）。"""
        engine = self._make_engine(rebalance_freq="weekly")
        trade_dates = [date(2024, 1, 8), date(2024, 1, 9), date(2024, 1, 10)]

        plan = engine._build_rebalance_plan(trade_dates, {}, "weekly")

        assert plan == [date(2024, 1, 9)]
        assert engine._next_rebalance_date_in_plan(plan, date(2024, 1, 9)) is None

    def test_signal_plan_uses_only_execution_days_with_signals(self):
        engine = self._make_engine(rebalance_freq="signal")
        trade_dates = [date(2024, 1, 2), date(2024, 1, 3), date(2024, 1, 4), date(2024, 1, 5)]
        signals = pl.DataFrame(
            {
                "signal_date": [date(2024, 1, 2), date(2024, 1, 4)],
                "execution_date": [date(2024, 1, 3), date(2024, 1, 5)],
                "ts_code": ["000001.SZ", "000001.SZ"],
                "signal_rank": [1, 1],
            }
        )
        signals_by_date = dict(signals.partition_by("execution_date", as_dict=True))

        plan = engine._build_rebalance_plan(trade_dates, signals_by_date, "signal")

        assert plan == [date(2024, 1, 3), date(2024, 1, 5)]
        assert engine._next_rebalance_date_in_plan(plan, date(2024, 1, 3)) == date(2024, 1, 5)
        # 无信号 → 该频率没有调仓日，不得退化为次交易日
        assert engine._build_rebalance_plan(trade_dates, {}, "signal") == []

    def test_plan_preserves_calendar_dates_without_timezone_shift(self):
        """计划日期沿用交易日历的 date 原值，不做时区换算/偏移。"""
        engine = self._make_engine(rebalance_freq="weekly")
        trade_dates = [date(2024, 1, 8), date(2024, 1, 9), date(2024, 1, 15)]

        plan = engine._build_rebalance_plan(trade_dates, {}, "weekly")

        assert all(type(d) is date for d in plan)
        assert [d.isoformat() for d in plan] == ["2024-01-09", "2024-01-15"]

    def test_signal_freq_ic_exit_is_next_signal_execution_day(self, monkeypatch):
        """D12-006 回归：signal 频率 IC 用下一实际调仓执行价，而非次交易日。

        构造：A 信号 → B 买入，E 信号 → F 调仓。次交易日 C 与真实持有期 F 的收益
        方向相反：旧口径（B→C）forward_return=[20,0,-20]，修复后（B→F）=[-20,0,20]。
        """
        engine = self._make_engine(rebalance_freq="signal", min_ic_sample_size=3)
        signal_a, buy, skip = date(2024, 1, 2), date(2024, 1, 3), date(2024, 1, 4)
        signal_e, next_rb = date(2024, 1, 8), date(2024, 1, 9)
        trade_dates = [signal_a, buy, skip, date(2024, 1, 5), signal_e, next_rb, date(2024, 1, 10)]
        codes = ["000001.SZ", "000002.SZ", "000003.SZ"]
        signals = pl.DataFrame(
            {
                "signal_date": [signal_a] * 3 + [signal_e] * 3,
                "execution_date": [buy] * 3 + [next_rb] * 3,
                "ts_code": codes * 2,
                "signal_rank": [1, 2, 3] * 2,
            }
        )
        quotes_df = pl.DataFrame(
            {
                "ts_code": codes * 3,
                "trade_date": [buy] * 3 + [skip] * 3 + [next_rb] * 3,
                "qfq_open": [10.0] * 3 + [12.0, 10.0, 8.0] + [8.0, 10.0, 12.0],
                "qfq_close": [10.0] * 3 + [12.0, 10.0, 8.0] + [8.0, 10.0, 12.0],
            }
        )
        captured = self._capture_forward_returns(monkeypatch)

        ic_series, ic_dates, _ic_sample_sizes = engine._calc_ic_series(signals, quotes_df, trade_dates)

        # E→F 之后无后续调仓 → 截尾跳过；仅 A 一期 IC，且退出价为 F（非 C）
        assert ic_series.len() == 1
        assert ic_dates == [signal_a]
        returns = captured[0].sort("signal_rank")["forward_return"].to_list()
        assert returns == pytest.approx([-20.0, 0.0, 20.0])

    def test_signal_freq_ic_without_later_rebalance_is_truncated(self):
        """signal 频率最后一期调仓无后续执行日 → IC 截尾跳过（不取次交易日兜底）。"""
        engine = self._make_engine(rebalance_freq="signal", min_ic_sample_size=3)
        signal_a, buy = date(2024, 1, 2), date(2024, 1, 3)
        trade_dates = [signal_a, buy]
        codes = ["000001.SZ", "000002.SZ", "000003.SZ"]
        signals = pl.DataFrame(
            {
                "signal_date": [signal_a] * 3,
                "execution_date": [buy] * 3,
                "ts_code": codes,
                "signal_rank": [1, 2, 3],
            }
        )
        quotes_df = pl.DataFrame(
            {
                "ts_code": codes,
                "trade_date": [buy] * 3,
                "qfq_open": [10.0, 10.0, 10.0],
                "qfq_close": [10.0, 10.0, 10.0],
            }
        )

        ic_series, ic_dates, ic_sample_sizes = engine._calc_ic_series(signals, quotes_df, trade_dates)

        assert ic_series.len() == 0
        assert ic_dates == []
        assert ic_sample_sizes == []

    def test_signal_freq_ic_skips_suspended_stock_on_exit_day(self, monkeypatch):
        """出场日停牌（无行情）的标的从该期 IC 中剔除，其余标的按下一调仓日计算。"""
        engine = self._make_engine(rebalance_freq="signal", min_ic_sample_size=3)
        signal_a, buy = date(2024, 1, 2), date(2024, 1, 3)
        signal_e, next_rb = date(2024, 1, 8), date(2024, 1, 9)
        trade_dates = [signal_a, buy, date(2024, 1, 5), signal_e, next_rb]
        codes = ["000001.SZ", "000002.SZ", "000003.SZ", "000004.SZ"]
        signals = pl.DataFrame(
            {
                "signal_date": [signal_a] * 4 + [signal_e] * 3,
                "execution_date": [buy] * 4 + [next_rb] * 3,
                "ts_code": codes + codes[:3],
                "signal_rank": [1, 2, 3, 4] + [1, 2, 3],
            }
        )
        # 000004.SZ 在出场日停牌（next_rb 无行情）→ 该期 IC 样本降为 3 只
        quotes_df = pl.DataFrame(
            {
                "ts_code": codes + codes[:3],
                "trade_date": [buy] * 4 + [next_rb] * 3,
                "qfq_open": [10.0] * 4 + [8.0, 9.5, 11.0],
                "qfq_close": [10.0] * 4 + [8.0, 9.5, 11.0],
            }
        )
        captured = self._capture_forward_returns(monkeypatch)

        ic_series, ic_dates, ic_sample_sizes = engine._calc_ic_series(signals, quotes_df, trade_dates)

        assert ic_series.len() == 1
        assert ic_dates == [signal_a]
        assert ic_sample_sizes == [3]
        returns = captured[0].sort("signal_rank")["forward_return"].to_list()
        assert returns == pytest.approx([-20.0, -5.0, 10.0])

    @staticmethod
    def _capture_forward_returns(monkeypatch) -> list[pl.DataFrame]:
        """替换 calc_ic 以捕获每期 (signal_rank, forward_return)，避免依赖 Spearman 实现。"""
        captured: list[pl.DataFrame] = []

        def _fake_calc_ic(signal_rank, forward_return):
            captured.append(
                pl.DataFrame(
                    {
                        "signal_rank": signal_rank,
                        "forward_return": forward_return,
                    }
                )
            )
            return 1.0

        monkeypatch.setattr(BacktestMetrics, "calc_ic", staticmethod(_fake_calc_ic))
        return captured


class TestCalcICSeries:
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

    def test_empty_signals_returns_empty_series(self):
        engine = self._make_engine()
        trade_dates = [date(2024, 1, 2), date(2024, 1, 3)]
        signals = pl.DataFrame(
            {
                "signal_date": [],
                "execution_date": [],
                "ts_code": [],
                "signal_rank": [],
            }
        )
        quotes_df = pl.DataFrame()

        ic_series, ic_dates, ic_sample_sizes = engine._calc_ic_series(signals, quotes_df, trade_dates)
        assert ic_series.len() == 0

    def test_missing_execution_quotes_skips_ic(self):
        """F3-03: 无执行日行情时跳过（不产生 0.0 稀释 IC 序列）。"""
        engine = self._make_engine()
        trade_dates = [date(2024, 1, 2), date(2024, 1, 3)]
        signals = pl.DataFrame(
            {
                "signal_date": [date(2024, 1, 2)],
                "execution_date": [date(2024, 1, 3)],
                "ts_code": ["000001.SZ"],
                "signal_rank": [1],
            }
        )
        quotes_df = pl.DataFrame(
            {
                "ts_code": ["000001.SZ"],
                "trade_date": [date(2024, 1, 2)],
                "qfq_close": [10.0],
            }
        )

        ic_series, ic_dates, ic_sample_sizes = engine._calc_ic_series(signals, quotes_df, trade_dates)
        assert ic_series.len() == 0

    def test_missing_next_rebalance_quotes_skips_ic(self):
        """F3-03: 无下次调仓行情时跳过（不产生 0.0 稀释 IC 序列）。"""
        engine = self._make_engine(rebalance_freq="daily")
        trade_dates = [date(2024, 1, 2), date(2024, 1, 3)]
        signals = pl.DataFrame(
            {
                "signal_date": [date(2024, 1, 2)],
                "execution_date": [date(2024, 1, 3)],
                "ts_code": ["000001.SZ"],
                "signal_rank": [1],
            }
        )
        quotes_df = pl.DataFrame(
            {
                "ts_code": ["000001.SZ"],
                "trade_date": [date(2024, 1, 3)],
                "qfq_close": [10.0],
                "qfq_open": [9.9],
            }
        )

        ic_series, ic_dates, ic_sample_sizes = engine._calc_ic_series(signals, quotes_df, trade_dates)
        assert ic_series.len() == 0

    def test_insufficient_signal_quotes_skips_ic(self):
        """F3-03: 信号匹配后不足 3 只时跳过（不产生 0.0 稀释 IC 序列）。"""
        engine = self._make_engine(rebalance_freq="daily")
        trade_dates = [date(2024, 1, 2), date(2024, 1, 3), date(2024, 1, 4)]
        signals = pl.DataFrame(
            {
                "signal_date": [date(2024, 1, 2)],
                "execution_date": [date(2024, 1, 3)],
                "ts_code": ["000001.SZ"],
                "signal_rank": [1],
            }
        )
        quotes_df = pl.DataFrame(
            {
                "ts_code": ["000001.SZ", "000001.SZ"],
                "trade_date": [date(2024, 1, 3), date(2024, 1, 4)],
                "qfq_close": [10.0, 10.5],
                "qfq_open": [9.9, 10.4],
            }
        )

        ic_series, ic_dates, ic_sample_sizes = engine._calc_ic_series(signals, quotes_df, trade_dates)
        assert ic_series.len() == 0

    def test_valid_ic_calculation(self):
        """F3-03: 有效信号 (>=3 只股票) 产生非空 IC 序列。"""
        engine = self._make_engine(rebalance_freq="daily", min_ic_sample_size=3)
        trade_dates = [date(2024, 1, 2), date(2024, 1, 3), date(2024, 1, 4)]
        signals = pl.DataFrame(
            {
                "signal_date": [date(2024, 1, 2), date(2024, 1, 2), date(2024, 1, 2)],
                "execution_date": [date(2024, 1, 3), date(2024, 1, 3), date(2024, 1, 3)],
                "ts_code": ["000001.SZ", "000002.SZ", "000003.SZ"],
                "signal_rank": [1, 2, 3],
            }
        )
        quotes_df = pl.DataFrame(
            {
                "ts_code": [
                    "000001.SZ",
                    "000002.SZ",
                    "000003.SZ",
                    "000001.SZ",
                    "000002.SZ",
                    "000003.SZ",
                    "000001.SZ",
                    "000002.SZ",
                    "000003.SZ",
                ],
                "trade_date": [
                    date(2024, 1, 2),
                    date(2024, 1, 2),
                    date(2024, 1, 2),
                    date(2024, 1, 3),
                    date(2024, 1, 3),
                    date(2024, 1, 3),
                    date(2024, 1, 4),
                    date(2024, 1, 4),
                    date(2024, 1, 4),
                ],
                "qfq_close": [10.0, 20.0, 30.0, 10.2, 20.4, 30.6, 10.5, 20.8, 31.0],
                "qfq_open": [9.9, 19.9, 29.9, 10.1, 20.2, 30.3, 10.4, 20.6, 30.9],
            }
        )

        ic_series, ic_dates, ic_sample_sizes = engine._calc_ic_series(signals, quotes_df, trade_dates)
        # i=0: signal_date=2024-1-2 有 3 只信号 → 计算 IC; i=1: signal_date=2024-1-3 无信号 → 跳过
        assert ic_series.len() == 1
        assert not math.isnan(ic_series[0])

    def test_ic_exit_price_uses_open_for_next_open(self):
        """D1-m2: execution_price=next_open 时，IC 出场价用 qfq_open_exit（与撮合层口径一致）。

        构造：入口价（execution 日）三股同为 10；出场日 open 差随 signal_rank 单调递增
        （qfq_open_exit=[11,12,13]→fwd_ret 正相关→IC≈+1），而 qfq_close_exit=[13,12,11]
        （逆序→IC≈-1）。若修复回退（误用 qfq_close_exit），断言即失败。
        """
        codes = ["000001.SZ", "000002.SZ", "000003.SZ"]
        signals = pl.DataFrame(
            {
                "signal_date": [date(2024, 1, 2)] * 3,
                "execution_date": [date(2024, 1, 3)] * 3,
                "ts_code": codes,
                "signal_rank": [1, 2, 3],
            }
        )
        quotes_df = pl.DataFrame(
            {
                "ts_code": codes + codes,
                "trade_date": [date(2024, 1, 3)] * 3 + [date(2024, 1, 4)] * 3,
                "qfq_open": [10.0, 10.0, 10.0, 11.0, 12.0, 13.0],
                "qfq_close": [10.0, 10.0, 10.0, 13.0, 12.0, 11.0],
            }
        )
        trade_dates = [date(2024, 1, 2), date(2024, 1, 3), date(2024, 1, 4)]
        engine = self._make_engine(rebalance_freq="daily", execution_price="next_open", min_ic_sample_size=3)
        ic_series, _, _ic_sample_sizes = engine._calc_ic_series(signals, quotes_df, trade_dates)
        assert ic_series.len() == 1
        assert ic_series[0] == pytest.approx(1.0, abs=1e-6)

    def test_ic_exit_price_uses_close_for_next_close(self):
        """D1-m2: execution_price=next_close 时，IC 出场价仍用 qfq_close_exit（行为不变）。

        入口价同为 10；出场日 close 差随 signal_rank 递增（qfq_close_exit=[11,12,13]→IC≈+1），
        而 qfq_open_exit=[13,12,11]（逆序→IC≈-1）。
        """
        codes = ["000001.SZ", "000002.SZ", "000003.SZ"]
        signals = pl.DataFrame(
            {
                "signal_date": [date(2024, 1, 2)] * 3,
                "execution_date": [date(2024, 1, 3)] * 3,
                "ts_code": codes,
                "signal_rank": [1, 2, 3],
            }
        )
        quotes_df = pl.DataFrame(
            {
                "ts_code": codes + codes,
                "trade_date": [date(2024, 1, 3)] * 3 + [date(2024, 1, 4)] * 3,
                "qfq_close": [10.0, 10.0, 10.0, 11.0, 12.0, 13.0],
                "qfq_open": [10.0, 10.0, 10.0, 13.0, 12.0, 11.0],
            }
        )
        trade_dates = [date(2024, 1, 2), date(2024, 1, 3), date(2024, 1, 4)]
        engine = self._make_engine(rebalance_freq="daily", execution_price="next_close", min_ic_sample_size=3)
        ic_series, _, _ic_sample_sizes = engine._calc_ic_series(signals, quotes_df, trade_dates)
        assert ic_series.len() == 1
        assert ic_series[0] == pytest.approx(1.0, abs=1e-6)

    def test_zero_variance_rank_produces_no_ic(self) -> None:
        """D4-01: signal_rank 全等（零方差）时 Spearman=NaN，该期 IC 不得进入序列。"""
        engine = self._make_engine(rebalance_freq="daily", min_ic_sample_size=3)
        d1, d2, d3 = date(2024, 1, 2), date(2024, 1, 3), date(2024, 1, 4)
        codes = ["000001.SZ", "000002.SZ", "000003.SZ"]
        signals = pl.DataFrame(
            {
                "signal_date": [d1] * 3,
                "execution_date": [d2] * 3,
                "ts_code": codes,
                "signal_rank": [1, 1, 1],
            }
        )
        quotes_df = pl.DataFrame(
            {
                "ts_code": codes + codes,
                "trade_date": [d2] * 3 + [d3] * 3,
                "qfq_open": [10.0] * 3 + [11.0, 12.0, 13.0],
                "qfq_close": [10.0] * 3 + [11.0, 12.0, 13.0],
            }
        )

        ic_series, ic_dates, ic_sample_sizes = engine._calc_ic_series(signals, quotes_df, [d1, d2, d3])

        assert ic_series.len() == 0
        assert ic_dates == []
        assert ic_sample_sizes == []

    def test_invalid_price_rows_excluded_before_sample_threshold(self) -> None:
        """D4-01: 入场价为 0/缺失的行先剔除，n_valid 达标才计算，三列共用有效掩码。"""
        engine = self._make_engine(rebalance_freq="daily", min_ic_sample_size=3)
        d1, d2, d3 = date(2024, 1, 2), date(2024, 1, 3), date(2024, 1, 4)
        codes = ["000001.SZ", "000002.SZ", "000003.SZ", "000004.SZ", "000005.SZ"]
        signals = pl.DataFrame(
            {
                "signal_date": [d1] * 5,
                "execution_date": [d2] * 5,
                "ts_code": codes,
                "signal_rank": [1, 2, 3, 4, 5],
            }
        )
        # 000004.SZ 入场价 0、000005.SZ 入场价缺失 → 有效样本仅 3 只（总行数 5）
        quotes_df = pl.DataFrame(
            {
                "ts_code": codes + codes,
                "trade_date": [d2] * 5 + [d3] * 5,
                "qfq_open": [10.0, 10.0, 10.0, 0.0, None, 11.0, 12.0, 13.0, 10.0, 10.0],
                "qfq_close": [10.0, 10.0, 10.0, 0.0, None, 11.0, 12.0, 13.0, 10.0, 10.0],
            }
        )

        ic_series, ic_dates, ic_sample_sizes = engine._calc_ic_series(signals, quotes_df, [d1, d2, d3])

        assert ic_series.len() == 1
        assert ic_dates == [d1]
        # 样本数记录的是有效样本（3），而非 join 后总行数（5）
        assert ic_sample_sizes == [3]
        assert ic_series[0] == pytest.approx(1.0, abs=1e-6)

    def test_valid_samples_below_threshold_after_filtering_skips_ic(self) -> None:
        """D4-01: 过滤后有效样本不足 max(3, min_ic_sample_size) 时不得用总行数蒙混过关。"""
        engine = self._make_engine(rebalance_freq="daily", min_ic_sample_size=3)
        d1, d2, d3 = date(2024, 1, 2), date(2024, 1, 3), date(2024, 1, 4)
        codes = ["000001.SZ", "000002.SZ", "000003.SZ", "000004.SZ"]
        signals = pl.DataFrame(
            {
                "signal_date": [d1] * 4,
                "execution_date": [d2] * 4,
                "ts_code": codes,
                "signal_rank": [1, 2, 3, 4],
            }
        )
        # 总行数 4 >= 3，但 2 只入场价为 0/缺失 → 有效样本仅 2，低于阈值
        quotes_df = pl.DataFrame(
            {
                "ts_code": codes + codes,
                "trade_date": [d2] * 4 + [d3] * 4,
                "qfq_open": [10.0, 10.0, 0.0, None, 11.0, 12.0, 13.0, 14.0],
                "qfq_close": [10.0, 10.0, 0.0, None, 11.0, 12.0, 13.0, 14.0],
            }
        )

        ic_series, ic_dates, ic_sample_sizes = engine._calc_ic_series(signals, quotes_df, [d1, d2, d3])

        assert ic_series.len() == 0
        assert ic_dates == []
        assert ic_sample_sizes == []

    def test_untradable_rows_excluded_from_ic(self) -> None:
        """D4-01: 带 is_tradable 时入场/出场停牌行参与剔除，而非仅按价格判断。"""
        engine = self._make_engine(rebalance_freq="daily", min_ic_sample_size=3)
        d1, d2, d3 = date(2024, 1, 2), date(2024, 1, 3), date(2024, 1, 4)
        codes = ["000001.SZ", "000002.SZ", "000003.SZ", "000004.SZ"]
        signals = pl.DataFrame(
            {
                "signal_date": [d1] * 4,
                "execution_date": [d2] * 4,
                "ts_code": codes,
                "signal_rank": [1, 2, 3, 4],
            }
        )
        # 价格均有效，但 000003.SZ 入场日停牌、000004.SZ 出场日停牌 → 有效样本仅 2
        quotes_df = pl.DataFrame(
            {
                "ts_code": codes + codes,
                "trade_date": [d2] * 4 + [d3] * 4,
                "qfq_open": [10.0, 10.0, 10.0, 10.0, 11.0, 12.0, 13.0, 14.0],
                "qfq_close": [10.0, 10.0, 10.0, 10.0, 11.0, 12.0, 13.0, 14.0],
                "is_tradable": [True, True, False, True, True, True, True, False],
            }
        )

        ic_series, ic_dates, ic_sample_sizes = engine._calc_ic_series(signals, quotes_df, [d1, d2, d3])

        assert ic_series.len() == 0
        assert ic_dates == []
        assert ic_sample_sizes == []


class TestICSeriesRebalanceWindow:
    """D4-06: 周/月频 IC 只取真实调仓执行日，非调仓日的虚拟入场不得混入持有期。

    断言全部由 ``_build_rebalance_plan`` 派生（不硬编码「首周含 / 不含」等首期语义），
    与 D4-02 对首期 T0/T1 调仓计划的修正兼容。
    """

    def _make_engine(self, **kwargs):
        config = BacktestConfig(
            start_date=date(2023, 12, 1),
            end_date=date(2024, 2, 28),
            **kwargs,
        )
        engine = VectorBacktestEngine.__new__(VectorBacktestEngine)
        engine.config = config
        engine.cost_model = TransactionCostModel(TransactionCostConfig())
        return engine

    @staticmethod
    def _signals_and_quotes(trade_dates: list[date], codes: list[str]) -> tuple[pl.DataFrame, pl.DataFrame]:
        """构造「每个交易日都有信号、执行日为次交易日」的信号与全交易日行情。

        价格为交易日序号与 signal_rank 的确定性单调函数，便于反推持有窗口的起止日。
        """
        rows = [
            (trade_dates[i], trade_dates[i + 1], code, rank)
            for i in range(len(trade_dates) - 1)
            for rank, code in enumerate(codes, start=1)
        ]
        signals = pl.DataFrame(
            {
                "signal_date": [r[0] for r in rows],
                "execution_date": [r[1] for r in rows],
                "ts_code": [r[2] for r in rows],
                "signal_rank": [r[3] for r in rows],
            }
        )
        price_rows = [
            (code, trade_dates[day_idx], 10.0 + day_idx * 0.5 + rank)
            for day_idx, trade_date in enumerate(trade_dates)
            for rank, code in enumerate(codes, start=1)
        ]
        quotes_df = pl.DataFrame(
            {
                "ts_code": [r[0] for r in price_rows],
                "trade_date": [r[1] for r in price_rows],
                "qfq_open": [r[2] for r in price_rows],
                "qfq_close": [r[2] for r in price_rows],
            }
        )
        return signals, quotes_df

    @staticmethod
    def _expected_windows(
        engine: VectorBacktestEngine,
        trade_dates: list[date],
        signals: pl.DataFrame,
    ) -> tuple[list[date], list[tuple[date, date, date]]]:
        """按同一调仓计划派生应产生 IC 的 (信号日, 入场日, 退出日) 窗口。"""
        plan = engine._build_rebalance_plan(
            trade_dates,
            dict(signals.partition_by("execution_date", as_dict=True)),
            engine.config.rebalance_freq,
        )
        plan_set = set(plan)
        windows: list[tuple[date, date, date]] = []
        for i, signal_date in enumerate(trade_dates[:-1]):
            execution_date = trade_dates[i + 1]
            if execution_date not in plan_set:
                continue
            exit_date = engine._next_rebalance_date_in_plan(plan, execution_date)
            if exit_date is not None:
                windows.append((signal_date, execution_date, exit_date))
        return plan, windows

    @staticmethod
    def _expected_returns(trade_dates: list[date], exec_date: date, exit_date: date, ranks: range) -> list[float]:
        entry_idx = trade_dates.index(exec_date)
        exit_idx = trade_dates.index(exit_date)
        return [((10.0 + exit_idx * 0.5 + rank) / (10.0 + entry_idx * 0.5 + rank) - 1) * 100 for rank in ranks]

    @staticmethod
    def _normalized_dates(values: list[date]) -> list[date]:
        """统一归一化为 ``datetime.date`` 后比较。

        ``date`` 与 ``datetime`` 的 repr 前缀相同，跨解释器/依赖版本时直接比较
        会产生「看起来相等却不相等」的断言差异；显式归一化消除该环境依赖。
        """
        return [value.date() if isinstance(value, datetime) else value for value in values]

    @staticmethod
    def _capture_forward_returns(monkeypatch) -> list[pl.DataFrame]:
        """替换 calc_ic 以捕获每期 (signal_rank, forward_return)，避免依赖 Spearman 实现。"""
        captured: list[pl.DataFrame] = []

        def _fake_calc_ic(signal_rank, forward_return):
            captured.append(
                pl.DataFrame(
                    {
                        "signal_rank": signal_rank,
                        "forward_return": forward_return,
                    }
                )
            )
            return 1.0

        monkeypatch.setattr(BacktestMetrics, "calc_ic", staticmethod(_fake_calc_ic))
        return captured

    def test_weekly_ic_only_uses_plan_execution_days(self, monkeypatch) -> None:
        """周频：仅调仓执行日的样本进入 IC，持有窗口与计划一致。"""
        engine = self._make_engine(rebalance_freq="weekly", min_ic_sample_size=3)
        trade_dates = (
            [date(2024, 1, d) for d in range(8, 13)]
            + [date(2024, 1, d) for d in (15, 16, 17, 18, 19)]
            + [date(2024, 1, d) for d in (22, 23, 24, 25, 26)]
            + [date(2024, 1, d) for d in (29, 30, 31)]
        )
        codes = ["000001.SZ", "000002.SZ", "000003.SZ"]
        signals, quotes_df = self._signals_and_quotes(trade_dates, codes)
        plan, expected = self._expected_windows(engine, trade_dates, signals)
        captured = self._capture_forward_returns(monkeypatch)

        ic_series, ic_dates, ic_sample_sizes = engine._calc_ic_series(signals, quotes_df, trade_dates)

        # 每个 IC 样本的入场日必须是计划内调仓日（非调仓日虚拟入场被剔除）
        assert all(trade_dates[trade_dates.index(d) + 1] in set(plan) for d in ic_dates)
        assert ic_dates == [w[0] for w in expected]
        assert ic_sample_sizes == [len(codes)] * len(expected)
        assert len(expected) >= 1
        assert ic_series.to_list() == pytest.approx([1.0] * len(expected), abs=1e-9)

        # 每期持有窗口严格等于 execution_date → next_rebalance_date（收益反推起止日）
        for (_, exec_date, exit_date), period in zip(expected, captured, strict=True):
            expected_returns = self._expected_returns(trade_dates, exec_date, exit_date, range(1, 4))
            assert period.sort("signal_rank")["forward_return"].to_list() == pytest.approx(expected_returns)

    def test_monthly_ic_only_uses_plan_execution_days(self, monkeypatch) -> None:
        """月频：仅月初调仓执行日的样本进入 IC，跨月持有窗口与计划一致。"""
        engine = self._make_engine(rebalance_freq="monthly", min_ic_sample_size=3)
        trade_dates = (
            [date(2023, 12, 28), date(2023, 12, 29)]
            + [
                date(2024, 1, d)
                for d in (2, 3, 4, 5, 8, 9, 10, 11, 12, 15, 16, 17, 18, 19, 22, 23, 24, 25, 26, 29, 30, 31)
            ]
            + [date(2024, 2, 1), date(2024, 2, 2)]
        )
        codes = ["000001.SZ", "000002.SZ", "000003.SZ"]
        signals, quotes_df = self._signals_and_quotes(trade_dates, codes)
        plan, expected = self._expected_windows(engine, trade_dates, signals)
        captured = self._capture_forward_returns(monkeypatch)

        ic_series, ic_dates, ic_sample_sizes = engine._calc_ic_series(signals, quotes_df, trade_dates)

        assert ic_dates == [w[0] for w in expected]
        assert all(trade_dates[trade_dates.index(d) + 1] in set(plan) for d in ic_dates)
        assert ic_sample_sizes == [len(codes)] * len(expected)
        assert len(expected) >= 1
        for (_, exec_date, exit_date), period in zip(expected, captured, strict=True):
            expected_returns = self._expected_returns(trade_dates, exec_date, exit_date, range(1, 4))
            assert period.sort("signal_rank")["forward_return"].to_list() == pytest.approx(expected_returns)

    def test_daily_ic_covers_every_signal_date_with_next_rebalance(self) -> None:
        """日频：调仓计划内的每个可测量窗口都产生 IC，非计划执行日不产生样本。

        期望窗口完全由 ``_build_rebalance_plan`` 与显式构造的行情日期派生，
        不硬编码「计划覆盖全部交易日」等首期语义（D4-02 起 T0 不可成交）。
        """
        engine = self._make_engine(rebalance_freq="daily", min_ic_sample_size=3)
        trade_dates = [date(2024, 1, d) for d in (2, 3, 4, 5)]
        codes = ["000001.SZ", "000002.SZ", "000003.SZ"]
        signals, quotes_df = self._signals_and_quotes(trade_dates, codes)
        plan, expected = self._expected_windows(engine, trade_dates, signals)
        plan_set = set(plan)

        ic_series, ic_dates, ic_sample_sizes = engine._calc_ic_series(signals, quotes_df, trade_dates)

        assert plan == sorted(plan_set)
        assert len(expected) >= 1
        # 每个期望窗口的入场日都必须属于调仓计划，退出日必须是计划中的下一个调仓日
        for _, exec_date, exit_date in expected:
            assert exec_date in plan_set
            assert engine._next_rebalance_date_in_plan(plan, exec_date) == exit_date
        # IC 信号日精确等于计划派生的窗口信号日
        assert self._normalized_dates(ic_dates) == self._normalized_dates([w[0] for w in expected])
        # 双向判定：可测量窗口必有 IC，不可测量窗口（执行日非计划日或无后续调仓日）必无 IC
        for i, signal_date in enumerate(trade_dates[:-1]):
            exec_date = trade_dates[i + 1]
            measurable = exec_date in plan_set and engine._next_rebalance_date_in_plan(plan, exec_date) is not None
            assert (signal_date in ic_dates) is measurable
        assert ic_sample_sizes == [len(codes)] * len(expected)
        # 价格随 rank 递增而收益分母更大 → 收益随 rank 递减，Spearman 恒为 -1（方向性仅用于验证非 NaN）
        assert ic_series.to_list() == pytest.approx([-1.0] * len(expected), abs=1e-9)

    def test_signal_freq_ic_dates_follow_plan_after_filter(self) -> None:
        """signal 频率：计划即「有信号的执行日」，入场日过滤不改变既有行为。"""
        engine = self._make_engine(rebalance_freq="signal", min_ic_sample_size=3)
        trade_dates = [date(2024, 1, d) for d in (2, 3, 4, 5, 8, 9, 10)]
        codes = ["000001.SZ", "000002.SZ", "000003.SZ"]
        signal_dates = [date(2024, 1, 2), date(2024, 1, 8), date(2024, 1, 9)]
        rows = [
            (signal_date, trade_dates[trade_dates.index(signal_date) + 1], code, rank)
            for signal_date in signal_dates
            for rank, code in enumerate(codes, start=1)
        ]
        signals = pl.DataFrame(
            {
                "signal_date": [r[0] for r in rows],
                "execution_date": [r[1] for r in rows],
                "ts_code": [r[2] for r in rows],
                "signal_rank": [r[3] for r in rows],
            }
        )
        quotes_df = pl.DataFrame(
            {
                "ts_code": [c for _ in trade_dates for c in codes],
                "trade_date": [d for d in trade_dates for _ in codes],
                "qfq_open": [10.0 + i * 0.5 + rank for i, _ in enumerate(trade_dates) for rank in range(1, 4)],
                "qfq_close": [10.0 + i * 0.5 + rank for i, _ in enumerate(trade_dates) for rank in range(1, 4)],
            }
        )
        plan, expected = self._expected_windows(engine, trade_dates, signals)

        ic_series, ic_dates, ic_sample_sizes = engine._calc_ic_series(signals, quotes_df, trade_dates)

        assert plan == [date(2024, 1, 3), date(2024, 1, 9), date(2024, 1, 10)]
        assert ic_dates == [w[0] for w in expected]
        assert all(trade_dates[trade_dates.index(d) + 1] in set(plan) for d in ic_dates)
        assert ic_sample_sizes == [len(codes)] * len(expected)
        assert len(expected) >= 1

    def test_weekly_ic_truncates_when_no_later_rebalance(self) -> None:
        """周频：计划内末个调仓执行日无后续调仓时截尾跳过（不把区间末日当退出日）。"""
        engine = self._make_engine(rebalance_freq="weekly", min_ic_sample_size=3)
        trade_dates = [date(2024, 1, d) for d in range(8, 13)] + [date(2024, 1, 15)]
        codes = ["000001.SZ", "000002.SZ", "000003.SZ"]
        signals, quotes_df = self._signals_and_quotes(trade_dates, codes)
        plan = engine._build_rebalance_plan(
            trade_dates,
            dict(signals.partition_by("execution_date", as_dict=True)),
            "weekly",
        )

        assert plan == sorted(set(plan))
        last_exec_date = plan[-1]
        assert engine._next_rebalance_date_in_plan(plan, last_exec_date) is None
        # 仅保留「执行日 = 计划末个调仓日」的信号：它应因无后续调仓而截尾
        last_exec_idx = trade_dates.index(last_exec_date)
        assert last_exec_idx >= 1
        truncate_signal_date = trade_dates[last_exec_idx - 1]
        signals = signals.filter(pl.col("signal_date") == truncate_signal_date)
        assert not signals.is_empty()
        assert self._normalized_dates(signals["execution_date"].unique().to_list()) == self._normalized_dates(
            [last_exec_date]
        )

        ic_series, ic_dates, ic_sample_sizes = engine._calc_ic_series(signals, quotes_df, trade_dates)

        assert ic_series.len() == 0
        assert ic_dates == []
        assert ic_sample_sizes == []


class TestApplyQfq:
    def _make_engine(self):
        config = BacktestConfig(
            start_date=date(2024, 1, 1),
            end_date=date(2024, 1, 31),
        )
        engine = VectorBacktestEngine.__new__(VectorBacktestEngine)
        engine.config = config
        engine.cost_model = TransactionCostModel(TransactionCostConfig())
        return engine

    def test_no_adj_factor_creates_qfq_columns(self):
        engine = self._make_engine()
        quotes_df = pl.DataFrame(
            {
                "ts_code": ["000001.SZ", "000001.SZ"],
                "trade_date": [date(2024, 1, 2), date(2024, 1, 3)],
                "open": [10.0, 10.5],
                "high": [10.2, 10.7],
                "low": [9.9, 10.4],
                "close": [10.1, 10.6],
            }
        )

        result = engine._apply_qfq(quotes_df)

        assert "raw_open" in result.columns
        assert "raw_high" in result.columns
        assert "raw_low" in result.columns
        assert "raw_close" in result.columns
        assert "qfq_open" in result.columns
        assert "qfq_high" in result.columns
        assert "qfq_low" in result.columns
        assert "qfq_close" in result.columns

        assert result["raw_open"].to_list() == [10.0, 10.5]
        assert result["qfq_open"].to_list() == [10.0, 10.5]
        # R21：整列因子缺失 = 未知，不得静默按恒等使用
        assert "qfq_ratio" in result.columns
        assert result["qfq_ratio"].to_list() == [None, None]
        assert result["qfq_adjustment_unknown"].to_list() == [True, True]

    def test_with_adj_factor_calculates_qfq(self):
        engine = self._make_engine()
        quotes_df = pl.DataFrame(
            {
                "ts_code": ["000001.SZ", "000001.SZ", "000001.SZ"],
                "trade_date": [date(2024, 1, 2), date(2024, 1, 3), date(2024, 1, 4)],
                "open": [10.0, 10.5, 5.0],
                "high": [10.2, 10.7, 5.1],
                "low": [9.9, 10.4, 4.9],
                "close": [10.1, 10.6, 5.0],
                "adj_factor": [2.0, 2.0, 1.0],
            }
        )

        result = engine._apply_qfq(quotes_df)

        assert "qfq_ratio" in result.columns
        assert "raw_open" in result.columns
        assert "qfq_open" in result.columns

        qfq_ratio_day1 = result.filter(pl.col("trade_date") == date(2024, 1, 2)).select("qfq_ratio").item()
        assert qfq_ratio_day1 == 1.0  # 回测起点基准=2.0, ratio=2.0/2.0=1.0

        qfq_ratio_day3 = result.filter(pl.col("trade_date") == date(2024, 1, 4)).select("qfq_ratio").item()
        assert qfq_ratio_day3 == pytest.approx(0.5)  # 回测起点基准=2.0, ratio=1.0/2.0=0.5

    def test_multiple_stocks_different_adj_factors(self):
        engine = self._make_engine()
        quotes_df = pl.DataFrame(
            {
                "ts_code": ["000001.SZ", "000001.SZ", "000002.SZ", "000002.SZ"],
                "trade_date": [date(2024, 1, 2), date(2024, 1, 3), date(2024, 1, 2), date(2024, 1, 3)],
                "open": [10.0, 10.5, 20.0, 20.5],
                "high": [10.2, 10.7, 20.2, 20.7],
                "low": [9.9, 10.4, 19.9, 20.4],
                "close": [10.1, 10.6, 20.1, 20.6],
                "adj_factor": [1.0, 1.0, 2.0, 1.0],
            }
        )

        result = engine._apply_qfq(quotes_df)

        stock1_ratios = result.filter(pl.col("ts_code") == "000001.SZ").select("qfq_ratio").to_series().to_list()
        assert all(r == 1.0 for r in stock1_ratios)

        stock2_ratios = result.filter(pl.col("ts_code") == "000002.SZ").select("qfq_ratio").to_series().to_list()
        assert stock2_ratios[0] == pytest.approx(1.0)  # 回测起点基准=2.0, ratio=2.0/2.0=1.0
        assert stock2_ratios[1] == pytest.approx(0.5)  # 回测起点基准=2.0, ratio=1.0/2.0=0.5

    def test_all_null_adj_factor_is_unknown_not_identity(self):
        """UIR-X01-105 / R21：因子全空 = 未知。ratio 为 null（非恒等 1.0），并逐行打标记。"""
        engine = self._make_engine()
        quotes_df = pl.DataFrame(
            {
                "ts_code": ["000001.SZ", "000001.SZ"],
                "trade_date": [date(2024, 1, 2), date(2024, 1, 3)],
                "open": [10.0, 10.5],
                "high": [10.2, 10.7],
                "low": [9.9, 10.4],
                "close": [10.1, 10.6],
                "adj_factor": [None, None],
            }
        )

        result = engine._apply_qfq(quotes_df)

        assert result["qfq_adjustment_unknown"].to_list() == [True, True]
        # 未知不得被降低为「恒等 1.0」：ratio 显式缺失
        assert result["qfq_ratio"].to_list() == [None, None]
        # 价格列保留 raw 值（数值连续），未知语义由 ratio=null + 标记列承载
        assert result["qfq_close"].to_list() == [10.1, 10.6]
        assert result["raw_close"].to_list() == [10.1, 10.6]

    def test_zero_base_adj_factor_is_unknown(self):
        """基准因子为 0（区间首日，ref="first"）→ 除零不可解 → 未知。"""
        engine = self._make_engine()
        quotes_df = pl.DataFrame(
            {
                "ts_code": ["000001.SZ", "000001.SZ"],
                "trade_date": [date(2024, 1, 2), date(2024, 1, 3)],
                "open": [10.0, 10.5],
                "high": [10.2, 10.7],
                "low": [9.9, 10.4],
                "close": [10.1, 10.6],
                "adj_factor": [0.0, 2.0],
            }
        )

        result = engine._apply_qfq(quotes_df)

        assert result["qfq_adjustment_unknown"].to_list() == [True, True]
        assert result["qfq_ratio"].to_list() == [None, None]

    def test_valid_adj_factor_not_flagged_unknown(self):
        """合法恒等（因子有效但全组相同）不是未知。"""
        engine = self._make_engine()
        quotes_df = pl.DataFrame(
            {
                "ts_code": ["000001.SZ", "000001.SZ"],
                "trade_date": [date(2024, 1, 2), date(2024, 1, 3)],
                "open": [10.0, 10.5],
                "high": [10.2, 10.7],
                "low": [9.9, 10.4],
                "close": [10.1, 10.6],
                "adj_factor": [1.0, 1.0],
            }
        )

        result = engine._apply_qfq(quotes_df)

        assert result["qfq_adjustment_unknown"].to_list() == [False, False]
        assert result["qfq_ratio"].to_list() == pytest.approx([1.0, 1.0])

    def test_qfq_unknown_warning_reports_affected_stocks(self):
        """结果级 warning：仅在受影响的股票上产出，且归类为数据质量。"""
        engine = self._make_engine()
        quotes = engine._apply_qfq(
            pl.DataFrame(
                {
                    "ts_code": ["000001.SZ", "000001.SZ", "000002.SZ", "000002.SZ"],
                    "trade_date": [date(2024, 1, 2), date(2024, 1, 3), date(2024, 1, 2), date(2024, 1, 3)],
                    "open": [10.0, 10.5, 20.0, 20.5],
                    "high": [10.2, 10.7, 20.2, 20.7],
                    "low": [9.9, 10.4, 19.9, 20.4],
                    "close": [10.1, 10.6, 20.1, 20.6],
                    "adj_factor": [None, None, 2.0, 1.0],
                }
            )
        )

        warning = engine._qfq_unknown_warning(quotes, "2024-01-02", "2024-01-03")

        assert warning is not None
        assert warning.warning_type == "qfq_adjustment_unknown"
        assert warning.category == WarningCategory.DATA_QUALITY
        assert warning.affected_stock_count == 1
        assert "000001.SZ" in warning.error_message

    def test_qfq_unknown_warning_none_when_all_valid(self):
        engine = self._make_engine()
        quotes = engine._apply_qfq(
            pl.DataFrame(
                {
                    "ts_code": ["000001.SZ", "000001.SZ"],
                    "trade_date": [date(2024, 1, 2), date(2024, 1, 3)],
                    "open": [10.0, 10.5],
                    "high": [10.2, 10.7],
                    "low": [9.9, 10.4],
                    "close": [10.1, 10.6],
                    "adj_factor": [2.0, 1.0],
                }
            )
        )

        assert engine._qfq_unknown_warning(quotes, "2024-01-02", "2024-01-03") is None

    def test_qfq_unknown_warning_none_when_column_absent(self):
        engine = self._make_engine()
        assert engine._qfq_unknown_warning(pl.DataFrame({"ts_code": ["000001.SZ"]}), "2024-01-02", "2024-01-03") is None


class TestCalcBenchmarkReturns:
    def _make_engine(self):
        config = BacktestConfig(
            start_date=date(2024, 1, 1),
            end_date=date(2024, 1, 31),
            benchmark_code="000300.SH",
        )
        engine = VectorBacktestEngine.__new__(VectorBacktestEngine)
        engine.config = config
        engine.cost_model = TransactionCostModel(TransactionCostConfig())
        return engine

    def test_empty_benchmark_returns_nulls_with_warning(self):
        engine = self._make_engine()
        trade_dates = [date(2024, 1, 2), date(2024, 1, 3)]
        benchmark_df = pl.DataFrame()

        returns, warning = engine._calc_benchmark_returns(benchmark_df, trade_dates)

        assert returns.len() == 2
        assert returns.null_count() == 2
        assert warning is not None
        assert warning.warning_type == "benchmark_data_absent"

    def test_benchmark_with_string_dates(self):
        engine = self._make_engine()
        trade_dates = [date(2024, 1, 2), date(2024, 1, 3)]
        # 带连字符日期串：覆盖 str.replace_all("-", "") 修复
        benchmark_df = pl.DataFrame(
            {
                "trade_date": ["2024-01-02", "2024-01-03"],
                "pct_chg": [1.0, -0.5],
            }
        )

        returns, warning = engine._calc_benchmark_returns(benchmark_df, trade_dates)

        assert returns.len() == 2
        assert returns[0] == 0.01
        assert returns[1] == -0.005
        assert warning is None

    def test_benchmark_with_date_objects(self):
        engine = self._make_engine()
        trade_dates = [date(2024, 1, 2), date(2024, 1, 3)]
        benchmark_df = pl.DataFrame(
            {
                "trade_date": [date(2024, 1, 2), date(2024, 1, 3)],
                "pct_chg": [1.5, 2.0],
            }
        )

        returns, warning = engine._calc_benchmark_returns(benchmark_df, trade_dates)

        assert returns.len() == 2
        assert returns[0] == 0.015
        assert returns[1] == 0.02
        assert warning is None

    def test_missing_dates_kept_null_with_partial_warning(self):
        # D1-M1: 基准缺失日保留 null（不再填 0.0 伪装"零涨跌"），并上报 partial 告警
        engine = self._make_engine()
        trade_dates = [date(2024, 1, 2), date(2024, 1, 3), date(2024, 1, 4)]
        benchmark_df = pl.DataFrame(
            {
                "trade_date": [date(2024, 1, 2), date(2024, 1, 4)],
                "pct_chg": [1.0, 2.0],
            }
        )

        returns, warning = engine._calc_benchmark_returns(benchmark_df, trade_dates)

        assert returns.len() == 3
        assert returns[0] == 0.01
        assert returns[1] is None
        assert returns[2] == 0.02
        assert warning is not None
        assert warning.warning_type == "benchmark_data_partial"
        assert warning.affected_stock_count == 1

    def test_all_benchmark_dates_missing_returns_all_nulls(self):
        """测试所有 Benchmark 日期缺失时返回全 null 序列 + partial 告警。

        本文件含测试替身/mock/monkey-patch 模式，触发 动态属性访问（mock/stub/monkey-patch）。
        pyright 无法验证替身类与生产类型的兼容性，统一在此文件局部禁用相关告警，
        测试行为由测试用例本身验证。
        """
        engine = self._make_engine()
        trade_dates = [date(2024, 1, 2), date(2024, 1, 3), date(2024, 1, 4)]
        benchmark_df = pl.DataFrame(
            {
                "trade_date": [date(2024, 1, 10)],
                "pct_chg": [1.0],
            }
        )

        returns, warning = engine._calc_benchmark_returns(benchmark_df, trade_dates)

        assert returns.len() == 3
        assert returns.null_count() == 3
        assert warning is not None
        assert warning.warning_type == "benchmark_data_partial"
        assert warning.affected_stock_count == 3

    def test_benchmark_pct_chg_unit_conversion(self):
        """测试 Benchmark pct_chg 从百分比转换为小数。

        IndexDaily.pct_chg 字段单位是"百分比"（如 1.5 表示 1.5%），
        需要除以 100 转换为小数形式（如 0.015）。
        """
        engine = self._make_engine()
        trade_dates = [date(2024, 1, 2)]
        benchmark_df = pl.DataFrame(
            {
                "trade_date": [date(2024, 1, 2)],
                "pct_chg": [1.5],
            }
        )

        returns, warning = engine._calc_benchmark_returns(benchmark_df, trade_dates)

        assert returns[0] == 0.015
        assert warning is None

    def test_benchmark_datetime_trade_date_normalized(self):
        """005-D05-10: Datetime（无时区）基准日期须归一为 Date 后对齐，不得抛 SchemaError。"""
        engine = self._make_engine()
        trade_dates = [date(2024, 1, 2), date(2024, 1, 3)]
        benchmark_df = pl.DataFrame(
            {
                "trade_date": pl.Series(
                    [datetime(2024, 1, 2), datetime(2024, 1, 3)],
                    dtype=pl.Datetime("us"),
                ),
                "pct_chg": [1.0, -0.5],
            }
        )

        returns, warning = engine._calc_benchmark_returns(benchmark_df, trade_dates)

        assert returns.to_list() == pytest.approx([0.01, -0.005])
        assert warning is None

    def test_benchmark_timezone_aware_datetime_normalized(self):
        """005-D05-10: 带时区 Datetime 按其日历时区取日期，与 date 型交易日均可对齐。"""
        engine = self._make_engine()
        trade_dates = [date(2024, 1, 2), date(2024, 1, 3)]
        benchmark_df = pl.DataFrame(
            {
                "trade_date": pl.Series(
                    [datetime(2024, 1, 2), datetime(2024, 1, 3)],
                    dtype=pl.Datetime("us", "UTC"),
                ),
                "pct_chg": [1.0, 2.0],
            }
        )

        returns, warning = engine._calc_benchmark_returns(benchmark_df, trade_dates)

        assert returns.to_list() == pytest.approx([0.01, 0.02])
        assert warning is None

    def test_benchmark_nan_pct_chg_becomes_null_and_triggers_partial(self):
        """005-D05-10 / R21: NaN 基准涨跌不得透传为「零涨跌」，须置 null 并计入 partial 告警。"""
        engine = self._make_engine()
        trade_dates = [date(2024, 1, 2), date(2024, 1, 3), date(2024, 1, 4)]
        benchmark_df = pl.DataFrame(
            {
                "trade_date": [date(2024, 1, 2), date(2024, 1, 3), date(2024, 1, 4)],
                "pct_chg": [1.0, float("nan"), 2.0],
            }
        )

        returns, warning = engine._calc_benchmark_returns(benchmark_df, trade_dates)

        assert returns.to_list() == [pytest.approx(0.01), None, pytest.approx(0.02)]
        assert warning is not None
        assert warning.warning_type == "benchmark_data_partial"
        assert warning.affected_stock_count == 1

    def test_benchmark_infinite_pct_chg_becomes_null_and_triggers_partial(self):
        """005-D05-10 / R21: ±inf 同属非有限值，须置 null 并计入 partial 告警。"""
        engine = self._make_engine()
        trade_dates = [date(2024, 1, 2), date(2024, 1, 3)]
        benchmark_df = pl.DataFrame(
            {
                "trade_date": [date(2024, 1, 2), date(2024, 1, 3)],
                "pct_chg": [float("inf"), 1.0],
            }
        )

        returns, warning = engine._calc_benchmark_returns(benchmark_df, trade_dates)

        assert returns.to_list() == [None, pytest.approx(0.01)]
        assert warning is not None
        assert warning.warning_type == "benchmark_data_partial"
        assert warning.affected_stock_count == 1

    def test_benchmark_duplicate_trade_dates_do_not_inflate_rows(self):
        """005-D05-10: 基准重复交易日须去重，否则 join 行数膨胀破坏按位置对齐契约。"""
        engine = self._make_engine()
        trade_dates = [date(2024, 1, 2), date(2024, 1, 3)]
        benchmark_df = pl.DataFrame(
            {
                "trade_date": [date(2024, 1, 2), date(2024, 1, 2), date(2024, 1, 3)],
                "pct_chg": [1.0, 2.0, 3.0],
            }
        )

        returns, warning = engine._calc_benchmark_returns(benchmark_df, trade_dates)

        assert returns.len() == 2
        assert returns.to_list() == pytest.approx([0.02, 0.03])
        assert warning is None

    def test_benchmark_duplicate_prefers_valid_pct_chg(self):
        """005-D05-10: 同日期重复时优先保留有效涨跌，避免缺失记录覆盖有效值而伪造 partial。"""
        engine = self._make_engine()
        trade_dates = [date(2024, 1, 2)]
        benchmark_df = pl.DataFrame(
            {
                "trade_date": [date(2024, 1, 2), date(2024, 1, 2)],
                "pct_chg": [1.5, None],
            }
        )

        returns, warning = engine._calc_benchmark_returns(benchmark_df, trade_dates)

        assert returns.to_list() == pytest.approx([0.015])
        assert warning is None

    def test_benchmark_invalid_string_dates_treated_as_missing(self):
        """005-D05-10: 无法解析的日期行按缺失处理并上报 partial，不得抛异常中断回测。"""
        engine = self._make_engine()
        trade_dates = [date(2024, 1, 2), date(2024, 1, 3)]
        benchmark_df = pl.DataFrame(
            {
                "trade_date": ["20240102", "not-a-date"],
                "pct_chg": [1.0, 2.0],
            }
        )

        returns, warning = engine._calc_benchmark_returns(benchmark_df, trade_dates)

        assert returns.to_list() == [pytest.approx(0.01), None]
        assert warning is not None
        assert warning.warning_type == "benchmark_data_partial"
        assert warning.affected_stock_count == 1

    def test_benchmark_string_pct_chg_cast_to_float(self):
        """005-D05-10: pct_chg 为字符串时按数值转换（strict=False），不因 dtype 差异崩溃。"""
        engine = self._make_engine()
        trade_dates = [date(2024, 1, 2)]
        benchmark_df = pl.DataFrame(
            {
                "trade_date": [date(2024, 1, 2)],
                "pct_chg": ["1.23"],
            }
        )

        returns, warning = engine._calc_benchmark_returns(benchmark_df, trade_dates)

        assert returns.to_list() == pytest.approx([0.0123])
        assert warning is None


class TestCalcPeriodStats:
    def _make_engine(self):
        config = BacktestConfig(
            start_date=date(2024, 1, 1),
            end_date=date(2024, 2, 28),
        )
        engine = VectorBacktestEngine.__new__(VectorBacktestEngine)
        engine.config = config
        engine.cost_model = TransactionCostModel(TransactionCostConfig())
        return engine

    def test_period_stats_structure(self):
        engine = self._make_engine()
        trade_dates = [date(2024, 1, 2), date(2024, 1, 3), date(2024, 2, 1)]
        nav_curve = pl.Series([1.0, 1.01, 1.02])
        daily_returns = pl.Series([0.01, 0.01, 0.01])
        benchmark_returns = pl.Series([0.005, 0.005, 0.005])

        result = engine._calc_period_stats(nav_curve, daily_returns, benchmark_returns, trade_dates)

        assert "year_month" in result.columns
        assert "monthly_return" in result.columns
        assert "benchmark_return" in result.columns
        assert "excess_return" in result.columns
        assert "start_nav" in result.columns
        assert "end_nav" in result.columns

    def test_period_stats_monthly_aggregation(self):
        engine = self._make_engine()
        trade_dates = [
            date(2024, 1, 2),
            date(2024, 1, 3),
            date(2024, 1, 4),
            date(2024, 2, 1),
            date(2024, 2, 2),
        ]
        nav_curve = pl.Series([100.0, 105.0, 102.9, 106.0, 110.24])
        daily_returns = pl.Series([0.0, 0.05, -0.02, 0.030125, 0.04])
        benchmark_returns = pl.Series([0.0, 0.02, -0.01, 0.015, 0.01])

        result = engine._calc_period_stats(nav_curve, daily_returns, benchmark_returns, trade_dates)

        assert result.height == 2
        year_months = result["year_month"].to_list()
        assert "2024-01" in year_months
        assert "2024-02" in year_months

        jan_row = result.filter(pl.col("year_month") == "2024-01")
        jan_monthly = float(jan_row["monthly_return"][0])
        expected_jan = (1.05 * 0.98) - 1
        assert jan_monthly == pytest.approx(expected_jan, rel=1e-4)

        jan_bench = float(jan_row["benchmark_return"][0])
        expected_jan_bench = (1.02 * 0.99) - 1
        assert jan_bench == pytest.approx(expected_jan_bench, rel=1e-4)

        feb_row = result.filter(pl.col("year_month") == "2024-02")
        feb_monthly = float(feb_row["monthly_return"][0])
        expected_feb = (1.030125 * 1.04) - 1
        assert feb_monthly == pytest.approx(expected_feb, rel=1e-4)

        feb_bench = float(feb_row["benchmark_return"][0])
        expected_feb_bench = (1.015 * 1.01) - 1
        assert feb_bench == pytest.approx(expected_feb_bench, rel=1e-4)

        jan_excess = float(jan_row["excess_return"][0])
        assert jan_excess == pytest.approx(expected_jan - expected_jan_bench, rel=1e-4)

        feb_excess = float(feb_row["excess_return"][0])
        assert feb_excess == pytest.approx(expected_feb - expected_feb_bench, rel=1e-4)

    def test_period_stats_nan_defense(self):
        engine = self._make_engine()
        trade_dates = [date(2024, 1, 2), date(2024, 1, 3)]
        nav_curve = pl.Series([100.0, 105.0])
        daily_returns = pl.Series([0.05, float("nan")])
        benchmark_returns = pl.Series([0.02, float("nan")])

        result = engine._calc_period_stats(nav_curve, daily_returns, benchmark_returns, trade_dates)

        assert not result.is_empty()
        monthly_ret = float(result["monthly_return"][0])
        bench_ret = float(result["benchmark_return"][0])

        assert not math.isnan(monthly_ret), "monthly_return should not be NaN"
        assert not math.isnan(bench_ret), "benchmark_return should not be NaN"

        expected_monthly = 1.05 * 1.0 - 1
        assert monthly_ret == pytest.approx(expected_monthly, rel=1e-4)

    def test_period_stats_benchmark_all_null_yields_none(self):
        """BT-04: 基准该月完全无数据时 benchmark_return/excess_return 应为 None 而非 0.0。"""
        engine = self._make_engine()
        trade_dates = [date(2024, 1, 2), date(2024, 1, 3), date(2024, 1, 4)]
        nav_curve = pl.Series([1.0, 1.05, 1.06])
        daily_returns = pl.Series([0.05, 0.01, 0.0])
        benchmark_returns = pl.Series([None, None, None], dtype=pl.Float64)

        result = engine._calc_period_stats(nav_curve, daily_returns, benchmark_returns, trade_dates)

        assert result.height == 1
        monthly_ret = float(result["monthly_return"][0])
        expected_monthly = 1.05 * 1.01 * 1.0 - 1
        assert monthly_ret == pytest.approx(expected_monthly, rel=1e-4)

        assert result["benchmark_return"][0] is None, "基准整月无数据时应为 None，不得伪装成基准涨跌 0%"
        assert result["excess_return"][0] is None, "基准缺失时超额收益应为 None，不得等于策略自身收益"

    def test_period_stats_benchmark_partial_null_yields_none(self):
        """D4-05: 基准部分交易日缺失时，月度基准/超额不可比，须置 None（R21 不伪造）。"""
        engine = self._make_engine()
        trade_dates = [date(2024, 1, 2), date(2024, 1, 3), date(2024, 1, 4)]
        nav_curve = pl.Series([100.0, 105.0, 102.9])
        daily_returns = pl.Series([None, 0.05, -0.02], dtype=pl.Float64)
        # 策略 2 个有效收益日，基准仅 T1 一天有效（T0 为锚点不计）
        benchmark_returns = pl.Series([None, 0.03, None], dtype=pl.Float64)

        result = engine._calc_period_stats(nav_curve, daily_returns, benchmark_returns, trade_dates)

        assert result.height == 1
        assert float(result["monthly_return"][0]) == pytest.approx(1.05 * 0.98 - 1, rel=1e-6)
        assert result["benchmark_return"][0] is None, "基准仅 1/2 天有效，不得用残缺样本产出月度基准"
        assert result["excess_return"][0] is None, "两侧有效交易日不等时超额不可比，不得与全月策略收益相减"

    def test_period_stats_benchmark_full_coverage_numeric(self):
        """D4-05: 策略与基准有效交易日完全一致时，月度基准与超额照常给出数值。"""
        engine = self._make_engine()
        trade_dates = [date(2024, 1, 2), date(2024, 1, 3), date(2024, 1, 4), date(2024, 1, 5)]
        nav_curve = pl.Series([100.0, 102.0, 100.98, 104.0094])
        daily_returns = pl.Series([None, 0.02, -0.01, 0.03], dtype=pl.Float64)
        # T0 两侧均为锚点不计；T1~T3 策略与基准均有效
        benchmark_returns = pl.Series([0.05, 0.01, 0.02, -0.02])

        result = engine._calc_period_stats(nav_curve, daily_returns, benchmark_returns, trade_dates)

        expected_monthly = 1.02 * 0.99 * 1.03 - 1
        expected_benchmark = 1.01 * 1.02 * 0.98 - 1
        assert result.height == 1
        assert float(result["monthly_return"][0]) == pytest.approx(expected_monthly, rel=1e-6)
        assert result["benchmark_return"][0] is not None, "两侧覆盖一致时基准必须给出数值"
        assert float(result["benchmark_return"][0]) == pytest.approx(expected_benchmark, rel=1e-6)
        assert float(result["excess_return"][0]) == pytest.approx(expected_monthly - expected_benchmark, rel=1e-6)

    def test_period_stats_benchmark_missing_month_only_null(self):
        """D4-05: 逐月判定——1 月基准整月缺失置 None，2 月两侧齐全仍给出数值。"""
        engine = self._make_engine()
        trade_dates = [
            date(2024, 1, 2),
            date(2024, 1, 3),
            date(2024, 2, 1),
            date(2024, 2, 2),
        ]
        nav_curve = pl.Series([100.0, 101.0, 102.0, 103.02])
        daily_returns = pl.Series([None, 0.01, 0.01, 0.01], dtype=pl.Float64)
        benchmark_returns = pl.Series([0.02, None, 0.02, 0.01], dtype=pl.Float64)

        result = engine._calc_period_stats(nav_curve, daily_returns, benchmark_returns, trade_dates)

        jan = result.filter(pl.col("year_month") == "2024-01")
        feb = result.filter(pl.col("year_month") == "2024-02")
        assert float(jan["monthly_return"][0]) == pytest.approx(0.01, rel=1e-6)
        assert jan["benchmark_return"][0] is None, "1 月基准整月缺失"
        assert jan["excess_return"][0] is None
        assert float(feb["benchmark_return"][0]) == pytest.approx(1.02 * 1.01 - 1, rel=1e-6)
        assert float(feb["excess_return"][0]) == pytest.approx((1.01 * 1.01 - 1) - (1.02 * 1.01 - 1), rel=1e-6)

    def test_period_stats_strategy_missing_day_yields_none(self):
        """D4-05: 基准覆盖多于策略（策略缺日，如爆仓日 null）时同样不可比，置 None。"""
        engine = self._make_engine()
        trade_dates = [date(2024, 1, 2), date(2024, 1, 3), date(2024, 1, 4)]
        nav_curve = pl.Series([100.0, 105.0, 105.0])
        daily_returns = pl.Series([None, 0.05, None], dtype=pl.Float64)
        benchmark_returns = pl.Series([0.01, 0.02, 0.03])

        result = engine._calc_period_stats(nav_curve, daily_returns, benchmark_returns, trade_dates)

        assert result.height == 1
        assert float(result["monthly_return"][0]) == pytest.approx(0.05, rel=1e-6)
        assert result["benchmark_return"][0] is None, "基准覆盖多于策略时月度超额不可比"
        assert result["excess_return"][0] is None

    def test_period_stats_empty_returns_yields_empty_frame(self):
        """D4-05: 无交易日（策略收益为空）时不做 T0 拼接，直接返回空月度统计。"""
        engine = self._make_engine()
        empty = pl.Series([], dtype=pl.Float64)

        result = engine._calc_period_stats(empty, empty, empty, [])

        assert result.is_empty(), "无交易日不应产出任何月度行"
        assert set(result.columns) == {
            "year_month",
            "monthly_return",
            "benchmark_return",
            "excess_return",
            "start_nav",
            "end_nav",
        }, "空输入仍须保持与正常输出一致的列集"
        assert result["monthly_return"].dtype == pl.Float64

    def test_period_stats_excludes_t0_benchmark_anchor(self):
        """D4-02: T0 是净值锚点（daily_return[0] 为 null），其基准当日涨跌不得计入首月乘积。"""
        engine = self._make_engine()
        trade_dates = [date(2024, 1, 2), date(2024, 1, 3)]
        nav_curve = pl.Series([1.0, 1.10])
        daily_returns = pl.Series([None, 0.10], dtype=pl.Float64)
        benchmark_returns = pl.Series([0.05, 0.02])

        result = engine._calc_period_stats(nav_curve, daily_returns, benchmark_returns, trade_dates)

        assert result.height == 1
        assert float(result["monthly_return"][0]) == pytest.approx(0.10, rel=1e-6)
        # 首月基准只累计 T1 的 0.02，而不是 (1.05 * 1.02) - 1
        assert float(result["benchmark_return"][0]) == pytest.approx(0.02, rel=1e-6)
        assert result["benchmark_return"][0] is not None, "锚点排除不得被误判为基准缺失日"
        assert float(result["excess_return"][0]) == pytest.approx(0.10 - 0.02, rel=1e-6)


class TestGetNextRebalanceDate:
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

    def test_execution_date_not_in_trade_dates(self):
        engine = self._make_engine()
        trade_dates = [date(2024, 1, 2), date(2024, 1, 3)]

        result = engine._get_next_rebalance_date(date(2024, 1, 10), trade_dates, "daily")

        assert result is None

    def test_daily_at_end_returns_none(self):
        engine = self._make_engine()
        trade_dates = [date(2024, 1, 2), date(2024, 1, 3)]

        result = engine._get_next_rebalance_date(date(2024, 1, 3), trade_dates, "daily")

        assert result is None

    def test_signal_at_end_returns_none(self):
        engine = self._make_engine()
        trade_dates = [date(2024, 1, 2), date(2024, 1, 3)]

        result = engine._get_next_rebalance_date(date(2024, 1, 3), trade_dates, "signal")

        assert result is None

    def test_weekly_no_further_rebalance(self):
        """D4-02: 首个可执行日之后再无周度边界 → 无下一调仓日。"""
        engine = self._make_engine()
        trade_dates = [date(2024, 1, 8), date(2024, 1, 9), date(2024, 1, 10)]

        result = engine._get_next_rebalance_date(date(2024, 1, 9), trade_dates, "weekly")

        assert result is None

    def test_monthly_no_further_rebalance(self):
        """D4-02: 首个可执行日之后再无月份边界 → 无下一调仓日。"""
        engine = self._make_engine()
        trade_dates = [date(2024, 1, 29), date(2024, 1, 30), date(2024, 1, 31)]

        result = engine._get_next_rebalance_date(date(2024, 1, 30), trade_dates, "monthly")

        assert result is None


class TestGetTradeDates:
    @staticmethod
    def _make_engine() -> "VectorBacktestEngine":
        """构造未初始化的 engine（绕过 __init__），仅装配 _get_trade_dates 所需最小状态。"""
        config = BacktestConfig(
            start_date=date(2024, 1, 1),
            end_date=date(2024, 1, 31),
        )
        engine = VectorBacktestEngine.__new__(VectorBacktestEngine)
        engine.config = config
        engine.cache = MagicMock()
        engine.cache.stock_dao.get_trade_cal = AsyncMock(return_value=None)
        engine.trade_calendar = None
        return engine

    @pytest.mark.asyncio
    async def test_empty_db_falls_back_to_offline(self):
        """D4-8：DB 无日历数据时，回测层经 TradeCalendarService 离线兜底获取交易日，而非抛错。"""
        engine = self._make_engine()

        trade_dates = await engine._get_trade_dates()

        # 2024-01 在 _OFFLINE_TRUSTED_UNTIL 可信区间内，离线日历应能返回真实交易日
        assert isinstance(trade_dates, list)
        assert trade_dates
        assert trade_dates[0] >= date(2024, 1, 1)
        assert trade_dates[-1] <= date(2024, 1, 31)

    @pytest.mark.asyncio
    async def test_all_calendar_sources_empty_raises(self):
        """D4-8：DB 与离线日历均无数据（全源耗尽）时仍显式抛错，与改前语义一致。"""
        engine = self._make_engine()
        # 由 _get_trade_dates 懒构造 TradeCalendarService，patch 其离线日历为空
        with patch.object(OfflineCalendar, "get_trade_dates", return_value=[]):
            with pytest.raises(ValueError, match="No trade dates found"):
                await engine._get_trade_dates()


class TestCheckTradeDatesCoverage:
    """M-DATA-12 D2-7 消费点：日历真实覆盖不足产出 trade_dates_truncated 告警。

    端点落在周末/节假日的预期内缩进不得告警（ROUND3-05 复核：原「任一端窄于
    请求区间即告警」在 end=周六 / start=节假日时误报，经 backtest_view_model
    的 _assess_credibility 把正常回测判为 unreliable）；端点缩进或相邻间隔
    超过最长连休窗口（12 天）才判定真实缺失（R21：已知缩窄伪装成完整区间）。
    """

    @staticmethod
    def _make_engine(start: date, end: date) -> "VectorBacktestEngine":
        config = BacktestConfig(start_date=start, end_date=end)
        engine = VectorBacktestEngine.__new__(VectorBacktestEngine)
        engine.config = config
        return engine

    def test_exact_trade_day_endpoints_returns_none(self):
        """端点即交易日且完整覆盖：不告警。"""
        engine = self._make_engine(date(2024, 1, 1), date(2024, 1, 5))

        assert engine._check_trade_dates_coverage([date(2024, 1, 1), date(2024, 1, 5)]) is None

    def test_end_on_weekend_returns_none(self):
        """复核场景1：end=周六，日历完整覆盖至周五——预期内缩进，不告警。"""
        engine = self._make_engine(date(2024, 1, 2), date(2024, 1, 6))

        assert engine._check_trade_dates_coverage([date(2024, 1, 2), date(2024, 1, 5)]) is None

    def test_start_on_holiday_returns_none(self):
        """复核场景2：start=元旦（休市），首个交易日顺延——预期内缩进，不告警。"""
        engine = self._make_engine(date(2024, 1, 1), date(2024, 1, 5))

        assert engine._check_trade_dates_coverage([date(2024, 1, 2), date(2024, 1, 5)]) is None

    def test_spring_festival_shape_returns_none(self):
        """2024 春节真实形态：最后交易日 02-08 → 首个交易日 02-19（gap=11 天），
        起端缩进 7 天、末端缩进 10 天，全部在最长连休窗口内，不告警。"""
        engine = self._make_engine(date(2024, 2, 1), date(2024, 2, 29))

        assert engine._check_trade_dates_coverage([date(2024, 2, 8), date(2024, 2, 19)]) is None

    def test_indent_at_tolerance_boundary_returns_none(self):
        """起端缩进恰为容差 12 天、相邻间隔恰为 12 天：边界内（仅 > 容差才告警）。"""
        engine = self._make_engine(date(2024, 1, 1), date(2024, 1, 31))

        assert engine._check_trade_dates_coverage([date(2024, 1, 13), date(2024, 1, 25)]) is None

    def test_single_trade_date_within_tolerance_returns_none(self):
        """单交易日序列（区间内仅一日）无相邻间隔，两端缩进均在容差内。"""
        engine = self._make_engine(date(2024, 1, 1), date(2024, 1, 20))

        assert engine._check_trade_dates_coverage([date(2024, 1, 10)]) is None

    def test_start_truncated_beyond_tolerance_returns_warning(self):
        """起端缩进 19 天（远超连休窗口）：真实覆盖不足，告警并记录实际模拟区间。"""
        engine = self._make_engine(date(2024, 1, 1), date(2024, 1, 31))

        warning = engine._check_trade_dates_coverage([date(2024, 1, 20), date(2024, 1, 31)])

        assert warning is not None
        assert warning.warning_type == "trade_dates_truncated"
        assert warning.category == WarningCategory.DATA_QUALITY
        # 告警区间为实际模拟区间（日历返回首末交易日），非请求区间
        assert warning.start_date == "20240120"
        assert warning.end_date == "20240131"
        assert "2024-01-20" in warning.error_message

    def test_end_truncated_beyond_tolerance_returns_warning(self):
        """末端截断（离线可信区间截断 D2-7 典型形态，缩进 21 天）：告警。"""
        engine = self._make_engine(date(2024, 1, 1), date(2024, 1, 31))

        warning = engine._check_trade_dates_coverage([date(2024, 1, 2), date(2024, 1, 10)])

        assert warning is not None
        assert warning.warning_type == "trade_dates_truncated"
        assert warning.category == WarningCategory.DATA_QUALITY
        assert warning.start_date == "20240102"
        assert warning.end_date == "20240110"

    def test_middle_gap_returns_warning(self):
        """复核场景3 对照：中间整段缺失（相邻间隔 14/15 天 > 12 天容差），告警。"""
        engine = self._make_engine(date(2024, 1, 1), date(2024, 1, 31))

        warning = engine._check_trade_dates_coverage([date(2024, 1, 2), date(2024, 1, 16), date(2024, 1, 31)])

        assert warning is not None
        assert warning.warning_type == "trade_dates_truncated"
        assert warning.category == WarningCategory.DATA_QUALITY
        # 端点均在容差内，仅中间缺口触发
        assert "中间缺口" in warning.error_message

    def test_wider_coverage_returns_none(self):
        """日历覆盖宽于请求区间（两端越界、间隔正常）不算缩窄。"""
        engine = self._make_engine(date(2024, 1, 8), date(2024, 1, 12))

        assert engine._check_trade_dates_coverage([date(2024, 1, 5), date(2024, 1, 15)]) is None


class TestRunTradeDatesTruncatedWarning:
    """engine.run 将 trade_dates_truncated 告警并入 BacktestResult.data_warnings。"""

    async def _run(self, monkeypatch, *, trade_dates: list[date], end_date: date = date(2024, 1, 5)):
        from strategies.backtest.metrics import BacktestMetrics

        config = BacktestConfig(start_date=date(2024, 1, 1), end_date=end_date)
        engine = VectorBacktestEngine.__new__(VectorBacktestEngine)
        engine.config = config
        engine.cost_model = MagicMock()

        dp = MagicMock()
        dp.range_preload_warnings = []
        dp.get_stock_meta = AsyncMock(return_value={})
        engine.data_provider = dp
        engine.strategy_adapter = MagicMock()

        empty_signals = pl.DataFrame({"ts_code": [], "trade_date": [], "signal_rank": []})

        monkeypatch.setattr(engine, "_get_trade_dates", AsyncMock(return_value=trade_dates))
        monkeypatch.setattr(engine, "_load_benchmark", AsyncMock(return_value=(pl.DataFrame(), None)))
        monkeypatch.setattr(engine, "_generate_signals", AsyncMock(return_value=empty_signals))
        monkeypatch.setattr(engine, "_load_quotes", AsyncMock(return_value=(pl.DataFrame(), [])))
        monkeypatch.setattr(
            engine, "_simulate_trades", MagicMock(return_value=(pl.DataFrame(), pl.DataFrame(), pl.DataFrame(), [], 0))
        )
        monkeypatch.setattr(
            engine, "_calc_ic_series", MagicMock(return_value=(pl.Series([], dtype=pl.Float64), [], []))
        )
        monkeypatch.setattr(engine, "_calc_benchmark_returns", MagicMock(return_value=(pl.DataFrame(), None)))
        monkeypatch.setattr(engine, "_calc_period_stats", MagicMock(return_value={}))
        # nav/日收益长度须与 trade_dates 对齐（中间缺口用例为 3 个交易日），
        # 否则 run() 组装 nav_curve DataFrame 时列高不一致触发 ShapeError。
        monkeypatch.setattr(
            BacktestMetrics,
            "calc_nav_curve",
            MagicMock(side_effect=lambda positions, capital, tds: pl.Series([0.0] * len(tds), dtype=pl.Float64)),
        )
        monkeypatch.setattr(
            BacktestMetrics,
            "calc_daily_returns",
            MagicMock(side_effect=lambda nav: pl.Series([0.0] * nav.len(), dtype=pl.Float64)),
        )
        monkeypatch.setattr(BacktestMetrics, "calc_all_metrics", MagicMock(return_value={}))
        # 005-D05-08: 保留 mock 引用，供「total_days 透传」断言使用
        self._investment_metrics_mock = MagicMock(return_value={})
        monkeypatch.setattr(BacktestMetrics, "calc_investment_metrics", self._investment_metrics_mock)

        strategy = MagicMock()
        strategy.name = "mock_strategy"

        return await engine.run(strategy=strategy)

    @pytest.mark.asyncio
    async def test_appends_warning_when_end_truncated(self, monkeypatch):
        """末端截断（缩进 21 天，远超连休窗口）时，data_warnings 携带 trade_dates_truncated（data_quality）。"""
        result = await self._run(
            monkeypatch, trade_dates=[date(2024, 1, 2), date(2024, 1, 10)], end_date=date(2024, 1, 31)
        )

        truncated = [
            w for w in result.data_warnings if isinstance(w, DataWarning) and w.warning_type == "trade_dates_truncated"
        ]
        assert len(truncated) == 1
        assert truncated[0].category == WarningCategory.DATA_QUALITY
        assert str(truncated[0]).startswith("[trade_dates_truncated]")

    @pytest.mark.asyncio
    async def test_appends_warning_when_middle_gap(self, monkeypatch):
        """中间整段缺失（相邻间隔 > 容差）也触发告警（真实缺口对照）。"""
        result = await self._run(
            monkeypatch,
            trade_dates=[date(2024, 1, 2), date(2024, 1, 16), date(2024, 1, 31)],
            end_date=date(2024, 1, 31),
        )

        truncated = [
            w for w in result.data_warnings if isinstance(w, DataWarning) and w.warning_type == "trade_dates_truncated"
        ]
        assert len(truncated) == 1
        assert "中间缺口" in truncated[0].error_message

    @pytest.mark.asyncio
    async def test_passes_total_days_to_investment_metrics(self, monkeypatch):
        """005-D05-08: 空仓日现金拖累天数依赖区间总天数，engine 必须透传 trade_dates 长度。"""
        trade_dates = [date(2024, 1, 2), date(2024, 1, 3), date(2024, 1, 4)]
        await self._run(monkeypatch, trade_dates=trade_dates)

        assert self._investment_metrics_mock.call_args.kwargs["total_days"] == len(trade_dates)

    @pytest.mark.asyncio
    async def test_omits_warning_when_full_coverage(self, monkeypatch):
        """日历区间完整覆盖请求区间时，data_warnings 不含该通道警告。"""
        result = await self._run(monkeypatch, trade_dates=[date(2024, 1, 1), date(2024, 1, 5)])

        assert not any(str(w).startswith("[trade_dates_truncated]") for w in result.data_warnings)

    @pytest.mark.asyncio
    async def test_omits_warning_when_end_on_weekend(self, monkeypatch):
        """复核场景1 run 级防御：end=周六（DatePicker 默认 end=today 的常态），
        日历完整覆盖至周五，不得误报 unreliable。"""
        result = await self._run(
            monkeypatch, trade_dates=[date(2024, 1, 2), date(2024, 1, 5)], end_date=date(2024, 1, 6)
        )

        assert not any(str(w).startswith("[trade_dates_truncated]") for w in result.data_warnings)


class TestLoadQuotes:
    @pytest.mark.asyncio
    async def test_empty_quotes_raises(self):
        config = BacktestConfig(
            start_date=date(2024, 1, 1),
            end_date=date(2024, 1, 31),
        )
        engine = VectorBacktestEngine.__new__(VectorBacktestEngine)
        engine.config = config
        engine.cache = MagicMock()
        engine.cache.quote_dao.get_daily_quotes = AsyncMock(return_value=None)

        trade_dates = [date(2024, 1, 2), date(2024, 1, 3)]

        with pytest.raises(ValueError, match="No quotes data found"):
            await engine._load_quotes(trade_dates)

    @pytest.mark.asyncio
    async def test_empty_dataframe_raises(self):
        import pandas as pd

        config = BacktestConfig(
            start_date=date(2024, 1, 1),
            end_date=date(2024, 1, 31),
        )
        engine = VectorBacktestEngine.__new__(VectorBacktestEngine)
        engine.config = config
        engine.cache = MagicMock()
        engine.cache.quote_dao.get_daily_quotes = AsyncMock(return_value=pd.DataFrame())

        trade_dates = [date(2024, 1, 2), date(2024, 1, 3)]

        with pytest.raises(ValueError, match="No quotes data found"):
            await engine._load_quotes(trade_dates)

    @pytest.mark.asyncio
    async def test_passes_ts_code_list_for_pruning(self):
        """D4-9：传 ts_codes 时 get_daily_quotes 收到 ts_code_list，按信号标的裁剪行情。"""
        import pandas as pd

        config = BacktestConfig(
            start_date=date(2024, 1, 1),
            end_date=date(2024, 1, 31),
            benchmark_code="000300.SH",
        )
        engine = VectorBacktestEngine.__new__(VectorBacktestEngine)
        engine.config = config
        engine.cache = MagicMock()
        quotes_df = pd.DataFrame(
            {
                "ts_code": ["000001.SZ", "000002.SZ"],
                "trade_date": ["20240103", "20240103"],
                "open": [10.0, 20.0],
            }
        )
        engine.cache.quote_dao.get_daily_quotes = AsyncMock(return_value=quotes_df)
        mock_dao = engine.cache.quote_dao

        # 裁剪断言只关心 get_daily_quotes 的 ts_code_list 参数；
        # 后续 enrich/qfq 不是本测试对象，直接短路以聚焦参数透传。
        engine._enrich_suspend_status = AsyncMock(side_effect=lambda df, s, e: (df, None))
        engine._enrich_limit_status = AsyncMock(side_effect=lambda df, s, e: (df, None))
        engine._compute_avg_daily_volume = lambda df: df
        engine._apply_qfq = lambda df: df

        trade_dates = [date(2024, 1, 2), date(2024, 1, 3)]
        result, _ = await engine._load_quotes(trade_dates, ts_codes=["000001.SZ"])

        mock_dao.get_daily_quotes.assert_awaited_once_with(
            start_date="20240102",
            end_date="20240103",
            ts_code_list=["000001.SZ"],
        )
        assert not result.is_empty()

    @pytest.mark.asyncio
    async def test_ts_codes_none_passes_none_for_full_market(self):
        """D4-9：ts_codes=None（空信号兜底）时 ts_code_list=None，等价全市场旧行为。"""
        import pandas as pd

        config = BacktestConfig(
            start_date=date(2024, 1, 1),
            end_date=date(2024, 1, 31),
            benchmark_code="000300.SH",
        )
        engine = VectorBacktestEngine.__new__(VectorBacktestEngine)
        engine.config = config
        engine.cache = MagicMock()
        engine.cache.quote_dao.get_daily_quotes = AsyncMock(
            return_value=pd.DataFrame({"ts_code": [], "trade_date": []})
        )
        mock_dao = engine.cache.quote_dao

        trade_dates = [date(2024, 1, 2), date(2024, 1, 3)]
        with pytest.raises(ValueError, match="No quotes data found"):
            await engine._load_quotes(trade_dates, ts_codes=None)

        mock_dao.get_daily_quotes.assert_awaited_once_with(
            start_date="20240102",
            end_date="20240103",
            ts_code_list=None,
        )


class TestLoadBenchmark:
    @pytest.mark.asyncio
    async def test_empty_benchmark_returns_empty_df(self):
        config = BacktestConfig(
            start_date=date(2024, 1, 1),
            end_date=date(2024, 1, 31),
            benchmark_code="000300.SH",
        )
        engine = VectorBacktestEngine.__new__(VectorBacktestEngine)
        engine.config = config
        engine.cache = MagicMock()
        engine.cache.get_index_daily_range = AsyncMock(return_value=None)

        trade_dates = [date(2024, 1, 2), date(2024, 1, 3)]

        result = await engine._load_benchmark(trade_dates)

        assert result.is_empty()

    @pytest.mark.asyncio
    async def test_empty_dataframe_returns_empty_df(self):
        import pandas as pd

        config = BacktestConfig(
            start_date=date(2024, 1, 1),
            end_date=date(2024, 1, 31),
            benchmark_code="000300.SH",
        )
        engine = VectorBacktestEngine.__new__(VectorBacktestEngine)
        engine.config = config
        engine.cache = MagicMock()
        engine.cache.get_index_daily_range = AsyncMock(return_value=pd.DataFrame())

        trade_dates = [date(2024, 1, 2), date(2024, 1, 3)]

        result = await engine._load_benchmark(trade_dates)

        assert result.is_empty()


class TestComputeAvgDailyVolume:
    def _make_engine(self):
        config = BacktestConfig(
            start_date=date(2024, 1, 1),
            end_date=date(2024, 1, 31),
        )
        engine = VectorBacktestEngine.__new__(VectorBacktestEngine)
        engine.config = config
        return engine

    def test_missing_vol_column_returns_unchanged(self):
        engine = self._make_engine()
        quotes_df = pl.DataFrame({"ts_code": ["000001.SZ"], "close": [10.0]})
        result = engine._compute_avg_daily_volume(quotes_df)
        assert "avg_daily_volume" not in result.columns

    def test_converts_vol_from_lot_to_share(self):
        """BT-06：vol 单位「手」（1 手=100 股），avg_daily_volume 须换算为「股」。
        25 天恒定 vol=100（手），rolling window=20/min_samples=5，日均成交量应≈10000（股）。
        若未 ×100 则会得到 100（手），据此区分换算是否生效。
        """
        engine = self._make_engine()
        n = 25
        quotes_df = pl.DataFrame(
            {
                "ts_code": ["000001.SZ"] * n,
                "trade_date": [date(2024, 1, 1 + i) for i in range(n)],
                "vol": [100.0] * n,
            }
        )
        result = engine._compute_avg_daily_volume(quotes_df)
        avg = result["avg_daily_volume"]
        # 末值应为换算后股数（前 20 日均=10000 股），而非原始「手」数 100；
        # 若换算缺失或窗口未生效（None），此强数值断言会失败，无需单独 is not None
        assert avg.to_list()[-1] == pytest.approx(10000.0, rel=1e-9)


class TestLoadQuotesSortBeforeAvgVolume:
    """D1-m1：_load_quotes 在计算 avg_daily_volume 前按 ts_code/trade_date 排序，
    使 rolling_mean(over ts_code) 不受上游行情行序影响（行序无关）。

    此处刻意提供不含 adj_factor 的输入，使 _apply_qfq 走 early-return（内部不排序），
    专门验证 _load_quotes 顶部的显式排序即为 avg_daily_volume 正确性的唯一保证。
    """

    _DATES = ("20240102", "20240103", "20240104", "20240105", "20240108", "20240109")
    # 两只股票各六个交易日；前五日常量，第六日放量尖峰用于验证 shift(1) 排除当日
    _VOL_BY_CODE = {
        "000001.SZ": (10.0, 20.0, 30.0, 40.0, 50.0, 999.0),
        "000002.SZ": (100.0, 200.0, 300.0, 400.0, 500.0, 9999.0),
    }

    def _make_engine(self, quotes_pd):
        config = BacktestConfig(
            start_date=date(2024, 1, 1),
            end_date=date(2024, 1, 31),
        )
        engine = VectorBacktestEngine.__new__(VectorBacktestEngine)
        engine.config = config
        engine.cache = MagicMock()
        engine.cache.quote_dao.get_daily_quotes = AsyncMock(return_value=quotes_pd)
        # enrich 不是本测试对象，短路以聚焦「排序→计算 avg_daily_volume」链路
        engine._enrich_suspend_status = AsyncMock(side_effect=lambda df, s, e: (df, None))
        engine._enrich_limit_status = AsyncMock(side_effect=lambda df, s, e: (df, None))
        return engine

    def _row(self, code: str, i: int) -> dict[str, object]:
        return {
            "ts_code": code,
            "trade_date": self._DATES[i],
            "open": 10.0,
            "high": 11.0,
            "low": 9.0,
            "close": 10.0,
            "vol": self._VOL_BY_CODE[code][i],
        }

    async def _load_avg(self, quotes_pd) -> pl.DataFrame:
        engine = self._make_engine(quotes_pd)
        trade_dates = [datetime.strptime(d, "%Y%m%d").date() for d in self._DATES]
        result, _ = await engine._load_quotes(trade_dates, ts_codes=list(self._VOL_BY_CODE))
        return result

    @staticmethod
    def _avg_by_key(result: pl.DataFrame) -> dict[tuple[str, str], float | None]:
        aligned = result.sort(["ts_code", "trade_date"])
        keys = list(zip(aligned["ts_code"].to_list(), aligned["trade_date"].to_list(), strict=True))
        values = aligned["avg_daily_volume"].to_list()
        assert len(keys) == len(values)
        return {key: value for key, value in zip(keys, values, strict=True)}

    @pytest.mark.asyncio
    async def test_avg_daily_volume_row_order_invariant(self):
        """同一逻辑数据的乱序输入与有序输入，经 _load_quotes 后 avg_daily_volume 逐键一致。

        乱序是真的「每股内部日期置换」（而非仅交错股票）：over(ts_code) 已按股票分组，
        组间交错不影响窗口，只有组内行序会让 rolling_mean 串窗。若排序未在计算前执行，
        乱序输入会按置换后的相邻行算窗（第六日峰值也会被当成「前一日」进入窗口），
        逐键比较即失败。同时用有序加载的解析解校验窗口口径：shift(1) 排除当日、
        min_samples=5 使前五日为缺失、vol 手→股 ×100。
        """
        import pandas as pd

        codes = list(self._VOL_BY_CODE)
        n_dates = len(self._DATES)
        ordered_rows = [self._row(code, i) for code in codes for i in range(n_dates)]
        # 真实置换：每只股票内部六个交易日不再递增，且与另一只股票交错
        shuffled_indices = (3, 0, 5, 1, 4, 2)
        shuffled_rows = [self._row(code, i) for i in shuffled_indices for code in codes]

        ordered = self._avg_by_key(await self._load_avg(pd.DataFrame(ordered_rows)))
        shuffled = self._avg_by_key(await self._load_avg(pd.DataFrame(shuffled_rows)))

        # 解析解：每只股票仅第六日可见前五日均量（手→股 ×100）；
        # 前五日因 shift(1)+min_samples=5 均为缺失，第六日尖峰不进入均量。
        expected: dict[tuple[str, str], float | None] = {}
        for code, vols in self._VOL_BY_CODE.items():
            for trade_date in self._DATES[:5]:
                expected[(code, trade_date)] = None
            expected[(code, self._DATES[-1])] = sum(vols[:5]) / 5.0 * 100.0

        assert set(ordered) == set(expected)
        assert set(shuffled) == set(expected)
        for key, expected_value in expected.items():
            ordered_value, shuffled_value = ordered[key], shuffled[key]
            if expected_value is None:
                assert ordered_value is None
                assert shuffled_value is None
            else:
                assert ordered_value == pytest.approx(expected_value, rel=1e-9)
                assert shuffled_value == pytest.approx(expected_value, rel=1e-9)

        # 有序版 vs 乱序版逐键全量比较（不只取末行）：所有交易日结果一致
        for key in expected:
            left, right = ordered[key], shuffled[key]
            if left is None or right is None:
                assert left is None and right is None
            else:
                assert left == pytest.approx(right, rel=1e-9)


class TestLoadQuotesQfqUnknownWarning:
    """UIR-X01-105：复权因子未知须在结果级 data_warnings 中可见，而非静默按恒等复权。"""

    def _make_engine(self, quotes_pd):
        config = BacktestConfig(start_date=date(2024, 1, 1), end_date=date(2024, 1, 31))
        engine = VectorBacktestEngine.__new__(VectorBacktestEngine)
        engine.config = config
        engine.cache = MagicMock()
        engine.cache.quote_dao.get_daily_quotes = AsyncMock(return_value=quotes_pd)
        engine._enrich_suspend_status = AsyncMock(side_effect=lambda df, s, e: (df, None))
        engine._enrich_limit_status = AsyncMock(side_effect=lambda df, s, e: (df, None))
        return engine

    @pytest.mark.asyncio
    async def test_load_quotes_appends_qfq_unknown_warning(self):
        import pandas as pd

        nan = float("nan")
        quotes_pd = pd.DataFrame(
            [
                {
                    "ts_code": "000001.SZ",
                    "trade_date": "20240102",
                    "open": 10.0,
                    "high": 11.0,
                    "low": 9.0,
                    "close": 10.0,
                    "adj_factor": nan,
                },
                {
                    "ts_code": "000001.SZ",
                    "trade_date": "20240103",
                    "open": 10.5,
                    "high": 11.5,
                    "low": 9.5,
                    "close": 10.6,
                    "adj_factor": nan,
                },
            ]
        )
        engine = self._make_engine(quotes_pd)

        _result, warnings = await engine._load_quotes([date(2024, 1, 2), date(2024, 1, 3)], ts_codes=["000001.SZ"])

        assert warnings, "未知复权因子必须产出结果级 DataWarning"
        matched = [w for w in warnings if w.warning_type == "qfq_adjustment_unknown"]
        assert len(matched) == 1
        assert matched[0].category == WarningCategory.DATA_QUALITY
        assert matched[0].affected_stock_count == 1

    @pytest.mark.asyncio
    async def test_load_quotes_no_warning_when_adj_factor_valid(self):
        import pandas as pd

        quotes_pd = pd.DataFrame(
            [
                {
                    "ts_code": "000001.SZ",
                    "trade_date": "20240102",
                    "open": 10.0,
                    "high": 11.0,
                    "low": 9.0,
                    "close": 10.0,
                    "adj_factor": 2.0,
                },
                {
                    "ts_code": "000001.SZ",
                    "trade_date": "20240103",
                    "open": 5.5,
                    "high": 6.0,
                    "low": 5.0,
                    "close": 5.6,
                    "adj_factor": 1.0,
                },
            ]
        )
        engine = self._make_engine(quotes_pd)

        _result, warnings = await engine._load_quotes([date(2024, 1, 2), date(2024, 1, 3)], ts_codes=["000001.SZ"])

        assert not [w for w in warnings if w.warning_type == "qfq_adjustment_unknown"]


class TestLoadQuotesWarmup:
    """D4-04①：回测起点前 20 交易日成交量预热，避免首日均量 null 导致滑点退化为 fixed_bps。"""

    @staticmethod
    def _fake_calendar(warmup_start, calls):
        class _Fake:
            async def get_start_date_by_trade_days(self, end_date, trade_days):
                calls.append((end_date, trade_days))
                return warmup_start

        return _Fake()

    @staticmethod
    def _rows(code: str, dates, *, vol: float = 100.0, adj: float = 2.0, close: float = 10.0):
        return [
            {
                "ts_code": code,
                "trade_date": d,
                "open": close,
                "high": close,
                "low": close,
                "close": close,
                "vol": vol,
                "adj_factor": adj,
            }
            for d in dates
        ]

    def _engine(
        self,
        quotes_pd,
        calendar,
        slippage_model: Literal["fixed_bps", "volume_ratio", "sqrt_volume"] = "volume_ratio",
        slippage_bps: float = 5.0,
    ):
        # D05-06：预热只服务于成交量滑点模型，本类用例显式使用 volume_ratio 验证预热链路。
        config = BacktestConfig(
            start_date=date(2024, 1, 1),
            end_date=date(2024, 1, 31),
            slippage_model=slippage_model,
            slippage_bps=slippage_bps,
        )
        engine = VectorBacktestEngine.__new__(VectorBacktestEngine)
        engine.config = config
        engine.cache = MagicMock()
        engine.cache.quote_dao.get_daily_quotes = AsyncMock(return_value=quotes_pd)
        engine.trade_calendar = calendar
        engine._enrich_suspend_status = AsyncMock(side_effect=lambda df, s, e: (df, None))
        engine._enrich_limit_status = AsyncMock(side_effect=lambda df, s, e: (df, None))
        return engine

    @staticmethod
    def _warmup_dates(n: int = 20):
        return [date(2024, 1, 1 + i) for i in range(n)]  # 2024-01-01..2024-01-20

    @pytest.mark.asyncio
    async def test_warmup_makes_first_day_avg_non_null(self):
        """预热 20 交易日后，回测首日 avg_daily_volume 非 null（滑点不再退化为 fixed_bps）。"""
        import pandas as pd

        calls: list = []
        calendar = self._fake_calendar(date(2024, 1, 1), calls)
        warmup = self._warmup_dates(20)
        backtest = [date(2024, 1, 21), date(2024, 1, 22)]
        engine = self._engine(pd.DataFrame(self._rows("000001.SZ", warmup + backtest)), calendar)

        result, _ = await engine._load_quotes(backtest)

        # 日历以「首日前一自然日」为回溯终点、回溯 20 个交易日
        assert calls == [(date(2024, 1, 20), 20)]
        # 预热区被过滤，结果只含回测区间
        assert min(result["trade_date"].to_list()) == date(2024, 1, 21)
        first_day = result.filter(pl.col("trade_date") == date(2024, 1, 21))
        avg = first_day["avg_daily_volume"].to_list()
        assert avg and avg[0] is not None
        # 20 个预热日 vol=100 手 ×100 = 10000 股
        assert avg[0] == pytest.approx(10000.0, rel=1e-9)
        # 行情加载起点为预热起点
        kwargs = engine.cache.quote_dao.get_daily_quotes.await_args.kwargs
        assert kwargs["start_date"] == "20240101"
        assert kwargs["end_date"] == "20240122"

    @pytest.mark.asyncio
    async def test_qfq_base_is_first_backtest_day_not_warmup(self):
        """复权基准取回测首日 adj_factor（2.0），而非预热首日（4.0）——预热不得污染复权口径。"""
        import pandas as pd

        calendar = self._fake_calendar(date(2024, 1, 1), [])
        warmup = self._warmup_dates(20)
        backtest = [date(2024, 1, 21), date(2024, 1, 22)]
        rows = self._rows("000001.SZ", warmup, adj=4.0)
        rows += self._rows("000001.SZ", backtest, adj=2.0)
        engine = self._engine(pd.DataFrame(rows), calendar)

        result, _ = await engine._load_quotes(backtest)

        first = result.filter(pl.col("trade_date") == date(2024, 1, 21))
        assert first["qfq_ratio"].to_list()[0] == pytest.approx(1.0)
        assert first["qfq_close"].to_list()[0] == pytest.approx(10.0)
        assert first["raw_close"].to_list()[0] == pytest.approx(10.0)

    @pytest.mark.asyncio
    async def test_warmup_insufficient_emits_data_quality_warning(self):
        """无预热的标的回测首日均量为 null → 产出 data_quality 告警，不得静默。"""
        import pandas as pd

        calendar = self._fake_calendar(date(2024, 1, 1), [])
        warmup = self._warmup_dates(20)
        backtest = [date(2024, 1, 21), date(2024, 1, 22)]
        rows = self._rows("000001.SZ", warmup + backtest)  # 有完整预热
        rows += self._rows("688001.SH", backtest)  # 无预热，首日均量 null
        engine = self._engine(pd.DataFrame(rows), calendar)

        _, warnings = await engine._load_quotes(backtest)

        matched = [w for w in warnings if w.warning_type == "avg_daily_volume_warmup_insufficient"]
        assert len(matched) == 1
        assert matched[0].category == WarningCategory.DATA_QUALITY
        assert matched[0].affected_stock_count == 1
        assert "688001.SH" in matched[0].error_message

    @pytest.mark.asyncio
    async def test_fixed_bps_skips_warmup_io_and_warning(self):
        """D05-06：fixed_bps 不读 avg_daily_volume，不得回溯预热或对次新股误报预热不足。

        误报会经 data_quality 告警把正常回测判为 unreliable；同时无谓多加载 20 日行情。
        """
        import pandas as pd

        calls: list = []
        calendar = self._fake_calendar(date(2024, 1, 1), calls)
        backtest = [date(2024, 1, 21), date(2024, 1, 22)]
        rows = self._rows("000001.SZ", backtest) + self._rows("688001.SH", backtest)
        engine = self._engine(pd.DataFrame(rows), calendar, slippage_model="fixed_bps")

        _result, warnings = await engine._load_quotes(backtest)

        # 未触发日历回溯预热（省 IO），行情加载起点即回测起点
        assert calls == []
        kwargs = engine.cache.quote_dao.get_daily_quotes.await_args.kwargs
        assert kwargs["start_date"] == "20240121"
        # 次新股首日均量为 null 也不得产出成交量预热告警（fixed_bps 与之无关）
        assert not [w for w in warnings if w.warning_type == "avg_daily_volume_warmup_insufficient"]

    @pytest.mark.asyncio
    async def test_zero_slippage_bps_skips_warmup_without_warning(self):
        """slippage_bps=0 时成交量模型同为无滑点，预热与告警均无业务含义，不得误报。"""
        import pandas as pd

        calls: list = []
        calendar = self._fake_calendar(date(2024, 1, 1), calls)
        backtest = [date(2024, 1, 21), date(2024, 1, 22)]
        engine = self._engine(
            pd.DataFrame(self._rows("688001.SH", backtest)),
            calendar,
            slippage_model="volume_ratio",
            slippage_bps=0.0,
        )

        _, warnings = await engine._load_quotes(backtest)

        assert calls == []
        assert engine.cache.quote_dao.get_daily_quotes.await_args.kwargs["start_date"] == "20240121"
        assert not [w for w in warnings if w.warning_type == "avg_daily_volume_warmup_insufficient"]

    @pytest.mark.asyncio
    async def test_calendar_dataframe_result_is_normalized_to_scalar(self):
        """真实路径：trade_cal 返回 DataFrame 时归一为标量日期，预热生效且仍过滤回区间（D4-04 回归）。

        不复用 mock 隐藏类型：日历对象直接返回仅含 ``cal_date`` 的 DataFrame，验证
        ``_resolve_warmup_start`` 归一为标量后 ``_load_quotes`` 能正确格式化、按预热起点加载、
        并仍过滤回 ``trade_date >= trade_dates[0]``。
        """
        import pandas as pd

        calls: list = []
        calendar = self._fake_calendar(pd.DataFrame({"cal_date": [date(2024, 1, 1)]}), calls)
        warmup = self._warmup_dates(20)
        backtest = [date(2024, 1, 21), date(2024, 1, 22)]
        engine = self._engine(pd.DataFrame(self._rows("000001.SZ", warmup + backtest)), calendar)

        result, _ = await engine._load_quotes(backtest)

        kwargs = engine.cache.quote_dao.get_daily_quotes.await_args.kwargs
        assert kwargs["start_date"] == "20240101"  # 预热起点取自 DataFrame.cal_date
        assert min(result["trade_date"].to_list()) == date(2024, 1, 21)  # 仍过滤回回测区间
        first_avg = result.filter(pl.col("trade_date") == date(2024, 1, 21))["avg_daily_volume"].to_list()[0]
        assert first_avg == pytest.approx(10000.0, rel=1e-9)

    @pytest.mark.asyncio
    async def test_calendar_empty_dataframe_falls_back_to_start(self):
        """真实路径：trade_cal 返回空 DataFrame（stock_dao 无数据）时归一为 None，退回起点且不崩溃。

        复现 golden snapshot 场景：engine 回退构造的 TradeCalendarService 经 stock_dao stub
        返回空 DataFrame；修复前对其 ``strftime`` 抛 AttributeError。
        """
        import pandas as pd

        calls: list = []
        calendar = self._fake_calendar(pd.DataFrame(columns=["cal_date"]), calls)
        backtest = [date(2024, 1, 21), date(2024, 1, 22)]
        engine = self._engine(pd.DataFrame(self._rows("000001.SZ", backtest)), calendar)

        result, _ = await engine._load_quotes(backtest)

        kwargs = engine.cache.quote_dao.get_daily_quotes.await_args.kwargs
        assert kwargs["start_date"] == "20240121"  # 无有效预热 → 退回回测起点
        assert min(result["trade_date"].to_list()) == date(2024, 1, 21)


class TestWarmupHelpers:
    """D4-04① 预热辅助分支：日历结果归一化、异常回退、区间过滤与告警边界。"""

    @staticmethod
    def _engine_with_calendar(calendar) -> VectorBacktestEngine:
        engine = VectorBacktestEngine.__new__(VectorBacktestEngine)
        # D05-06：预热链路仅对成交量滑点模型生效。
        engine.config = BacktestConfig(
            start_date=date(2024, 1, 1),
            end_date=date(2024, 1, 31),
            slippage_model="volume_ratio",
        )
        engine.cache = MagicMock()
        engine.trade_calendar = calendar
        return engine

    @pytest.mark.asyncio
    async def test_load_quotes_raises_when_warmup_filter_leaves_empty(self):
        """仅预热区有行情、回测区间无行情：过滤后为空须显式报错，不得返回空结果。"""
        import pandas as pd

        class _Calendar:
            async def get_start_date_by_trade_days(self, end_date, trade_days):
                return date(2024, 1, 1)

        warmup_rows = [
            {
                "ts_code": "000001.SZ",
                "trade_date": date(2024, 1, d),
                "open": 10.0,
                "high": 10.0,
                "low": 10.0,
                "close": 10.0,
                "vol": 100.0,
                "adj_factor": 1.0,
            }
            for d in range(1, 20)
        ]
        engine = self._engine_with_calendar(_Calendar())
        engine.cache.quote_dao.get_daily_quotes = AsyncMock(return_value=pd.DataFrame(warmup_rows))

        with pytest.raises(ValueError, match="No quotes data found"):
            await engine._load_quotes([date(2024, 1, 21), date(2024, 1, 22)])

    @pytest.mark.asyncio
    async def test_resolve_warmup_start_returns_none_when_calendar_raises(self, caplog):
        """日历回溯异常：记录告警并返回 None（调用方退回回测起点），不中断回测。"""

        class _BrokenCalendar:
            async def get_start_date_by_trade_days(self, end_date, trade_days):
                raise RuntimeError("calendar backend down")

        engine = self._engine_with_calendar(_BrokenCalendar())
        caplog.set_level("WARNING")

        assert await engine._resolve_warmup_start(date(2024, 1, 21)) is None
        assert "预热起点解析失败" in caplog.text

    @pytest.mark.asyncio
    async def test_resolve_warmup_start_propagates_cancelled_error(self):
        """asyncio.CancelledError 不得被吞没（R2），须原样向调用方传播。"""

        class _CancelledCalendar:
            async def get_start_date_by_trade_days(self, end_date, trade_days):
                raise asyncio.CancelledError

        engine = self._engine_with_calendar(_CancelledCalendar())

        with pytest.raises(asyncio.CancelledError) as exc_info:
            await engine._resolve_warmup_start(date(2024, 1, 21))
        # 原样传播：异常实例与日历抛出的一致（无参数、未被包装）
        assert exc_info.value.args == ()

    @pytest.mark.parametrize(
        ("value", "expected"),
        [
            (None, None),
            (pl.DataFrame({"cal_date": [date(2024, 1, 1), date(2024, 1, 2)]}), date(2024, 1, 2)),
            (pl.DataFrame({"cal_date": []}), None),
            (pl.DataFrame({"other": [date(2024, 1, 3), date(2024, 1, 4)]}), date(2024, 1, 4)),
            (pl.Series([date(2024, 1, 2), date(2024, 1, 3)]), date(2024, 1, 3)),
            (pl.Series([], dtype=pl.Date), None),
        ],
    )
    def test_coerce_warmup_start_polars_shapes(self, value, expected):
        """polars DataFrame/Series 结果集归一为标量日期；空结果与 None 归一为 None。"""
        assert VectorBacktestEngine._coerce_warmup_start(value) == expected

    @pytest.mark.parametrize(
        ("value", "expected"),
        [
            (pd.Series([date(2024, 1, 1), date(2024, 1, 2)]), date(2024, 1, 2)),
            (pd.Series([], dtype="datetime64[ns]"), None),
            (pd.DataFrame({"cal_date": [date(2024, 1, 1)]}), date(2024, 1, 1)),
            (pd.DataFrame({"other": [date(2024, 1, 5)]}), date(2024, 1, 5)),
            (pd.DataFrame(), None),
        ],
    )
    def test_coerce_warmup_start_pandas_shapes(self, value, expected):
        """pandas DataFrame/Series 结果集归一为标量日期；空结果归一为 None。"""
        assert VectorBacktestEngine._coerce_warmup_start(value) == expected

    def test_coerce_warmup_start_datetime_scalar_returns_date(self):
        """datetime 标量截取 .date()，不保留时间分量。"""
        assert VectorBacktestEngine._coerce_warmup_start(datetime(2024, 1, 5, 15, 30)) == date(2024, 1, 5)

    def test_coerce_warmup_start_parses_other_scalars_and_returns_none_on_failure(self):
        """非 date/datetime 标量走 pandas 解析兜底；无法解析时返回 None 而非抛错。"""
        assert VectorBacktestEngine._coerce_warmup_start("2024-01-05") == date(2024, 1, 5)
        assert VectorBacktestEngine._coerce_warmup_start("not-a-date") is None

    def test_filter_quotes_without_trade_date_column_returns_input(self):
        """缺少 trade_date 列时原样返回（无区间信息可过滤）。"""
        frame = pl.DataFrame({"ts_code": ["000001.SZ"], "open": [10.0]})

        result = VectorBacktestEngine._filter_quotes_to_backtest_range(frame, "20240121")

        assert result.equals(frame)

    def test_filter_quotes_keeps_only_backtest_range_dates(self):
        """预热区行被剔除、回测区间行保留，连字符日期格式按 YYYYMMDD 归一比较。"""
        frame = pl.DataFrame(
            {
                "ts_code": ["000001.SZ", "000001.SZ", "000001.SZ"],
                "trade_date": ["20240120", "2024-01-21", "20240122"],
            }
        )

        result = VectorBacktestEngine._filter_quotes_to_backtest_range(frame, "20240121")

        assert result["trade_date"].to_list() == ["2024-01-21", "20240122"]

    def test_warmup_insufficient_warning_none_when_first_day_missing(self):
        """回测首日无行情（停牌/日历错位）时不得产出「预热不足」告警。"""
        engine = self._engine_with_calendar(None)
        frame = pl.DataFrame(
            {
                "ts_code": ["000001.SZ"],
                "trade_date": [date(2024, 1, 22)],
                "avg_daily_volume": [None],
            }
        )

        assert engine._warmup_insufficient_warning(frame, "20240121", "20240122") is None


class TestSlippageDegradedWarning:
    """D05-06：成交量滑点模型在实际成交时因均量缺失/非正退化，必须落为结果级告警。"""

    _DATES = [date(2024, 1, 22), date(2024, 1, 23)]

    @staticmethod
    def _engine(
        slippage_model: Literal["fixed_bps", "volume_ratio", "sqrt_volume"],
        slippage_bps: float = 5.0,
    ) -> VectorBacktestEngine:
        engine = VectorBacktestEngine.__new__(VectorBacktestEngine)
        engine.config = BacktestConfig(
            start_date=date(2024, 1, 1),
            end_date=date(2024, 1, 31),
            slippage_model=slippage_model,
            slippage_bps=slippage_bps,
        )
        return engine

    @staticmethod
    def _trades(*entries: tuple[str, date, str | None]) -> pl.DataFrame:
        return pl.DataFrame(
            {
                "trade_date": [e[1] for e in entries],
                "ts_code": [e[0] for e in entries],
                "action": ["buy" if e[2] is None else "sell" for e in entries],
                "exit_reason": [e[2] for e in entries],
            },
            schema={"trade_date": pl.Date, "ts_code": pl.Utf8, "action": pl.Utf8, "exit_reason": pl.Utf8},
        )

    @staticmethod
    def _quotes(rows: list[tuple[str, date, float | None]]) -> pl.DataFrame:
        return pl.DataFrame(
            {
                "ts_code": [r[0] for r in rows],
                "trade_date": [r[1] for r in rows],
                "avg_daily_volume": [r[2] for r in rows],
            },
            schema={"ts_code": pl.Utf8, "trade_date": pl.Date, "avg_daily_volume": pl.Float64},
        )

    def test_volume_ratio_flags_trade_after_listing(self):
        """首日后上市的次新股成交：首日检查覆盖不到，须在实际成交时补报（漏报修复）。"""
        engine = self._engine("volume_ratio")
        trades = self._trades(("688001.SH", date(2024, 1, 22), None))
        quotes = self._quotes([("000001.SZ", date(2024, 1, 22), 1_000_000.0), ("688001.SH", date(2024, 1, 22), None)])

        warning = engine._slippage_degraded_warning(trades, quotes, self._DATES)

        assert warning is not None
        assert warning.warning_type == "slippage_cost_degraded"
        assert warning.category == WarningCategory.DATA_QUALITY
        assert warning.affected_stock_count == 1
        assert "688001.SH" in warning.error_message
        assert "1 笔" in warning.error_message

    def test_zero_or_nan_avg_flags_degradation(self):
        """vol 缺失使均量为 0 / NaN 时同样退化为 fixed_bps，须计入受影响笔数。"""
        engine = self._engine("sqrt_volume")
        trades = self._trades(
            ("000001.SZ", date(2024, 1, 22), None),
            ("000002.SZ", date(2024, 1, 23), None),
        )
        quotes = self._quotes([("000001.SZ", date(2024, 1, 22), 0.0), ("000002.SZ", date(2024, 1, 23), float("nan"))])

        warning = engine._slippage_degraded_warning(trades, quotes, self._DATES)

        assert warning is not None
        assert warning.affected_stock_count == 2
        assert "2 笔" in warning.error_message

    def test_healthy_avg_produces_no_warning(self):
        """均量有效时不产告警（避免对正常回测误报 unreliable）。"""
        engine = self._engine("volume_ratio")
        trades = self._trades(("000001.SZ", date(2024, 1, 22), None))
        quotes = self._quotes([("000001.SZ", date(2024, 1, 22), 1_000_000.0)])

        assert engine._slippage_degraded_warning(trades, quotes, self._DATES) is None

    def test_fixed_bps_never_warns(self):
        """fixed_bps 不读均量，均量为空也不构成退化（误报修复）。"""
        engine = self._engine("fixed_bps")
        trades = self._trades(("688001.SH", date(2024, 1, 22), None))
        quotes = self._quotes([("688001.SH", date(2024, 1, 22), None)])

        assert engine._slippage_degraded_warning(trades, quotes, self._DATES) is None

    def test_zero_slippage_bps_produces_no_warning(self):
        """slippage_bps=0 时成交量模型与 fixed_bps 同为零滑点，退化不改变结果，不得误报。"""
        engine = self._engine("volume_ratio", slippage_bps=0.0)
        trades = self._trades(("688001.SH", date(2024, 1, 22), None))
        quotes = self._quotes([("688001.SH", date(2024, 1, 22), None)])

        assert engine._slippage_degraded_warning(trades, quotes, self._DATES) is None

    def test_delisted_liquidation_excluded(self):
        """退市清算按设计无成交量（avg=None 属假设），不得误报为数据质量退化。"""
        engine = self._engine("volume_ratio")
        trades = self._trades(("000001.SZ", date(2024, 1, 22), "DELISTED"))
        quotes = self._quotes([])

        assert engine._slippage_degraded_warning(trades, quotes, self._DATES) is None

    def test_missing_avg_column_marks_all_trades_degraded(self):
        """行情缺 avg_daily_volume 列时成本模型拿不到均量 → 全部成交退化。"""
        engine = self._engine("volume_ratio")
        trades = self._trades(("000001.SZ", date(2024, 1, 22), None))
        quotes = pl.DataFrame({"ts_code": ["000001.SZ"], "trade_date": [date(2024, 1, 22)]})

        warning = engine._slippage_degraded_warning(trades, quotes, self._DATES)

        assert warning is not None
        assert warning.warning_type == "slippage_cost_degraded"
        assert warning.category == WarningCategory.DATA_QUALITY
        assert warning.affected_stock_count == 1
        assert "1 笔" in warning.error_message

    @pytest.mark.asyncio
    async def test_run_merges_slippage_degraded_warning(self, monkeypatch):
        """run() 必须把成交时的滑点退化汇入 result.data_warnings（端到端接线）。"""
        config = BacktestConfig(
            start_date=date(2024, 1, 1),
            end_date=date(2024, 1, 5),
            slippage_model="volume_ratio",
        )
        engine = VectorBacktestEngine.__new__(VectorBacktestEngine)
        engine.config = config
        engine.cost_model = MagicMock()
        engine.data_provider = MagicMock()
        engine.data_provider.get_stock_meta = AsyncMock(return_value={})
        engine.strategy_adapter = MagicMock()

        trade_dates = [date(2024, 1, 2), date(2024, 1, 3)]
        empty_signals = pl.DataFrame({"ts_code": [], "trade_date": [], "signal_rank": []})
        trades = pl.DataFrame(
            {
                "trade_date": [date(2024, 1, 3)],
                "ts_code": ["688001.SH"],
                "action": ["buy"],
                "exit_reason": [None],
            },
            schema={"trade_date": pl.Date, "ts_code": pl.Utf8, "action": pl.Utf8, "exit_reason": pl.Utf8},
        )
        quotes = self._quotes([("688001.SH", date(2024, 1, 3), None)])

        monkeypatch.setattr(engine, "_get_trade_dates", AsyncMock(return_value=trade_dates))
        monkeypatch.setattr(engine, "_load_benchmark", AsyncMock(return_value=pl.DataFrame()))
        monkeypatch.setattr(engine, "_generate_signals", AsyncMock(return_value=empty_signals))
        monkeypatch.setattr(engine, "_load_quotes", AsyncMock(return_value=(quotes, [])))
        monkeypatch.setattr(
            engine,
            "_simulate_trades",
            MagicMock(return_value=(trades, pl.DataFrame(), pl.DataFrame(), [], 0)),
        )
        monkeypatch.setattr(
            engine, "_calc_ic_series", MagicMock(return_value=(pl.Series([], dtype=pl.Float64), [], []))
        )
        monkeypatch.setattr(engine, "_calc_benchmark_returns", MagicMock(return_value=(pl.DataFrame(), None)))
        monkeypatch.setattr(engine, "_calc_period_stats", MagicMock(return_value={}))
        monkeypatch.setattr(
            BacktestMetrics, "calc_nav_curve", MagicMock(return_value=pl.Series([0.0, 0.0], dtype=pl.Float64))
        )
        monkeypatch.setattr(
            BacktestMetrics, "calc_daily_returns", MagicMock(return_value=pl.Series([0.0, 0.0], dtype=pl.Float64))
        )
        monkeypatch.setattr(BacktestMetrics, "calc_all_metrics", MagicMock(return_value={}))
        monkeypatch.setattr(BacktestMetrics, "calc_investment_metrics", MagicMock(return_value={}))

        strategy = MagicMock()
        strategy.name = "mock_strategy"

        result = await engine.run(strategy=strategy)

        matched = [
            w for w in result.data_warnings if isinstance(w, DataWarning) and w.warning_type == "slippage_cost_degraded"
        ]
        assert len(matched) == 1
        assert matched[0].category == WarningCategory.DATA_QUALITY


class _PreloadTrackingProvider:
    """D05-13 测试替身：以真实属性承载 _preloaded，验证信号生成结束即释放缓存。"""

    def __init__(self, *, preload_error: Exception | None = None):
        self._preloaded: dict | None = {"screening_data": {}}
        self.preload_error = preload_error

    async def preload_range(self, _start: date, _end: date) -> None:
        if self.preload_error is not None:
            raise self.preload_error

    async def build_context(self, _signal_date: date, disable_ai: bool = False) -> dict:
        return {}

    def clear_preloaded(self) -> None:
        self._preloaded = None


class TestGenerateSignals:
    def _make_engine(self, *, fail_fast: bool = False):
        config = BacktestConfig(
            start_date=date(2024, 1, 1),
            end_date=date(2024, 1, 31),
            fail_fast=fail_fast,
        )
        engine = VectorBacktestEngine.__new__(VectorBacktestEngine)
        engine.config = config
        engine.data_provider = MagicMock()
        engine.data_provider.preload_range = AsyncMock()
        engine.strategy_adapter = MagicMock()
        return engine

    @pytest.mark.asyncio
    async def test_releases_preloaded_after_normal_return(self):
        """D05-13: 信号生成正常返回后立即释放预载缓存。"""
        engine = self._make_engine()
        provider = _PreloadTrackingProvider()
        engine.data_provider = provider
        engine.strategy_adapter.generate_signal = AsyncMock(return_value=pl.DataFrame())
        trade_dates = [date(2024, 1, 2), date(2024, 1, 3)]

        await engine._generate_signals(strategy=MagicMock(), params={}, trade_dates=trade_dates)

        assert provider._preloaded is None

    @pytest.mark.asyncio
    async def test_releases_preloaded_when_strategy_raises(self):
        """D05-13: fail_fast 策略异常中止时同样释放预载缓存。"""
        engine = self._make_engine(fail_fast=True)
        provider = _PreloadTrackingProvider()
        engine.data_provider = provider
        engine.strategy_adapter.generate_signal = AsyncMock(side_effect=RuntimeError("strategy error"))
        trade_dates = [date(2024, 1, 2), date(2024, 1, 3)]

        with pytest.raises(RuntimeError, match="strategy error"):
            await engine._generate_signals(strategy=MagicMock(), params={}, trade_dates=trade_dates)

        assert provider._preloaded is None

    @pytest.mark.asyncio
    async def test_releases_preloaded_when_cancelled(self):
        """D05-13: 取消（CancelledError 传播）路径仍释放预载缓存，且异常不被吞没（R2）。"""
        engine = self._make_engine()
        provider = _PreloadTrackingProvider()
        engine.data_provider = provider
        engine.strategy_adapter.generate_signal = AsyncMock(side_effect=asyncio.CancelledError())
        trade_dates = [date(2024, 1, 2), date(2024, 1, 3)]

        with pytest.raises(asyncio.CancelledError) as exc_info:
            await engine._generate_signals(strategy=MagicMock(), params={}, trade_dates=trade_dates)

        assert isinstance(exc_info.value, asyncio.CancelledError)
        assert provider._preloaded is None

    @pytest.mark.asyncio
    async def test_releases_preloaded_when_preload_raises(self):
        """D05-13: 预载本身失败时 finally 仍覆盖（finally 包住 preload）。"""
        engine = self._make_engine()
        provider = _PreloadTrackingProvider(preload_error=RuntimeError("db down"))
        engine.data_provider = provider
        trade_dates = [date(2024, 1, 2), date(2024, 1, 3)]

        with pytest.raises(RuntimeError, match="db down"):
            await engine._generate_signals(strategy=MagicMock(), params={}, trade_dates=trade_dates)

        assert provider._preloaded is None

    @pytest.mark.asyncio
    async def test_cancel_check_stops_generation(self):
        engine = self._make_engine()
        engine.data_provider.build_context = AsyncMock(return_value={})
        engine.strategy_adapter.generate_signal = AsyncMock(
            return_value=pl.DataFrame(
                {
                    "signal_date": [date(2024, 1, 2)],
                    "execution_date": [date(2024, 1, 3)],
                    "ts_code": ["000001.SZ"],
                    "signal_rank": [1],
                }
            )
        )

        trade_dates = [date(2024, 1, 2), date(2024, 1, 3), date(2024, 1, 4)]
        cancel_calls = [False, True]

        def cancel_check():
            return cancel_calls.pop(0)

        signals = await engine._generate_signals(
            strategy=MagicMock(),
            params={},
            trade_dates=trade_dates,
            cancel_check=cancel_check,
        )

        engine.data_provider.preload_range.assert_called_once_with(trade_dates[0], trade_dates[-1])
        assert signals.is_empty() or signals.height == 1

    @pytest.mark.asyncio
    async def test_signal_executes_on_next_trade_date(self):
        """R24: 信号在当日生成、下一交易日执行（T+1），禁止信号日即执行（前视偏差）。"""
        engine = self._make_engine()
        engine.data_provider.build_context = AsyncMock(return_value={})
        engine.strategy_adapter.generate_signal = AsyncMock(return_value=pl.DataFrame())
        trade_dates = [date(2024, 1, 2), date(2024, 1, 3)]

        await engine._generate_signals(strategy=MagicMock(), params={}, trade_dates=trade_dates)

        engine.data_provider.build_context.assert_awaited_once_with(date(2024, 1, 2), disable_ai=True)
        generate_signal_mock = engine.strategy_adapter.generate_signal
        assert generate_signal_mock.await_args is not None
        kwargs = generate_signal_mock.await_args.kwargs
        assert kwargs["signal_date"] == date(2024, 1, 2)
        assert kwargs["execution_date"] == date(2024, 1, 3)

    @pytest.mark.asyncio
    async def test_strategy_exception_with_fail_fast(self):
        config = BacktestConfig(
            start_date=date(2024, 1, 1),
            end_date=date(2024, 1, 31),
            fail_fast=True,
        )
        engine = VectorBacktestEngine.__new__(VectorBacktestEngine)
        engine.config = config
        engine.data_provider = MagicMock()
        engine.data_provider.preload_range = AsyncMock()
        engine.strategy_adapter = MagicMock()
        engine.data_provider.build_context = AsyncMock(return_value={})
        engine.strategy_adapter.generate_signal = AsyncMock(side_effect=Exception("strategy error"))

        trade_dates = [date(2024, 1, 2), date(2024, 1, 3)]

        with pytest.raises(Exception, match="strategy error"):
            await engine._generate_signals(
                strategy=MagicMock(),
                params={},
                trade_dates=trade_dates,
            )

        engine.data_provider.preload_range.assert_called_once_with(trade_dates[0], trade_dates[-1])

    @pytest.mark.asyncio
    async def test_strategy_exception_without_fail_fast(self):
        config = BacktestConfig(
            start_date=date(2024, 1, 1),
            end_date=date(2024, 1, 31),
            fail_fast=False,
        )
        engine = VectorBacktestEngine.__new__(VectorBacktestEngine)
        engine.config = config
        engine.data_provider = MagicMock()
        engine.data_provider.preload_range = AsyncMock()
        engine.strategy_adapter = MagicMock()
        engine.data_provider.build_context = AsyncMock(return_value={})
        engine.strategy_adapter.generate_signal = AsyncMock(side_effect=Exception("strategy error"))

        trade_dates = [date(2024, 1, 2), date(2024, 1, 3)]

        failed_signal_dates = []
        signals = await engine._generate_signals(
            strategy=MagicMock(),
            params={},
            trade_dates=trade_dates,
            failed_signal_dates=failed_signal_dates,
        )

        engine.data_provider.preload_range.assert_called_once_with(trade_dates[0], trade_dates[-1])
        assert signals.is_empty()
        assert len(failed_signal_dates) == 1


class TestGenerateSignalsRebalanceDates:
    """D05-09：weekly/monthly 只在调仓计划的执行日生成信号，与撮合/IC 口径一致。

    信号层逐日跑策略会让非调仓日的标的污染 target_codes（行情裁剪告警误判）并把
    非调仓日的策略失败写入 failed_signal_dates；daily/signal 频率必须保持逐日不变。
    """

    # 20 个交易日，跨 2024-01 / 2024-02：月度计划执行日为 T1（01-09，首建仓）
    # 与跨月首日 02-01；周度计划执行日为 T1 与每周首个交易日。
    TRADE_DATES = [
        date(2024, 1, 8),
        date(2024, 1, 9),
        date(2024, 1, 10),
        date(2024, 1, 11),
        date(2024, 1, 12),
        date(2024, 1, 15),
        date(2024, 1, 16),
        date(2024, 1, 17),
        date(2024, 1, 18),
        date(2024, 1, 19),
        date(2024, 1, 22),
        date(2024, 1, 23),
        date(2024, 1, 24),
        date(2024, 1, 25),
        date(2024, 1, 26),
        date(2024, 1, 29),
        date(2024, 1, 30),
        date(2024, 1, 31),
        date(2024, 2, 1),
        date(2024, 2, 2),
    ]

    @staticmethod
    def _signal_for(signal_date: date, execution_date: date) -> pl.DataFrame:
        return pl.DataFrame(
            {
                "signal_date": [signal_date],
                "execution_date": [execution_date],
                "ts_code": [f"{signal_date:%m%d}.SZ"],
                "signal_rank": [1],
            }
        )

    def _make_engine(
        self,
        *,
        rebalance_freq: Literal["daily", "weekly", "monthly", "signal"],
        side_effect,
        fail_fast: bool = False,
    ) -> VectorBacktestEngine:
        config = BacktestConfig(
            start_date=self.TRADE_DATES[0],
            end_date=self.TRADE_DATES[-1],
            rebalance_freq=rebalance_freq,
            fail_fast=fail_fast,
        )
        engine = VectorBacktestEngine.__new__(VectorBacktestEngine)
        engine.config = config
        engine.data_provider = MagicMock()
        engine.data_provider.preload_range = AsyncMock()
        engine.data_provider.build_context = AsyncMock(return_value={})
        engine.strategy_adapter = MagicMock()
        engine.strategy_adapter.generate_signal = AsyncMock(side_effect=side_effect)
        return engine

    @pytest.mark.asyncio
    async def test_monthly_only_generates_signals_before_plan_execution_days(self):
        calls: list[tuple[date, date]] = []

        def _side_effect(**kwargs):
            calls.append((kwargs["signal_date"], kwargs["execution_date"]))
            return self._signal_for(kwargs["signal_date"], kwargs["execution_date"])

        engine = self._make_engine(rebalance_freq="monthly", side_effect=_side_effect)
        progress: list[float] = []

        signals = await engine._generate_signals(
            strategy=MagicMock(),
            params={},
            trade_dates=self.TRADE_DATES,
            progress_callback=lambda p, _m: progress.append(p),
        )

        assert calls == [
            (date(2024, 1, 8), date(2024, 1, 9)),
            (date(2024, 1, 31), date(2024, 2, 1)),
        ]
        assert sorted(signals["ts_code"].to_list()) == ["0108.SZ", "0131.SZ"]
        # 进度按有效任务序号推进，不随被跳过的交易日虚增。
        assert progress and all(0.1 <= p < 0.5 for p in progress)

    @pytest.mark.asyncio
    async def test_monthly_non_rebalance_day_failure_does_not_pollute_failed_dates(self):
        expected_tasks = {
            (date(2024, 1, 8), date(2024, 1, 9)),
            (date(2024, 1, 31), date(2024, 2, 1)),
        }
        attempted: list[date] = []

        def _side_effect(**kwargs):
            attempted.append(kwargs["signal_date"])
            if (kwargs["signal_date"], kwargs["execution_date"]) not in expected_tasks:
                raise RuntimeError("non-rebalance day must not be processed")
            return self._signal_for(kwargs["signal_date"], kwargs["execution_date"])

        # fail_fast=True：非调仓日若被误执行并抛错，这里会直接中止测试。
        engine = self._make_engine(rebalance_freq="monthly", side_effect=_side_effect, fail_fast=True)
        failed_signal_dates: list[dict] = []

        signals = await engine._generate_signals(
            strategy=MagicMock(),
            params={},
            trade_dates=self.TRADE_DATES,
            failed_signal_dates=failed_signal_dates,
        )

        assert attempted == [date(2024, 1, 8), date(2024, 1, 31)]
        assert failed_signal_dates == []
        assert signals.height == 2

    @pytest.mark.asyncio
    async def test_weekly_signal_dates_follow_rebalance_plan(self):
        engine = self._make_engine(
            rebalance_freq="weekly",
            side_effect=lambda **kwargs: self._signal_for(kwargs["signal_date"], kwargs["execution_date"]),
        )
        plan = set(engine._build_rebalance_plan(self.TRADE_DATES, None, "weekly"))
        expected = [
            (self.TRADE_DATES[i], self.TRADE_DATES[i + 1])
            for i in range(len(self.TRADE_DATES) - 1)
            if self.TRADE_DATES[i + 1] in plan
        ]

        await engine._generate_signals(strategy=MagicMock(), params={}, trade_dates=self.TRADE_DATES)

        calls = [
            (c.kwargs["signal_date"], c.kwargs["execution_date"])
            for c in engine.strategy_adapter.generate_signal.await_args_list
        ]
        assert calls == expected
        assert len(calls) < len(self.TRADE_DATES) - 1

    @pytest.mark.asyncio
    @pytest.mark.parametrize("rebalance_freq", ["daily", "signal"])
    async def test_daily_and_signal_frequencies_still_scan_every_signal_date(
        self, rebalance_freq: Literal["daily", "signal"]
    ):
        """daily/signal 的调仓日无法静态预判（signal 依赖实际信号），必须保持逐日生成。"""
        engine = self._make_engine(
            rebalance_freq=rebalance_freq,
            side_effect=lambda **kwargs: self._signal_for(kwargs["signal_date"], kwargs["execution_date"]),
        )

        await engine._generate_signals(strategy=MagicMock(), params={}, trade_dates=self.TRADE_DATES)

        calls = [c.kwargs["signal_date"] for c in engine.strategy_adapter.generate_signal.await_args_list]
        assert calls == self.TRADE_DATES[:-1]

    @pytest.mark.asyncio
    async def test_run_target_codes_exclude_non_rebalance_day_stocks(self, monkeypatch):
        """月度调仓下行情裁剪只取调仓信号的标的，不拉入非调仓日标的。"""
        engine = self._make_engine(
            rebalance_freq="monthly",
            side_effect=lambda **kwargs: self._signal_for(kwargs["signal_date"], kwargs["execution_date"]),
        )
        engine.cost_model = MagicMock()
        engine.data_provider.validate_history_capabilities = MagicMock()
        engine.data_provider.range_preload_warnings = []
        engine.data_provider.get_stock_meta = AsyncMock(return_value={})
        engine.data_provider.delisting_flag_seen = False
        engine.data_provider.st_name_fallback_seen = False

        load_quotes = AsyncMock(return_value=(pl.DataFrame(), []))
        monkeypatch.setattr(engine, "_get_trade_dates", AsyncMock(return_value=self.TRADE_DATES))
        monkeypatch.setattr(engine, "_load_benchmark", AsyncMock(return_value=pl.DataFrame()))
        monkeypatch.setattr(engine, "_load_quotes", load_quotes)
        monkeypatch.setattr(
            engine, "_simulate_trades", MagicMock(return_value=(pl.DataFrame(), pl.DataFrame(), pl.DataFrame(), [], 0))
        )
        monkeypatch.setattr(
            engine, "_calc_ic_series", MagicMock(return_value=(pl.Series([], dtype=pl.Float64), [], []))
        )
        monkeypatch.setattr(
            engine, "_calc_benchmark_returns", MagicMock(return_value=(pl.Series([], dtype=pl.Float64), None))
        )
        monkeypatch.setattr(engine, "_calc_period_stats", MagicMock(return_value={}))
        monkeypatch.setattr(
            BacktestMetrics,
            "calc_nav_curve",
            MagicMock(return_value=pl.Series([0.0] * len(self.TRADE_DATES), dtype=pl.Float64)),
        )
        monkeypatch.setattr(
            BacktestMetrics, "calc_daily_returns", MagicMock(return_value=pl.Series([0.0, 0.0], dtype=pl.Float64))
        )
        monkeypatch.setattr(BacktestMetrics, "calc_all_metrics", MagicMock(return_value={}))
        monkeypatch.setattr(BacktestMetrics, "calc_investment_metrics", MagicMock(return_value={}))

        strategy = MagicMock()
        strategy.name = "mock_strategy"

        await engine.run(strategy=strategy)

        assert len(load_quotes.await_args_list) == 1
        target_codes = load_quotes.await_args_list[0].args[1]
        assert set(target_codes) == {"0108.SZ", "0131.SZ"}


class TestSimulateTrades:
    def _make_engine(self):
        config = BacktestConfig(
            start_date=date(2024, 1, 1),
            end_date=date(2024, 1, 31),
        )
        engine = VectorBacktestEngine.__new__(VectorBacktestEngine)
        engine.config = config
        engine.cost_model = TransactionCostModel(TransactionCostConfig())
        return engine

    def test_empty_signals_returns_empty_results(self):
        engine = self._make_engine()
        signals = pl.DataFrame(
            {
                "execution_date": [],
                "ts_code": [],
                "signal_rank": [],
            }
        )
        quotes_df = pl.DataFrame()
        trade_dates = [date(2024, 1, 2), date(2024, 1, 3)]

        trades, positions, skipped, warnings, _ = engine._simulate_trades(signals, quotes_df, trade_dates)

        assert trades.is_empty()
        assert positions.is_empty()
        assert skipped.is_empty()
        assert warnings == []


class TestRunMethod:
    @pytest.mark.asyncio
    async def test_invalid_config_raises(self):
        config = BacktestConfig(
            start_date=date(2024, 1, 31),
            end_date=date(2024, 1, 1),
        )
        engine = VectorBacktestEngine.__new__(VectorBacktestEngine)
        engine.config = config

        with pytest.raises(ValueError, match="Invalid backtest config"):
            await engine.run(strategy=MagicMock())


class TestRunMergesRangePreloadWarnings:
    """D3-M4: engine.run 将区间预载降级警告并入 BacktestResult.data_warnings。"""

    @pytest.mark.asyncio
    async def test_run_includes_range_preload_warnings(self, monkeypatch):
        """区间预载走了慢路径（range_preload_warnings 非空）时，result 应携带该警告，让降级在 UI 可见。"""
        from strategies.backtest.metrics import BacktestMetrics

        config = BacktestConfig(start_date=date(2024, 1, 1), end_date=date(2024, 1, 5))
        engine = VectorBacktestEngine.__new__(VectorBacktestEngine)
        engine.config = config
        engine.cost_model = MagicMock()

        dp = MagicMock()
        dp.range_preload_warnings = [
            "preload_range_too_wide: preload_max_days=366, requested=370 days. Fallback to daily query."
        ]
        dp.get_stock_meta = AsyncMock(return_value={})
        engine.data_provider = dp
        engine.strategy_adapter = MagicMock()

        trade_dates = [date(2024, 1, 2), date(2024, 1, 3)]
        empty_signals = pl.DataFrame({"ts_code": [], "trade_date": [], "signal_rank": []})

        # 短路内部依赖，仅验证 all_warnings 汇入逻辑
        monkeypatch.setattr(engine, "_get_trade_dates", AsyncMock(return_value=trade_dates))
        monkeypatch.setattr(engine, "_load_benchmark", AsyncMock(return_value=(pl.DataFrame(), None)))
        monkeypatch.setattr(engine, "_generate_signals", AsyncMock(return_value=empty_signals))
        monkeypatch.setattr(engine, "_load_quotes", AsyncMock(return_value=(pl.DataFrame(), [])))
        monkeypatch.setattr(
            engine, "_simulate_trades", MagicMock(return_value=(pl.DataFrame(), pl.DataFrame(), pl.DataFrame(), [], 0))
        )
        monkeypatch.setattr(
            engine, "_calc_ic_series", MagicMock(return_value=(pl.Series([], dtype=pl.Float64), [], []))
        )
        monkeypatch.setattr(engine, "_calc_benchmark_returns", MagicMock(return_value=(pl.DataFrame(), None)))
        monkeypatch.setattr(engine, "_calc_period_stats", MagicMock(return_value={}))
        # stub 静态指标计算，避免依赖真实财务逻辑
        monkeypatch.setattr(
            BacktestMetrics, "calc_nav_curve", MagicMock(return_value=pl.Series([0.0, 0.0], dtype=pl.Float64))
        )
        monkeypatch.setattr(
            BacktestMetrics, "calc_daily_returns", MagicMock(return_value=pl.Series([0.0, 0.0], dtype=pl.Float64))
        )
        monkeypatch.setattr(BacktestMetrics, "calc_all_metrics", MagicMock(return_value={}))
        monkeypatch.setattr(BacktestMetrics, "calc_investment_metrics", MagicMock(return_value={}))

        strategy = MagicMock()
        strategy.name = "mock_strategy"

        result = await engine.run(strategy=strategy)

        assert any(str(w).startswith("[preload_range_too_wide]") for w in result.data_warnings)

    @pytest.mark.asyncio
    async def test_run_omits_when_no_range_preload_warnings(self, monkeypatch):
        """无区间预载降级时 data_warnings 不含该通道警告。"""
        from strategies.backtest.metrics import BacktestMetrics

        config = BacktestConfig(start_date=date(2024, 1, 1), end_date=date(2024, 1, 5))
        engine = VectorBacktestEngine.__new__(VectorBacktestEngine)
        engine.config = config
        engine.cost_model = MagicMock()

        dp = MagicMock()
        dp.range_preload_warnings = []
        dp.get_stock_meta = AsyncMock(return_value={})
        engine.data_provider = dp
        engine.strategy_adapter = MagicMock()

        trade_dates = [date(2024, 1, 2), date(2024, 1, 3)]
        empty_signals = pl.DataFrame({"ts_code": [], "trade_date": [], "signal_rank": []})

        monkeypatch.setattr(engine, "_get_trade_dates", AsyncMock(return_value=trade_dates))
        monkeypatch.setattr(engine, "_load_benchmark", AsyncMock(return_value=(pl.DataFrame(), None)))
        monkeypatch.setattr(engine, "_generate_signals", AsyncMock(return_value=empty_signals))
        monkeypatch.setattr(engine, "_load_quotes", AsyncMock(return_value=(pl.DataFrame(), [])))
        monkeypatch.setattr(
            engine, "_simulate_trades", MagicMock(return_value=(pl.DataFrame(), pl.DataFrame(), pl.DataFrame(), [], 0))
        )
        monkeypatch.setattr(
            engine, "_calc_ic_series", MagicMock(return_value=(pl.Series([], dtype=pl.Float64), [], []))
        )
        monkeypatch.setattr(engine, "_calc_benchmark_returns", MagicMock(return_value=(pl.DataFrame(), None)))
        monkeypatch.setattr(engine, "_calc_period_stats", MagicMock(return_value={}))
        monkeypatch.setattr(
            BacktestMetrics, "calc_nav_curve", MagicMock(return_value=pl.Series([0.0, 0.0], dtype=pl.Float64))
        )
        monkeypatch.setattr(
            BacktestMetrics, "calc_daily_returns", MagicMock(return_value=pl.Series([0.0, 0.0], dtype=pl.Float64))
        )
        monkeypatch.setattr(BacktestMetrics, "calc_all_metrics", MagicMock(return_value={}))
        monkeypatch.setattr(BacktestMetrics, "calc_investment_metrics", MagicMock(return_value={}))

        strategy = MagicMock()
        strategy.name = "mock_strategy"

        result = await engine.run(strategy=strategy)

        assert not any(str(w).startswith("[preload_range_too_wide]") for w in result.data_warnings)
        assert result.status == BacktestStatus.COMPLETED


class TestRunCancellationTerminalState:
    """D12-005: 取消是显式终态，不得被当作正常完成结果返回。"""

    @pytest.mark.asyncio
    async def test_cancel_before_run_returns_cancelled_without_data_access(self):
        """无进展取消：取数/预载前直接短路，返回 CANCELLED 且完成态字段为空。"""
        config = BacktestConfig(start_date=date(2024, 1, 1), end_date=date(2024, 1, 5))
        engine = VectorBacktestEngine.__new__(VectorBacktestEngine)
        engine.config = config
        engine.data_provider = MagicMock()
        engine._get_trade_dates = AsyncMock(return_value=[date(2024, 1, 2)])

        strategy = MagicMock()
        strategy.name = "mock_strategy"

        result = await engine.run(strategy=strategy, cancel_check=lambda: True)

        assert result.status == BacktestStatus.CANCELLED
        assert result.run_id
        assert result.metrics == {}
        assert result.nav_curve.is_empty()
        assert result.trades.is_empty()
        engine._get_trade_dates.assert_not_called()
        engine.data_provider.validate_history_capabilities.assert_not_called()

    @pytest.mark.asyncio
    async def test_cancel_during_signal_generation_returns_cancelled_and_skips_simulation(self, monkeypatch):
        """中途取消：信号生成 break 后再次确认取消，不进入行情加载/撮合。"""
        config = BacktestConfig(start_date=date(2024, 1, 1), end_date=date(2024, 1, 5))
        engine = VectorBacktestEngine.__new__(VectorBacktestEngine)
        engine.config = config
        engine.cost_model = MagicMock()

        dp = MagicMock()
        dp.range_preload_warnings = []
        dp.preload_range = AsyncMock(return_value=None)
        dp.build_context = AsyncMock(return_value={})
        engine.data_provider = dp

        state = {"cancel": False}

        async def _generate_signal(*args, **kwargs):
            state["cancel"] = True
            return pl.DataFrame()

        strategy_adapter = MagicMock()
        strategy_adapter.generate_signal = AsyncMock(side_effect=_generate_signal)
        engine.strategy_adapter = strategy_adapter

        trade_dates = [date(2024, 1, 2), date(2024, 1, 3), date(2024, 1, 4)]
        monkeypatch.setattr(engine, "_get_trade_dates", AsyncMock(return_value=trade_dates))
        monkeypatch.setattr(engine, "_check_trade_dates_coverage", MagicMock(return_value=trade_dates))
        monkeypatch.setattr(engine, "_load_benchmark", AsyncMock(return_value=(pl.DataFrame(), None)))
        load_quotes = AsyncMock(return_value=(pl.DataFrame(), []))
        monkeypatch.setattr(engine, "_load_quotes", load_quotes)

        strategy = MagicMock()
        strategy.name = "mock_strategy"

        result = await engine.run(strategy=strategy, cancel_check=lambda: state["cancel"])

        assert result.status == BacktestStatus.CANCELLED
        assert result.metrics == {}
        assert result.nav_curve.is_empty()
        load_quotes.assert_not_called()


class TestRunDelistingAsOfApproximationWarning:
    """R24: 票池内出现退市整理期标记标的时，engine.run 在 data_warnings 显式标注口径近似。

    退市排除口径（screener_dao._delisting_flag_expr）在区间回放时以**当前**名称/
    delist_date 快照参与历史计算，name-history 缺覆盖时可能前视——按 R24「显式声明并在
    结果中标注」，provider.delisting_flag_seen 置位时产出 delisting_asof_approximation
    告警（不改动票池行为），供 VM 经 caveat 通道呈现。
    """

    async def _run(self, monkeypatch, *, delisting_seen: bool):
        from strategies.backtest.metrics import BacktestMetrics

        config = BacktestConfig(start_date=date(2024, 1, 1), end_date=date(2024, 1, 5))
        engine = VectorBacktestEngine.__new__(VectorBacktestEngine)
        engine.config = config
        engine.cost_model = MagicMock()

        dp = MagicMock()
        dp.range_preload_warnings = []
        dp.delisting_flag_seen = delisting_seen
        dp.get_stock_meta = AsyncMock(return_value={})
        engine.data_provider = dp
        engine.strategy_adapter = MagicMock()

        trade_dates = [date(2024, 1, 2), date(2024, 1, 3)]
        empty_signals = pl.DataFrame({"ts_code": [], "trade_date": [], "signal_rank": []})

        monkeypatch.setattr(engine, "_get_trade_dates", AsyncMock(return_value=trade_dates))
        monkeypatch.setattr(engine, "_load_benchmark", AsyncMock(return_value=(pl.DataFrame(), None)))
        monkeypatch.setattr(engine, "_generate_signals", AsyncMock(return_value=empty_signals))
        monkeypatch.setattr(engine, "_load_quotes", AsyncMock(return_value=(pl.DataFrame(), [])))
        monkeypatch.setattr(
            engine, "_simulate_trades", MagicMock(return_value=(pl.DataFrame(), pl.DataFrame(), pl.DataFrame(), [], 0))
        )
        monkeypatch.setattr(
            engine, "_calc_ic_series", MagicMock(return_value=(pl.Series([], dtype=pl.Float64), [], []))
        )
        monkeypatch.setattr(engine, "_calc_benchmark_returns", MagicMock(return_value=(pl.DataFrame(), None)))
        monkeypatch.setattr(engine, "_calc_period_stats", MagicMock(return_value={}))
        monkeypatch.setattr(
            BacktestMetrics, "calc_nav_curve", MagicMock(return_value=pl.Series([0.0, 0.0], dtype=pl.Float64))
        )
        monkeypatch.setattr(
            BacktestMetrics, "calc_daily_returns", MagicMock(return_value=pl.Series([0.0, 0.0], dtype=pl.Float64))
        )
        monkeypatch.setattr(BacktestMetrics, "calc_all_metrics", MagicMock(return_value={}))
        monkeypatch.setattr(BacktestMetrics, "calc_investment_metrics", MagicMock(return_value={}))

        strategy = MagicMock()
        strategy.name = "mock_strategy"

        return await engine.run(strategy=strategy)

    @pytest.mark.asyncio
    async def test_appends_warning_when_flag_seen(self, monkeypatch):
        result = await self._run(monkeypatch, delisting_seen=True)

        assert any(
            isinstance(w, DataWarning) and w.warning_type == "delisting_asof_approximation"
            for w in result.data_warnings
        )
        assert any(str(w).startswith("[delisting_asof_approximation]") for w in result.data_warnings)

    @pytest.mark.asyncio
    async def test_omits_warning_when_flag_absent(self, monkeypatch):
        result = await self._run(monkeypatch, delisting_seen=False)

        assert not any(str(w).startswith("[delisting_asof_approximation]") for w in result.data_warnings)


class TestRunStAsOfApproximationWarning:
    """D12-002 / R21+R24：历史 ST 状态未知时，engine.run 在 data_warnings 显式标注口径近似。

    ST 判定（screener_dao._st_columns_sql）在 name-history 无 as-of 覆盖行时为 NULL（未知），
    不再回退当前名称冒充历史取值；provider.st_name_fallback_seen 置位时产出
    st_asof_approximation（category=asof_approximation，不升级可信度级别），并随
    quality_json 落库，供 VM 经 caveat 通道呈现（保存重载不丢声明）。
    """

    async def _run(self, monkeypatch, *, fallback_seen: bool):
        from strategies.backtest.metrics import BacktestMetrics

        config = BacktestConfig(start_date=date(2024, 1, 1), end_date=date(2024, 1, 5))
        engine = VectorBacktestEngine.__new__(VectorBacktestEngine)
        engine.config = config
        engine.cost_model = MagicMock()

        dp = MagicMock()
        dp.range_preload_warnings = []
        dp.delisting_flag_seen = False
        dp.st_name_fallback_seen = fallback_seen
        dp.get_stock_meta = AsyncMock(return_value={})
        engine.data_provider = dp
        engine.strategy_adapter = MagicMock()

        trade_dates = [date(2024, 1, 2), date(2024, 1, 3)]
        empty_signals = pl.DataFrame({"ts_code": [], "trade_date": [], "signal_rank": []})

        monkeypatch.setattr(engine, "_get_trade_dates", AsyncMock(return_value=trade_dates))
        monkeypatch.setattr(engine, "_load_benchmark", AsyncMock(return_value=(pl.DataFrame(), None)))
        monkeypatch.setattr(engine, "_generate_signals", AsyncMock(return_value=empty_signals))
        monkeypatch.setattr(engine, "_load_quotes", AsyncMock(return_value=(pl.DataFrame(), [])))
        monkeypatch.setattr(
            engine, "_simulate_trades", MagicMock(return_value=(pl.DataFrame(), pl.DataFrame(), pl.DataFrame(), [], 0))
        )
        monkeypatch.setattr(
            engine, "_calc_ic_series", MagicMock(return_value=(pl.Series([], dtype=pl.Float64), [], []))
        )
        monkeypatch.setattr(engine, "_calc_benchmark_returns", MagicMock(return_value=(pl.DataFrame(), None)))
        monkeypatch.setattr(engine, "_calc_period_stats", MagicMock(return_value={}))
        monkeypatch.setattr(
            BacktestMetrics, "calc_nav_curve", MagicMock(return_value=pl.Series([0.0, 0.0], dtype=pl.Float64))
        )
        monkeypatch.setattr(
            BacktestMetrics, "calc_daily_returns", MagicMock(return_value=pl.Series([0.0, 0.0], dtype=pl.Float64))
        )
        monkeypatch.setattr(BacktestMetrics, "calc_all_metrics", MagicMock(return_value={}))
        monkeypatch.setattr(BacktestMetrics, "calc_investment_metrics", MagicMock(return_value={}))

        strategy = MagicMock()
        strategy.name = "mock_strategy"

        return await engine.run(strategy=strategy)

    @pytest.mark.asyncio
    async def test_appends_warning_and_persists_declaration(self, monkeypatch):
        result = await self._run(monkeypatch, fallback_seen=True)

        warnings = [
            w for w in result.data_warnings if isinstance(w, DataWarning) and w.warning_type == "st_asof_approximation"
        ]
        assert warnings, "应产出 st_asof_approximation 声明"
        assert warnings[0].category == "asof_approximation"
        assert any(str(w).startswith("[st_asof_approximation]") for w in result.data_warnings)
        # 保存重载不丢声明：quality_json 落库后仍可识别该类型前缀。
        persisted = result.to_persist_dict()["quality_json"]["data_warnings"]
        assert any(str(w).startswith("[st_asof_approximation]") for w in persisted)

    @pytest.mark.asyncio
    async def test_omits_warning_when_flag_absent(self, monkeypatch):
        result = await self._run(monkeypatch, fallback_seen=False)

        assert not any(str(w).startswith("[st_asof_approximation]") for w in result.data_warnings)


class TestRunPortfolioWipedOutWarning:
    """D5-M2: 净值归零（爆仓）必须通过 portfolio_wiped_out 告警在 UI 可见。

    calc_daily_returns 已把爆仓日转为 null（无定义）供 drop_nulls 剔除，
    但 null 本身不会告知用户"爆仓发生了"——由 engine.run 在此处追加
    DataWarning 进入 unreliable 判定，避免 volatility/sharpe 降级被静默掩盖。
    """

    async def _run_with_nav(self, monkeypatch, nav_curve: pl.Series):
        """短路全部内部依赖，仅剩 nav 驱动爆仓检测，返回 engine.run 结果。"""
        from strategies.backtest.metrics import BacktestMetrics

        config = BacktestConfig(start_date=date(2024, 1, 1), end_date=date(2024, 1, 5))
        engine = VectorBacktestEngine.__new__(VectorBacktestEngine)
        engine.config = config
        engine.cost_model = MagicMock()

        dp = MagicMock()
        dp.range_preload_warnings = []
        dp.get_stock_meta = AsyncMock(return_value={})
        engine.data_provider = dp
        engine.strategy_adapter = MagicMock()

        trade_dates = [date(2024, 1, 2), date(2024, 1, 3)]
        empty_signals = pl.DataFrame({"ts_code": [], "trade_date": [], "signal_rank": []})

        monkeypatch.setattr(engine, "_get_trade_dates", AsyncMock(return_value=trade_dates))
        monkeypatch.setattr(engine, "_load_benchmark", AsyncMock(return_value=(pl.DataFrame(), None)))
        monkeypatch.setattr(engine, "_generate_signals", AsyncMock(return_value=empty_signals))
        monkeypatch.setattr(engine, "_load_quotes", AsyncMock(return_value=(pl.DataFrame(), [])))
        monkeypatch.setattr(
            engine, "_simulate_trades", MagicMock(return_value=(pl.DataFrame(), pl.DataFrame(), pl.DataFrame(), [], 0))
        )
        monkeypatch.setattr(
            engine, "_calc_ic_series", MagicMock(return_value=(pl.Series([], dtype=pl.Float64), [], []))
        )
        monkeypatch.setattr(engine, "_calc_benchmark_returns", MagicMock(return_value=(pl.DataFrame(), None)))
        monkeypatch.setattr(engine, "_calc_period_stats", MagicMock(return_value={}))
        monkeypatch.setattr(BacktestMetrics, "calc_nav_curve", MagicMock(return_value=nav_curve))
        monkeypatch.setattr(
            BacktestMetrics, "calc_daily_returns", MagicMock(return_value=pl.Series([0.0, 0.0], dtype=pl.Float64))
        )
        monkeypatch.setattr(BacktestMetrics, "calc_all_metrics", MagicMock(return_value={}))
        monkeypatch.setattr(BacktestMetrics, "calc_investment_metrics", MagicMock(return_value={}))

        strategy = MagicMock()
        strategy.name = "mock_strategy"

        return await engine.run(strategy=strategy)

    @pytest.mark.asyncio
    async def test_run_appends_wiped_out_warning_when_nav_zero(self, monkeypatch):
        """nav 曲线含 0（爆仓）时，data_warnings 追加 portfolio_wiped_out，让爆仓首屏可见。"""
        result = await self._run_with_nav(monkeypatch, pl.Series([100.0, 0.0], dtype=pl.Float64))
        # DataWarning.__str__ 以 "[portfolio_wiped_out] ..." 起始，故用包含匹配
        assert any(str(w).startswith("[portfolio_wiped_out]") for w in result.data_warnings)

    @pytest.mark.asyncio
    async def test_run_appends_wiped_out_warning_when_nav_negative(self, monkeypatch):
        """D05-05: 净值由正跳负（负现金残留）同样属于爆仓，不得漏报。"""
        result = await self._run_with_nav(monkeypatch, pl.Series([100.0, -2.0], dtype=pl.Float64))
        assert any(str(w).startswith("[portfolio_wiped_out]") for w in result.data_warnings)

    @pytest.mark.asyncio
    async def test_run_omits_warning_when_nav_never_zero(self, monkeypatch):
        """nav 全程为正（未爆仓）时，data_warnings 不含 portfolio_wiped_out。"""
        result = await self._run_with_nav(monkeypatch, pl.Series([100.0, 105.0], dtype=pl.Float64))
        assert not any(str(w).startswith("[portfolio_wiped_out]") for w in result.data_warnings)


class TestEnrichSuspendStatus:
    def _make_engine(self):
        config = BacktestConfig(
            start_date=date(2024, 1, 1),
            end_date=date(2024, 1, 31),
        )
        engine = VectorBacktestEngine.__new__(VectorBacktestEngine)
        engine.config = config
        engine.cost_model = TransactionCostModel(TransactionCostConfig())
        return engine

    @pytest.mark.asyncio
    async def test_no_suspend_data_returns_all_tradable_and_warns(self):
        """DATA-03：查询成功但区间内无 suspend_d 数据 → 全可交易 + suspend_data_absent 告警。"""
        engine = self._make_engine()
        engine.cache = MagicMock()
        engine.cache.quote_dao.get_suspend_d = AsyncMock(return_value=None)

        quotes_df = pl.DataFrame(
            {
                "ts_code": ["000001.SZ", "000002.SZ"],
                "trade_date": [date(2024, 1, 2), date(2024, 1, 2)],
                "close": [10.0, 20.0],
            }
        )

        result, warning = await engine._enrich_suspend_status(quotes_df, "20240102", "20240131")

        assert "is_tradable" in result.columns
        assert all(result["is_tradable"].to_list())
        assert warning is not None
        assert warning.warning_type == "suspend_data_absent"
        assert warning.start_date == "20240102"
        assert warning.end_date == "20240131"
        assert warning.affected_stock_count == 2
        assert "suspend_d" in warning.error_message

    @pytest.mark.asyncio
    async def test_empty_suspend_data_returns_all_tradable_and_warns(self):
        """DATA-03：suspend_d 返回空 DataFrame → 全可交易 + suspend_data_absent 告警。"""
        import pandas as pd

        engine = self._make_engine()
        engine.cache = MagicMock()
        engine.cache.quote_dao.get_suspend_d = AsyncMock(return_value=pd.DataFrame())

        quotes_df = pl.DataFrame(
            {
                "ts_code": ["000001.SZ", "000002.SZ"],
                "trade_date": [date(2024, 1, 2), date(2024, 1, 2)],
                "close": [10.0, 20.0],
            }
        )

        result, warning = await engine._enrich_suspend_status(quotes_df, "20240102", "20240131")

        assert "is_tradable" in result.columns
        assert all(result["is_tradable"].to_list())
        assert warning is not None
        assert warning.warning_type == "suspend_data_absent"
        assert "suspend_d" in warning.error_message

    @pytest.mark.asyncio
    async def test_suspend_data_marks_suspended_stocks(self):
        import pandas as pd

        engine = self._make_engine()
        engine.cache = MagicMock()
        suspend_pd = pd.DataFrame(
            {
                "ts_code": ["000001.SZ"],
                "trade_date": [date(2024, 1, 2)],
                "suspend_timing": ["09:30"],
                "suspend_type": ["S"],
            }
        )
        engine.cache.quote_dao.get_suspend_d = AsyncMock(return_value=suspend_pd)

        quotes_df = pl.DataFrame(
            {
                "ts_code": ["000001.SZ", "000002.SZ"],
                "trade_date": [date(2024, 1, 2), date(2024, 1, 2)],
                "close": [10.0, 20.0],
            }
        )

        result, warning = await engine._enrich_suspend_status(quotes_df, "20240102", "20240131")

        assert "is_tradable" in result.columns
        is_tradable_list = result["is_tradable"].to_list()
        assert is_tradable_list[0] is False
        assert is_tradable_list[1] is True
        assert warning is None

    @pytest.mark.asyncio
    async def test_suspend_type_filters_reopen_rows(self):
        """D05-11: 仅 suspend_type=S 计入停牌；同区间复牌（R）行不得把可交易日误标停牌。"""
        import pandas as pd

        engine = self._make_engine()
        engine.cache = MagicMock()
        suspend_pd = pd.DataFrame(
            {
                "ts_code": ["000001.SZ", "000001.SZ", "000002.SZ"],
                "trade_date": [date(2024, 1, 2), date(2024, 1, 2), date(2024, 1, 2)],
                "suspend_timing": ["09:30", "15:00", "09:30"],
                "suspend_type": ["S", "S", "R"],
            }
        )
        engine.cache.quote_dao.get_suspend_d = AsyncMock(return_value=suspend_pd)

        quotes_df = pl.DataFrame(
            {
                "ts_code": ["000001.SZ", "000002.SZ"],
                "trade_date": [date(2024, 1, 2), date(2024, 1, 2)],
                "close": [10.0, 20.0],
            }
        )

        result, warning = await engine._enrich_suspend_status(quotes_df, "20240102", "20240131")

        assert warning is None
        # 重复 S 行去重后不得因 JOIN 放大行情行数
        assert result.height == 2
        assert result["is_tradable"].to_list() == [False, True]
        assert engine._suspended_keys == {("000001.SZ", date(2024, 1, 2))}

    @pytest.mark.asyncio
    async def test_only_reopen_rows_not_reported_as_data_absent(self):
        """D05-11: 区间内仅有复牌（R）记录 ⇒ 已知无停牌，不得误报 suspend_data_absent。"""
        import pandas as pd

        engine = self._make_engine()
        engine.cache = MagicMock()
        suspend_pd = pd.DataFrame(
            {
                "ts_code": ["000001.SZ"],
                "trade_date": [date(2024, 1, 2)],
                "suspend_timing": ["09:30"],
                "suspend_type": ["R"],
            }
        )
        engine.cache.quote_dao.get_suspend_d = AsyncMock(return_value=suspend_pd)
        engine._suspended_keys = {("999999.SZ", date(2024, 1, 2))}  # 预置脏值

        quotes_df = pl.DataFrame(
            {
                "ts_code": ["000001.SZ"],
                "trade_date": [date(2024, 1, 2)],
                "close": [10.0],
            }
        )

        result, warning = await engine._enrich_suspend_status(quotes_df, "20240102", "20240131")

        assert warning is None
        assert result["is_tradable"].to_list() == [True]
        assert engine._suspended_keys == set()

    @pytest.mark.asyncio
    async def test_null_suspend_type_treated_as_suspended(self):
        """D05-11: 旧库/外部导入 suspend_type 为空 ⇒ 保守按停牌处理（与 QuoteDao 口径一致）。"""
        import pandas as pd

        engine = self._make_engine()
        engine.cache = MagicMock()
        suspend_pd = pd.DataFrame(
            {
                "ts_code": ["000001.SZ"],
                "trade_date": [date(2024, 1, 2)],
                "suspend_timing": ["09:30"],
                "suspend_type": [None],
            }
        )
        engine.cache.quote_dao.get_suspend_d = AsyncMock(return_value=suspend_pd)

        quotes_df = pl.DataFrame(
            {
                "ts_code": ["000001.SZ", "000002.SZ"],
                "trade_date": [date(2024, 1, 2), date(2024, 1, 2)],
                "close": [10.0, 20.0],
            }
        )

        result, warning = await engine._enrich_suspend_status(quotes_df, "20240102", "20240131")

        assert warning is None
        assert result["is_tradable"].to_list() == [False, True]
        assert engine._suspended_keys == {("000001.SZ", date(2024, 1, 2))}

    @pytest.mark.asyncio
    async def test_suspend_data_builds_suspended_keys(self):
        """BT-03 MAJOR-02: 成功 enrich 时构建 (ts_code, trade_date) 停牌键集合供撮合层区分停牌/数据缺口。"""
        import pandas as pd

        engine = self._make_engine()
        engine.cache = MagicMock()
        suspend_pd = pd.DataFrame(
            {
                "ts_code": ["000001.SZ", "000002.SZ"],
                "trade_date": [date(2024, 1, 2), date(2024, 1, 3)],
            }
        )
        engine.cache.quote_dao.get_suspend_d = AsyncMock(return_value=suspend_pd)

        quotes_df = pl.DataFrame(
            {
                "ts_code": ["000001.SZ", "000002.SZ"],
                "trade_date": [date(2024, 1, 2), date(2024, 1, 3)],
                "close": [10.0, 20.0],
            }
        )

        await engine._enrich_suspend_status(quotes_df, "20240102", "20240131")

        assert engine._suspended_keys == {("000001.SZ", date(2024, 1, 2)), ("000002.SZ", date(2024, 1, 3))}

    @pytest.mark.asyncio
    async def test_no_suspend_data_clears_suspended_keys(self):
        """BT-03 MAJOR-02: 停牌数据缺失时 _suspended_keys 置 None（simulator 退化为统一按停牌处理）。"""
        engine = self._make_engine()
        engine.cache = MagicMock()
        engine.cache.quote_dao.get_suspend_d = AsyncMock(return_value=None)
        engine._suspended_keys = {("999999.SZ", date(2024, 1, 2))}  # 预置脏值

        quotes_df = pl.DataFrame(
            {
                "ts_code": ["000001.SZ"],
                "trade_date": [date(2024, 1, 2)],
                "close": [10.0],
            }
        )
        await engine._enrich_suspend_status(quotes_df, "20240102", "20240131")

        assert engine._suspended_keys is None

    def test_coerce_trade_date_handles_mixed_types(self):
        """BT-03 MAJOR-02: _coerce_trade_date 兼容 date/datetime/str 混型，非法输入返回 None。"""
        assert VectorBacktestEngine._coerce_trade_date(date(2024, 1, 2)) == date(2024, 1, 2)
        assert VectorBacktestEngine._coerce_trade_date(datetime(2024, 1, 2, 15, 0)) == date(2024, 1, 2)
        assert VectorBacktestEngine._coerce_trade_date("2024-01-02") == date(2024, 1, 2)
        assert VectorBacktestEngine._coerce_trade_date("20240102") == date(2024, 1, 2)
        assert VectorBacktestEngine._coerce_trade_date(None) is None
        assert VectorBacktestEngine._coerce_trade_date("not-a-date") is None

    @pytest.mark.asyncio
    async def test_exception_marks_all_tradable_and_creates_warning(self):

        engine = self._make_engine()
        engine.cache = MagicMock()
        engine.cache.quote_dao.get_suspend_d = AsyncMock(side_effect=Exception("DB error"))

        quotes_df = pl.DataFrame(
            {
                "ts_code": ["000001.SZ", "000002.SZ"],
                "trade_date": [date(2024, 1, 2), date(2024, 1, 3)],
                "close": [10.0, 20.0],
            }
        )

        result, warning = await engine._enrich_suspend_status(quotes_df, "20240102", "20240131")

        assert "is_tradable" in result.columns
        assert all(result["is_tradable"].to_list())
        assert warning is not None
        assert warning.warning_type == "suspend_enrich_failed"
        assert warning.start_date == "20240102"
        assert warning.end_date == "20240131"
        assert warning.affected_stock_count == 2
        assert "DB error" in warning.error_message


class TestEnrichLimitStatus:
    def _make_engine(self):
        config = BacktestConfig(
            start_date=date(2024, 1, 1),
            end_date=date(2024, 1, 31),
        )
        engine = VectorBacktestEngine.__new__(VectorBacktestEngine)
        engine.config = config
        engine.cost_model = TransactionCostModel(TransactionCostConfig())
        return engine

    @pytest.mark.asyncio
    async def test_no_limit_data_returns_none_limit_status_and_warns(self):
        """DATA-03：区间内无 stk_limit 价格数据 → 限价列全 None + limit_data_absent 告警。"""
        engine = self._make_engine()
        engine.cache = MagicMock()
        engine.cache.stk_limit_dao.get_stk_limit_range = AsyncMock(return_value=None)

        quotes_df = pl.DataFrame(
            {
                "ts_code": ["000001.SZ", "000002.SZ"],
                "trade_date": [date(2024, 1, 2), date(2024, 1, 2)],
                "close": [10.0, 20.0],
            }
        )

        result, warning = await engine._enrich_limit_status(quotes_df, "20240102", "20240131")

        assert "limit_up_price" in result.columns
        assert "limit_down_price" in result.columns
        assert all(v is None for v in result["limit_up_price"].to_list())
        assert all(v is None for v in result["limit_down_price"].to_list())
        assert warning is not None
        assert warning.warning_type == "limit_data_absent"
        assert warning.start_date == "20240102"
        assert warning.end_date == "20240131"
        assert warning.affected_stock_count == 2
        assert "stk_limit" in warning.error_message

    @pytest.mark.asyncio
    async def test_limit_data_marks_limit_stocks(self):
        """ENGINE-01：表非空但只覆盖部分标的 → 覆盖未核实告警（不是「已确认无限价」）。"""
        import pandas as pd

        engine = self._make_engine()
        engine.cache = MagicMock()
        limit_pd = pd.DataFrame(
            {
                "ts_code": ["000001.SZ"],
                "trade_date": [date(2024, 1, 2)],
                "up_limit": [11.0],
                "down_limit": [9.0],
            }
        )
        engine.cache.stk_limit_dao.get_stk_limit_range = AsyncMock(return_value=limit_pd)

        quotes_df = pl.DataFrame(
            {
                "ts_code": ["000001.SZ", "000002.SZ"],
                "trade_date": [date(2024, 1, 2), date(2024, 1, 2)],
                "close": [10.0, 20.0],
            }
        )

        result, warning = await engine._enrich_limit_status(quotes_df, "20240102", "20240131")

        assert "limit_up_price" in result.columns
        assert "limit_down_price" in result.columns
        limit_up_list = result["limit_up_price"].to_list()
        limit_down_list = result["limit_down_price"].to_list()
        assert limit_up_list[0] == 11.0
        assert limit_down_list[0] == 9.0
        assert limit_up_list[1] is None
        assert limit_down_list[1] is None
        assert warning is not None
        assert warning.warning_type == "limit_coverage_unverified"
        assert warning.category == WarningCategory.DATA_QUALITY
        assert warning.affected_stock_count == 1
        assert "未核实" in warning.error_message
        # R21 BT-03：落库 round-trip 后 category 仍为 data_quality（不得退化为无信息）。
        assert WarningCategory.category_of(str(warning)) == WarningCategory.DATA_QUALITY

    @pytest.mark.asyncio
    async def test_full_limit_coverage_returns_no_warning(self):
        """完整覆盖（每只标的每行均有涨跌停价）→ 不产生告警。"""
        import pandas as pd

        engine = self._make_engine()
        engine.cache = MagicMock()
        limit_pd = pd.DataFrame(
            {
                "ts_code": ["000001.SZ", "000002.SZ"],
                "trade_date": [date(2024, 1, 2), date(2024, 1, 2)],
                "up_limit": [11.0, 22.0],
                "down_limit": [9.0, 18.0],
            }
        )
        engine.cache.stk_limit_dao.get_stk_limit_range = AsyncMock(return_value=limit_pd)

        quotes_df = pl.DataFrame(
            {
                "ts_code": ["000001.SZ", "000002.SZ"],
                "trade_date": [date(2024, 1, 2), date(2024, 1, 2)],
                "close": [10.0, 20.0],
            }
        )

        result, warning = await engine._enrich_limit_status(quotes_df, "20240102", "20240131")

        assert warning is None
        assert result["limit_up_price"].to_list() == [11.0, 22.0]
        assert result["limit_down_price"].to_list() == [9.0, 18.0]

    @pytest.mark.asyncio
    async def test_limit_table_nonempty_but_no_matching_rows_warns_unverified(self):
        """表非空但与行情键完全不匹配 → 全部行情行覆盖未核实（不是 limit_data_absent）。"""
        import pandas as pd

        engine = self._make_engine()
        engine.cache = MagicMock()
        limit_pd = pd.DataFrame(
            {
                "ts_code": ["000003.SZ"],
                "trade_date": [date(2024, 1, 2)],
                "up_limit": [33.0],
                "down_limit": [27.0],
            }
        )
        engine.cache.stk_limit_dao.get_stk_limit_range = AsyncMock(return_value=limit_pd)

        quotes_df = pl.DataFrame(
            {
                "ts_code": ["000001.SZ", "000002.SZ"],
                "trade_date": [date(2024, 1, 2), date(2024, 1, 2)],
                "close": [10.0, 20.0],
            }
        )

        result, warning = await engine._enrich_limit_status(quotes_df, "20240102", "20240131")

        assert all(v is None for v in result["limit_up_price"].to_list())
        assert all(v is None for v in result["limit_down_price"].to_list())
        assert warning is not None
        assert warning.warning_type == "limit_coverage_unverified"
        assert warning.category == WarningCategory.DATA_QUALITY
        assert warning.affected_stock_count == 2

    @pytest.mark.asyncio
    async def test_partially_null_limit_field_warns_unverified(self):
        """命中行但单个字段为空（源数据 NULL/NaN）→ 仍视为覆盖未核实。"""
        import pandas as pd

        engine = self._make_engine()
        engine.cache = MagicMock()
        limit_pd = pd.DataFrame(
            {
                "ts_code": ["000001.SZ"],
                "trade_date": [date(2024, 1, 2)],
                "up_limit": [11.0],
                "down_limit": [None],
            }
        )
        engine.cache.stk_limit_dao.get_stk_limit_range = AsyncMock(return_value=limit_pd)

        quotes_df = pl.DataFrame(
            {
                "ts_code": ["000001.SZ"],
                "trade_date": [date(2024, 1, 2)],
                "close": [10.0],
            }
        )

        result, warning = await engine._enrich_limit_status(quotes_df, "20240102", "20240131")

        assert result["limit_up_price"].to_list() == [11.0]
        assert result["limit_down_price"].to_list()[0] is None
        assert warning is not None
        assert warning.warning_type == "limit_coverage_unverified"
        assert warning.category == WarningCategory.DATA_QUALITY
        assert warning.affected_stock_count == 1

    @pytest.mark.asyncio
    async def test_non_finite_limit_prices_cleaned_to_null_and_warn(self):
        """005-D05-04 / R21：NaN/±inf 限价不是「未涨停」，须清洗为 NULL 并计入覆盖未核实。"""
        import pandas as pd

        engine = self._make_engine()
        engine.cache = MagicMock()
        limit_pd = pd.DataFrame(
            {
                "ts_code": ["000001.SZ"],
                "trade_date": [date(2024, 1, 2)],
                "up_limit": [float("nan")],
                "down_limit": [float("inf")],
            }
        )
        engine.cache.stk_limit_dao.get_stk_limit_range = AsyncMock(return_value=limit_pd)

        quotes_df = pl.DataFrame(
            {
                "ts_code": ["000001.SZ"],
                "trade_date": [date(2024, 1, 2)],
                "close": [10.0],
            }
        )

        result, warning = await engine._enrich_limit_status(quotes_df, "20240102", "20240131")

        assert result["limit_up_price"].to_list() == [None]
        assert result["limit_down_price"].to_list() == [None]
        assert warning is not None
        assert warning.warning_type == "limit_coverage_unverified"
        assert warning.category == WarningCategory.DATA_QUALITY
        assert warning.affected_stock_count == 1

    @pytest.mark.asyncio
    async def test_non_positive_limit_prices_cleaned_to_null_and_warn(self):
        """005-D05-04 / R21：占位/负值限价同样按「未知」处理，不得当作真实限价参与撮合。"""
        import pandas as pd

        engine = self._make_engine()
        engine.cache = MagicMock()
        limit_pd = pd.DataFrame(
            {
                "ts_code": ["000001.SZ"],
                "trade_date": [date(2024, 1, 2)],
                "up_limit": [0.0],
                "down_limit": [-1.0],
            }
        )
        engine.cache.stk_limit_dao.get_stk_limit_range = AsyncMock(return_value=limit_pd)

        quotes_df = pl.DataFrame(
            {
                "ts_code": ["000001.SZ"],
                "trade_date": [date(2024, 1, 2)],
                "close": [10.0],
            }
        )

        result, warning = await engine._enrich_limit_status(quotes_df, "20240102", "20240131")

        assert result["limit_up_price"].to_list() == [None]
        assert result["limit_down_price"].to_list() == [None]
        assert warning is not None
        assert warning.warning_type == "limit_coverage_unverified"
        assert warning.affected_stock_count == 1

    @pytest.mark.asyncio
    async def test_exception_creates_warning(self):
        engine = self._make_engine()
        engine.cache = MagicMock()
        engine.cache.stk_limit_dao.get_stk_limit_range = AsyncMock(side_effect=Exception("DB error"))

        quotes_df = pl.DataFrame(
            {
                "ts_code": ["000001.SZ", "000002.SZ"],
                "trade_date": [date(2024, 1, 2), date(2024, 1, 3)],
                "close": [10.0, 20.0],
            }
        )

        result, warning = await engine._enrich_limit_status(quotes_df, "20240102", "20240131")

        assert "limit_up_price" in result.columns
        assert "limit_down_price" in result.columns
        assert all(v is None for v in result["limit_up_price"].to_list())
        assert all(v is None for v in result["limit_down_price"].to_list())
        assert warning is not None
        assert warning.warning_type == "limit_enrich_failed"
        assert warning.start_date == "20240102"
        assert warning.end_date == "20240131"
        assert warning.affected_stock_count == 2
        assert "DB error" in warning.error_message


class TestEngineEndToEndPipeline:
    """引擎级端到端测试：验证 _enrich_* → _simulate_trades 全链路。

    覆盖涨跌停限制、停牌过滤的完整数据流，
    确保数据 enrich 层的枚举值与撮合层的判断逻辑一致。
    """

    def _make_engine(self, **kwargs):
        config = BacktestConfig(
            start_date=date(2024, 1, 1),
            end_date=date(2024, 1, 31),
            slippage_bps=0.0,
            **kwargs,
        )
        engine = VectorBacktestEngine.__new__(VectorBacktestEngine)
        engine.config = config
        engine.cost_model = TransactionCostModel(TransactionCostConfig(slippage_bps=0.0))
        return engine

    @pytest.mark.asyncio
    async def test_limit_up_skips_buy_in_simulation(self):
        """涨停股票在撮合层被跳过：raw_open >= limit_up_price → PortfolioSimulator 跳过买入"""
        from strategies.backtest.portfolio import PortfolioSimulator

        engine = self._make_engine(allow_limit_up_buy=False)
        quotes_df = pl.DataFrame(
            {
                "ts_code": ["000001.SZ"],
                "trade_date": [date(2024, 1, 2)],
                "open": [10.0],
                "high": [10.0],
                "low": [10.0],
                "close": [10.0],
                "vol": [100000],
                "is_tradable": [True],
                "limit_up_price": [10.0],
                "raw_open": [10.0],
                "raw_close": [10.0],
                "qfq_open": [10.0],
                "qfq_close": [10.0],
            }
        )

        signals = pl.DataFrame(
            {
                "signal_date": [date(2024, 1, 1)],
                "execution_date": [date(2024, 1, 2)],
                "ts_code": ["000001.SZ"],
                "score": [1.0],
                "signal_rank": [1],
                "reason": [None],
            }
        )

        simulator = PortfolioSimulator(engine.config, engine.cost_model)
        day_signals = signals.filter(pl.col("execution_date") == date(2024, 1, 2))
        day_quotes = quotes_df.filter(pl.col("trade_date") == date(2024, 1, 2))

        simulator.process_day(date(2024, 1, 2), day_signals, day_quotes, is_rebalance=True)

        assert len(simulator.positions) == 0
        # MAJOR-01: 常规涨跌停 skip 仅进结构化 skipped_list，不再写 warnings。
        assert any(r["reason"] == "up_limit" for r in simulator.skipped_list)

    @pytest.mark.asyncio
    async def test_limit_down_skips_sell_in_simulation(self):
        """跌停股票在撮合层被跳过卖出：raw_open <= limit_down_price → PortfolioSimulator 跳过卖出"""
        from strategies.backtest.portfolio import PortfolioSimulator

        engine = self._make_engine(allow_limit_down_sell=False)
        quotes_df = pl.DataFrame(
            {
                "ts_code": ["000001.SZ"],
                "trade_date": [date(2024, 1, 2)],
                "open": [10.0],
                "high": [10.0],
                "low": [10.0],
                "close": [10.0],
                "vol": [100000],
                "is_tradable": [True],
                "limit_down_price": [10.0],
                "raw_open": [10.0],
                "raw_close": [10.0],
                "qfq_open": [10.0],
                "qfq_close": [10.0],
            }
        )

        simulator = PortfolioSimulator(replace(engine.config, on_empty_signal="liquidate"), engine.cost_model)
        simulator.positions["000001.SZ"] = {
            "volume": 100,
            "cost_basis": 1000.0,
            "entry_date": date(2024, 1, 1),
            "entry_price": 10.0,
            "qfq_entry_price": 10.0,
        }

        day_quotes = quotes_df.filter(pl.col("trade_date") == date(2024, 1, 2))
        simulator.process_day(date(2024, 1, 2), pl.DataFrame(), day_quotes, is_rebalance=True)

        assert "000001.SZ" in simulator.positions
        # MAJOR-01: 常规跌停 skip 仅进结构化 skipped_list，不再写 warnings。
        assert any(r["reason"] == "down_limit" for r in simulator.skipped_list)

    @pytest.mark.asyncio
    async def test_suspended_skips_trading(self):
        """停牌股票在撮合层被跳过：is_tradable=False → 买入和卖出均跳过"""
        from strategies.backtest.portfolio import PortfolioSimulator

        engine = self._make_engine()
        quotes_df = pl.DataFrame(
            {
                "ts_code": ["000001.SZ"],
                "trade_date": [date(2024, 1, 2)],
                "open": [10.0],
                "high": [10.0],
                "low": [10.0],
                "close": [10.0],
                "vol": [100000],
                "is_tradable": [False],
                "raw_open": [10.0],
                "raw_close": [10.0],
                "qfq_open": [10.0],
                "qfq_close": [10.0],
            }
        )

        signals = pl.DataFrame(
            {
                "signal_date": [date(2024, 1, 1)],
                "execution_date": [date(2024, 1, 2)],
                "ts_code": ["000001.SZ"],
                "score": [1.0],
                "signal_rank": [1],
                "reason": [None],
            }
        )

        simulator = PortfolioSimulator(engine.config, engine.cost_model)
        day_signals = signals.filter(pl.col("execution_date") == date(2024, 1, 2))
        day_quotes = quotes_df.filter(pl.col("trade_date") == date(2024, 1, 2))

        simulator.process_day(date(2024, 1, 2), day_signals, day_quotes, is_rebalance=True)

        assert len(simulator.positions) == 0
        # MAJOR-01: 常规停牌 skip 仅进结构化 skipped_list，不再写 warnings。
        assert any(r["reason"] == "suspended" for r in simulator.skipped_list)


class TestRangePreloadWarningMeta:
    """MAJOR-01 决策③：range_preload_warnings 字符串 → (warning_type, category) 映射。

    覆盖 _range_preload_warning_meta 全部分支：区间缺口→data_quality（unreliable）；
    慢路径（preload_range_too_wide / range_preload_failed / range_preload_error）→
    performance_path（仅提示）；未知前缀→data_quality（fail-closed，未知按不可信处理）。
    """

    def test_range_quality_gaps_maps_to_data_quality(self):
        from strategies.backtest.engine import _range_preload_warning_meta

        wtype, category = _range_preload_warning_meta("[range_quality_gaps] 区间不可用")
        assert wtype == "range_quality_gaps"
        assert category == "data_quality"

    def test_range_quality_unverified_maps_to_data_quality(self):
        """UIR-F11-005: 区间覆盖未核实（质量未知）→ data_quality（未知不等于无缺口，
        不得落入慢路径 performance_path 提示）。"""
        from strategies.backtest.engine import _range_preload_warning_meta

        wtype, category = _range_preload_warning_meta(
            "[range_quality_coverage_unverified] 2024-01-01-2025-02-04: 覆盖查询失败"
        )
        assert wtype == "range_quality_coverage_unverified"
        assert category == "data_quality"

    def test_slow_path_variants_map_to_performance_path(self):
        from strategies.backtest.engine import _range_preload_warning_meta

        for raw, expect_type in (
            ("preload_range_too_wide: 宽区间", "preload_range_too_wide"),
            ("range_preload_failed: 拉取失败", "range_preload_failed"),
            ("range_preload_error: 异常", "range_preload_error"),
        ):
            wtype, category = _range_preload_warning_meta(raw)
            assert wtype == expect_type
            assert category == "performance_path"

    def test_unknown_prefix_falls_back_to_data_quality(self):
        """R21: 未知前缀按「覆盖未核实」fail-closed，不默认降级为性能提示。"""
        from strategies.backtest.engine import _range_preload_warning_meta

        wtype, category = _range_preload_warning_meta("unforeseen_string")
        assert wtype == "range_quality_coverage_unverified"
        assert category == "data_quality"

    def test_unknown_prefix_with_bracket_type_is_not_slow_path(self):
        """未知 [type] 前缀的告警不得被当作慢路径。"""
        from strategies.backtest.engine import _range_preload_warning_meta

        wtype, category = _range_preload_warning_meta("[unforeseen_type] 未知质量事件")
        assert wtype == "range_quality_coverage_unverified"
        assert category == "data_quality"


class TestVectorizationEquivalence:
    """Verify the partition_by-based vectorized path produces identical results
    to the original loop-filter approach (PERF-C1, PERF-C2)."""

    def _make_engine(self, **kwargs):
        config = BacktestConfig(
            start_date=date(2024, 1, 1),
            end_date=date(2024, 1, 31),
            slippage_bps=0.0,
            **kwargs,
        )
        engine = VectorBacktestEngine.__new__(VectorBacktestEngine)
        engine.config = config
        engine.cost_model = TransactionCostModel(TransactionCostConfig(slippage_bps=0.0))
        return engine

    def test_simulate_trades_multi_date_multi_stock_matches_filter(self):
        """_simulate_trades with multiple dates/stocks produces same trades as
        a reference implementation using per-date filter."""
        engine = self._make_engine(rebalance_freq="signal")
        trade_dates = [date(2024, 1, 2), date(2024, 1, 3), date(2024, 1, 4), date(2024, 1, 5)]
        signals = pl.DataFrame(
            {
                "signal_date": [date(2024, 1, 2), date(2024, 1, 2), date(2024, 1, 3)],
                "execution_date": [date(2024, 1, 3), date(2024, 1, 3), date(2024, 1, 4)],
                "ts_code": ["000001.SZ", "000002.SZ", "000001.SZ"],
                "signal_rank": [1, 2, 1],
            }
        )
        quotes_df = pl.DataFrame(
            {
                "ts_code": [
                    "000001.SZ",
                    "000002.SZ",
                    "000001.SZ",
                    "000002.SZ",
                    "000001.SZ",
                    "000002.SZ",
                    "000001.SZ",
                    "000002.SZ",
                ],
                "trade_date": [
                    date(2024, 1, 2),
                    date(2024, 1, 2),
                    date(2024, 1, 3),
                    date(2024, 1, 3),
                    date(2024, 1, 4),
                    date(2024, 1, 4),
                    date(2024, 1, 5),
                    date(2024, 1, 5),
                ],
                "raw_open": [10.0, 20.0, 10.5, 20.5, 11.0, 21.0, 11.5, 21.5],
                "raw_close": [10.2, 20.2, 10.8, 20.8, 11.2, 21.2, 11.8, 21.8],
                "qfq_open": [10.0, 20.0, 10.5, 20.5, 11.0, 21.0, 11.5, 21.5],
                "qfq_close": [10.2, 20.2, 10.8, 20.8, 11.2, 21.2, 11.8, 21.8],
                "is_tradable": [True] * 8,
            }
        )

        trades, positions, skipped, warnings, _ = engine._simulate_trades(signals, quotes_df, trade_dates)

        # Reference: build expected trades by checking buy actions occurred on expected dates
        buy_trades = trades.filter(pl.col("action") == "buy")
        # Day 2024-01-03: two buy signals (000001.SZ, 000002.SZ)
        # Day 2024-01-04: one buy signal (000001.SZ) after selling prior positions
        assert buy_trades.height >= 2
        buy_codes_day1 = sorted(buy_trades.filter(pl.col("trade_date") == date(2024, 1, 3))["ts_code"].to_list())
        assert buy_codes_day1 == ["000001.SZ", "000002.SZ"]

        # Positions recorded for every trade date
        assert positions.height == len(trade_dates)

    def test_simulate_trades_date_with_no_quotes_preserves_schema(self):
        """A trade_date with no quotes should not crash (schema preserved via clear())."""
        engine = self._make_engine(rebalance_freq="daily")
        trade_dates = [date(2024, 1, 2), date(2024, 1, 3)]
        signals = pl.DataFrame(
            {
                "signal_date": [date(2024, 1, 2)],
                "execution_date": [date(2024, 1, 3)],
                "ts_code": ["000001.SZ"],
                "signal_rank": [1],
            }
        )
        # Quotes only for 2024-01-02, NOT for 2024-01-03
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

        # Should not raise ColumnNotFoundError despite missing quotes on 2024-01-03
        trades, positions, skipped, warnings, _ = engine._simulate_trades(signals, quotes_df, trade_dates)

        # Buy on 2024-01-03 skipped due to no_quote (schema preserved, filter works)
        no_quote_skips = skipped.filter(pl.col("reason") == "no_quote")
        assert no_quote_skips.height >= 1

    def test_simulate_trades_delist_stats_on_liquidation(self):
        """BT-02: _simulate_trades 把退市清算分项统计填入 out-param delist_stats。"""
        engine = self._make_engine(rebalance_freq="daily")
        trade_dates = [date(2024, 1, 2), date(2024, 1, 3), date(2024, 1, 4)]
        signals = pl.DataFrame(
            {
                "signal_date": [date(2024, 1, 2)],
                "execution_date": [date(2024, 1, 3)],
                "ts_code": ["000001.SZ"],
                "signal_rank": [1],
            }
        )
        # T1 有行情建仓；T2 该标的退市后无行情（结算走 _last_known_prices）
        quotes_df = pl.DataFrame(
            {
                "ts_code": ["000001.SZ"],
                "trade_date": [date(2024, 1, 3)],
                "raw_open": [10.0],
                "raw_close": [10.5],
                "qfq_open": [10.0],
                "qfq_close": [10.5],
                "is_tradable": [True],
            }
        )
        stock_meta = {"000001.SZ": {"delist_date": date(2024, 1, 4)}}

        delist_stats: dict[str, float | int] = {}
        trades, positions, skipped, warnings, _ = engine._simulate_trades(
            signals,
            quotes_df,
            trade_dates,
            stock_meta=stock_meta,
            delist_stats=delist_stats,
        )

        assert delist_stats["delist_liquidation_count"] == 1
        assert delist_stats["delist_loss_amount"] > 0
        # 退市强制清算以 sell / DELISTED 落账
        assert "DELISTED" in trades["exit_reason"].to_list()

    def test_simulate_trades_date_with_no_signals(self):
        """A trade_date with no signals should produce empty day_signals (not crash)."""
        engine = self._make_engine(rebalance_freq="daily")
        trade_dates = [date(2024, 1, 2), date(2024, 1, 3), date(2024, 1, 4)]
        signals = pl.DataFrame(
            {
                "signal_date": [date(2024, 1, 2)],
                "execution_date": [date(2024, 1, 3)],
                "ts_code": ["000001.SZ"],
                "signal_rank": [1],
            }
        )
        quotes_df = pl.DataFrame(
            {
                "ts_code": ["000001.SZ", "000001.SZ", "000001.SZ"],
                "trade_date": [date(2024, 1, 2), date(2024, 1, 3), date(2024, 1, 4)],
                "raw_open": [10.0, 10.5, 11.0],
                "raw_close": [10.2, 10.8, 11.2],
                "qfq_open": [10.0, 10.5, 11.0],
                "qfq_close": [10.2, 10.8, 11.2],
                "is_tradable": [True, True, True],
            }
        )

        trades, positions, skipped, warnings, _ = engine._simulate_trades(signals, quotes_df, trade_dates)

        # Buy only on 2024-01-03 (the only execution_date in signals)
        buy_trades = trades.filter(pl.col("action") == "buy")
        assert buy_trades.height == 1
        assert buy_trades["trade_date"][0] == date(2024, 1, 3)
        # R24: 撮合价必须取执行日（T+1）开盘价 10.5，而非信号日价格 10.0（前视偏差回归守卫）。
        assert float(buy_trades["price"][0]) == pytest.approx(10.5)

    @pytest.mark.parametrize(
        ("freq", "trade_dates"),
        [
            ("weekly", [date(2024, 1, 8), date(2024, 1, 9)]),
            ("monthly", [date(2024, 1, 30), date(2024, 1, 31)]),
        ],
        ids=["weekly", "monthly"],
    )
    def test_first_executable_day_builds_position_without_t0_empty_count(self, freq, trade_dates):
        """D4-02 回归：T0 与 T1 同周/同月时首批信号在 T1 建仓，T0 不得空转计入空信号天数。"""
        engine = self._make_engine(rebalance_freq=freq)
        signals = pl.DataFrame(
            {
                "signal_date": [trade_dates[0]],
                "execution_date": [trade_dates[1]],
                "ts_code": ["000001.SZ"],
                "signal_rank": [1],
            }
        )
        quotes_df = pl.DataFrame(
            {
                "ts_code": ["000001.SZ", "000001.SZ"],
                "trade_date": trade_dates,
                "raw_open": [10.0, 10.5],
                "raw_close": [10.2, 10.8],
                "qfq_open": [10.0, 10.5],
                "qfq_close": [10.2, 10.8],
                "is_tradable": [True, True],
            }
        )

        trades, _, _, _, empty_signal_days = engine._simulate_trades(signals, quotes_df, trade_dates)

        buy_trades = trades.filter(pl.col("action") == "buy")
        assert buy_trades.height == 1
        assert buy_trades["trade_date"][0] == trade_dates[1]
        assert empty_signal_days == 0

    @pytest.mark.parametrize(
        ("freq", "trade_dates", "expected"),
        [
            ("daily", [date(2024, 1, 2), date(2024, 1, 3), date(2024, 1, 4)], 2),
            ("weekly", [date(2024, 1, 8), date(2024, 1, 9), date(2024, 1, 15)], 2),
            ("monthly", [date(2024, 1, 30), date(2024, 1, 31), date(2024, 2, 1)], 2),
            ("signal", [date(2024, 1, 2), date(2024, 1, 3)], 0),
        ],
        ids=["daily", "weekly", "monthly", "signal"],
    )
    def test_empty_signals_counts_rebalance_days_excluding_t0(self, freq, trade_dates, expected):
        """D4-02: 全区间无信号时 empty_signal_days 与实际调仓日数一致，T0 不计入。"""
        engine = self._make_engine(rebalance_freq=freq)

        _, _, _, _, empty_signal_days = engine._simulate_trades(pl.DataFrame(), pl.DataFrame(), trade_dates)

        assert empty_signal_days == expected

    def test_calc_ic_series_multi_date_matches_expected(self):
        """_calc_ic_series with multiple signal dates produces valid IC values
        (>=3 stocks per date required for IC calculation)."""
        engine = self._make_engine(rebalance_freq="daily", min_ic_sample_size=3)
        trade_dates = [date(2024, 1, 2), date(2024, 1, 3), date(2024, 1, 4), date(2024, 1, 5)]
        signals = pl.DataFrame(
            {
                "signal_date": [
                    date(2024, 1, 2),
                    date(2024, 1, 2),
                    date(2024, 1, 2),
                    date(2024, 1, 3),
                    date(2024, 1, 3),
                    date(2024, 1, 3),
                ],
                "execution_date": [
                    date(2024, 1, 3),
                    date(2024, 1, 3),
                    date(2024, 1, 3),
                    date(2024, 1, 4),
                    date(2024, 1, 4),
                    date(2024, 1, 4),
                ],
                "ts_code": [
                    "000001.SZ",
                    "000002.SZ",
                    "000003.SZ",
                    "000001.SZ",
                    "000002.SZ",
                    "000003.SZ",
                ],
                "signal_rank": [1, 2, 3, 1, 2, 3],
            }
        )
        quotes_df = pl.DataFrame(
            {
                "ts_code": [
                    "000001.SZ",
                    "000002.SZ",
                    "000003.SZ",
                    "000001.SZ",
                    "000002.SZ",
                    "000003.SZ",
                    "000001.SZ",
                    "000002.SZ",
                    "000003.SZ",
                    "000001.SZ",
                    "000002.SZ",
                    "000003.SZ",
                ],
                "trade_date": [
                    date(2024, 1, 2),
                    date(2024, 1, 2),
                    date(2024, 1, 2),
                    date(2024, 1, 3),
                    date(2024, 1, 3),
                    date(2024, 1, 3),
                    date(2024, 1, 4),
                    date(2024, 1, 4),
                    date(2024, 1, 4),
                    date(2024, 1, 5),
                    date(2024, 1, 5),
                    date(2024, 1, 5),
                ],
                "qfq_close": [
                    10.0,
                    20.0,
                    30.0,
                    10.5,
                    20.5,
                    30.5,
                    11.0,
                    21.0,
                    31.0,
                    11.5,
                    21.5,
                    31.5,
                ],
                "qfq_open": [
                    9.9,
                    19.9,
                    29.9,
                    10.4,
                    20.4,
                    30.4,
                    10.9,
                    20.9,
                    30.9,
                    11.4,
                    21.4,
                    31.4,
                ],
            }
        )

        ic_series, ic_dates, ic_sample_sizes = engine._calc_ic_series(signals, quotes_df, trade_dates)

        # F3-03: 2 有效信号日 (2024-1-2, 2024-1-3) → 2 个 IC; 2024-1-4 无信号 → 跳过
        assert ic_series.len() == 2
        # IC values should be valid floats (not NaN)
        for v in ic_series.to_list():
            assert not math.isnan(v)

    def test_calc_ic_series_missing_signal_date_skipped(self):
        """F3-03: A signal_date with no signals is skipped (no 0.0 produced)."""
        engine = self._make_engine(rebalance_freq="daily")
        trade_dates = [date(2024, 1, 2), date(2024, 1, 3), date(2024, 1, 4)]
        # Signals only for 2024-01-03, not 2024-01-02
        signals = pl.DataFrame(
            {
                "signal_date": [date(2024, 1, 3)],
                "execution_date": [date(2024, 1, 4)],
                "ts_code": ["000001.SZ"],
                "signal_rank": [1],
            }
        )
        quotes_df = pl.DataFrame(
            {
                "ts_code": ["000001.SZ", "000001.SZ", "000001.SZ"],
                "trade_date": [date(2024, 1, 2), date(2024, 1, 3), date(2024, 1, 4)],
                "qfq_close": [10.0, 10.5, 11.0],
                "qfq_open": [9.9, 10.4, 10.9],
            }
        )

        ic_series, ic_dates, ic_sample_sizes = engine._calc_ic_series(signals, quotes_df, trade_dates)

        # F3-03: 无信号日跳过，1 只股票 < 3 也跳过 → 空 IC 序列
        assert ic_series.len() == 0

    def test_calc_ic_series_respects_min_sample_size_threshold(self) -> None:
        """BT-07: 单日候选数低于 min_ic_sample_size（默认 10）时该期 IC 被剔除，
        且 ic_sample_sizes 与 ic_values 等长记录每期样本数。"""
        engine = self._make_engine(rebalance_freq="daily")  # 默认 min_ic_sample_size=10
        codes = [f"{i:06d}.SZ" for i in range(1, 11)]  # 10 只（恰好达阈值）
        trade_dates = [date(2024, 1, 2), date(2024, 1, 3), date(2024, 1, 4)]
        signals = pl.DataFrame(
            {
                "signal_date": [date(2024, 1, 2)] * 10,
                "execution_date": [date(2024, 1, 3)] * 10,
                "ts_code": codes,
                "signal_rank": list(range(1, 11)),
            }
        )
        quotes_df = pl.DataFrame(
            {
                "ts_code": codes + codes,
                "trade_date": [date(2024, 1, 3)] * 10 + [date(2024, 1, 4)] * 10,
                "qfq_open": [10.0] * 10 + [10.0 + i for i in range(1, 11)],
                "qfq_close": [10.0] * 10 + [10.0 + i for i in range(1, 11)],
            }
        )
        ic_series, _, ic_sample_sizes = engine._calc_ic_series(signals, quotes_df, trade_dates)
        assert ic_series.len() == 1  # 10 只达到阈值 → 1 个 IC
        assert ic_sample_sizes == [10]

    def test_calc_ic_series_drops_below_threshold_date(self) -> None:
        """BT-07: 默认 min_ic_sample_size=10 下，单日 9 只候选被剔除（噪声日不入 IC 序列）。"""
        engine = self._make_engine(rebalance_freq="daily")  # 默认 10
        codes = [f"{i:06d}.SZ" for i in range(1, 10)]  # 仅 9 只
        trade_dates = [date(2024, 1, 2), date(2024, 1, 3), date(2024, 1, 4)]
        signals = pl.DataFrame(
            {
                "signal_date": [date(2024, 1, 2)] * 9,
                "execution_date": [date(2024, 1, 3)] * 9,
                "ts_code": codes,
                "signal_rank": list(range(1, 10)),
            }
        )
        quotes_df = pl.DataFrame(
            {
                "ts_code": codes + codes,
                "trade_date": [date(2024, 1, 3)] * 9 + [date(2024, 1, 4)] * 9,
                "qfq_open": [10.0] * 9 + [10.0 + i for i in range(1, 10)],
                "qfq_close": [10.0] * 9 + [10.0 + i for i in range(1, 10)],
            }
        )
        ic_series, _, ic_sample_sizes = engine._calc_ic_series(signals, quotes_df, trade_dates)
        assert ic_series.len() == 0
        assert ic_sample_sizes == []

    def test_partition_by_lookup_matches_filter_directly(self):
        """Directly verify partition_by dict lookup returns same DataFrame as filter."""
        df = pl.DataFrame(
            {
                "ts_code": ["A", "B", "A", "B"],
                "trade_date": [date(2024, 1, 2), date(2024, 1, 2), date(2024, 1, 3), date(2024, 1, 3)],
                "val": [1, 2, 3, 4],
            }
        )

        by_date = {k[0]: v for k, v in df.partition_by("trade_date", as_dict=True).items()}

        for d in [date(2024, 1, 2), date(2024, 1, 3)]:
            filter_result = df.filter(pl.col("trade_date") == d)
            partition_result = by_date.get(d)
            assert partition_result is not None
            assert filter_result.equals(partition_result)

        # Missing date: filter returns empty with schema, clear() also empty with schema
        missing_filter = df.filter(pl.col("trade_date") == date(2024, 1, 10))
        missing_clear = df.clear()
        assert missing_filter.is_empty()
        assert missing_clear.is_empty()
        assert missing_filter.schema == missing_clear.schema


class TestR9SanitizationGuard:
    """R9 红线守护测试：验证 except 块中 str(e) 进入业务数据结构前经 DataSanitizer 脱敏。

    覆盖 3 处修复点：
    - _enrich_suspend_status: DataWarning.error_message
    - _enrich_limit_status: DataWarning.error_message
    - _generate_signals: failed_signal_dates[i]["error"]
    """

    # 含 DB 凭证的敏感 payload（password 23 字符，>= 16 字符阈值）
    _SECRET_URL = "postgresql://dbuser:supersecretpass123456@host:5432/mydb"
    _SECRET_PASSWORD = "supersecretpass123456"

    def _make_engine(self):
        config = BacktestConfig(
            start_date=date(2024, 1, 1),
            end_date=date(2024, 1, 31),
        )
        engine = VectorBacktestEngine.__new__(VectorBacktestEngine)
        engine.config = config
        engine.cost_model = TransactionCostModel(TransactionCostConfig())
        return engine

    @pytest.mark.asyncio
    async def test_enrich_suspend_status_sanitizes_secrets(self):
        """_enrich_suspend_status 异常时 DataWarning.error_message 不含明文密码"""
        engine = self._make_engine()
        engine.cache = MagicMock()
        engine.cache.quote_dao.get_suspend_d = AsyncMock(side_effect=Exception(self._SECRET_URL))

        quotes_df = pl.DataFrame(
            {
                "ts_code": ["000001.SZ", "000002.SZ"],
                "trade_date": [date(2024, 1, 2), date(2024, 1, 3)],
                "close": [10.0, 20.0],
            }
        )

        _, warning = await engine._enrich_suspend_status(quotes_df, "20240102", "20240131")

        assert warning is not None
        assert warning.warning_type == "suspend_enrich_failed"
        assert self._SECRET_PASSWORD not in warning.error_message
        assert "***" in warning.error_message

    @pytest.mark.asyncio
    async def test_enrich_limit_status_sanitizes_secrets(self):
        """_enrich_limit_status 异常时 DataWarning.error_message 不含明文密码"""
        engine = self._make_engine()
        engine.cache = MagicMock()
        engine.cache.stk_limit_dao.get_stk_limit_range = AsyncMock(side_effect=Exception(self._SECRET_URL))

        quotes_df = pl.DataFrame(
            {
                "ts_code": ["000001.SZ", "000002.SZ"],
                "trade_date": [date(2024, 1, 2), date(2024, 1, 3)],
                "close": [10.0, 20.0],
            }
        )

        _, warning = await engine._enrich_limit_status(quotes_df, "20240102", "20240131")

        assert warning is not None
        assert warning.warning_type == "limit_enrich_failed"
        assert self._SECRET_PASSWORD not in warning.error_message
        assert "***" in warning.error_message

    @pytest.mark.asyncio
    async def test_generate_signals_sanitizes_failed_signal_error(self):
        """_generate_signals 策略异常时 failed_signal_dates[i]['error'] 不含明文密码"""
        config = BacktestConfig(
            start_date=date(2024, 1, 1),
            end_date=date(2024, 1, 31),
            fail_fast=False,
        )
        engine = VectorBacktestEngine.__new__(VectorBacktestEngine)
        engine.config = config
        engine.data_provider = MagicMock()
        engine.data_provider.preload_range = AsyncMock()
        engine.strategy_adapter = MagicMock()
        engine.data_provider.build_context = AsyncMock(return_value={})
        engine.strategy_adapter.generate_signal = AsyncMock(side_effect=Exception(self._SECRET_URL))

        trade_dates = [date(2024, 1, 2), date(2024, 1, 3)]
        failed_signal_dates: list[dict] = []
        await engine._generate_signals(
            strategy=MagicMock(),
            params={},
            trade_dates=trade_dates,
            failed_signal_dates=failed_signal_dates,
        )

        assert len(failed_signal_dates) == 1
        assert self._SECRET_PASSWORD not in failed_signal_dates[0]["error"]
        assert "***" in failed_signal_dates[0]["error"]


class _RequiredDataFailureStrategy(BaseStrategy):
    """D12-001 替身：依赖行情表，但当日取数失败（不得进入 filter）。"""

    required_context_keys = ("screening_data",)
    required_tables = ("daily_quotes",)

    def __init__(self):
        super().__init__("required_failure_strategy", "Required Failure Strategy")

    async def filter(self, context):  # pragma: no cover - 不应被调用
        raise AssertionError("filter must not run when required data failed")


class TestRequiredDataFailureFailFast:
    """D12-001：必需数据失败经既有 failed_signal_dates / fail_fast 通道暴露。"""

    def _make_engine(self, *, fail_fast: bool) -> VectorBacktestEngine:
        config = BacktestConfig(
            start_date=date(2024, 1, 1),
            end_date=date(2024, 1, 31),
            fail_fast=fail_fast,
        )
        engine = VectorBacktestEngine.__new__(VectorBacktestEngine)
        engine.config = config
        engine.data_provider = MagicMock()
        engine.data_provider.preload_range = AsyncMock()
        engine.data_provider.build_context = AsyncMock(
            return_value={
                "screening_data": None,
                "_diagnostics": {
                    "required_failures": {"screening_data": "DB read failed"},
                    "table_status": {"screening_data": {"ready": False, "rows": 0}},
                },
            }
        )
        engine.strategy_adapter = BacktestStrategyAdapter()
        return engine

    @pytest.mark.asyncio
    async def test_fail_fast_true_aborts_on_required_data_failure(self) -> None:
        engine = self._make_engine(fail_fast=True)

        with pytest.raises(BacktestRequiredDataError, match="screening_data"):
            await engine._generate_signals(
                strategy=_RequiredDataFailureStrategy(),
                params={},
                trade_dates=[date(2024, 1, 2), date(2024, 1, 3)],
            )

    @pytest.mark.asyncio
    async def test_fail_fast_false_records_failed_signal_date(self) -> None:
        engine = self._make_engine(fail_fast=False)
        failed_signal_dates: list[dict] = []

        signals = await engine._generate_signals(
            strategy=_RequiredDataFailureStrategy(),
            params={},
            trade_dates=[date(2024, 1, 2), date(2024, 1, 3)],
            failed_signal_dates=failed_signal_dates,
        )

        assert signals.is_empty()
        assert len(failed_signal_dates) == 1
        entry = failed_signal_dates[0]
        assert entry["date"] == date(2024, 1, 2)
        assert "screening_data" in entry["error"]
        assert "daily_quotes" in entry["error"]
        assert "DB read failed" in entry["error"]


class TestMarketCapSizingDisclosureInResult:
    """D4-07：market_cap 降级须进入 BacktestResult.data_warnings 并标注生效加权方式。"""

    async def _run(self, monkeypatch, *, stats: dict, sim_warnings: list[str]):
        config = BacktestConfig(
            start_date=date(2024, 1, 2),
            end_date=date(2024, 1, 3),
            position_sizing="market_cap_weight",
        )
        engine = VectorBacktestEngine.__new__(VectorBacktestEngine)
        engine.config = config
        engine.cost_model = MagicMock()

        dp = MagicMock()
        dp.range_preload_warnings = []
        dp.delisting_flag_seen = False
        dp.st_name_fallback_seen = False
        dp.get_stock_meta = AsyncMock(return_value={})
        engine.data_provider = dp
        engine.strategy_adapter = MagicMock()

        empty_signals = pl.DataFrame({"ts_code": [], "trade_date": [], "signal_rank": []})

        def _fake_simulate(*args, **kwargs):
            engine._last_sizing_stats = stats
            return (pl.DataFrame(), pl.DataFrame(), pl.DataFrame(), sim_warnings, 0)

        monkeypatch.setattr(engine, "_get_trade_dates", AsyncMock(return_value=[date(2024, 1, 2), date(2024, 1, 3)]))
        monkeypatch.setattr(engine, "_load_benchmark", AsyncMock(return_value=(pl.DataFrame(), None)))
        monkeypatch.setattr(engine, "_generate_signals", AsyncMock(return_value=empty_signals))
        monkeypatch.setattr(engine, "_load_quotes", AsyncMock(return_value=(pl.DataFrame(), [])))
        monkeypatch.setattr(engine, "_simulate_trades", MagicMock(side_effect=_fake_simulate))
        monkeypatch.setattr(
            engine, "_calc_ic_series", MagicMock(return_value=(pl.Series([], dtype=pl.Float64), [], []))
        )
        monkeypatch.setattr(engine, "_calc_benchmark_returns", MagicMock(return_value=(pl.DataFrame(), None)))
        monkeypatch.setattr(engine, "_calc_period_stats", MagicMock(return_value={}))
        monkeypatch.setattr(
            BacktestMetrics,
            "calc_nav_curve",
            MagicMock(side_effect=lambda positions, capital, tds: pl.Series([0.0] * len(tds), dtype=pl.Float64)),
        )
        monkeypatch.setattr(
            BacktestMetrics,
            "calc_daily_returns",
            MagicMock(side_effect=lambda nav: pl.Series([0.0] * nav.len(), dtype=pl.Float64)),
        )
        monkeypatch.setattr(BacktestMetrics, "calc_all_metrics", MagicMock(return_value={}))
        monkeypatch.setattr(BacktestMetrics, "calc_investment_metrics", MagicMock(return_value={}))

        strategy = MagicMock()
        strategy.name = "mock_strategy"
        return await engine.run(strategy=strategy)

    @pytest.mark.asyncio
    async def test_degraded_sizing_emits_data_warning_and_effective_equal_weight(self, monkeypatch):
        result = await self._run(
            monkeypatch,
            stats={"attempts": 2, "degraded": 2},
            sim_warnings=[
                "[position_sizing_degraded] 2024-01-02: position_sizing=market_cap_weight 无法按信号日市值执行"
            ],
        )

        warnings = [
            w
            for w in result.data_warnings
            if isinstance(w, DataWarning) and w.warning_type == "position_sizing_degraded"
        ]
        assert len(warnings) == 1
        assert warnings[0].category == WarningCategory.DATA_QUALITY
        assert result.effective_position_sizing == "equal_weight"
        assert result.to_persist_dict()["quality_json"]["effective_position_sizing"] == "equal_weight"

    @pytest.mark.asyncio
    async def test_partial_degradation_marks_partial(self, monkeypatch):
        result = await self._run(
            monkeypatch,
            stats={"attempts": 2, "degraded": 1},
            sim_warnings=["[position_sizing_degraded] 2024-01-02: partial"],
        )

        assert result.effective_position_sizing == "market_cap_weight_partial"

    @pytest.mark.asyncio
    async def test_full_market_cap_success_keeps_requested(self, monkeypatch):
        result = await self._run(monkeypatch, stats={"attempts": 2, "degraded": 0}, sim_warnings=[])

        assert result.effective_position_sizing == "market_cap_weight"
        assert not [
            w
            for w in result.data_warnings
            if isinstance(w, DataWarning) and w.warning_type == "position_sizing_degraded"
        ]


class TestRunScopedStateIsolation:
    """005-D05-12：run() 的可变运行态必须只存在于本次运行。

    修复前停牌键集合写在 ``self._suspended_keys``、仓位分配统计写在
    ``self._last_sizing_stats``：同一引擎实例被顺序（或并发）复用时，上一轮的
    停牌集合与分配统计会残留到下一轮，导致撮合层误判「停牌/数据缺口」、结果
    元数据错标实际生效的加权方式。
    """

    @staticmethod
    def _engine(position_sizing: str = "market_cap_weight") -> VectorBacktestEngine:
        config = BacktestConfig(
            start_date=date(2024, 1, 2),
            end_date=date(2024, 1, 3),
            position_sizing=position_sizing,
        )
        engine = VectorBacktestEngine.__new__(VectorBacktestEngine)
        engine.config = config
        engine.cost_model = MagicMock()
        dp = MagicMock()
        dp.range_preload_warnings = []
        dp.delisting_flag_seen = False
        dp.st_name_fallback_seen = False
        dp.get_stock_meta = AsyncMock(return_value={})
        engine.data_provider = dp
        engine.strategy_adapter = MagicMock()
        return engine

    async def _run(self, engine: VectorBacktestEngine, monkeypatch, *, load_quotes, simulate):
        empty_signals = pl.DataFrame({"ts_code": [], "trade_date": [], "signal_rank": []})
        monkeypatch.setattr(engine, "_get_trade_dates", AsyncMock(return_value=[date(2024, 1, 2), date(2024, 1, 3)]))
        monkeypatch.setattr(engine, "_load_benchmark", AsyncMock(return_value=pl.DataFrame()))
        monkeypatch.setattr(engine, "_generate_signals", AsyncMock(return_value=empty_signals))
        monkeypatch.setattr(engine, "_load_quotes", load_quotes)
        monkeypatch.setattr(engine, "_simulate_trades", simulate)
        monkeypatch.setattr(
            engine, "_calc_ic_series", MagicMock(return_value=(pl.Series([], dtype=pl.Float64), [], []))
        )
        monkeypatch.setattr(engine, "_calc_benchmark_returns", MagicMock(return_value=(pl.DataFrame(), None)))
        monkeypatch.setattr(engine, "_calc_period_stats", MagicMock(return_value=pl.DataFrame()))
        monkeypatch.setattr(
            BacktestMetrics,
            "calc_nav_curve",
            MagicMock(side_effect=lambda positions, capital, tds: pl.Series([0.0] * len(tds), dtype=pl.Float64)),
        )
        monkeypatch.setattr(
            BacktestMetrics,
            "calc_daily_returns",
            MagicMock(side_effect=lambda nav: pl.Series([0.0] * nav.len(), dtype=pl.Float64)),
        )
        monkeypatch.setattr(BacktestMetrics, "calc_all_metrics", MagicMock(return_value={}))
        monkeypatch.setattr(BacktestMetrics, "calc_investment_metrics", MagicMock(return_value={}))
        strategy = MagicMock()
        strategy.name = "mock_strategy"
        return await engine.run(strategy=strategy)

    @pytest.mark.asyncio
    async def test_second_run_does_not_reuse_previous_suspended_keys(self, monkeypatch) -> None:
        """上一轮取到停牌集合、本轮停牌信息不可得 → 本轮必须按 None（未知）撮合。"""
        engine = self._engine()
        first_keys = {("000001.SZ", date(2024, 1, 2))}
        suspended_inputs = [first_keys, None]
        forwarded: list = []

        async def _load_quotes(trade_dates, ts_codes=None, *, run_state=None):
            run_state["suspended_keys"] = suspended_inputs.pop(0)
            return pl.DataFrame(), []

        def _simulate(*args, **kwargs):
            forwarded.append(kwargs["suspended_keys"])
            return pl.DataFrame(), pl.DataFrame(), pl.DataFrame(), [], 0

        await self._run(engine, monkeypatch, load_quotes=_load_quotes, simulate=_simulate)
        await self._run(engine, monkeypatch, load_quotes=_load_quotes, simulate=_simulate)

        assert forwarded == [first_keys, None]

    @pytest.mark.asyncio
    async def test_second_run_does_not_reuse_previous_sizing_stats(self, monkeypatch) -> None:
        """上一轮全部降级、本轮无降级 → 本轮实际加权方式不得沿用上一轮的 equal_weight。"""
        engine = self._engine()
        stats_inputs = [{"attempts": 2, "degraded": 2}, {"attempts": 0, "degraded": 0}]

        async def _load_quotes(trade_dates, ts_codes=None, *, run_state=None):
            run_state["suspended_keys"] = None
            return pl.DataFrame(), []

        def _simulate(*args, **kwargs):
            kwargs["sizing_stats"].update(stats_inputs.pop(0))
            return pl.DataFrame(), pl.DataFrame(), pl.DataFrame(), [], 0

        first = await self._run(engine, monkeypatch, load_quotes=_load_quotes, simulate=_simulate)
        second = await self._run(engine, monkeypatch, load_quotes=_load_quotes, simulate=_simulate)

        assert first.effective_position_sizing == "equal_weight"
        assert second.effective_position_sizing == "market_cap_weight"

    @pytest.mark.asyncio
    async def test_enrich_suspend_status_writes_run_state_not_instance(self) -> None:
        """指定 run_state 时停牌键只回传本次运行，不覆盖实例上的历史镜像。"""
        engine = VectorBacktestEngine.__new__(VectorBacktestEngine)
        engine.cache = MagicMock()
        engine.cache.quote_dao.get_suspend_d = AsyncMock(
            return_value=pd.DataFrame({"ts_code": ["000001.SZ"], "trade_date": [date(2024, 1, 2)]})
        )
        stale = {("999999.SZ", date(2024, 1, 2))}
        engine._suspended_keys = stale
        quotes_df = pl.DataFrame({"ts_code": ["000001.SZ"], "trade_date": [date(2024, 1, 2)]})
        run_state: dict = {}

        await engine._enrich_suspend_status(quotes_df, "20240102", "20240131", run_state=run_state)

        assert run_state["suspended_keys"] == {("000001.SZ", date(2024, 1, 2))}
        assert engine._suspended_keys is stale

    def test_simulate_trades_forwards_explicit_suspended_keys(self, monkeypatch) -> None:
        """显式传入的停牌键优先于实例上的历史镜像（本轮运行态不透支上一轮）。"""
        from strategies.backtest import engine as engine_module

        created: list = []
        real_simulator = engine_module.PortfolioSimulator

        def _factory(*args, **kwargs):
            sim = real_simulator(*args, **kwargs)
            created.append(sim)
            return sim

        monkeypatch.setattr(engine_module, "PortfolioSimulator", _factory)

        engine = VectorBacktestEngine.__new__(VectorBacktestEngine)
        engine.config = BacktestConfig(start_date=date(2024, 1, 2), end_date=date(2024, 1, 3))
        engine.cost_model = TransactionCostModel(TransactionCostConfig(slippage_bps=0.0))
        engine._suspended_keys = {("999999.SZ", date(2024, 1, 2))}
        keys = {("000001.SZ", date(2024, 1, 2))}
        exec_date = date(2024, 1, 2)
        signals = pl.DataFrame({"execution_date": [exec_date], "ts_code": ["000001.SZ"], "signal_rank": [1]})
        quotes = pl.DataFrame(
            {
                "ts_code": ["000001.SZ"],
                "trade_date": [exec_date],
                "raw_open": [10.0],
                "raw_close": [10.0],
                "qfq_open": [10.0],
                "qfq_close": [10.0],
                "is_tradable": [True],
            }
        )

        engine._simulate_trades(signals, quotes, [exec_date], suspended_keys=keys)

        assert created and created[0]._suspended_keys == keys


class TestTradableFlagUnknownDisclosure:
    """005-D05-12 / R21 BT-03：``is_tradable`` 缺失按可交易放行必须随结果披露。

    修复前 provider 只累加计数并首次 logger.warning，无任何结果出口 → 「已知不可信」
    在持久化边界丢失，UI 视为「无问题」（R21 BT-03 缺失值伪装）。
    """

    @pytest.mark.asyncio
    async def test_run_surfaces_unknown_tradable_warning_with_persist_roundtrip(self, monkeypatch) -> None:
        harness = TestRunScopedStateIsolation()
        engine = harness._engine()
        engine.data_provider.unknown_tradable_rows = 3

        async def _load_quotes(trade_dates, ts_codes=None, *, run_state=None):
            run_state["suspended_keys"] = None
            return pl.DataFrame(), []

        def _simulate(*args, **kwargs):
            kwargs["sizing_stats"].update({"attempts": 0, "degraded": 0})
            return pl.DataFrame(), pl.DataFrame(), pl.DataFrame(), [], 0

        result = await harness._run(engine, monkeypatch, load_quotes=_load_quotes, simulate=_simulate)

        flagged = [
            w for w in result.data_warnings if isinstance(w, DataWarning) and w.warning_type == "tradable_flag_unknown"
        ]
        assert len(flagged) == 1
        assert flagged[0].affected_stock_count == 3
        assert flagged[0].category == WarningCategory.DATA_QUALITY
        # 落库串（str(w)）回读仍须为 data_quality，不得在持久化边界丢失。
        assert str(flagged[0]).startswith("[tradable_flag_unknown]")
        assert WarningCategory.category_of(str(flagged[0])) == WarningCategory.DATA_QUALITY


class TestCalcPeriodStatsBustAndBaseNav:
    """005-D05-03：月度统计的爆仓月 / 空月 / 基期口径（R21 不得把「无法计算」伪装成 0.00%）。

    覆盖 `_calc_period_stats` 三重缺陷：
    - 月内爆仓（nav 归零）后 `product()` 跳过 null 收益日，曾算出虚假正收益；
    - 组内有效收益日计数为 0 时空积 1.0-1.0 曾伪造 0.00%；
    - 分组未保证行序、非首月 `start_nav` 取本月首日净值曾与 `end_nav` 基期错位。
    """

    def _make_engine(self) -> VectorBacktestEngine:
        config = BacktestConfig(start_date=date(2024, 1, 1), end_date=date(2024, 2, 28))
        engine = VectorBacktestEngine.__new__(VectorBacktestEngine)
        engine.config = config
        engine.cost_model = TransactionCostModel(TransactionCostConfig())
        return engine

    def _calc(
        self,
        nav: list[float | None],
        daily_returns: list[float | None],
        benchmark_returns: list[float | None],
        trade_dates: list[date],
    ) -> pl.DataFrame:
        return self._make_engine()._calc_period_stats(
            pl.Series(nav, dtype=pl.Float64),
            pl.Series(daily_returns, dtype=pl.Float64),
            pl.Series(benchmark_returns, dtype=pl.Float64),
            trade_dates,
        )

    def test_bust_month_reports_minus_one_not_fake_gain(self):
        """月内先涨 10% 后爆仓归零：月度收益必须是 -100%，不得 +10%。"""
        result = self._calc(
            nav=[100.0, 110.0, 0.0, 0.0],
            daily_returns=[None, 0.1, None, None],
            benchmark_returns=[0.05, 0.01, None, None],
            trade_dates=[date(2024, 1, 2), date(2024, 1, 3), date(2024, 1, 4), date(2024, 1, 5)],
        )

        assert result.height == 1
        assert float(result["monthly_return"][0]) == pytest.approx(-1.0)
        assert float(result["start_nav"][0]) == pytest.approx(100.0)
        assert float(result["end_nav"][0]) == pytest.approx(0.0)
        # end_nav / start_nav - 1 与 monthly_return 自洽
        assert float(result["end_nav"][0]) / float(result["start_nav"][0]) - 1 == pytest.approx(
            float(result["monthly_return"][0]),
        )
        # 基准聚合口径未被削弱：两侧有效日数一致（各 1 天）时照常给出月度基准与超额
        assert float(result["benchmark_return"][0]) == pytest.approx(0.01)
        assert float(result["excess_return"][0]) == pytest.approx(-1.01)

    def test_single_day_first_month_is_none_not_zero(self):
        """区间只有 1 天（T0 锚点无收益）：月度收益为 None，不得伪造 0.00%。"""
        result = self._calc(
            nav=[1.0],
            daily_returns=[None],
            benchmark_returns=[0.02],
            trade_dates=[date(2024, 1, 2)],
        )

        assert result.height == 1
        assert result["monthly_return"][0] is None, "无有效收益日时必须为 None（R21）"
        assert result["benchmark_return"][0] is None
        assert result["excess_return"][0] is None
        assert float(result["start_nav"][0]) == pytest.approx(1.0)
        assert float(result["end_nav"][0]) == pytest.approx(1.0)

    def test_month_after_bust_is_none_not_zero(self):
        """爆仓月记 -100%；爆仓后续月基期为 0，收益为 None。"""
        result = self._calc(
            nav=[100.0, 0.0, 0.0, 0.0],
            daily_returns=[None, -1.0, None, None],
            benchmark_returns=[0.0, 0.0, 0.0, 0.0],
            trade_dates=[date(2024, 1, 2), date(2024, 1, 3), date(2024, 2, 1), date(2024, 2, 2)],
        )

        jan = result.filter(pl.col("year_month") == "2024-01")
        feb = result.filter(pl.col("year_month") == "2024-02")
        assert float(jan["monthly_return"][0]) == pytest.approx(-1.0)
        assert float(jan["end_nav"][0]) == pytest.approx(0.0)
        assert feb["monthly_return"][0] is None, "基期净值为 0 时月度收益不可计算，禁止伪造 0.00%"
        assert float(feb["start_nav"][0]) == pytest.approx(0.0)
        assert float(feb["end_nav"][0]) == pytest.approx(0.0)

    def test_start_nav_uses_prior_month_close(self):
        """非首月 start_nav 取上月末净值，使 end_nav / start_nav - 1 与 monthly_return 自洽。"""
        result = self._calc(
            nav=[100.0, 110.0, 121.0, 133.1],
            daily_returns=[None, 0.1, 0.1, 0.1],
            benchmark_returns=[0.0, 0.01, 0.01, 0.01],
            trade_dates=[date(2024, 1, 2), date(2024, 1, 30), date(2024, 2, 1), date(2024, 2, 2)],
        )

        jan = result.filter(pl.col("year_month") == "2024-01")
        feb = result.filter(pl.col("year_month") == "2024-02")
        assert float(jan["start_nav"][0]) == pytest.approx(100.0)
        assert float(jan["end_nav"][0]) == pytest.approx(110.0)
        assert float(feb["start_nav"][0]) == pytest.approx(110.0), "非首月基期须为上月末净值"
        assert float(feb["end_nav"][0]) == pytest.approx(133.1)
        assert float(feb["monthly_return"][0]) == pytest.approx(133.1 / 110.0 - 1, rel=1e-9)
        assert float(feb["end_nav"][0]) / float(feb["start_nav"][0]) - 1 == pytest.approx(
            float(feb["monthly_return"][0]),
            rel=1e-9,
        )

    def test_unsorted_trade_dates_aggregate_chronologically(self):
        """分组聚合不得依赖输入行序（maintain_order + 先按 trade_date 排序）。"""
        result = self._calc(
            nav=[121.0, 100.0, 110.0],
            daily_returns=[0.1, None, 0.1],
            benchmark_returns=[0.01, 0.0, 0.01],
            trade_dates=[date(2024, 2, 1), date(2024, 1, 2), date(2024, 1, 3)],
        )

        assert result["year_month"].to_list() == ["2024-01", "2024-02"]
        jan = result.filter(pl.col("year_month") == "2024-01")
        feb = result.filter(pl.col("year_month") == "2024-02")
        assert float(jan["start_nav"][0]) == pytest.approx(100.0)
        assert float(jan["end_nav"][0]) == pytest.approx(110.0)
        assert float(jan["monthly_return"][0]) == pytest.approx(0.1)
        assert float(feb["start_nav"][0]) == pytest.approx(110.0)
        assert float(feb["end_nav"][0]) == pytest.approx(121.0)
        assert float(feb["monthly_return"][0]) == pytest.approx(0.1)

    def test_bust_on_first_trading_day_of_month_reports_minus_one(self):
        """爆仓发生在月首：整月 `daily_return` 全 null 时仍须 -100%（R21 独立复核检出）。

        生产口径下 `BacktestMetrics.calc_daily_returns` 把 `nav <= 0`（及前一日 `nav <= 0`）
        的收益一律置 null，故「月首爆仓月」的有效收益日计数为 0；若先判「无有效收益日」，
        本金归零会被降级为 None，`_has_bust -> -1.0` 永不执行（行内 start_nav/end_nav 自相矛盾）。
        """
        nav_curve = pl.Series([100.0, 100.0, 0.0, 0.0, 0.0, 0.0], dtype=pl.Float64)
        trade_dates = [
            date(2024, 1, 30),
            date(2024, 1, 31),
            date(2024, 2, 1),
            date(2024, 2, 2),
            date(2024, 2, 5),
            date(2024, 3, 1),
        ]
        daily_returns = BacktestMetrics.calc_daily_returns(nav_curve)
        assert daily_returns.to_list() == [None, 0.0, None, None, None, None]

        result = self._make_engine()._calc_period_stats(
            nav_curve,
            daily_returns,
            pl.Series([None] * len(trade_dates), dtype=pl.Float64),
            trade_dates,
        )

        feb = result.filter(pl.col("year_month") == "2024-02")
        assert float(feb["monthly_return"][0]) == pytest.approx(-1.0), "月首爆仓不得降级为 None"
        assert float(feb["start_nav"][0]) == pytest.approx(100.0), "基期须为上月末净值"
        assert float(feb["end_nav"][0]) == pytest.approx(0.0)
        # 回归：爆仓后续月基期为 0，仍为 None（`start_nav <= 0` 分支排在最前）
        mar = result.filter(pl.col("year_month") == "2024-03")
        assert mar["monthly_return"][0] is None
        assert float(mar["start_nav"][0]) == pytest.approx(0.0)

    def test_bust_on_second_day_of_first_month_reports_minus_one(self):
        """回测首月第 2 天爆仓：首月整月收益全 null（生产口径）仍须 -100%。"""
        nav_curve = pl.Series([100.0, 0.0, 0.0], dtype=pl.Float64)
        trade_dates = [date(2024, 1, 2), date(2024, 1, 3), date(2024, 1, 4)]
        daily_returns = BacktestMetrics.calc_daily_returns(nav_curve)
        assert daily_returns.to_list() == [None, None, None]

        result = self._make_engine()._calc_period_stats(
            nav_curve,
            daily_returns,
            pl.Series([None] * len(trade_dates), dtype=pl.Float64),
            trade_dates,
        )

        assert result.height == 1
        assert float(result["monthly_return"][0]) == pytest.approx(-1.0)
        assert float(result["start_nav"][0]) == pytest.approx(100.0)
        assert float(result["end_nav"][0]) == pytest.approx(0.0)


class TestAuxTableFetchFailureWarningMeta:
    """005-D05-05 / R21：辅助表逐日兜底失败 → data_quality（不得逃逸为慢路径提示）。

    覆盖「逐日兜底也失败」这条路径的归一语义，以及预载阶段慢路径前缀保持不变。
    """

    RAW = "[aux_table_fetch_failed] top_list: read timeout. Daily fetch failed; table unavailable."

    def test_aux_table_fetch_failed_maps_to_data_quality(self):
        from strategies.backtest.engine import _range_preload_warning_meta

        wtype, category = _range_preload_warning_meta(self.RAW)
        assert wtype == "aux_table_fetch_failed"
        assert category == WarningCategory.DATA_QUALITY

    def test_engine_entry_and_config_parser_agree(self):
        """同一字符串在 engine 入口与 WarningCategory 解析器两处必须得到同一类别。"""
        from strategies.backtest.engine import _range_preload_warning_meta

        _, category = _range_preload_warning_meta(self.RAW)
        assert category == WarningCategory.category_of(self.RAW)

    def test_preload_stage_prefix_stays_performance_path(self):
        from strategies.backtest.engine import _range_preload_warning_meta

        for raw in (
            "range_preload_failed:top_list: x. Fallback to daily query.",
            "range_preload_error: x. Fallback to daily query.",
        ):
            _, category = _range_preload_warning_meta(raw)
            assert category == WarningCategory.PERFORMANCE_PATH

    def test_aux_warning_str_form_is_parsed_as_data_quality(self):
        """落库串（DataWarning.__str__）回读后仍为 data_quality（R21 持久化边界不丢类别）。"""
        from strategies.backtest.engine import _range_preload_warning_meta

        wtype, category = _range_preload_warning_meta(self.RAW)
        warning = DataWarning(
            warning_type=wtype,
            start_date="2024-01-02",
            end_date="2024-01-03",
            affected_stock_count=0,
            error_message=self.RAW,
            category=category,
        )
        assert warning.category == WarningCategory.DATA_QUALITY
        assert WarningCategory.category_of(str(warning)) == WarningCategory.DATA_QUALITY
