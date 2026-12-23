"""BacktestViewModel 单元测试（state-based, §3.0.1 paradigm）"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from contextlib import contextmanager
from dataclasses import replace
from datetime import date
from typing import Any, cast
from unittest.mock import AsyncMock, MagicMock, patch

import polars as pl
import pytest

from data.constants import DEFAULT_BENCHMARK_INDEX
from data.domain_services.transaction_cost import TransactionCostModel
from services.backtest_service import BacktestService
from services.task_manager import AppTask, TaskManager, TaskStatus
from strategies.backtest.config import BacktestConfig, BacktestStatus, DataWarning
from strategies.backtest.engine import VectorBacktestEngine
from ui.viewmodels import Message
from ui.viewmodels.backtest_view_model import (
    BacktestState,
    BacktestViewModel,
    LastRunSnapshot,
    TradeRow,
    _build_benchmark_curve,
    _optional_ratio,
    _to_date_strings,
    _to_period_stats_rows,
    consume_pending_prefill,
    set_pending_prefill,
)

pytestmark = pytest.mark.unit


class TestPendingPrefill:
    """Task 8.3: 选股→回测参数透传 stash 函数测试."""

    def test_set_and_consume_prefill(self):
        """set → consume 单次消费语义."""
        set_pending_prefill("value_oversold", {"rsi_threshold": 25})
        data = consume_pending_prefill()
        assert data is not None
        assert data["strategy_key"] == "value_oversold"
        assert data["params"] == {"rsi_threshold": 25}

    def test_consume_clears_stash(self):
        """consume 后再次 consume 返回 None (单次消费)."""
        set_pending_prefill("test_strategy")
        consume_pending_prefill()
        assert consume_pending_prefill() is None

    def test_consume_empty_returns_none(self):
        """无 pending 时 consume 返回 None."""
        # 确保 stash 为空 (前序测试可能残留)
        consume_pending_prefill()
        assert consume_pending_prefill() is None

    def test_set_overwrites_previous(self):
        """多次 set 覆盖, 只保留最后一次."""
        set_pending_prefill("strategy_a", {"a": 1})
        set_pending_prefill("strategy_b", {"b": 2})
        data = consume_pending_prefill()
        assert data["strategy_key"] == "strategy_b"
        assert data["params"] == {"b": 2}

    def test_set_with_none_params(self):
        """params=None 时存为空 dict."""
        set_pending_prefill("test_strategy", None)
        data = consume_pending_prefill()
        assert data["params"] == {}


class TestBacktestViewModel:
    """BacktestViewModel 测试用例。"""

    def test_init(self):
        """测试初始化。"""
        vm = BacktestViewModel()
        assert vm.state.metrics == ()
        assert vm.state.is_running is False

    def test_state_defaults(self):
        """VM 不再有回调属性；state 字段覆盖原回调承载的 UI 状态。"""
        vm = BacktestViewModel()
        assert vm.state.is_running is False
        assert vm.state.progress == 0.0
        assert vm.state.progress_message is None
        assert vm.state.status_message is None
        assert vm.state.status_color == ""
        assert vm.state.metrics == ()

    def test_notifies_subscribers(self):
        """subscribe 接收状态快照；_set_state 触发通知。"""
        vm = BacktestViewModel()
        snapshots: list = []
        vm.subscribe(lambda s: snapshots.append(s))
        vm._set_state(is_running=True, status_color="info")
        assert len(snapshots) >= 1
        assert snapshots[-1].is_running is True
        assert snapshots[-1].status_color == "info"

    def test_init_assembles_default_engine_factory_and_strategy_lookup(self):
        """未显式注入 service 时，viewmodel 应装配默认 engine_factory 和 strategy_lookup。

        回归保障：若未来重构误删装配代码，本测试可捕获。
        """
        vm = BacktestViewModel()
        assert vm.service._engine_factory is not None
        assert vm.service._strategy_lookup is not None

        # strategy_lookup 应委托给 get_strategy_registry（未知 key 返回 None）
        assert vm.service._strategy_lookup("__nonexistent_key__") is None

        # engine_factory 调用应实例化 VectorBacktestEngine（验证延迟 import 装配正确）
        with patch("strategies.backtest.engine.VectorBacktestEngine") as mock_engine_cls:
            engine = vm.service._engine_factory(MagicMock(), MagicMock(), None)
            mock_engine_cls.assert_called_once()
            assert engine is mock_engine_cls.return_value

    def test_default_engine_factory_provides_history_context_for_optional_strategies(self):
        """UIR-F11-001: 默认 UI 路径（data_processor=None）须具备 cache/calendar 历史能力。

        oversold 等可选策略在历史窗口取数前即访问 dp.trade_calendar / dp.cache，
        默认路径不得退化为无 delegate 的质量代理（否则 AttributeError）。
        """
        vm = BacktestViewModel()
        cache = MagicMock()
        config = BacktestConfig(start_date=date(2024, 1, 1), end_date=date(2024, 3, 1))
        assert vm.service._engine_factory is not None

        engine = vm.service._engine_factory(cache, config, None)

        ctx = engine.data_provider.history_context
        assert ctx.cache is cache
        assert ctx.trade_calendar is not None
        assert ctx.trade_calendar._api is None  # 无 live API（离线/仅 DB 两级）
        assert engine.trade_calendar is ctx.trade_calendar
        engine.data_provider.validate_history_capabilities()

    def test_dispose(self):
        """测试资源清理。"""
        vm = BacktestViewModel()
        vm._set_state(is_running=True, status_color="info", progress=0.5)
        vm.dispose()

        assert vm.state.metrics == ()
        assert vm.state.is_running is False
        assert vm.state.status_color == ""
        assert vm.state.progress == 0.0

    def test_dispose_cancels_running_task(self):
        """dispose() 必须先取消运行中任务再清引用，防止孤儿任务（R.1.1）。"""
        vm = BacktestViewModel()
        vm._task_id = "running_task_001"
        vm._set_state(is_running=True, progress=0.5, status_color="info")

        with patch("ui.viewmodels.backtest_view_model.TaskManager") as mock_tm_cls:
            mock_tm = MagicMock(spec=TaskManager)
            mock_tm_cls.return_value = mock_tm

            vm.dispose()

            mock_tm.cancel_task.assert_called_once_with("running_task_001")

        assert vm._task_id is None
        assert vm.state.metrics == ()
        assert vm.state.is_running is False
        assert vm.state.progress == 0.0
        assert vm.state.status_color == ""
        assert vm.state.status_message is None
        assert vm.state.progress_message is None

    def test_dispose_no_running_task_is_noop(self):
        """dispose() 在无运行任务时不应调用 cancel_task（幂等性，R.1.1）。"""
        vm = BacktestViewModel()

        with patch("ui.viewmodels.backtest_view_model.TaskManager") as mock_tm_cls:
            mock_tm = MagicMock(spec=TaskManager)
            mock_tm_cls.return_value = mock_tm

            vm.dispose()

            mock_tm.cancel_task.assert_not_called()

        assert vm._task_id is None

    def test_dispose_is_idempotent(self):
        """dispose() 连续调用两次：第二次不应重复调 cancel_task（R.1.1 幂等性）。"""
        vm = BacktestViewModel()
        vm._task_id = "running_task_001"

        with patch("ui.viewmodels.backtest_view_model.TaskManager") as mock_tm_cls:
            mock_tm = MagicMock(spec=TaskManager)
            mock_tm_cls.return_value = mock_tm

            vm.dispose()
            vm.dispose()

            mock_tm.cancel_task.assert_called_once_with("running_task_001")

        assert vm._task_id is None
        assert vm.state.metrics == ()
        assert vm.state.is_running is False

    def test_is_running_via_state(self):
        """测试 is_running 通过 state 暴露（L771 合规, 无 property dual-track）。"""
        vm = BacktestViewModel()
        assert vm.state.is_running is False

        vm._set_state(is_running=True)
        assert vm.state.is_running is True

    def test_create_config(self):
        """测试创建配置。"""
        vm = BacktestViewModel()
        config = vm.create_config(
            start_date=date(2024, 1, 1),
            end_date=date(2024, 12, 31),
            initial_capital=500_000.0,
            commission_rate=5e-4,
            rebalance_freq="weekly",
        )

        assert isinstance(config, BacktestConfig)
        assert config.start_date == date(2024, 1, 1)
        assert config.end_date == date(2024, 12, 31)
        assert config.initial_capital == 500_000.0
        assert config.commission_rate == 5e-4
        assert config.rebalance_freq == "weekly"

    def test_create_config_default_values(self):
        """测试创建配置默认值。"""
        vm = BacktestViewModel()
        config = vm.create_config(
            start_date=date(2024, 1, 1),
            end_date=date(2024, 12, 31),
        )

        assert config.initial_capital == 1_000_000.0
        assert config.commission_rate == 3e-4
        assert config.commission_min == 5.0
        # D4-10: 未显式传参时必须保持自动分段语义，不得固化千一税率。
        assert config.stamp_duty_rate is None
        assert config.slippage_bps == 5.0
        assert config.rebalance_freq == "signal"
        assert config.max_position_count == 50
        assert config.benchmark_code == DEFAULT_BENCHMARK_INDEX  # D2-5: 单源基准正本
        assert config.risk_free_rate == 0.02

    def test_create_config_default_stamp_duty_follows_auto_schedule(self):
        """D4-10: 默认 None 应按交易日自动分段（2023-08-28 减半），而非固定千一。"""
        vm = BacktestViewModel()
        config = vm.create_config(
            start_date=date(2023, 1, 1),
            end_date=date(2023, 12, 31),
            slippage_bps=0.0,
        )
        assert config.stamp_duty_rate is None

        model = TransactionCostModel(config.get_cost_config())
        before_halving = model.calculate(
            price=10.0,
            volume=1000,
            is_buy=False,
            trade_date=date(2023, 8, 25),
        )
        after_halving = model.calculate(
            price=10.0,
            volume=1000,
            is_buy=False,
            trade_date=date(2023, 8, 28),
        )

        assert before_halving.stamp_duty == pytest.approx(10_000.0 * 1e-3)
        assert after_halving.stamp_duty == pytest.approx(10_000.0 * 5e-4)

    def test_create_config_custom_values(self):
        """测试创建配置自定义值。"""
        vm = BacktestViewModel()
        config = vm.create_config(
            start_date=date(2024, 1, 1),
            end_date=date(2024, 12, 31),
            initial_capital=2_000_000.0,
            commission_rate=5e-4,
            commission_min=10.0,
            stamp_duty_rate=2e-3,
            slippage_bps=10.0,
            rebalance_freq="daily",
            max_position_count=100,
            benchmark_code="000905.SH",
            risk_free_rate=0.03,
        )

        assert config.initial_capital == 2_000_000.0
        assert config.commission_rate == 5e-4
        assert config.commission_min == 10.0
        assert config.stamp_duty_rate == 2e-3
        assert config.slippage_bps == 10.0
        assert config.rebalance_freq == "daily"
        assert config.max_position_count == 100
        assert config.benchmark_code == "000905.SH"
        assert config.risk_free_rate == 0.03

    @patch("strategies.all_strategies.StrategyManager")
    def test_init_assembles_available_strategies(self, mock_manager):
        """D2: VM 初始化装配 (key, name_key) 到 state.available_strategies, 并默认选中首个。"""
        mock_strategy = MagicMock()
        mock_strategy.name_key = "strategy_test_name"
        mock_manager.return_value.strategies = {"test_strategy": mock_strategy}

        vm = BacktestViewModel()

        assert ("test_strategy", "strategy_test_name") in vm.state.available_strategies
        assert vm.state.selected_strategy_key == "test_strategy"

    @patch("strategies.all_strategies.StrategyManager")
    def test_init_empty_strategies(self, mock_manager):
        """D2: 空策略 → available_strategies==() 且 selected_strategy_key=None。"""
        mock_manager.return_value.strategies = {}

        vm = BacktestViewModel()

        assert vm.state.available_strategies == ()
        assert vm.state.selected_strategy_key is None

    @patch("strategies.all_strategies.StrategyManager")
    def test_init_multiple_strategies(self, mock_manager):
        """D16/D2: 多策略 name_key pairs 含缺 name_key 回退 key, 默认选中首个。"""
        s1 = MagicMock()
        s1.name_key = "strategy_1_name"
        s2 = MagicMock()
        s2.name_key = "strategy_2_name"
        s3 = MagicMock()
        del s3.name_key  # 无 name_key → 回退 key
        mock_manager.return_value.strategies = {
            "strategy1": s1,
            "strategy2": s2,
            "strategy3": s3,
        }

        vm = BacktestViewModel()
        strategies = dict(vm.state.available_strategies)

        assert len(strategies) == 3
        assert strategies["strategy1"] == "strategy_1_name"
        assert strategies["strategy2"] == "strategy_2_name"
        assert strategies["strategy3"] == "strategy3"
        assert vm.state.selected_strategy_key == "strategy1"

    @patch("strategies.all_strategies.StrategyManager")
    def test_select_strategy_updates_state(self, mock_manager):
        """D2: select_strategy(key) → state.selected_strategy_key 更新。"""
        mock_manager.return_value.strategies = {"s1": MagicMock(), "s2": MagicMock()}

        vm = BacktestViewModel()
        vm.select_strategy("s2")
        assert vm.state.selected_strategy_key == "s2"

    @patch("strategies.all_strategies.StrategyManager")
    def test_select_strategy_none_clears_selection(self, mock_manager):
        """D2: select_strategy(None) → selected_strategy_key=None (清空选择)。"""
        mock_manager.return_value.strategies = {"s1": MagicMock()}

        vm = BacktestViewModel()
        vm.select_strategy(None)
        assert vm.state.selected_strategy_key is None

    def test_record_last_run_updates_state(self):
        """D2: record_last_run(strategy_key, config) → state.last_run_summary 记录。"""
        vm = BacktestViewModel()
        config = vm.create_config(
            start_date=date(2024, 1, 1),
            end_date=date(2024, 12, 31),
        )
        vm.record_last_run("ma_cross", config)

        assert vm.state.last_run_summary == LastRunSnapshot("ma_cross", config, None)

    def test_record_last_run_freezes_params_snapshot(self):
        """UIV-BT-01: 提交时 params 以不可变元组快照入 state, 不受后续草稿修改影响。"""
        vm = BacktestViewModel()
        config = vm.create_config(
            start_date=date(2024, 1, 1),
            end_date=date(2024, 12, 31),
        )
        draft = {"window": 20}
        vm.record_last_run("ma_cross", config, draft)
        draft["window"] = 99  # 事后修改 View 透传草稿

        summary = vm.state.last_run_summary
        assert summary is not None
        assert summary.params == (("window", 20),)
        assert isinstance(summary.params, tuple), "state 不得持有可变 dict"

    def test_record_last_run_none_params_stays_none(self):
        """UIV-BT-01: None params 保持 None (不得伪装成空 dict/默认值, R21)。"""
        vm = BacktestViewModel()
        config = vm.create_config(
            start_date=date(2024, 1, 1),
            end_date=date(2024, 12, 31),
        )
        vm.record_last_run("ma_cross", config, None)

        assert vm.state.last_run_summary == LastRunSnapshot(strategy_key="ma_cross", config=config, params=None)

    def test_record_last_run_empty_params_preserved_as_empty(self):
        """UIV-BT-01: 空 dict 与 None 语义不同, 空 dict 快照为空元组而非 None。"""
        vm = BacktestViewModel()
        config = vm.create_config(
            start_date=date(2024, 1, 1),
            end_date=date(2024, 12, 31),
        )
        vm.record_last_run("ma_cross", config, {})

        assert vm.state.last_run_summary == LastRunSnapshot(strategy_key="ma_cross", config=config, params=())

    def test_report_prefill_rejected_sets_warning_status(self):
        """F13: report_prefill_rejected() → 明确反馈 (warning 色 + 缺失策略 i18n 键)。"""
        vm = BacktestViewModel()
        vm.report_prefill_rejected()

        assert vm.state.status_color == "warning"
        assert vm.state.status_message is not None
        assert vm.state.status_message.key == "backtest_prefill_strategy_missing"

    @pytest.mark.asyncio
    async def test_run_backtest_already_running(self):
        """测试回测已在运行时的处理。"""
        vm = BacktestViewModel()
        vm._set_state(is_running=True)

        config = BacktestConfig(
            start_date=date(2024, 1, 1),
            end_date=date(2024, 12, 31),
        )

        await vm.run_backtest("test_strategy", config)

        assert vm.state.status_color == "warning"
        assert vm.state.status_message is not None
        assert vm.state.status_message.key == "backtest_already_running"

    @pytest.mark.asyncio
    async def test_get_historical_results(self):
        """测试获取历史回测结果。"""
        vm = BacktestViewModel()
        vm.service.list_results = AsyncMock(return_value=[{"run_id": "test123"}])

        results = await vm.get_historical_results()

        assert len(results) == 1
        assert results[0]["run_id"] == "test123"
        vm.service.list_results.assert_called_once()

    @pytest.mark.asyncio
    async def test_get_historical_results_with_filter(self):
        """测试获取历史回测结果（带策略过滤）。"""
        vm = BacktestViewModel()
        vm.service.list_results = AsyncMock(return_value=[{"run_id": "test123"}])

        results = await vm.get_historical_results(strategy_name="test_strategy", limit=10)

        assert len(results) == 1
        vm.service.list_results.assert_called_once_with(strategy_name="test_strategy", limit=10)

    @pytest.mark.asyncio
    async def test_get_historical_results_empty(self):
        """测试获取空历史回测结果。"""
        vm = BacktestViewModel()
        vm.service.list_results = AsyncMock(return_value=[])

        results = await vm.get_historical_results()

        assert results == []

    @pytest.mark.asyncio
    async def test_load_historical_result(self):
        """测试加载历史回测结果。"""
        vm = BacktestViewModel()
        vm.service.get_result = AsyncMock(return_value={"run_id": "test123", "metrics": {}})

        result = await vm.load_historical_result("test123")

        assert result is not None
        assert result["run_id"] == "test123"
        vm.service.get_result.assert_called_once_with("test123")

    @pytest.mark.asyncio
    async def test_load_historical_result_not_found(self):
        """测试加载不存在的历史回测结果。"""
        vm = BacktestViewModel()
        vm.service.get_result = AsyncMock(return_value=None)

        result = await vm.load_historical_result("nonexistent")

        assert result is None
        vm.service.get_result.assert_called_once_with("nonexistent")


class TestBacktestViewModelRunBacktest:
    """BacktestViewModel.run_backtest 核心路径测试。"""

    def _make_vm_with_mocks(self):
        vm = BacktestViewModel()
        mock_result = MagicMock()
        mock_result.duration_ms = 1500
        mock_result.run_id = "run-success"  # UIR-F11-004: 结果稳定身份透传到 state
        mock_result.metrics = {"sharpe_ratio": 1.5, "total_return": 0.1}
        mock_result.trades = pl.DataFrame()
        mock_result.period_stats = pl.DataFrame()
        mock_result.nav_curve = pl.DataFrame({"trade_date": [date(2024, 1, 2), date(2024, 1, 3)], "nav": [1.0, 1.1]})
        mock_result.ic_series = pl.Series([0.1, 0.2])
        mock_result.ic_dates = pl.Series([date(2024, 1, 2), date(2024, 1, 3)], dtype=pl.Date)
        mock_result.benchmark_returns = pl.Series([0.0, 0.1])
        # UX-01: 无告警的结果 (clean result stays ok)
        mock_result.data_warnings = ()
        mock_result.skipped_orders = pl.DataFrame()
        mock_result.failed_signal_dates = ()
        vm.service.run_backtest = AsyncMock(return_value=mock_result)
        return vm, mock_result

    @staticmethod
    def _result_with(**overrides) -> MagicMock:
        """构造带告警字段默认值的回测结果 Mock (UX-01).

        默认无告警 (clean), 调用方通过 overrides 指定 data_warnings / skipped_orders /
        failed_signal_dates 以制造具体可信度场景。
        """
        base = {
            "duration_ms": 100,
            "metrics": {"sharpe_ratio": 1.0},
            "nav_curve": pl.DataFrame({"trade_date": [], "nav": []}),
            "ic_series": pl.Series([]),
            "ic_dates": pl.Series([], dtype=pl.Date),
            "benchmark_returns": pl.Series([]),
            "data_warnings": (),
            "skipped_orders": pl.DataFrame(),
            "failed_signal_dates": (),
        }
        base.update(overrides)
        return MagicMock(**base)

    async def _exec_backtest(self, result) -> BacktestViewModel:
        """运行一次成功的回测并对每个 scene 应用相同 setup/拆解."""
        vm = BacktestViewModel()
        vm.service.run_backtest = AsyncMock(return_value=result)

        captured: dict[str, Any] = {}

        def capture_submit(name, task_type, coroutine_factory, cancellable=False, **kwargs):
            captured["factory"] = coroutine_factory
            return "task_credibility"

        config = BacktestConfig(start_date=date(2024, 1, 1), end_date=date(2024, 12, 31))
        with (
            patch("ui.viewmodels.backtest_view_model.TaskManager") as mock_tm_cls,
            patch("ui.viewmodels.backtest_view_model.get_strategy_registry") as mock_registry,
        ):
            mock_tm = MagicMock(spec=TaskManager)
            mock_tm.submit_task = MagicMock(side_effect=capture_submit)
            mock_tm_cls.return_value = mock_tm
            mock_registry.return_value = {"test_strategy": MagicMock(__name__="TestStrategy", supports_ai=False)}
            await vm.run_backtest("test_strategy", config)

        assert captured["factory"] is not None
        await captured["factory"](task_id="task_credibility")
        return vm

    @pytest.mark.asyncio
    async def test_cancelled_result_maps_to_cancelled_not_completed(self):
        """D12-005: 服务返回 CANCELLED 终态 → UI 落取消态，且不写成功结果字段。"""
        result = self._result_with(status=BacktestStatus.CANCELLED)

        vm = await self._exec_backtest(result)

        assert vm.state.is_running is False
        assert vm.state.status_color == "warning"
        assert vm.state.status_message == Message("backtest_cancelled")
        assert vm.state.metrics == ()
        assert vm.state.run_id is None
        assert vm.state.nav_dates == ()
        assert vm.state.trades == ()
        assert vm.state.caveats == ()

    async def _exec_backtest_with_strategy(self, strategy_obj: Any, result: Any = None) -> BacktestViewModel:
        """运行一次成功的回测, 使用指定策略对象 (BIZ-04: 控制 supports_ai)."""
        vm = BacktestViewModel()
        result = result or self._result_with()
        vm.service.run_backtest = AsyncMock(return_value=result)

        captured: dict[str, Any] = {}

        def capture_submit(name, task_type, coroutine_factory, cancellable=False, **kwargs):
            captured["factory"] = coroutine_factory
            return "task_caveat"

        config = BacktestConfig(start_date=date(2024, 1, 1), end_date=date(2024, 12, 31))
        with (
            patch("ui.viewmodels.backtest_view_model.TaskManager") as mock_tm_cls,
            patch("ui.viewmodels.backtest_view_model.get_strategy_registry") as mock_registry,
        ):
            mock_tm = MagicMock(spec=TaskManager)
            mock_tm.submit_task = MagicMock(side_effect=capture_submit)
            mock_tm_cls.return_value = mock_tm
            mock_registry.return_value = {"test_strategy": strategy_obj}
            await vm.run_backtest("test_strategy", config)

            assert captured["factory"] is not None
            await captured["factory"](task_id="task_caveat")
        return vm

    @pytest.mark.asyncio
    async def test_ai_strategy_with_ai_disabled_emits_caveat(self):
        """BIZ-04: AI 策略 + 回测默认禁用 AI (disable_ai=True) → 产出能力边界声明。"""
        vm = await self._exec_backtest_with_strategy(MagicMock(supports_ai=True))

        assert vm.state.caveats == (Message("backtest_caveat_ai_disabled"),)

    @pytest.mark.asyncio
    async def test_non_ai_strategy_no_caveat(self):
        """BIZ-04: 非 AI 策略 (supports_ai=False) → 无能力边界声明。"""
        vm = await self._exec_backtest_with_strategy(MagicMock(supports_ai=False))

        assert vm.state.caveats == ()

    @pytest.mark.asyncio
    async def test_ai_strategy_with_ai_enabled_no_caveat(self):
        """BIZ-04: AI 策略但回测显式启用 AI (disable_ai=False) → 无能力边界声明。"""
        result = self._result_with(
            config=BacktestConfig(
                start_date=date(2024, 1, 1),
                end_date=date(2024, 12, 31),
                disable_ai=False,
            )
        )
        vm = await self._exec_backtest_with_strategy(MagicMock(supports_ai=True), result=result)

        assert vm.state.caveats == ()

    @pytest.mark.asyncio
    async def test_delisting_asof_approximation_emits_caveat_without_level_upgrade(self):
        """R24: 结果标注退市排除口径当期近似 → caveat 呈现，且不升级可信度级别。"""
        result = self._result_with(
            data_warnings=(
                DataWarning(
                    warning_type="delisting_asof_approximation",
                    start_date="2024-01-01",
                    end_date="2024-12-31",
                    affected_stock_count=0,
                    error_message="口径近似",
                ),
            )
        )
        vm = await self._exec_backtest_with_strategy(MagicMock(supports_ai=False), result=result)

        assert vm.state.caveats == (Message("backtest_caveat_delisting_asof_approximation"),)
        # 方法学声明不计入可信度分级，也不产生 data_quality/performance_path 提示。
        assert vm.state.credibility_level == "ok"
        assert vm.state.warnings == ()

    @pytest.mark.asyncio
    async def test_delisting_asof_approximation_legacy_str_emits_caveat(self):
        """R24: 持久化 round-trip 的 '[delisting_asof_approximation] ...' 字符串同样在结果中标注。"""
        result = self._result_with(data_warnings=("[delisting_asof_approximation] 2024-01-01-2024-12-31: 口径近似",))
        vm = await self._exec_backtest_with_strategy(MagicMock(supports_ai=False), result=result)

        assert vm.state.caveats == (Message("backtest_caveat_delisting_asof_approximation"),)
        assert vm.state.credibility_level == "ok"

    @pytest.mark.asyncio
    async def test_st_asof_approximation_emits_caveat_without_level_upgrade(self):
        """D12-002/R24: 历史 ST 状态未知 → caveat 呈现，且不升级可信度级别。"""
        result = self._result_with(
            data_warnings=(
                DataWarning(
                    warning_type="st_asof_approximation",
                    start_date="2024-01-01",
                    end_date="2024-12-31",
                    affected_stock_count=0,
                    error_message="口径近似",
                ),
            )
        )
        vm = await self._exec_backtest_with_strategy(MagicMock(supports_ai=False), result=result)

        assert vm.state.caveats == (Message("backtest_caveat_st_asof_approximation"),)
        assert vm.state.credibility_level == "ok"
        assert vm.state.warnings == ()

    @pytest.mark.asyncio
    async def test_st_asof_approximation_legacy_str_emits_caveat(self):
        """D12-002/R24: 持久化 round-trip 的 '[st_asof_approximation] ...' 字符串同样在结果中标注。"""
        result = self._result_with(data_warnings=("[st_asof_approximation] 2024-01-01-2024-12-31: 口径近似",))
        vm = await self._exec_backtest_with_strategy(MagicMock(supports_ai=False), result=result)

        assert vm.state.caveats == (Message("backtest_caveat_st_asof_approximation"),)
        assert vm.state.credibility_level == "ok"

    @pytest.mark.asyncio
    async def test_delisting_and_st_approximation_both_caveats(self):
        """D12-002 + R24: 退市与 ST 两类口径近似可叠加呈现。"""
        result = self._result_with(
            data_warnings=("[delisting_asof_approximation] 2024-01-01: x", "[st_asof_approximation] 2024-01-01: y")
        )
        vm = await self._exec_backtest_with_strategy(MagicMock(supports_ai=False), result=result)

        assert vm.state.caveats == (
            Message("backtest_caveat_delisting_asof_approximation"),
            Message("backtest_caveat_st_asof_approximation"),
        )

    @pytest.mark.asyncio
    async def test_ai_disabled_and_delisting_approximation_both_caveats(self):
        """R24 + BIZ-04: 两类 caveat 叠加呈现（AI 能力边界 + 退市口径近似）。"""
        result = self._result_with(data_warnings=("[delisting_asof_approximation] 2024-01-01: x",))
        vm = await self._exec_backtest_with_strategy(MagicMock(supports_ai=True), result=result)

        assert vm.state.caveats == (
            Message("backtest_caveat_ai_disabled"),
            Message("backtest_caveat_delisting_asof_approximation"),
        )

    @pytest.mark.asyncio
    async def test_caveats_reset_on_next_run_start(self):
        """BIZ-04: 再次运行 (running 初始态) 时 caveats 归零, 避免残留上次结果。"""
        vm = await self._exec_backtest_with_strategy(MagicMock(supports_ai=True))
        assert vm.state.caveats == (Message("backtest_caveat_ai_disabled"),)

        snapshots: list = []
        vm.subscribe(lambda s: snapshots.append(s))

        captured_factory: Callable[[str], Awaitable[Any]] | None = None

        def capture_submit(name, task_type, coroutine_factory, cancellable=False, **kwargs):
            nonlocal captured_factory
            captured_factory = coroutine_factory
            return "task_caveat_2"

        config = BacktestConfig(start_date=date(2024, 1, 1), end_date=date(2024, 12, 31))
        with (
            patch("ui.viewmodels.backtest_view_model.TaskManager") as mock_tm_cls,
            patch("ui.viewmodels.backtest_view_model.get_strategy_registry") as mock_registry,
        ):
            mock_tm = MagicMock(spec=TaskManager)
            mock_tm.submit_task = MagicMock(side_effect=capture_submit)
            mock_tm_cls.return_value = mock_tm
            mock_registry.return_value = {"test_strategy": MagicMock(supports_ai=True)}
            await vm.run_backtest("test_strategy", config)

        # running 初始态已归零
        assert vm.state.caveats == ()

    @pytest.mark.asyncio
    async def test_run_backtest_success_path(self):
        """测试回测成功执行完整路径。"""
        vm, mock_result = self._make_vm_with_mocks()

        snapshots: list = []
        vm.subscribe(lambda s: snapshots.append(s))

        captured_factory: Callable[[str], Awaitable[Any]] | None = None

        def capture_submit(name, task_type, coroutine_factory, cancellable=False, **kwargs):
            nonlocal captured_factory
            captured_factory = coroutine_factory
            return "task_123"

        config = BacktestConfig(start_date=date(2024, 1, 1), end_date=date(2024, 12, 31))

        with (
            patch("ui.viewmodels.backtest_view_model.TaskManager") as mock_tm_cls,
            patch("ui.viewmodels.backtest_view_model.get_strategy_registry") as mock_registry,
        ):
            mock_tm = MagicMock(spec=TaskManager)
            mock_tm.submit_task = MagicMock(side_effect=capture_submit)
            mock_tm.update_progress = MagicMock()
            mock_tm_cls.return_value = mock_tm
            mock_registry.return_value = {"test_strategy": MagicMock(__name__="TestStrategy", supports_ai=False)}

            await vm.run_backtest("test_strategy", config)

        assert captured_factory is not None
        assert vm.state.is_running is True
        # UIR-F11-004: 新一轮回测起始清空上一轮结果身份
        assert vm.state.run_id is None

        execution_result = await captured_factory(task_id="task_123")

        assert vm.state.metrics == (("sharpe_ratio", 1.5), ("total_return", 0.1))
        assert vm.state.run_id == "run-success"
        assert vm.state.nav_curve == (1.0, 1.1)
        assert vm.state.ic_series == (0.1, 0.2)
        # 横轴日期与基准曲线正确透传/构造
        assert vm.state.nav_dates == ("2024-01-02", "2024-01-03")
        assert vm.state.ic_dates == ("2024-01-02", "2024-01-03")
        assert vm.state.benchmark_curve == (1.0, 1.1)
        assert vm.state.is_running is False
        assert vm.state.status_color == "success"
        assert vm.state.error_detail is None
        assert execution_result is not None

    @pytest.mark.asyncio
    async def test_run_backtest_non_finite_ic_filtered_and_dates_aligned(self):
        """D4-01: IC 序列含 None/NaN 时不得 float(None) 崩溃，过滤后与日期一一对应。"""
        result = self._result_with(
            ic_series=pl.Series([0.1, None, float("nan"), 0.2]),
            ic_dates=pl.Series(
                [date(2024, 1, 2), date(2024, 1, 3), date(2024, 1, 4), date(2024, 1, 5)],
                dtype=pl.Date,
            ),
        )

        vm = await self._exec_backtest(result)

        assert vm.state.ic_series == (0.1, 0.2)
        assert vm.state.ic_dates == ("2024-01-02", "2024-01-05")
        assert vm.state.is_running is False
        assert vm.state.status_color == "success"

    @pytest.mark.asyncio
    async def test_run_backtest_success_sharpe_none_reports_na(self):
        """D5-C1: sharpe_ratio 无定义 (None) → backtest_success 消息 sharpe 渲染 N/A。"""
        vm, mock_result = self._make_vm_with_mocks()
        mock_result.metrics = {"sharpe_ratio": None, "total_return": 0.1}

        captured_factory: Callable[[str], Awaitable[Any]] | None = None

        def capture_submit(name, task_type, coroutine_factory, cancellable=False, **kwargs):
            nonlocal captured_factory
            captured_factory = coroutine_factory
            return "task_123"

        config = BacktestConfig(start_date=date(2024, 1, 1), end_date=date(2024, 12, 31))
        with (
            patch("ui.viewmodels.backtest_view_model.TaskManager") as mock_tm_cls,
            patch("ui.viewmodels.backtest_view_model.get_strategy_registry") as mock_registry,
        ):
            mock_tm = MagicMock(spec=TaskManager)
            mock_tm.submit_task = MagicMock(side_effect=capture_submit)
            mock_tm.update_progress = MagicMock()
            mock_tm_cls.return_value = mock_tm
            mock_registry.return_value = {"test_strategy": MagicMock(__name__="TestStrategy", supports_ai=False)}
            await vm.run_backtest("test_strategy", config)

        assert captured_factory is not None
        execution_result = await captured_factory(task_id="task_123")

        assert isinstance(execution_result, Message)
        assert execution_result.key == "backtest_success"
        assert execution_result.params["sharpe"] == "N/A"

    @pytest.mark.asyncio
    async def test_clean_result_stays_ok(self):
        """UX-01: 无任何告警的结果保持 credibility_level=ok，无告警消息。"""
        vm = await self._exec_backtest(self._result_with())

        assert vm.state.credibility_level == "ok"
        assert vm.state.warnings == ()
        assert vm.state.skipped_order_count == 0
        assert vm.state.failed_date_count == 0

    @pytest.mark.asyncio
    async def test_delist_fields_pass_through(self):
        """BT-02 + D1-m3: 成功终态透传 delist_liquidation_count / delist_loss_amount /
        delist_recovery_rate，失败/取消路径归零/还原默认。"""
        # 成功: mock result 显式携带退市分项统计与回收率假设
        result = self._result_with(delist_liquidation_count=3, delist_loss_amount=1234.56)
        result.config.delist_recovery_rate = 0.15
        vm = await self._exec_backtest(result)

        assert vm.state.delist_liquidation_count == 3
        assert vm.state.delist_loss_amount == 1234.56
        assert vm.state.delist_recovery_rate == 0.15

    @pytest.mark.asyncio
    async def test_delist_fields_reset_on_start(self):
        """BT-02: 开始回测（running 态）时退市分项统计归零，避免残留上次结果。"""
        result = self._result_with(delist_liquidation_count=3, delist_loss_amount=1234.56)
        result.config.delist_recovery_rate = 0.15
        vm = await self._exec_backtest(result)
        assert vm.state.delist_liquidation_count == 3

        # 再次运行: 断言 running 初始态归零 (跟踪 state 快照)
        snapshots: list = []
        vm.subscribe(lambda s: snapshots.append(s))

        captured_factory: Callable[[str], Awaitable[Any]] | None = None

        def capture_submit(name, task_type, coroutine_factory, cancellable=False, **kwargs):
            nonlocal captured_factory
            captured_factory = coroutine_factory
            return "task_delist_2"

        config = BacktestConfig(start_date=date(2024, 1, 1), end_date=date(2024, 12, 31))
        with (
            patch("ui.viewmodels.backtest_view_model.TaskManager") as mock_tm_cls,
            patch("ui.viewmodels.backtest_view_model.get_strategy_registry") as mock_registry,
        ):
            mock_tm = MagicMock(spec=TaskManager)
            mock_tm.submit_task = MagicMock(side_effect=capture_submit)
            mock_tm_cls.return_value = mock_tm
            mock_registry.return_value = {"test_strategy": MagicMock(__name__="TestStrategy", supports_ai=False)}
            await vm.run_backtest("test_strategy", config)

        # running 初始态已归零
        assert vm.state.delist_liquidation_count == 0
        assert vm.state.delist_loss_amount == 0.0
        # D1-m3: run 初始态时回收率假设还原默认 0.3
        assert vm.state.delist_recovery_rate == 0.3

    @pytest.mark.asyncio
    async def test_data_warning_marks_unreliable(self):
        """UX-01: 数据质量告警(如缺停牌/涨跌停数据)标记 unreliable 并产出后果文案。"""
        # 无 [type] 前缀的历史字符串（fail-closed 白名单命中 data_quality）
        vm = await self._exec_backtest(
            self._result_with(data_warnings=("suspend_data_absent: 600001", "valued at last known price for 600002"))
        )

        assert vm.state.credibility_level == "unreliable"
        assert vm.state.warnings == (Message("backtest_warn_data_quality", {"count": 2}),)

    @pytest.mark.asyncio
    async def test_persist_failed_warning_visible_without_level_upgrade(self):
        """D1: 持久化失败（services 追加的裸字符串）在 ok 级仍须产出提示文案。

        结果正确性未受影响故不升级级别，但「结果未落库」必须对用户可见
        （R21 BT-03：已知不可信信号不得静默）。
        """
        vm = await self._exec_backtest(self._result_with(data_warnings=("persist_failed: db down",)))

        assert vm.state.credibility_level == "ok"
        assert vm.state.warnings == (Message("backtest_warn_persist_failed", {"count": 1}),)

    @pytest.mark.asyncio
    async def test_persist_failed_with_dq_keyword_payload_not_unreliable(self):
        """D1 对抗用例: 持久化失败 payload 含 benchmark/suspension 关键词时不得误判 unreliable。"""
        vm = await self._exec_backtest(
            self._result_with(data_warnings=("persist_failed: null value in column benchmark_code",))
        )

        assert vm.state.credibility_level == "ok"
        assert vm.state.warnings == (Message("backtest_warn_persist_failed", {"count": 1}),)

    @pytest.mark.asyncio
    async def test_data_warning_structured_type_marks_unreliable(self):
        """MAJOR-01 决策⑤: [type] 前缀/结构化 DataWarning 的 data_quality 亦判 unreliable。"""
        from strategies.backtest.config import WarningCategory

        vm = await self._exec_backtest(self._result_with(data_warnings=("[suspend_enrich_failed] 2024-01-02: x",)))
        assert vm.state.credibility_level == "unreliable"
        assert WarningCategory.DATA_QUALITY  # 仅验证静态常量可用

        vm2 = await self._exec_backtest(self._result_with(data_warnings=("[range_quality_gaps] 2024-01-02: x",)))
        assert vm2.state.credibility_level == "unreliable"

    @pytest.mark.asyncio
    async def test_range_quality_unverified_marks_unreliable_and_emits_reason(self):
        """UIR-F11-005 / R21: 区间覆盖未核实（质量未知）→ unreliable，且横幅给出专门原因。

        覆盖两条来源：引擎实时产出的结构化 DataWarning、经 quality_json 落库回读的
        字符串（round-trip）；JSON 的「未核实」不得被通用 data_quality 汇总掩盖。
        """
        from strategies.backtest.config import DataWarning

        vm = await self._exec_backtest(
            self._result_with(
                data_warnings=(
                    DataWarning(
                        warning_type="range_quality_coverage_unverified",
                        start_date="2024-01-01",
                        end_date="2024-12-31",
                        affected_stock_count=0,
                        error_message="区间覆盖查询失败",
                    ),
                )
            )
        )
        assert vm.state.credibility_level == "unreliable"
        assert vm.state.warnings == (
            Message("backtest_warn_data_quality", {"count": 1}),
            Message("backtest_warn_range_quality_unverified"),
        )

        # 持久化 round-trip：quality_json 落库为字符串，回读后仍须保留「质量未核」
        vm2 = await self._exec_backtest(
            self._result_with(data_warnings=("[range_quality_coverage_unverified] 2024-01-01-2024-12-31: 覆盖未核实",))
        )
        assert vm2.state.credibility_level == "unreliable"
        assert vm2.state.warnings == (
            Message("backtest_warn_data_quality", {"count": 1}),
            Message("backtest_warn_range_quality_unverified"),
        )

    @pytest.mark.asyncio
    async def test_real_range_gaps_do_not_claim_unverified(self):
        """UIR-F11-005: 真实缺口（覆盖已核实）只报缺口，不得叠加「质量未核实」提示。"""
        vm = await self._exec_backtest(
            self._result_with(data_warnings=("[range_quality_gaps] 2024-01-02-2024-01-03: 1 of 2",))
        )

        assert vm.state.credibility_level == "unreliable"
        assert Message("backtest_warn_range_quality_unverified") not in vm.state.warnings

    @pytest.mark.asyncio
    async def test_benchmark_absent_marks_unreliable(self):
        """MAJOR-01 验证方式②: 基准缺失判 unreliable。

        覆盖两条路径：结构化 `[benchmark_data_absent]` 前缀（category 映射）；
        以及历史无前缀字符串经 fail-closed 白名单 `benchmark` 关键词兜底。
        """
        vm = await self._exec_backtest(self._result_with(data_warnings=("[benchmark_data_absent] 2024-01-02: 基准缺",)))
        assert vm.state.credibility_level == "unreliable"

        vm2 = await self._exec_backtest(self._result_with(data_warnings=("benchmark data missing for 000300.SH",)))
        assert vm2.state.credibility_level == "unreliable"

    @pytest.mark.asyncio
    async def test_termination_warning_marks_unreliable(self):
        """MAJOR-01 决策⑤: termination（portfolio_wiped_out 爆仓）判 unreliable。"""
        vm = await self._exec_backtest(self._result_with(data_warnings=("[portfolio_wiped_out] 2024-01-02: wiped",)))
        assert vm.state.credibility_level == "unreliable"
        assert vm.state.warnings == (Message("backtest_warn_termination", {"count": 1}),)

    @pytest.mark.asyncio
    async def test_performance_path_warning_not_unreliable(self):
        """MAJOR-01 决策⑤: 仅 performance_path（慢路径）不升级到 unreliable。"""
        vm = await self._exec_backtest(self._result_with(data_warnings=("[preload_range_too_wide] 2024-01-02: slow",)))
        assert vm.state.credibility_level == "ok"
        assert vm.state.warnings == (Message("backtest_warn_perf_path", {"count": 1}),)

    @pytest.mark.asyncio
    async def test_performance_path_with_skipped_is_degraded(self):
        """MAJOR-01 决策⑤: performance_path + 仅 skipped → degraded（不 unreliable）。"""
        vm = await self._exec_backtest(
            self._result_with(
                data_warnings=("[range_preload_failed] 2024-01-02: slow",),
                skipped_orders=pl.DataFrame({"a": [1]}),
            )
        )
        assert vm.state.credibility_level == "degraded"

    @pytest.mark.asyncio
    async def test_legacy_noise_warning_not_unreliable(self):
        """MAJOR-01 决策⑤: 旧撮合噪音（无前缀、无白名单关键词）不判 unreliable。"""
        vm = await self._exec_backtest(self._result_with(data_warnings=("20240102: 600001 buy skipped(up_limit)",)))
        assert vm.state.credibility_level == "ok"
        assert vm.state.warnings == ()

    @pytest.mark.asyncio
    async def test_empty_signal_days_hint_only(self):
        """MAJOR-01 决策⑦: empty_signal_days>0 仅追加次级提示，不独立驱动 degraded。"""
        vm = await self._exec_backtest(self._result_with(metrics={"empty_signal_days": 3, "sharpe_ratio": 1.0}))
        assert vm.state.credibility_level == "ok"
        assert vm.state.warnings == (Message("backtest_warn_empty_signal_days", {"count": 3}),)

    @pytest.mark.asyncio
    async def test_failed_signal_dates_marks_unreliable(self):
        """UX-01: 策略执行失败交易日标记 unreliable，failed_date_count 正确。"""
        vm = await self._exec_backtest(self._result_with(failed_signal_dates=({"date": "20240102", "error": "x"},)))

        assert vm.state.credibility_level == "unreliable"
        assert vm.state.failed_date_count == 1
        assert vm.state.warnings == (Message("backtest_warn_failed_dates", {"count": 1}),)

    @pytest.mark.asyncio
    async def test_skipped_orders_marks_degraded(self):
        """UX-01: 仅被跳过订单时标记 degraded（无数据/执行失败告警不升 unreliable）。"""
        vm = await self._exec_backtest(self._result_with(skipped_orders=pl.DataFrame({"a": [1]})))

        assert vm.state.credibility_level == "degraded"
        assert vm.state.skipped_order_count == 1
        assert vm.state.warnings == (Message("backtest_warn_skipped_orders", {"count": 1}),)

    @pytest.mark.asyncio
    async def test_failed_details_extracted(self):
        """UX-01 细化: 策略执行失败日期明细写入 failed_details (date 或 str 日期均可)。"""
        vm = await self._exec_backtest(
            self._result_with(
                failed_signal_dates=({"date": date(2024, 3, 1), "error": "e1"}, {"date": "20240102", "error": "e2"})
            )
        )

        assert vm.state.failed_details == (("2024-03-01", "e1"), ("20240102", "e2"))
        assert vm.state.failed_date_count == 2

    @pytest.mark.asyncio
    async def test_failed_details_capped_with_overflow_message(self):
        """UX-01 细化: 失败日期超过上限时, 明细截断且追加溢出计数文案。"""
        many = tuple({"date": f"202401{i:02d}", "error": "x"} for i in range(25))
        vm = await self._exec_backtest(self._result_with(failed_signal_dates=many))

        assert len(vm.state.failed_details) == 20
        assert vm.state.warnings[-1] == Message("backtest_warn_more_days", {"count": 5})

    @pytest.mark.asyncio
    async def test_skipped_reasons_grouped_by_known_reason(self):
        """UX-01 细化: 跳过订单按 reason 汇总为 (i18n key, 笔数)。"""
        skipped = pl.DataFrame({"reason": ["no_quote", "no_quote", "down_limit"]})
        vm = await self._exec_backtest(self._result_with(skipped_orders=skipped))

        assert sorted(vm.state.skipped_reasons) == [
            ("backtest_skip_down_limit", 1),
            ("backtest_skip_no_quote", 2),
        ]

    @pytest.mark.asyncio
    async def test_skipped_lot_size_indivisible_mapped_to_i18n(self):
        """BT-05: lot_size_indivisible reason 映射到专用 i18n key（不落未知原因）。"""
        skipped = pl.DataFrame({"reason": ["lot_size_indivisible", "lot_size_indivisible", "lot_size_indivisible"]})
        vm = await self._exec_backtest(self._result_with(skipped_orders=skipped))

        assert vm.state.skipped_reasons == (("backtest_skip_lot_size_indivisible", 3),)

    @pytest.mark.asyncio
    async def test_skipped_missing_qfq_ratio_mapped_to_i18n(self):
        """D4-09: missing_qfq_ratio 映射到专用 i18n key（不落兜底「其他原因」）。"""
        skipped = pl.DataFrame({"reason": ["missing_qfq_ratio", "missing_qfq_ratio"]})
        vm = await self._exec_backtest(self._result_with(skipped_orders=skipped))

        assert vm.state.skipped_reasons == (("backtest_skip_missing_qfq_ratio", 2),)

    @pytest.mark.asyncio
    async def test_skipped_unknown_reason_mapped_and_merged(self):
        """UX-01 细化: 未知 reason 归并到通用 key, 避免产生多个无归属条目。"""
        skipped = pl.DataFrame({"reason": ["foo_unknown", "bar_unknown"]})
        vm = await self._exec_backtest(self._result_with(skipped_orders=skipped))

        assert vm.state.skipped_reasons == (("backtest_skip_unknown", 2),)

    @pytest.mark.asyncio
    async def test_clean_result_has_no_detail(self):
        """UX-01 细化: 无告警结果不产出任何明细字段。"""
        vm = await self._exec_backtest(self._result_with())

        assert vm.state.failed_details == ()
        assert vm.state.skipped_reasons == ()

    @pytest.mark.asyncio
    async def test_skipped_without_reason_column_produces_no_detail(self):
        """UX-01 细化: 缺失 reason 列的最小构造表不产出跳过明细 (兼容既有测试表)。"""
        vm = await self._exec_backtest(self._result_with(skipped_orders=pl.DataFrame({"a": [1]})))

        assert vm.state.skipped_reasons == ()

    @pytest.mark.asyncio
    async def test_run_backtest_progress_callback(self):
        """测试回测进度回调。"""
        vm = BacktestViewModel()

        async def service_run(**kwargs):
            progress_cb = kwargs.get("progress_callback")
            if progress_cb:
                progress_cb(0.5, Message("halfway"))
            return MagicMock(
                duration_ms=500,
                metrics={"sharpe_ratio": 2.0},
                nav_curve=pl.DataFrame({"trade_date": [], "nav": []}),
                ic_series=pl.Series([]),
                ic_dates=pl.Series([], dtype=pl.Date),
                benchmark_returns=pl.Series([]),
                data_warnings=(),
                skipped_orders=pl.DataFrame(),
                failed_signal_dates=(),
            )

        vm.service.run_backtest = AsyncMock(side_effect=service_run)

        snapshots: list = []
        vm.subscribe(lambda s: snapshots.append(s))

        captured_factory: Callable[[str], Awaitable[Any]] | None = None

        def capture_submit(name, task_type, coroutine_factory, cancellable=False, **kwargs):
            nonlocal captured_factory
            captured_factory = coroutine_factory
            return "task_456"

        config = BacktestConfig(start_date=date(2024, 1, 1), end_date=date(2024, 12, 31))

        with (
            patch("ui.viewmodels.backtest_view_model.TaskManager") as mock_tm_cls,
            patch("ui.viewmodels.backtest_view_model.get_strategy_registry") as mock_registry,
        ):
            mock_tm = MagicMock(spec=TaskManager)
            mock_tm.submit_task = MagicMock(side_effect=capture_submit)
            mock_tm.update_progress = MagicMock()
            mock_tm_cls.return_value = mock_tm
            mock_registry.return_value = {"test_strategy": MagicMock(__name__="TestStrategy", supports_ai=False)}

            await vm.run_backtest("test_strategy", config)

        assert captured_factory is not None
        await captured_factory(task_id="task_456")

        progress_snapshots = [s for s in snapshots if s.progress == 0.5]
        assert len(progress_snapshots) >= 1
        assert progress_snapshots[-1].progress_message is not None
        assert progress_snapshots[-1].progress_message.key == "halfway"
        assert progress_snapshots[-1].progress_message.params == {}

    @pytest.mark.asyncio
    async def test_run_backtest_exception_path(self):
        """测试回测执行异常路径。"""
        vm = BacktestViewModel()
        vm.service.run_backtest = AsyncMock(side_effect=RuntimeError("strategy crashed"))

        snapshots: list = []
        vm.subscribe(lambda s: snapshots.append(s))

        captured_factory: Callable[[str], Awaitable[Any]] | None = None

        def capture_submit(name, task_type, coroutine_factory, cancellable=False, **kwargs):
            nonlocal captured_factory
            captured_factory = coroutine_factory
            return "task_789"

        config = BacktestConfig(start_date=date(2024, 1, 1), end_date=date(2024, 12, 31))

        with (
            patch("ui.viewmodels.backtest_view_model.TaskManager") as mock_tm_cls,
            patch("ui.viewmodels.backtest_view_model.get_strategy_registry") as mock_registry,
        ):
            mock_tm = MagicMock(spec=TaskManager)
            mock_tm.submit_task = MagicMock(side_effect=capture_submit)
            mock_tm_cls.return_value = mock_tm
            mock_registry.return_value = {"test_strategy": MagicMock(__name__="TestStrategy", supports_ai=False)}

            await vm.run_backtest("test_strategy", config)

        assert captured_factory is not None
        with pytest.raises(RuntimeError, match="strategy crashed"):
            await captured_factory(task_id="task_789")

        assert vm.state.is_running is False
        assert vm.state.status_color == "error"
        # F3-11: 异常路径显式终态 progress=0.0（清空避免 UI 残留文案）
        assert vm.state.progress == 0.0
        assert vm.state.progress_message is None
        assert vm.state.error_detail is not None
        # error_detail 应为脱敏后的错误信息 (包含原始消息文本)
        assert "strategy crashed" in vm.state.error_detail
        # Both starting (info) and failed (error) states were observed
        assert any(s.status_color == "info" for s in snapshots)
        assert any(s.status_color == "error" for s in snapshots)

    @pytest.mark.asyncio
    async def test_run_backtest_error_detail_is_sanitized(self):
        """Task 11.4: 失败时 error_detail 经 DataSanitizer 脱敏 (路径/密钥被替换)."""
        vm = BacktestViewModel()
        vm.service.run_backtest = AsyncMock(
            side_effect=RuntimeError("failed at C:\\Users\\secret\\token\\cache.db"),
        )

        captured_factory: Callable[[str], Awaitable[Any]] | None = None

        def capture_submit(name, task_type, coroutine_factory, cancellable=False, **kwargs):
            nonlocal captured_factory
            captured_factory = coroutine_factory
            return "task_san"

        config = BacktestConfig(start_date=date(2024, 1, 1), end_date=date(2024, 12, 31))

        with (
            patch("ui.viewmodels.backtest_view_model.TaskManager") as mock_tm_cls,
            patch("ui.viewmodels.backtest_view_model.get_strategy_registry") as mock_registry,
        ):
            mock_tm = MagicMock(spec=TaskManager)
            mock_tm.submit_task = MagicMock(side_effect=capture_submit)
            mock_tm_cls.return_value = mock_tm
            mock_registry.return_value = {"test_strategy": MagicMock(__name__="TestStrategy", supports_ai=False)}

            await vm.run_backtest("test_strategy", config)

        assert captured_factory is not None
        with pytest.raises(RuntimeError, match="failed at"):
            await captured_factory(task_id="task_san")

        assert vm.state.error_detail is not None
        # Windows 路径应被脱敏为 <PATH>
        assert "C:\\Users\\secret\\token\\cache.db" not in vm.state.error_detail
        assert "<PATH>" in vm.state.error_detail

    @pytest.mark.asyncio
    async def test_run_backtest_error_detail_cleared_on_retry_after_failure(self):
        """Task 11.4: 失败后重新运行成功时 error_detail 被清空."""
        vm, mock_result = self._make_vm_with_mocks()

        captured_factory: Callable[[str], Awaitable[Any]] | None = None

        def capture_submit(name, task_type, coroutine_factory, cancellable=False, **kwargs):
            nonlocal captured_factory
            captured_factory = coroutine_factory
            return "task_retry"

        config = BacktestConfig(start_date=date(2024, 1, 1), end_date=date(2024, 12, 31))

        with (
            patch("ui.viewmodels.backtest_view_model.TaskManager") as mock_tm_cls,
            patch("ui.viewmodels.backtest_view_model.get_strategy_registry") as mock_registry,
        ):
            mock_tm = MagicMock(spec=TaskManager)
            mock_tm.submit_task = MagicMock(side_effect=capture_submit)
            mock_tm_cls.return_value = mock_tm
            mock_registry.return_value = {"test_strategy": MagicMock(__name__="TestStrategy", supports_ai=False)}

            # 第一次: 失败
            vm.service.run_backtest = AsyncMock(side_effect=RuntimeError("first fail"))
            await vm.run_backtest("test_strategy", config)
            assert captured_factory is not None
            with pytest.raises(RuntimeError, match="first fail"):
                await captured_factory(task_id="task_retry")
            assert vm.state.error_detail is not None

            # 第二次: 成功
            vm.service.run_backtest = AsyncMock(return_value=mock_result)
            await vm.run_backtest("test_strategy", config)
            assert captured_factory is not None
            await captured_factory(task_id="task_retry")
            assert vm.state.error_detail is None

    @pytest.mark.asyncio
    async def test_run_backtest_task_rejected(self):
        """测试 TaskManager 拒绝任务（返回 None）。"""
        vm, _ = self._make_vm_with_mocks()

        config = BacktestConfig(start_date=date(2024, 1, 1), end_date=date(2024, 12, 31))

        with (
            patch("ui.viewmodels.backtest_view_model.TaskManager") as mock_tm_cls,
            patch("ui.viewmodels.backtest_view_model.get_strategy_registry") as mock_registry,
        ):
            mock_tm = MagicMock(spec=TaskManager)
            mock_tm.submit_task = MagicMock(return_value=None)
            mock_tm_cls.return_value = mock_tm
            mock_registry.return_value = {"test_strategy": MagicMock(__name__="TestStrategy", supports_ai=False)}

            await vm.run_backtest("test_strategy", config)

        assert vm.state.is_running is False
        assert vm.state.status_color == "warning"

    @pytest.mark.asyncio
    async def test_run_backtest_sets_running_state(self):
        """测试回测运行状态管理。"""
        vm, _ = self._make_vm_with_mocks()

        config = BacktestConfig(start_date=date(2024, 1, 1), end_date=date(2024, 12, 31))

        with (
            patch("ui.viewmodels.backtest_view_model.TaskManager") as mock_tm_cls,
            patch("ui.viewmodels.backtest_view_model.get_strategy_registry") as mock_registry,
        ):
            mock_tm = MagicMock(spec=TaskManager)
            mock_tm.submit_task = MagicMock(return_value="task_001")
            mock_tm_cls.return_value = mock_tm
            mock_registry.return_value = {"test_strategy": MagicMock(__name__="TestStrategy", supports_ai=False)}

            await vm.run_backtest("test_strategy", config)

        assert vm.state.is_running is True
        assert vm.state.metrics == ()
        assert vm.state.status_color == "info"
        assert vm.state.progress == 0.0

    @pytest.mark.asyncio
    async def test_run_backtest_no_callbacks(self):
        """测试无订阅时回测不报错。"""
        vm, _ = self._make_vm_with_mocks()

        config = BacktestConfig(start_date=date(2024, 1, 1), end_date=date(2024, 12, 31))

        with (
            patch("ui.viewmodels.backtest_view_model.TaskManager") as mock_tm_cls,
            patch("ui.viewmodels.backtest_view_model.get_strategy_registry") as mock_registry,
        ):
            mock_tm = MagicMock(spec=TaskManager)
            mock_tm.submit_task = MagicMock(return_value="task_002")
            mock_tm_cls.return_value = mock_tm
            mock_registry.return_value = {"test_strategy": MagicMock(__name__="TestStrategy", supports_ai=False)}

            await vm.run_backtest("test_strategy", config)

        assert vm.state.is_running is True

    @pytest.mark.asyncio
    async def test_run_backtest_exception_no_callbacks(self):
        """测试无订阅时回测异常不报错。"""
        vm = BacktestViewModel()
        vm.service.run_backtest = AsyncMock(side_effect=ValueError("config error"))

        config = BacktestConfig(start_date=date(2024, 1, 1), end_date=date(2024, 12, 31))

        captured_factory: Callable[[str], Awaitable[Any]] | None = None

        def capture_submit(name, task_type, coroutine_factory, cancellable=False, **kwargs):
            nonlocal captured_factory
            captured_factory = coroutine_factory
            return "task_err"

        with (
            patch("ui.viewmodels.backtest_view_model.TaskManager") as mock_tm_cls,
            patch("ui.viewmodels.backtest_view_model.get_strategy_registry") as mock_registry,
        ):
            mock_tm = MagicMock(spec=TaskManager)
            mock_tm.submit_task = MagicMock(side_effect=capture_submit)
            mock_tm_cls.return_value = mock_tm
            mock_registry.return_value = {"test_strategy": MagicMock(__name__="TestStrategy", supports_ai=False)}

            await vm.run_backtest("test_strategy", config)

        assert captured_factory is not None
        with pytest.raises(ValueError, match="config error"):
            await captured_factory(task_id="task_err")

        assert vm.state.is_running is False

    @pytest.mark.asyncio
    async def test_progress_not_updated_after_task_cancellation(self):
        """测试任务取消后进度回调不更新状态。"""
        vm = BacktestViewModel()

        captured_progress_cb: Callable[[float, Message], None] | None = None

        async def service_run(**kwargs):
            nonlocal captured_progress_cb
            captured_progress_cb = kwargs.get("progress_callback")
            if captured_progress_cb:
                captured_progress_cb(0.3, Message("test_progress"))
            raise asyncio.CancelledError()

        vm.service.run_backtest = AsyncMock(side_effect=service_run)

        snapshots: list = []
        vm.subscribe(lambda s: snapshots.append(s))

        captured_factory: Callable[[str], Awaitable[Any]] | None = None

        def capture_submit(name, task_type, coroutine_factory, cancellable=False, **kwargs):
            nonlocal captured_factory
            captured_factory = coroutine_factory
            return "task_cancel"

        config = BacktestConfig(start_date=date(2024, 1, 1), end_date=date(2024, 12, 31))

        with (
            patch("ui.viewmodels.backtest_view_model.TaskManager") as mock_tm_cls,
            patch("ui.viewmodels.backtest_view_model.get_strategy_registry") as mock_registry,
        ):
            mock_tm = MagicMock(spec=TaskManager)
            mock_tm.submit_task = MagicMock(side_effect=capture_submit)
            mock_tm.update_progress = MagicMock()
            mock_tm_cls.return_value = mock_tm
            mock_registry.return_value = {"test_strategy": MagicMock(__name__="TestStrategy", supports_ai=False)}

            await vm.run_backtest("test_strategy", config)

        assert captured_factory is not None

        # Execute the coroutine — CancelledError propagates
        with pytest.raises(asyncio.CancelledError):
            await captured_factory(task_id="task_cancel")

        # After cancellation, is_running must be False
        assert vm.state.is_running is False
        # Result must remain None (no partial result)
        assert vm.state.metrics == ()

        # F3-11: 取消路径显式终态 progress=0.0（清空避免 UI 残留文案）
        assert vm.state.progress == 0.0
        assert vm.state.progress_message is None

        # Simulate a late progress callback after cancellation
        if captured_progress_cb:
            captured_progress_cb(0.8, "late update")

        # The late callback should NOT have updated state — is_running is False,
        # meaning the guard in _progress_callback prevented the update
        assert vm.state.progress == 0.0
        assert vm.state.progress_message != Message("late update")

    @pytest.mark.asyncio
    async def test_run_backtest_failure_reverts_state_properly(self):
        """测试回测执行失败后状态正确恢复。"""
        vm = BacktestViewModel()
        vm.service.run_backtest = AsyncMock(side_effect=RuntimeError("strategy crashed"))

        snapshots: list = []
        vm.subscribe(lambda s: snapshots.append(s))

        captured_factory: Callable[[str], Awaitable[Any]] | None = None

        def capture_submit(name, task_type, coroutine_factory, cancellable=False, **kwargs):
            nonlocal captured_factory
            captured_factory = coroutine_factory
            return "task_fail"

        config = BacktestConfig(start_date=date(2024, 1, 1), end_date=date(2024, 12, 31))

        with (
            patch("ui.viewmodels.backtest_view_model.TaskManager") as mock_tm_cls,
            patch("ui.viewmodels.backtest_view_model.get_strategy_registry") as mock_registry,
        ):
            mock_tm = MagicMock(spec=TaskManager)
            mock_tm.submit_task = MagicMock(side_effect=capture_submit)
            mock_tm_cls.return_value = mock_tm
            mock_registry.return_value = {"test_strategy": MagicMock(__name__="TestStrategy", supports_ai=False)}

            await vm.run_backtest("test_strategy", config)

        assert captured_factory is not None
        with pytest.raises(RuntimeError, match="strategy crashed"):
            await captured_factory(task_id="task_fail")

        # Verify state reverts properly
        assert vm.state.is_running is False
        assert vm.state.metrics == ()
        # Verify status was set to error
        assert vm.state.status_color == "error"
        assert vm.state.status_message is not None
        assert vm.state.status_message.key == "backtest_failed"
        # F3-11: 失败路径显式终态 progress=0.0（清空避免 UI 残留文案）
        assert vm.state.progress == 0.0
        assert vm.state.progress_message is None

    # --- UIR-F11-003: 月表缺失值不得在 VM 映射时伪装成 0 ---

    @staticmethod
    def _engine_for_period_stats() -> VectorBacktestEngine:
        """构造仅用于 _calc_period_stats/_calc_benchmark_returns 的引擎（不启动回测）。"""
        engine = VectorBacktestEngine.__new__(VectorBacktestEngine)
        engine.config = BacktestConfig(start_date=date(2024, 1, 1), end_date=date(2024, 1, 31))
        return engine

    def test_period_stats_rows_keep_none_benchmark_and_excess(self):
        """Given monthly=.1、benchmark/excess=None → state 两项保持 None（不填 0）。"""
        period_df = pl.DataFrame(
            {
                "year_month": ["2024-01"],
                "monthly_return": [0.1],
                "benchmark_return": [None],
                "excess_return": [None],
            },
            schema_overrides={"benchmark_return": pl.Float64, "excess_return": pl.Float64},
        )

        rows = _to_period_stats_rows(period_df)

        assert rows == (("2024-01", 0.1, None, None),)

    def test_period_stats_rows_keep_real_zero(self):
        """基准/超额真实为 0 → 映射仍为 0.0（不得与缺失混淆）。"""
        period_df = pl.DataFrame(
            {
                "year_month": ["2024-01"],
                "monthly_return": [0.0],
                "benchmark_return": [0.0],
                "excess_return": [0.0],
            }
        )

        rows = _to_period_stats_rows(period_df)

        assert rows == (("2024-01", 0.0, 0.0, 0.0),)
        assert all(v is not None for v in rows[0][1:])

    def test_optional_ratio_rejects_non_finite(self):
        """NaN/inf 视为未测量 → None；有效数值与 0 原样保留。"""
        assert _optional_ratio(None) is None
        assert _optional_ratio(float("nan")) is None
        assert _optional_ratio(float("inf")) is None
        assert _optional_ratio("bad") is None
        assert _optional_ratio(0.0) == 0.0
        assert _optional_ratio(0.25) == pytest.approx(0.25)

    def test_period_stats_rows_old_history_missing_columns(self):
        """旧历史缺 benchmark/excess 列 → None（不得因 r.get 默认 0 伪装零收益）。"""
        period_df = pl.DataFrame({"year_month": ["2024-01"], "monthly_return": [0.1]})

        rows = _to_period_stats_rows(period_df)

        assert rows == (("2024-01", 0.1, None, None),)

    @pytest.mark.asyncio
    async def test_engine_missing_benchmark_month_survives_to_state_with_warning(self):
        """真实引擎整月基准缺失 → 月表 None 贯穿到 state，且全局告警仍为 unreliable。"""
        engine = self._engine_for_period_stats()
        trade_dates = [date(2024, 1, 2), date(2024, 1, 3)]
        bench_returns, warning = engine._calc_benchmark_returns(pl.DataFrame(), trade_dates)
        assert warning is not None
        assert warning.warning_type == "benchmark_data_absent"

        period_df = engine._calc_period_stats(
            pl.Series([1.0, 1.05]),
            pl.Series([0.0, 0.05]),
            bench_returns,
            trade_dates,
        )
        result = self._result_with(period_stats=period_df, data_warnings=(warning,))

        vm = await self._exec_backtest_with_strategy(MagicMock(supports_ai=False), result=result)

        year_month, monthly, bench, excess = vm.state.period_stats[0]
        assert year_month == "2024-01"
        assert monthly == pytest.approx(0.05)
        assert bench is None, "整月基准缺失不得在 VM 映射时变为 0.0"
        assert excess is None
        assert vm.state.credibility_level == "unreliable"
        assert Message("backtest_warn_data_quality", {"count": 1}) in vm.state.warnings

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("persist_arg", "expected_persist"),
        [(None, True), (True, True), (False, False)],
        ids=["default", "explicit_true", "explicit_false"],
    )
    async def test_run_backtest_forwards_persist_flag_to_service(self, persist_arg, expected_persist):
        """BT-01: run_backtest 的 persist 必须原样透传给 service（默认 True）。

        persist=False 属临时回测，不得落库，也不得凭空产生「未落库失败」告警。
        """
        result = self._result_with(run_id="run-persist")

        class _SpyService:
            """DI spy: 记录 service 调用参数，仅 persist=True 时模拟落库。"""

            def __init__(self) -> None:
                self.calls: list[dict[str, Any]] = []
                self.persisted: list[str] = []

            async def run_backtest(self, **kwargs: Any):
                self.calls.append(kwargs)
                if kwargs.get("persist", True):
                    self.persisted.append(kwargs["strategy_key"])
                return result

        spy = _SpyService()
        vm = BacktestViewModel(service=cast(BacktestService, spy))

        captured_factory: Callable[..., Awaitable[Any]] | None = None

        def capture_submit(name, task_type, coroutine_factory, cancellable=False, **kwargs):
            nonlocal captured_factory
            captured_factory = coroutine_factory
            return "task_persist"

        config = BacktestConfig(start_date=date(2024, 1, 1), end_date=date(2024, 12, 31))

        with (
            patch("ui.viewmodels.backtest_view_model.TaskManager") as mock_tm_cls,
            patch("ui.viewmodels.backtest_view_model.get_strategy_registry") as mock_registry,
        ):
            mock_tm = MagicMock(spec=TaskManager)
            mock_tm.submit_task = MagicMock(side_effect=capture_submit)
            mock_tm_cls.return_value = mock_tm
            mock_registry.return_value = {"test_strategy": MagicMock(__name__="TestStrategy", supports_ai=False)}
            if persist_arg is None:
                await vm.run_backtest("test_strategy", config)
            else:
                await vm.run_backtest("test_strategy", config, persist=persist_arg)

            assert captured_factory is not None
            await captured_factory(task_id="task_persist")

        assert spy.calls[-1]["persist"] is expected_persist
        assert spy.calls[-1]["strategy_key"] == "test_strategy"
        assert spy.calls[-1]["config"] is config
        if expected_persist:
            assert spy.persisted == ["test_strategy"]
        else:
            assert spy.persisted == []
            assert vm.state.credibility_level == "ok"
            assert vm.state.warnings == ()
            assert all(m.key != "backtest_warn_persist_failed" for m in vm.state.warnings)
            assert vm.state.status_color == "success"


class TestBacktestViewModelCoverageGaps:
    """补充测试：覆盖剩余未覆盖分支/行（显式 service 注入、unsubscribe、_cancel_check）。"""

    def test_init_with_explicit_service_skips_default_factory(self):
        """显式注入 service 时，VM 应直接使用该 service，跳过默认 engine_factory 装配。

        覆盖 __init__ 中 `if service is None` 的 false 分支（行 61->78）。
        """
        mock_service = MagicMock()
        vm = BacktestViewModel(service=mock_service)

        assert vm.service is mock_service

    def test_subscribe_unsubscribe_removes_callback(self):
        """subscribe 返回的 unsubscribe 函数应从订阅列表移除回调，后续状态变更不再通知。

        覆盖 _unsubscribe 函数体（行 94-95）。
        """
        vm = BacktestViewModel()
        snapshots: list = []

        def cb(s):  # noqa: ANN001
            snapshots.append(s)

        unsubscribe = vm.subscribe(cb)

        vm._set_state(is_running=True)
        assert len(snapshots) == 1

        unsubscribe()

        vm._set_state(is_running=False)
        # 取消订阅后不再收到通知
        assert len(snapshots) == 1
        assert vm._subscribers == []

    def test_subscribe_unsubscribe_idempotent(self):
        """unsubscribe 重复调用不应抛异常（callback 已移除时跳过 remove）。

        覆盖 _unsubscribe 中 `if callback in self._subscribers` 的 false 分支。
        """
        vm = BacktestViewModel()

        def cb(s):  # noqa: ANN001
            pass

        unsubscribe = vm.subscribe(cb)

        unsubscribe()
        # 第二次调用：callback 已不在列表，不应抛异常
        unsubscribe()

        assert vm._subscribers == []

    @pytest.mark.asyncio
    async def test_run_backtest_invokes_cancel_check(self):
        """_execute_backtest 应将 _cancel_check 传给 service.run_backtest，且该回调委托给 TaskManager.is_cancelled。

        覆盖 _cancel_check 函数体（行 207）。验证 cancel_check 回调被 service 调用后，
        正确委托给 TaskManager().is_cancelled(task_id)。
        """
        vm = BacktestViewModel()

        captured_cancel_check: Callable[[], bool] | None = None

        async def service_run(**kwargs):
            nonlocal captured_cancel_check
            captured_cancel_check = kwargs.get("cancel_check")
            # 调用 cancel_check 验证其委托行为
            assert captured_cancel_check is not None
            result = captured_cancel_check()
            assert result is False
            return MagicMock(
                duration_ms=100,
                metrics={"sharpe_ratio": 1.0},
                nav_curve=pl.DataFrame({"trade_date": [], "nav": []}),
                ic_series=pl.Series([]),
                ic_dates=pl.Series([], dtype=pl.Date),
                benchmark_returns=pl.Series([]),
                data_warnings=(),
                skipped_orders=pl.DataFrame(),
                failed_signal_dates=(),
            )

        vm.service.run_backtest = AsyncMock(side_effect=service_run)

        captured_factory: Callable[..., Awaitable[Any]] | None = None

        def capture_submit(name, task_type, coroutine_factory, cancellable=False, **kwargs):
            nonlocal captured_factory
            captured_factory = coroutine_factory
            return "task_cancel_check"

        config = BacktestConfig(start_date=date(2024, 1, 1), end_date=date(2024, 12, 31))

        with (
            patch("ui.viewmodels.backtest_view_model.TaskManager") as mock_tm_cls,
            patch("ui.viewmodels.backtest_view_model.get_strategy_registry") as mock_registry,
        ):
            mock_tm = MagicMock(spec=TaskManager)
            mock_tm.submit_task = MagicMock(side_effect=capture_submit)
            mock_tm.is_cancelled = MagicMock(return_value=False)
            mock_tm_cls.return_value = mock_tm
            mock_registry.return_value = {"test_strategy": MagicMock(__name__="TestStrategy", supports_ai=False)}

            await vm.run_backtest("test_strategy", config)

            assert captured_factory is not None
            # 必须在 patch 作用域内执行，因为 _cancel_check 内部会再次调用 TaskManager()
            await captured_factory(task_id="task_cancel_check")

            # 验证 cancel_check 已委托给 TaskManager.is_cancelled
            mock_tm.is_cancelled.assert_called_once_with("task_cancel_check")


class TestBacktestStateEquality:
    """BacktestState 自定义 __eq__/__hash__ 合约测试。

    自定义 equality 的目的（frozen dataclass + L771 合规 + spec.md use_state setter 安全性）:
    - result 字段用 identity 比较，避免 BacktestResult.__eq__ 触发 DataFrame __eq__ 抛 TypeError
    - 非 BacktestState 类型返回 NotImplemented（Python 数据模型约定，让反射比较生效）
    - 自定义 __eq__ 会 disable 默认 __hash__，必须显式重定义才能保持 hashable
    """

    def test_eq_returns_not_implemented_for_non_backtest_state(self):
        """非 BacktestState 类型应返回 NotImplemented（不抛异常）。

        覆盖行 54-56: `if not isinstance(other, BacktestState): return NotImplemented`.
        """
        state = BacktestState()
        assert state.__eq__("not a state") is NotImplemented
        assert state.__eq__(123) is NotImplemented
        assert state.__eq__(None) is NotImplemented

    def test_eq_default_semantics_for_render_fields(self):
        """D11: 渲染就绪字段走 dataclass 默认 __eq__（frozen tuple 可哈希比较）。

        回归保障：若重引入 BacktestResult 领域对象并自定义 __eq__，本测试
        通过渲染字段（metrics/trades 等）差异即可捕获（D11 删除自定义 __eq__/__hash__）。
        """
        trade_a = TradeRow("20240101", "000001.SZ", "buy", 10.0, 100.0, 0.0)
        trade_b = TradeRow("20240101", "000002.SZ", "buy", 10.0, 100.0, 0.0)
        base = BacktestState(
            is_running=True,
            progress=0.5,
            progress_message=Message("prog"),
            status_message=Message("status"),
            status_color="info",
            metrics=(("sharpe_ratio", 1.2),),
            trades=(trade_a,),
            nav_curve=(1.0,),
            ic_series=(0.1,),
            period_stats=(("2024-01", 0.05, 0.03, 0.02),),
        )
        # 同一值 → ((默认 __eq__ 全字段比较)) 相等
        same = replace(base)
        assert base == same
        # 渲染字段任一差异 → 不等
        assert base != replace(base, metrics=(("sharpe_ratio", 1.5),))
        assert base != replace(base, trades=(trade_b,))
        assert base != replace(base, nav_curve=(2.0,))
        assert base != replace(base, ic_series=(0.2,))
        assert base != replace(base, period_stats=(("2024-02", 0.06, 0.04, 0.02),))
        # 其他字段仍参与比较
        assert base != replace(base, is_running=False)
        assert base != replace(base, error_detail="some detail")

    def test_state_is_hashable_with_render_fields(self):
        """D11: 全渲染字段可哈希 → dict key 可用（默认 dataclass __hash__）。"""
        trade = TradeRow("20240101", "000001.SZ", "buy", 10.0, 100.0, 0.0)
        state_a = BacktestState(
            is_running=True,
            progress=0.5,
            metrics=(("sharpe_ratio", 1.2),),
            trades=(trade,),
        )
        state_b = BacktestState(
            is_running=True,
            progress=0.5,
            metrics=(("sharpe_ratio", 1.2),),
            trades=(trade,),
        )

        assert hash(state_a) == hash(state_b)

        # 可作为 dict key（验证默认 __hash__ + __eq__ 一致性）
        d: dict = {state_a: "value"}
        assert d[state_b] == "value"


class TestBackgroundTaskLifecycle:
    """fire-and-forget 后台任务生命周期测试。

    覆盖 _on_background_task_done 三个分支（正常完成/cancelled/异常）
    与 dispose 取消未完成 background task 的孤儿防护（R.1.1）。
    """

    def test_on_background_task_done_normal_completion_discards_without_logging(self, caplog: pytest.LogCaptureFixture):
        """正常完成的任务：从 _background_tasks 移除且不记 error 日志。

        覆盖行 141 (`discard`) + 142-143 (`if task.cancelled(): return` false 分支)
        + 144-146 (`if exc is not None` false 分支).
        """
        import logging

        vm = BacktestViewModel()

        async def _noop() -> None:
            return None

        loop = asyncio.new_event_loop()
        try:
            asyncio.set_event_loop(loop)
            task = loop.create_task(_noop())
            vm._background_tasks.add(task)
            loop.run_until_complete(task)
            assert task.done()
            assert not task.cancelled()

            with caplog.at_level(logging.ERROR, logger="ui.viewmodels.backtest_view_model"):
                vm._on_background_task_done(task)

            assert task not in vm._background_tasks
            assert not any("Background task failed" in r.message for r in caplog.records)
        finally:
            loop.close()
            asyncio.set_event_loop(None)

    def test_on_background_task_done_cancelled_does_not_log_error(self, caplog: pytest.LogCaptureFixture):
        """被取消的任务：不记录 error 日志（R2 — CancelledError 是正常取消传播）。

        覆盖行 142-143 (`if task.cancelled(): return` true 分支).
        """
        import logging

        vm = BacktestViewModel()

        async def _hang() -> None:
            await asyncio.Event().wait()  # 永不完成

        loop = asyncio.new_event_loop()
        try:
            asyncio.set_event_loop(loop)
            task = loop.create_task(_hang())
            vm._background_tasks.add(task)
            task.cancel()
            try:
                loop.run_until_complete(task)
            except asyncio.CancelledError:
                pass
            assert task.cancelled()

            with caplog.at_level(logging.ERROR, logger="ui.viewmodels.backtest_view_model"):
                vm._on_background_task_done(task)

            assert task not in vm._background_tasks
            assert not any("Background task failed" in r.message for r in caplog.records)
        finally:
            loop.close()
            asyncio.set_event_loop(None)

    def test_on_background_task_done_with_exception_logs_error(self, caplog: pytest.LogCaptureFixture):
        """抛异常的任务：记录 error 日志并读取异常（避免 'Task exception was never retrieved'）。

        覆盖行 144-146 (`exc = task.exception(); if exc is not None: logger.error(...)`).
        """
        import logging

        vm = BacktestViewModel()

        async def _boom() -> None:
            raise RuntimeError("background task boom")

        loop = asyncio.new_event_loop()
        try:
            asyncio.set_event_loop(loop)
            task = loop.create_task(_boom())
            vm._background_tasks.add(task)
            try:
                loop.run_until_complete(task)
            except RuntimeError:
                pass
            assert task.done()
            assert not task.cancelled()

            with caplog.at_level(logging.ERROR, logger="ui.viewmodels.backtest_view_model"):
                vm._on_background_task_done(task)

            assert task not in vm._background_tasks
            assert any(
                "Background task failed" in r.message and "background task boom" in r.message for r in caplog.records
            )
        finally:
            loop.close()
            asyncio.set_event_loop(None)

    def test_dispose_cancels_pending_background_tasks(self):
        """dispose() 必须取消未完成的 background task（R.1.1 孤儿任务防护）。

        覆盖行 124-126 (`for t in list(self._background_tasks): if not t.done(): t.cancel()`).
        """
        vm = BacktestViewModel()

        # 注入一个未完成的 fake task（避免真实事件循环依赖）
        fake_task = MagicMock(spec=asyncio.Task)
        fake_task.done.return_value = False
        vm._background_tasks.add(fake_task)

        vm.dispose()

        fake_task.cancel.assert_called_once_with()
        # _background_tasks 不立即 clear（done_callback 负责移除，见 NOTE(lazy) L127-130）
        # 但 dispose 已对每个未完成任务调用 cancel()

    def test_dispose_skips_done_background_tasks(self):
        """dispose() 对已完成的 background task 不重复 cancel（幂等性）。"""
        vm = BacktestViewModel()

        done_task = MagicMock(spec=asyncio.Task)
        done_task.done.return_value = True
        vm._background_tasks.add(done_task)

        vm.dispose()

        done_task.cancel.assert_not_called()


class TestSplitterWidthPersistence:
    """splitter 宽度的读写委托测试（P1-1/P2-1: View 经 VM 读写 ConfigHandler）。

    覆盖 get_splitter_width/persist_splitter_width 的全部代码路径，
    包括 R16 关键路径：同步签名包裹异步写盘，避免 Flet 事件处理器阻塞。
    """

    def test_get_splitter_width_delegates_to_config_handler(self):
        """get_splitter_width 应委托给 ConfigHandler.get_typed 并返回其结果。

        覆盖行 155-157. 同时验证 default 透传（mock 返回值就是 default 时也透传）。
        """
        vm = BacktestViewModel()

        with patch("utils.config_handler.ConfigHandler.get_typed", return_value=250) as mock_get:
            result = vm.get_splitter_width("backtest.splitter.left_width", 200)

        mock_get.assert_called_once_with("backtest.splitter.left_width", int, 200)
        assert result == 250

    def test_persist_splitter_width_no_running_loop_is_noop(self):
        """无 running loop 时静默跳过（不抛 RuntimeError）。

        覆盖行 177-180 (`except RuntimeError: return`).
        这是测试环境/CLI 启动前的合法场景。
        """
        vm = BacktestViewModel()

        # 无 running loop：不应抛异常、不应创建 task
        with (
            patch("utils.config_handler.ConfigHandler.set_typed") as mock_set,
            patch("utils.thread_pool.ThreadPoolManager") as mock_tpm_cls,
        ):
            vm.persist_splitter_width("backtest.splitter.left_width", 300)

        mock_set.assert_not_called()
        mock_tpm_cls.assert_not_called()
        assert vm._background_tasks == set()

    def test_persist_splitter_width_creates_background_task_and_writes(
        self,
    ):
        """有 running loop 时创建 background task 并经 ThreadPoolManager 异步写盘。

        覆盖行 166-175 + 181-183: _persist 协程定义、ThreadPoolManager.run_async 提交、
        task 加入 _background_tasks、add_done_callback 注册.
        这是 R16 关键路径：同步签名 → 异步写盘，避免 Flet 事件处理器阻塞。
        """
        vm = BacktestViewModel()

        async def _run_test():
            with (
                patch("utils.config_handler.ConfigHandler.set_typed", return_value=True) as mock_set,
                patch("utils.thread_pool.ThreadPoolManager") as mock_tpm_cls,
            ):
                mock_tpm = MagicMock()
                mock_tpm.run_async = AsyncMock(return_value=None)
                mock_tpm_cls.return_value = mock_tpm

                vm.persist_splitter_width("backtest.splitter.left_width", 350)

                # task 应已加入 _background_tasks
                assert len(vm._background_tasks) == 1
                task = next(iter(vm._background_tasks))
                assert isinstance(task, asyncio.Task)
                assert task in vm._background_tasks

                # 等待 task 完成
                await task

                # 验证 ThreadPoolManager.run_async 被调用，传入 TaskType.IO + set_typed + 参数
                from utils.thread_pool import TaskType

                mock_tpm.run_async.assert_called_once_with(
                    TaskType.IO,
                    mock_set,
                    "backtest.splitter.left_width",
                    350,
                )
                mock_set.assert_not_called()  # 由 run_async 执行，不直接调用

            # task 完成后 done_callback 应将其从 _background_tasks 移除
            assert vm._background_tasks == set()

        asyncio.run(_run_test())

    def test_persist_splitter_width_swallows_exception_as_debug_log(self, caplog: pytest.LogCaptureFixture):
        """写盘失败时异常应被吞为 debug 日志（fire-and-forget 契约：不向调用方抛）。

        覆盖行 172-175 (`except CancelledError: raise; except Exception: logger.debug(...)`).
        """
        import logging

        vm = BacktestViewModel()

        async def _run_test():
            with (
                patch("utils.config_handler.ConfigHandler.set_typed", side_effect=OSError("disk full")),
                patch("utils.thread_pool.ThreadPoolManager") as mock_tpm_cls,
            ):
                mock_tpm = MagicMock()
                mock_tpm.run_async = AsyncMock(side_effect=OSError("disk full"))
                mock_tpm_cls.return_value = mock_tpm

                with caplog.at_level(logging.DEBUG, logger="ui.viewmodels.backtest_view_model"):
                    vm.persist_splitter_width("backtest.splitter.left_width", 400)
                    # 等待 background task 完成
                    await asyncio.gather(*vm._background_tasks, return_exceptions=True)

                # 验证异常被吞为 debug 日志，未抛到调用方
                assert any("persist_splitter_width failed" in r.message for r in caplog.records)

        asyncio.run(_run_test())

    def test_persist_splitter_width_propagates_cancelled_error(self):
        """CancelledError 不应被通用 except 吞没（R2 红线）。

        覆盖行 172-173 (`except asyncio.CancelledError: raise`).
        """
        vm = BacktestViewModel()

        async def _run_test():
            with (
                patch("utils.config_handler.ConfigHandler.set_typed"),
                patch("utils.thread_pool.ThreadPoolManager") as mock_tpm_cls,
            ):
                mock_tpm = MagicMock()
                mock_tpm.run_async = AsyncMock(side_effect=asyncio.CancelledError())
                mock_tpm_cls.return_value = mock_tpm

                vm.persist_splitter_width("backtest.splitter.left_width", 400)
                # CancelledError 应传播出 _persist，task 状态为 cancelled
                done, pending = await asyncio.wait(vm._background_tasks, return_when=asyncio.ALL_COMPLETED)
                assert len(done) == 1
                task = done.pop()
                assert task.cancelled()

        asyncio.run(_run_test())


class TestBacktestChartHelpers:
    """图表语境辅助纯函数测试。"""

    def test_to_date_strings_date_input(self):
        """date 对象格式化为 %Y-%m-%d。"""
        assert _to_date_strings([date(2024, 1, 2), date(2024, 3, 15)]) == ("2024-01-02", "2024-03-15")

    def test_to_date_strings_str_input_passthrough(self):
        """str 输入透明透传（不二次格式化）。"""
        assert _to_date_strings(["2024-01-02", "20240103"]) == ("2024-01-02", "20240103")

    def test_to_date_strings_empty_and_none(self):
        """空/None 输入返回空元组；None 元素被跳过。"""
        assert _to_date_strings([]) == ()
        assert _to_date_strings(None) == ()
        assert _to_date_strings([date(2024, 1, 2), None]) == ("2024-01-02",)

    def test_to_date_strings_polars_date_column(self):
        """polars Date 列 to_list() (datetime.date) 统一格式化。"""
        pl_dates = pl.Series([date(2024, 1, 2), date(2024, 1, 3)], dtype=pl.Date)
        assert _to_date_strings(pl_dates.to_list()) == ("2024-01-02", "2024-01-03")

    def test_build_benchmark_curve_zero_returns_is_flat(self):
        """全 0 收益 → 恒等曲线 = nav0 全程（与净值曲线对齐锚点）。"""
        assert _build_benchmark_curve(1_000_000.0, [0.0, 0.0, 0.0]) == (1_000_000.0, 1_000_000.0, 1_000_000.0)

    def test_build_benchmark_curve_increasing_returns(self):
        """递增序列数值正确（首项收益被跳过，因 bench[0] 已锚定 nav0）。"""
        # returns=[0.0, 0.1, 0.2] → bench=[nav0, nav0*1.1, nav0*1.1*1.2]
        curve = _build_benchmark_curve(100.0, [0.0, 0.1, 0.2])
        assert len(curve) == 3
        assert curve[0] == pytest.approx(100.0)
        assert curve[1] == pytest.approx(110.0)
        assert curve[2] == pytest.approx(132.0)

    def test_build_benchmark_curve_empty_returns(self):
        """空收益序列返回空元组。"""
        assert _build_benchmark_curve(100.0, []) == ()

    def test_build_benchmark_curve_single_return(self):
        """单元素收益序列返回 len=1（仅锚点）。"""
        assert _build_benchmark_curve(100.0, [0.0]) == (100.0,)

    def test_build_benchmark_curve_null_return_flat(self):
        """D1-M1: 基准缺失日 (None) 沿用上一净值，不崩溃。"""
        assert _build_benchmark_curve(100.0, [0.1, None, 0.1]) == pytest.approx((100.0, 100.0, 110.0))


class TestBacktestRunOwnership:
    """BT-02: 运行归属判定与终态兜底（取消-重提竞态 / 迟到回调 / submit 失败）。

    核心不变量：
    - 只有当前运行（``_task_id`` 归属）的回调可以写 state；旧任务迟到回调必须被丢弃。
    - 成功 / 失败 / 取消三条终态都必须复位 ``is_running`` 与 ``_task_id``。
    - 取消命令同步进入取消终态：TaskManager 在协程启动前取消（QUEUED→CANCELLED）
      时协程永不执行，不能依赖协程内的终态复位。
    """

    @staticmethod
    def _result(run_id: str, sharpe: float) -> MagicMock:
        """构造最小可用的成功回测结果（字段与 _execute_backtest 拆解路径对齐）。"""
        return MagicMock(
            duration_ms=100,
            run_id=run_id,
            metrics={"sharpe_ratio": sharpe},
            trades=pl.DataFrame(),
            period_stats=pl.DataFrame(),
            nav_curve=pl.DataFrame({"trade_date": [], "nav": []}),
            ic_series=pl.Series([]),
            ic_dates=pl.Series([], dtype=pl.Date),
            benchmark_returns=pl.Series([]),
            data_warnings=(),
            skipped_orders=pl.DataFrame(),
            failed_signal_dates=(),
            config=BacktestConfig(start_date=date(2024, 1, 1), end_date=date(2024, 12, 31)),
            strategy_name="test_strategy",
            real_score_ratio=1.0,
            delist_liquidation_count=0,
            delist_loss_amount=0.0,
        )

    @staticmethod
    @contextmanager
    def _patch_scope(mock_tm: MagicMock):
        """统一 patch TaskManager（实例注入）+ 策略注册表（返回确定策略对象）。"""
        with (
            patch("ui.viewmodels.backtest_view_model.TaskManager", return_value=mock_tm),
            patch(
                "ui.viewmodels.backtest_view_model.get_strategy_registry",
                return_value={"test_strategy": MagicMock(supports_ai=False)},
            ),
        ):
            yield

    @staticmethod
    def _config() -> BacktestConfig:
        return BacktestConfig(start_date=date(2024, 1, 1), end_date=date(2024, 12, 31))

    @pytest.mark.asyncio
    async def test_late_success_from_cancelled_run_does_not_overwrite_new_run(self):
        """旧任务取消后立即重提：旧任务迟到成功不得覆盖新任务结果（跨任务串扰）。"""
        vm = BacktestViewModel()
        mock_tm = MagicMock(spec=TaskManager)
        submissions: list[tuple[str, Callable[..., Awaitable[Any]]]] = []

        def capture_submit(name, task_type, coroutine_factory, cancellable=False, **kwargs):
            task_id = f"task_{len(submissions) + 1}"
            submissions.append((task_id, coroutine_factory))
            return task_id

        mock_tm.submit_task = MagicMock(side_effect=capture_submit)
        mock_tm.get_task = MagicMock(return_value=MagicMock(status=TaskStatus.QUEUED))

        with self._patch_scope(mock_tm):
            await vm.run_backtest("test_strategy", self._config())
            assert vm._task_id == "task_1"
            old_factory = submissions[0][1]

            # 取消（模拟协程尚未启动即被 TaskManager 终结），并立即重新提交新回测
            vm.cancel_backtest()
            assert vm.state.is_running is False
            assert vm._task_id is None

            vm.service.run_backtest = AsyncMock(return_value=self._result("run-new", 2.0))
            await vm.run_backtest("test_strategy", self._config())
            assert vm._task_id == "task_2"
            new_factory = submissions[1][1]
            await new_factory(task_id="task_2")

            assert vm.state.run_id == "run-new"
            assert vm.state.metrics == (("sharpe_ratio", 2.0),)
            assert vm.state.is_running is False

            # 旧任务的迟到成功结果（run_id/metrics 均不同）必须被归属判定丢弃
            vm.service.run_backtest = AsyncMock(return_value=self._result("run-old", 9.9))
            await old_factory(task_id="task_1")

        assert vm.state.run_id == "run-new"
        assert vm.state.metrics == (("sharpe_ratio", 2.0),)
        assert vm.state.is_running is False
        assert vm._task_id is None

    @pytest.mark.asyncio
    async def test_late_error_from_cancelled_run_does_not_overwrite_new_run(self):
        """旧任务迟到异常不得把新任务的成功终态改写为失败（R21：不得伪造失败/成功）。"""
        vm = BacktestViewModel()
        mock_tm = MagicMock(spec=TaskManager)
        submissions: list[tuple[str, Callable[..., Awaitable[Any]]]] = []

        def capture_submit(name, task_type, coroutine_factory, cancellable=False, **kwargs):
            task_id = f"task_{len(submissions) + 1}"
            submissions.append((task_id, coroutine_factory))
            return task_id

        mock_tm.submit_task = MagicMock(side_effect=capture_submit)
        mock_tm.get_task = MagicMock(return_value=MagicMock(status=TaskStatus.QUEUED))

        with self._patch_scope(mock_tm):
            await vm.run_backtest("test_strategy", self._config())
            old_factory = submissions[0][1]
            vm.cancel_backtest()

            vm.service.run_backtest = AsyncMock(return_value=self._result("run-new", 1.0))
            await vm.run_backtest("test_strategy", self._config())
            new_factory = submissions[1][1]
            await new_factory(task_id="task_2")

            vm.service.run_backtest = AsyncMock(side_effect=RuntimeError("old crash"))
            with pytest.raises(RuntimeError, match="old crash"):
                await old_factory(task_id="task_1")

        assert vm.state.status_color == "success"
        assert vm.state.error_detail is None
        assert vm.state.run_id == "run-new"
        assert vm.state.is_running is False
        assert vm._task_id is None

    @pytest.mark.asyncio
    async def test_late_progress_from_cancelled_run_ignored(self):
        """旧任务迟到进度不得写入新任务的运行态（进度只接受当前 run）。"""
        vm = BacktestViewModel()
        mock_tm = MagicMock(spec=TaskManager)
        submissions: list[tuple[str, Callable[..., Awaitable[Any]]]] = []
        captured_progress: list[Callable[..., None]] = []

        def capture_submit(name, task_type, coroutine_factory, cancellable=False, **kwargs):
            task_id = f"task_{len(submissions) + 1}"
            submissions.append((task_id, coroutine_factory))
            return task_id

        mock_tm.submit_task = MagicMock(side_effect=capture_submit)

        async def service_run_old(**kwargs):
            captured_progress.append(kwargs["progress_callback"])
            raise asyncio.CancelledError()

        with self._patch_scope(mock_tm):
            vm.service.run_backtest = AsyncMock(side_effect=service_run_old)
            await vm.run_backtest("test_strategy", self._config())
            old_factory = submissions[0][1]
            with pytest.raises(asyncio.CancelledError) as exc_info:
                await old_factory(task_id="task_1")
            assert isinstance(exc_info.value, asyncio.CancelledError)

            assert vm.state.is_running is False
            assert len(captured_progress) == 1

            # 立即重提新任务（运行中），旧进度回调必须被丢弃
            vm.service.run_backtest = AsyncMock(return_value=self._result("run-new", 1.0))
            await vm.run_backtest("test_strategy", self._config())
            assert vm.state.is_running is True
            assert vm.state.progress == 0.0

            captured_progress[0](0.9, Message("late_progress"))

        assert vm.state.progress == 0.0
        assert vm.state.progress_message == Message("backtest_initializing")
        mock_tm.update_progress.assert_not_called()

    @pytest.mark.asyncio
    async def test_progress_accepted_within_run_and_rejected_after_terminal(self):
        """当前 run 的进度被接受；run 终结后同一回调的迟到进度被丢弃。"""
        vm = BacktestViewModel()
        mock_tm = MagicMock(spec=TaskManager)
        submissions: list[tuple[str, Callable[..., Awaitable[Any]]]] = []
        captured_progress: list[Callable[..., None]] = []

        def capture_submit(name, task_type, coroutine_factory, cancellable=False, **kwargs):
            task_id = f"task_{len(submissions) + 1}"
            submissions.append((task_id, coroutine_factory))
            return task_id

        mock_tm.submit_task = MagicMock(side_effect=capture_submit)

        async def service_run(**kwargs):
            progress_cb = kwargs["progress_callback"]
            captured_progress.append(progress_cb)
            progress_cb(0.4, Message("halfway"))
            raise asyncio.CancelledError()

        with self._patch_scope(mock_tm):
            snapshots: list[BacktestState] = []
            vm.subscribe(snapshots.append)
            vm.service.run_backtest = AsyncMock(side_effect=service_run)
            await vm.run_backtest("test_strategy", self._config())

            with pytest.raises(asyncio.CancelledError) as exc_info:
                await submissions[0][1](task_id="task_1")
            assert isinstance(exc_info.value, asyncio.CancelledError)

            # 运行中（归属匹配）的进度被接受并已通知订阅者
            assert any(s.progress == 0.4 and s.progress_message == Message("halfway") for s in snapshots)
            # 终态后 progress 复位；同一回调的迟到进度被丢弃
            assert vm.state.progress == 0.0
            captured_progress[0](0.8, Message("late_progress"))

        assert vm.state.progress == 0.0

    @pytest.mark.asyncio
    async def test_cancel_before_coroutine_launch_resets_running_state(self):
        """取消抢先于协程启动（QUEUED→CANCELLED 跳过 launch）：取消命令同步复位运行态。"""
        vm = BacktestViewModel()
        mock_tm = MagicMock(spec=TaskManager)
        mock_tm.submit_task = MagicMock(return_value="task_queued")
        mock_tm.get_task = MagicMock(return_value=MagicMock(status=TaskStatus.QUEUED))

        with self._patch_scope(mock_tm):
            await vm.run_backtest("test_strategy", self._config())
            assert vm.state.is_running is True
            assert vm._task_id == "task_queued"

            # 不执行协程：模拟 TaskManager 在协程启动前已将其置为 CANCELLED
            vm.cancel_backtest()

        mock_tm.cancel_task.assert_called_once_with("task_queued")
        assert vm.state.is_running is False
        assert vm._task_id is None
        assert vm.state.progress == 0.0
        assert vm.state.progress_message is None
        assert vm.state.status_message == Message("backtest_cancelled")
        assert vm.state.status_color == "warning"

    @pytest.mark.asyncio
    async def test_late_success_after_sync_cancel_does_not_revive_result(self):
        """QUEUED 取消后不再重提：同一闭包迟到成功不得复活结果（_cancelled_run_id 兜底，R21）。"""
        vm = BacktestViewModel()
        mock_tm = MagicMock(spec=TaskManager)
        captured: list[Callable[..., Awaitable[Any]]] = []

        def capture_submit(name, task_type, coroutine_factory, cancellable=False, **kwargs):
            captured.append(coroutine_factory)
            return "task_queued"

        mock_tm.submit_task = MagicMock(side_effect=capture_submit)
        mock_tm.get_task = MagicMock(return_value=MagicMock(status=TaskStatus.QUEUED))

        late_result = self._result("run-late", 9.9)
        late_result.trades = pl.DataFrame(
            {
                "trade_date": ["2024-01-02"],
                "ts_code": ["000001.SZ"],
                "action": ["buy"],
                "price": [10.0],
                "volume": [100.0],
                "realized_pnl": [0.0],
            }
        )
        late_result.nav_curve = pl.DataFrame({"trade_date": [date(2024, 1, 2)], "nav": [1.0]})

        with self._patch_scope(mock_tm):
            await vm.run_backtest("test_strategy", self._config())
            vm.cancel_backtest()
            assert vm._cancelled_run_id == "task_queued"
            assert vm.state.status_message == Message("backtest_cancelled")

            # 不重新提交：同一 factory 闭包（同一 run_token）迟到成功回调
            vm.service.run_backtest = AsyncMock(return_value=late_result)
            await captured[0](task_id="task_queued")

        assert vm.state.status_message == Message("backtest_cancelled")
        assert vm.state.status_color == "warning"
        assert vm.state.run_id is None
        assert vm.state.metrics == ()
        assert vm.state.trades == ()
        assert vm.state.nav_curve == ()
        assert vm.state.is_running is False
        assert vm._task_id is None

    @pytest.mark.asyncio
    async def test_submit_rejected_resets_running_state_and_task_id(self):
        """submit 返回 None（任务未登记）路径必须复位运行态，不得停留在「回测中」。"""
        vm = BacktestViewModel()
        mock_tm = MagicMock(spec=TaskManager)
        mock_tm.submit_task = MagicMock(return_value=None)

        with self._patch_scope(mock_tm):
            await vm.run_backtest("test_strategy", self._config())

        assert vm.state.is_running is False
        assert vm._task_id is None
        assert vm.state.progress == 0.0
        assert vm.state.progress_message is None
        assert vm.state.status_message == Message("backtest_task_rejected")
        assert vm.state.status_color == "warning"

    @pytest.mark.asyncio
    @pytest.mark.parametrize("outcome", ["success", "error", "cancelled"])
    async def test_terminal_states_clear_run_ownership(self, outcome: str):
        """成功 / 失败 / 取消三条终态都必须复位 is_running 与 _task_id。"""
        vm = BacktestViewModel()
        mock_tm = MagicMock(spec=TaskManager)
        captured_factory: Callable[..., Awaitable[Any]] | None = None

        def capture_submit(name, task_type, coroutine_factory, cancellable=False, **kwargs):
            nonlocal captured_factory
            captured_factory = coroutine_factory
            return "task_terminal"

        mock_tm.submit_task = MagicMock(side_effect=capture_submit)

        if outcome == "success":
            vm.service.run_backtest = AsyncMock(return_value=self._result("run-ok", 1.0))
        elif outcome == "error":
            vm.service.run_backtest = AsyncMock(side_effect=RuntimeError("boom"))
        else:
            vm.service.run_backtest = AsyncMock(side_effect=asyncio.CancelledError())

        with self._patch_scope(mock_tm):
            await vm.run_backtest("test_strategy", self._config())
            assert captured_factory is not None
            assert vm._task_id == "task_terminal"

            if outcome == "success":
                await captured_factory(task_id="task_terminal")
            else:
                with pytest.raises((RuntimeError, asyncio.CancelledError)) as exc_info:
                    await captured_factory(task_id="task_terminal")
                assert isinstance(exc_info.value, (RuntimeError, asyncio.CancelledError))

        assert vm.state.is_running is False
        assert vm._task_id is None

    @pytest.mark.asyncio
    async def test_duplicate_late_terminal_callback_is_idempotent(self):
        """重复执行同一闭包等价 TaskCenter 重试语义：终态保持一致，不复活运行态。"""
        vm = BacktestViewModel()
        mock_tm = MagicMock(spec=TaskManager)
        captured_factory: Callable[..., Awaitable[Any]] | None = None

        def capture_submit(name, task_type, coroutine_factory, cancellable=False, **kwargs):
            nonlocal captured_factory
            captured_factory = coroutine_factory
            return "task_dup"

        mock_tm.submit_task = MagicMock(side_effect=capture_submit)
        vm.service.run_backtest = AsyncMock(return_value=self._result("run-dup", 3.0))

        with self._patch_scope(mock_tm):
            await vm.run_backtest("test_strategy", self._config())
            assert captured_factory is not None
            await captured_factory(task_id="task_dup")
            assert vm.state.run_id == "run-dup"

            # 重复执行同一闭包（等价 TaskCenter 重试）：终态一致，is_running 不复活
            await captured_factory(task_id="task_dup")

        assert vm.state.run_id == "run-dup"
        assert vm.state.is_running is False
        assert vm._task_id is None

    @pytest.mark.asyncio
    async def test_external_cancel_queued_clears_running_state(self):
        """TaskCenter 直接取消 QUEUED 任务（协程不启动）：订阅兜底复位运行态。"""
        mock_tm = MagicMock(spec=TaskManager)
        mock_tm.submit_task = MagicMock(return_value="task_ext")
        cancelled = MagicMock()
        cancelled.id = "task_ext"
        cancelled.status = TaskStatus.CANCELLED

        with self._patch_scope(mock_tm):
            vm = BacktestViewModel()
            await vm.run_backtest("test_strategy", self._config())
            callback = mock_tm.subscribe.call_args.args[0]
            assert vm.state.is_running is True
            assert vm._task_id == "task_ext"

            # 外部取消：VM 未调用 cancel_task，仅收到全局任务快照
            callback(cast("list[AppTask]", [cancelled]))

            assert vm.state.is_running is False
            assert vm._task_id is None
            assert vm.state.progress == 0.0
            assert vm.state.progress_message is None
            assert vm.state.status_message == Message("backtest_cancelled")
            assert vm.state.status_color == "warning"
            assert mock_tm.cancel_task.call_count == 0

            # 新 run 启动后，旧任务的终态事件不得影响新 run 的运行态
            mock_tm.submit_task = MagicMock(return_value="task_next")
            await vm.run_backtest("test_strategy", self._config())
            callback(cast("list[AppTask]", [cancelled]))
            assert vm.state.is_running is True
            assert vm._task_id == "task_next"

    @pytest.mark.asyncio
    async def test_cancel_after_completion_keeps_success_result(self):
        """取消与完成竞态：已完成不得显示取消，结果必须保留。"""
        vm = BacktestViewModel()
        mock_tm = MagicMock(spec=TaskManager)
        captured: list[Callable[..., Awaitable[Any]]] = []

        def capture_submit(name, task_type, coroutine_factory, cancellable=False, **kwargs):
            captured.append(coroutine_factory)
            return "task_done"

        mock_tm.submit_task = MagicMock(side_effect=capture_submit)
        vm.service.run_backtest = AsyncMock(return_value=self._result("run-done", 4.0))

        with self._patch_scope(mock_tm):
            await vm.run_backtest("test_strategy", self._config())
            await captured[0](task_id="task_done")
            assert vm.state.status_color == "success"
            assert vm.state.run_id == "run-done"
            assert vm._task_id is None

            vm.cancel_backtest()

        assert vm.state.status_color == "success"
        assert vm.state.run_id == "run-done"
        assert vm.state.metrics == (("sharpe_ratio", 4.0),)
        assert vm.state.is_running is False
        assert vm._task_id is None
        mock_tm.cancel_task.assert_not_called()

    @pytest.mark.asyncio
    async def test_cancel_running_defers_to_cancelled_callback(self):
        """RUNNING 任务的取消不得乐观宣告取消，应由 CancelledError 终态回调决定。"""
        vm = BacktestViewModel()
        mock_tm = MagicMock(spec=TaskManager)
        captured: list[Callable[..., Awaitable[Any]]] = []

        def capture_submit(name, task_type, coroutine_factory, cancellable=False, **kwargs):
            captured.append(coroutine_factory)
            return "task_run"

        mock_tm.submit_task = MagicMock(side_effect=capture_submit)
        mock_tm.get_task = MagicMock(return_value=MagicMock(status=TaskStatus.RUNNING))
        vm.service.run_backtest = AsyncMock(side_effect=asyncio.CancelledError())

        with self._patch_scope(mock_tm):
            await vm.run_backtest("test_strategy", self._config())
            assert vm.state.is_running is True

            vm.cancel_backtest()
            mock_tm.cancel_task.assert_called_once_with("task_run")
            # 未乐观清态：仍等待协程的取消终态
            assert vm.state.is_running is True
            assert vm._task_id == "task_run"

            with pytest.raises(asyncio.CancelledError) as exc_info:
                await captured[0](task_id="task_run")
            assert isinstance(exc_info.value, asyncio.CancelledError)

        assert vm.state.is_running is False
        assert vm._task_id is None
        assert vm.state.status_message == Message("backtest_cancelled")

    @pytest.mark.asyncio
    async def test_taskcenter_retry_result_visible_after_failure(self):
        """TaskCenter 重试复用闭包但分配新 task_id：结果仍归属最后一次 VM 提交。"""
        vm = BacktestViewModel()
        mock_tm = MagicMock(spec=TaskManager)
        captured: list[Callable[..., Awaitable[Any]]] = []

        def capture_submit(name, task_type, coroutine_factory, cancellable=False, **kwargs):
            captured.append(coroutine_factory)
            return "task_1"

        mock_tm.submit_task = MagicMock(side_effect=capture_submit)

        with self._patch_scope(mock_tm):
            vm.service.run_backtest = AsyncMock(side_effect=RuntimeError("boom"))
            await vm.run_backtest("test_strategy", self._config())
            assert vm._task_id == "task_1"
            with pytest.raises(RuntimeError, match="boom"):
                await captured[0](task_id="task_1")

            assert vm._task_id is None
            assert vm._last_run_id == "task_1"
            assert vm.state.status_color == "error"

            # TaskCenter 重试：新 task_id，复用同一 coroutine 闭包
            vm.service.run_backtest = AsyncMock(return_value=self._result("run-retry", 5.0))
            await captured[0](task_id="task_retry")

        assert vm.state.run_id == "run-retry"
        assert vm.state.metrics == (("sharpe_ratio", 5.0),)
        assert vm.state.is_running is False
        assert vm._task_id is None
        assert vm._last_run_id == "task_1"

    @pytest.mark.asyncio
    async def test_new_submission_drops_old_retry_callback(self):
        """一旦有新提交，_last_run_id 更新，旧运行（含其重试）的迟到回调仍被丢弃。"""
        vm = BacktestViewModel()
        mock_tm = MagicMock(spec=TaskManager)
        submissions: list[tuple[str, Callable[..., Awaitable[Any]]]] = []

        def capture_submit(name, task_type, coroutine_factory, cancellable=False, **kwargs):
            task_id = f"task_{len(submissions) + 1}"
            submissions.append((task_id, coroutine_factory))
            return task_id

        mock_tm.submit_task = MagicMock(side_effect=capture_submit)

        with self._patch_scope(mock_tm):
            vm.service.run_backtest = AsyncMock(side_effect=RuntimeError("boom"))
            await vm.run_backtest("test_strategy", self._config())
            with pytest.raises(RuntimeError, match="boom"):
                await submissions[0][1](task_id="task_1")

            # 新提交 new run（保持运行中，不执行其协程）
            vm.service.run_backtest = AsyncMock(return_value=self._result("run-new", 1.0))
            await vm.run_backtest("test_strategy", self._config())
            assert vm._task_id == "task_2"
            assert vm._last_run_id == "task_2"

            # 旧 run 的 TaskCenter 重试迟到：新 task_id 也不得写入新 run 的 state
            await submissions[0][1](task_id="task_retry_old")

            assert vm.state.run_id is None
            assert vm.state.is_running is True
            assert vm._task_id == "task_2"

    def test_dispose_unsubscribes_task_updates(self):
        """dispose 必须注销全局任务订阅，避免 VM 泄漏与游离回调。"""
        mock_tm = MagicMock(spec=TaskManager)
        with self._patch_scope(mock_tm):
            vm = BacktestViewModel()
            _ = vm._task_manager  # 首次解析时注册订阅
            callback = mock_tm.subscribe.call_args.args[0]
            vm.dispose()
        mock_tm.unsubscribe.assert_called_once_with(callback)


class TestAuxTableFetchFailureCredibility:
    """005-D05-05 / R21：辅助表逐日兜底失败必须在 UI 可信度分级中判 unreliable。

    旧实现把该失败归为 performance_path（慢路径提示），``_assess_credibility`` 仍判 ok，
    UI 渲染为「无问题」——已知不可信被伪装成正常（R21 BT-03）。
    """

    @staticmethod
    def _result_with(**overrides) -> MagicMock:
        base = {
            "metrics": {"sharpe_ratio": 1.0},
            "data_warnings": (),
            "skipped_orders": pl.DataFrame(),
            "failed_signal_dates": (),
        }
        base.update(overrides)
        return MagicMock(**base)

    def test_aux_table_fetch_failed_marks_unreliable(self):
        from ui.viewmodels.backtest_view_model import _assess_credibility

        raw = "[aux_table_fetch_failed] top_list: read timeout. Daily fetch failed; table unavailable."
        level, msgs, _, _ = _assess_credibility(self._result_with(data_warnings=(raw,)))

        assert level == "unreliable"
        assert msgs == (Message("backtest_warn_data_quality", {"count": 1}),)

    def test_preload_slow_path_still_not_unreliable(self):
        """预载阶段失败/宽区间仍仅性能提示：不得因本次修复被升级为 unreliable。"""
        from ui.viewmodels.backtest_view_model import _assess_credibility

        raw = "range_preload_failed:top_list: x. Fallback to daily query."
        level, msgs, _, _ = _assess_credibility(self._result_with(data_warnings=(raw,)))

        assert level == "ok"
        assert msgs == (Message("backtest_warn_perf_path", {"count": 1}),)
