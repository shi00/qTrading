"""BacktestResultPanel 测试（声明式 V1）。

测试策略：
1. 模块级纯函数单测（颜色判断/metric_card/各子构建器/分页回调）
2. 契约守护测试（grep 命令式禁止模式 = 0）

声明式组件的渲染逻辑由 Flet 框架保证，不测组件实例化（参考 3.2.1-3.2.5 范式）。
"""

# pyright: reportAttributeAccessIssue=false, reportOptionalMemberAccess=false
# 本文件含测试替身/mock/monkey-patch 模式，触发 动态属性访问（mock/stub/monkey-patch）, Optional 成员访问（mock 返回 None）。
# pyright 无法验证替身类与生产类型的兼容性，统一在此文件局部禁用相关告警，
# 测试行为由测试用例本身验证。

from datetime import date, datetime
from typing import Any
from unittest.mock import MagicMock, patch

import flet as ft
import flet_charts as fch
import polars as pl
import pytest

from strategies.backtest.config import BacktestConfig, BacktestResult
from ui.components.backtest.backtest_result_panel import (
    _MONTHLY_TABLE_MIN_WIDTH,
    _TRADES_PAGE_SIZE,
    _TRADES_TABLE_MIN_WIDTH,
    BacktestResultPanel,
    _build_chart_summary,
    _build_empty_content,
    _build_ic_chart,
    _build_metrics_section,
    _build_monthly_table,
    _build_nav_chart,
    _build_trades_table,
    _delist_warning,
    _get_color_for_drawdown,
    _get_color_for_ic,
    _get_color_for_sharpe,
    _get_color_for_value,
    _ic_ir_label,
    _ic_label_kind,
    _ic_mean_label,
    _ic_sort_tooltip,
    _invested_color,
    _invested_warning,
    _metric_card,
    _profit_factor_card,
    _resolve_trades_page,
    _sample_tick_indices,
)
from ui.i18n import I18n
from ui.theme import AppColors
from ui.viewmodels.backtest_view_model import TradeRow, _to_period_stats_rows, _to_trade_rows

from tests.unit.ui.component_renderer import make_component, render_once, run_mount_effects

pytestmark = pytest.mark.unit


@pytest.fixture
def backtest_config() -> BacktestConfig:
    return BacktestConfig(
        start_date=date(2024, 1, 1),
        end_date=date(2024, 1, 31),
        initial_capital=1_000_000.0,
    )


@pytest.fixture
def sample_result(backtest_config: BacktestConfig) -> BacktestResult:
    return BacktestResult(
        config=backtest_config,
        strategy_name="test_strategy",
        params_snapshot={"param1": "value1"},
        nav_curve=pl.DataFrame(
            {
                "trade_date": [date(2024, 1, 1), date(2024, 1, 2)],
                "nav": [1_000_000.0, 1_010_000.0],
            }
        ),
        daily_returns=pl.Series([0.0, 0.01]),
        benchmark_returns=pl.Series([0.0, 0.008]),
        trades=pl.DataFrame(
            {
                "trade_date": [date(2024, 1, 2), date(2024, 1, 3)],
                "ts_code": ["000001.SZ", "000002.SZ"],
                "action": ["buy", "sell"],
                "price": [10.0, 20.0],
                "volume": [1000, 500],
                "realized_pnl": [0.0, 100.0],
            }
        ),
        positions=pl.DataFrame(
            {
                "trade_date": [date(2024, 1, 1), date(2024, 1, 2)],
                "total_value": [1_000_000.0, 1_010_000.0],
            }
        ),
        skipped_orders=pl.DataFrame(),
        metrics={
            "total_return": 0.15,
            "annualized_return": 0.20,
            "sharpe_ratio": 1.8,
            "max_drawdown": 0.08,
            "calmar_ratio": 2.5,
            "ic_mean": 0.06,
            "ic_ir": 0.8,
            "win_rate": 0.65,
        },
        ic_series=pl.Series([0.02, 0.04, -0.01, 0.05]),
        period_stats=pl.DataFrame(
            {
                "year_month": ["2024-01", "2024-02"],
                "monthly_return": [0.05, -0.02],
                "benchmark_return": [0.03, 0.01],
                "excess_return": [0.02, -0.03],
                "start_nav": [100.0, 105.0],
                "end_nav": [105.0, 102.9],
            }
        ),
        data_warnings=(),
        failed_signal_dates=(),
        run_id="test_run_001",
        executed_at=datetime(2024, 1, 31, 12, 0, 0),
        duration_ms=1000,
    )


@pytest.fixture
def empty_result(backtest_config: BacktestConfig) -> BacktestResult:
    return BacktestResult(
        config=backtest_config,
        strategy_name="empty_strategy",
        params_snapshot={},
        nav_curve=pl.DataFrame(),
        daily_returns=pl.Series(),
        benchmark_returns=pl.Series(),
        trades=pl.DataFrame(),
        positions=pl.DataFrame(),
        skipped_orders=pl.DataFrame(),
        metrics={},
        ic_series=pl.Series(),
        period_stats=pl.DataFrame(),
        data_warnings=(),
        failed_signal_dates=(),
        run_id="empty_run_001",
        executed_at=datetime(2024, 1, 31, 12, 0, 0),
        duration_ms=500,
    )


class TestColorHelpers:
    """颜色判断纯函数单测。"""

    def test_get_color_for_value_positive(self) -> None:
        """正收益 → A 股红涨（UP_RED），非系统成功色。"""
        assert _get_color_for_value(0.1) == AppColors.UP_RED

    def test_get_color_for_value_negative(self) -> None:
        """负收益 → A 股绿跌（DOWN_GREEN），非系统错误色。"""
        assert _get_color_for_value(-0.1) == AppColors.DOWN_GREEN

    def test_get_color_for_value_zero(self) -> None:
        assert _get_color_for_value(0.0) == AppColors.TEXT_PRIMARY

    def test_get_color_for_sharpe_excellent(self) -> None:
        assert _get_color_for_sharpe(2.0) == AppColors.SUCCESS

    def test_get_color_for_sharpe_good(self) -> None:
        assert _get_color_for_sharpe(1.0) == AppColors.WARNING

    def test_get_color_for_sharpe_negative(self) -> None:
        assert _get_color_for_sharpe(-0.5) == AppColors.ERROR

    def test_get_color_for_sharpe_neutral(self) -> None:
        assert _get_color_for_sharpe(0.3) == AppColors.TEXT_PRIMARY

    def test_get_color_for_ic_positive_significant(self) -> None:
        assert _get_color_for_ic(0.06) == AppColors.SUCCESS

    def test_get_color_for_ic_negative_significant(self) -> None:
        assert _get_color_for_ic(-0.06) == AppColors.ERROR

    def test_get_color_for_ic_insignificant(self) -> None:
        assert _get_color_for_ic(0.03) == AppColors.TEXT_PRIMARY

    def test_get_color_for_drawdown_zero_is_normal(self) -> None:
        """MINOR-08: 0% 回撤（无回撤）→ 正常/中性色，不再误判为警告色。"""
        assert _get_color_for_drawdown(0.0) == AppColors.TEXT_PRIMARY

    def test_get_color_for_drawdown_tiny_is_normal(self) -> None:
        """极小回撤（<= 5%）→ 正常/中性色。"""
        assert _get_color_for_drawdown(0.03) == AppColors.TEXT_PRIMARY
        assert _get_color_for_drawdown(0.05) == AppColors.TEXT_PRIMARY

    def test_get_color_for_drawdown_moderate_is_warning(self) -> None:
        """中等回撤（5% < dd <= 20%）→ 警告色。"""
        assert _get_color_for_drawdown(0.1) == AppColors.WARNING
        assert _get_color_for_drawdown(0.2) == AppColors.WARNING

    def test_get_color_for_drawdown_severe_is_error(self) -> None:
        """严重回撤（> 20%）→ 红色。"""
        assert _get_color_for_drawdown(0.25) == AppColors.ERROR


class TestSampleTickIndices:
    """MINOR-08: 轴刻度抽样纯函数（避免逐日一标签密集不可读）。"""

    def test_empty_returns_empty(self) -> None:
        assert _sample_tick_indices(0) == ()

    def test_negative_returns_empty(self) -> None:
        assert _sample_tick_indices(-3) == ()

    def test_under_max_returns_all(self) -> None:
        assert _sample_tick_indices(3) == (0, 1, 2)

    def test_equal_max_returns_all(self) -> None:
        assert _sample_tick_indices(8) == tuple(range(8))

    def test_over_max_is_bounded_inclusive_and_sorted(self) -> None:
        """超过阈值 → 抽样至 6~10 个刻度，首尾必含且升序去重。"""
        idx = _sample_tick_indices(100)
        assert 6 <= len(idx) <= 10
        assert idx[0] == 0
        assert idx[-1] == 99
        assert list(idx) == sorted(set(idx))


class TestMetricCard:
    """_metric_card 纯函数单测。"""

    def test_metric_card_structure(self) -> None:
        with patch("ui.components.backtest.backtest_result_panel.I18n.get") as mock_i18n:
            mock_i18n.return_value = "mock_text"
            card = _metric_card("Test Label", "Test Value", AppColors.SUCCESS)

        assert isinstance(card, ft.Container)
        assert card.width is None  # 移除固定宽度，改用 ResponsiveRow col
        assert isinstance(card.content, ft.Column)
        assert len(card.content.controls) == 2


class TestProfitFactorCard:
    """_profit_factor_card 纯函数单测（D4-5：无亏损交易时显示 N/A）。"""

    def test_profit_factor_card_null_shows_na(self) -> None:
        """profit_factor 为 None（指标无定义）→ 显示 N/A，secondary 色。"""
        with patch("ui.components.backtest.backtest_result_panel.I18n.get") as mock_i18n:
            mock_i18n.return_value = "mock_text"
            card = _profit_factor_card({"profit_factor": None})

        assert isinstance(card, ft.Container)
        label_text, value_text = card.content.content.controls
        assert value_text.value == "N/A"
        assert value_text.color == AppColors.TEXT_SECONDARY

    def test_profit_factor_card_high_shows_success(self) -> None:
        """profit_factor > 1 → 显示两位小数，SUCCESS 色。"""
        with patch("ui.components.backtest.backtest_result_panel.I18n.get") as mock_i18n:
            mock_i18n.return_value = "mock_text"
            card = _profit_factor_card({"profit_factor": 2.0})

        assert isinstance(card, ft.Container)
        label_text, value_text = card.content.content.controls
        assert value_text.value == "2.00"
        assert value_text.color == AppColors.SUCCESS

    def test_profit_factor_card_low_shows_error(self) -> None:
        """profit_factor <= 1 → 显示两位小数，ERROR 色。"""
        with patch("ui.components.backtest.backtest_result_panel.I18n.get") as mock_i18n:
            mock_i18n.return_value = "mock_text"
            card = _profit_factor_card({"profit_factor": 0.5})

        assert isinstance(card, ft.Container)
        label_text, value_text = card.content.content.controls
        assert value_text.value == "0.50"
        assert value_text.color == AppColors.ERROR


class TestBuildMetricsSection:
    """_build_metrics_section 纯函数单测。"""

    def test_build_metrics_section_full(self) -> None:
        with patch("ui.components.backtest.backtest_result_panel.I18n.get") as mock_i18n:
            mock_i18n.return_value = "mock_text"
            metrics = {
                "total_return": 0.15,
                "annualized_return": 0.20,
                "sharpe_ratio": 1.8,
                "max_drawdown": 0.08,
                "calmar_ratio": 2.5,
                "ic_mean": 0.06,
                "ic_ir": 0.8,
                "win_rate": 0.65,
            }
            content = _build_metrics_section(metrics)

        assert isinstance(content, ft.Column)
        assert len(content.controls) == 4  # title + row1 + row2 + row3(BT-03 仓位指标)

    def test_build_metrics_section_empty(self) -> None:
        with patch("ui.components.backtest.backtest_result_panel.I18n.get") as mock_i18n:
            mock_i18n.return_value = "mock_text"
            content = _build_metrics_section({})

        assert isinstance(content, ft.Column)

    def test_max_drawdown_color_high(self) -> None:
        """max_drawdown > 0.2 → ERROR 色。"""
        with patch("ui.components.backtest.backtest_result_panel.I18n.get") as mock_i18n:
            mock_i18n.return_value = "mock_text"
            content = _build_metrics_section({"max_drawdown": 0.25})

        assert isinstance(content, ft.Column)

    def test_max_drawdown_color_low(self) -> None:
        """max_drawdown <= 0.2 → WARNING 色。"""
        with patch("ui.components.backtest.backtest_result_panel.I18n.get") as mock_i18n:
            mock_i18n.return_value = "mock_text"
            content = _build_metrics_section({"max_drawdown": 0.10})

        assert isinstance(content, ft.Column)

    def test_metrics_section_none_metrics_render_na(self) -> None:
        """D5-C1: sharpe/ic_mean/ic_ir 无定义 (None) → 渲染 N/A 并走次要色，不崩溃。"""
        with patch("ui.components.backtest.backtest_result_panel.I18n.get") as mock_i18n:
            mock_i18n.return_value = "mock_text"
            content = _build_metrics_section({"sharpe_ratio": None, "ic_mean": None, "ic_ir": None})

        # controls: [title, row1, row2, row3]（无退市/资金告警条）
        assert len(content.controls) == 4
        row1, row2 = content.controls[1], content.controls[2]

        # sharpe 卡片在 row1 第 3 位（index 2）
        sharpe_value = row1.controls[2].content.content.controls[1]
        assert sharpe_value.value == "N/A"
        assert sharpe_value.color == AppColors.TEXT_SECONDARY

        # ic_mean / ic_ir 卡片在 row2 第 2/3 位（index 1/2）
        ic_mean_value = row2.controls[1].content.content.controls[1]
        assert ic_mean_value.value == "N/A"
        assert ic_mean_value.color == AppColors.TEXT_SECONDARY

        ic_ir_value = row2.controls[2].content.content.controls[1]
        assert ic_ir_value.value == "N/A"
        assert ic_ir_value.color == AppColors.TEXT_SECONDARY

    def test_missing_metric_keys_render_na(self) -> None:
        """BRR-F1: trades/nav 非空但指标缺键 → N/A + 次要色，不得伪装 0（R21）。"""
        with patch("ui.components.backtest.backtest_result_panel.I18n.get") as mock_i18n:
            mock_i18n.return_value = "mock_text"
            content = _build_metrics_section({})

        row1, row2, row3 = content.controls[1], content.controls[2], content.controls[3]
        # 收益 / 回撤 / 交易数 / 现金拖累天数
        for card in (row1.controls[0], row1.controls[3], row2.controls[3], row3.controls[2]):
            value_text = card.content.content.controls[1]
            assert value_text.value == "N/A"
            assert value_text.color == AppColors.TEXT_SECONDARY

    def test_explicit_none_metrics_render_na(self) -> None:
        """BRR-F1: 指标键存在但值为 None（未测量）→ N/A + 次要色。"""
        with patch("ui.components.backtest.backtest_result_panel.I18n.get") as mock_i18n:
            mock_i18n.return_value = "mock_text"
            content = _build_metrics_section(
                {
                    "total_return": None,
                    "max_drawdown": None,
                    "total_trades": None,
                    "cash_drag_days": None,
                }
            )

        row1, row2, row3 = content.controls[1], content.controls[2], content.controls[3]
        for card in (row1.controls[0], row1.controls[3], row2.controls[3], row3.controls[2]):
            value_text = card.content.content.controls[1]
            assert value_text.value == "N/A"
            assert value_text.color == AppColors.TEXT_SECONDARY

    def test_real_zero_metrics_render_zero_not_na(self) -> None:
        """BRR-F1: 真实 0 仍渲染 0.00%/0，与缺失（N/A）可区分。"""
        with patch("ui.components.backtest.backtest_result_panel.I18n.get") as mock_i18n:
            mock_i18n.return_value = "mock_text"
            content = _build_metrics_section(
                {
                    "total_return": 0.0,
                    "max_drawdown": 0.0,
                    "total_trades": 0,
                    "cash_drag_days": 0,
                }
            )

        row1, row2, row3 = content.controls[1], content.controls[2], content.controls[3]
        cards = (row1.controls[0], row1.controls[3], row2.controls[3], row3.controls[2])
        values = [card.content.content.controls[1] for card in cards]
        assert [v.value for v in values] == ["0.00%", "0.00%", "0", "0"]
        assert [v.color for v in values] == [
            AppColors.TEXT_PRIMARY,
            AppColors.TEXT_PRIMARY,
            AppColors.TEXT_PRIMARY,
            AppColors.TEXT_PRIMARY,
        ]

    def test_present_metrics_unchanged(self) -> None:
        """BRR-F1: 有值时格式不变；收益方向色遵循 A 股红涨绿跌（D4-09）。"""
        with patch("ui.components.backtest.backtest_result_panel.I18n.get") as mock_i18n:
            mock_i18n.return_value = "mock_text"
            content = _build_metrics_section(
                {
                    "total_return": 0.15,
                    "max_drawdown": 0.08,
                    "total_trades": 7,
                    "cash_drag_days": 3,
                }
            )

        row1, row2, row3 = content.controls[1], content.controls[2], content.controls[3]
        cards = (row1.controls[0], row1.controls[3], row2.controls[3], row3.controls[2])
        values = [card.content.content.controls[1] for card in cards]
        assert [v.value for v in values] == ["15.00%", "8.00%", "7", "3"]
        assert [v.color for v in values] == [
            AppColors.UP_RED,
            AppColors.WARNING,
            AppColors.TEXT_PRIMARY,
            AppColors.ERROR,
        ]

    def test_ic_cards_unaffected_by_missing_trade_metrics(self) -> None:
        """BRR-F1: 成交/收益类指标缺失不影响 IC 分支（仍按原值渲染）。"""
        with patch("ui.components.backtest.backtest_result_panel.I18n.get") as mock_i18n:
            mock_i18n.return_value = "mock_text"
            content = _build_metrics_section({"ic_mean": 0.06, "ic_ir": 0.8})

        row1, row2 = content.controls[1], content.controls[2]
        assert row1.controls[0].content.content.controls[1].value == "N/A"
        assert row2.controls[1].content.content.controls[1].value == "0.0600"
        assert row2.controls[2].content.content.controls[1].value == "0.80"


class TestIcSortLabel:
    """BT-01/MINOR-02: 按独立打分占比 real_score_ratio 切换 IC 卡片三态。

    1.0=真实 IC；0.0=排序 IC（附 sort tooltip）；0<r<1=混合口径（附占比 tooltip）。
    纯真实口径须 100% 覆盖，部分缺失不得冒充纯真实口径（R21）。
    """

    def test_ic_label_kind_three_states(self) -> None:
        assert _ic_label_kind(1.0) == "real"
        assert _ic_label_kind(0.0) == "sort"
        assert _ic_label_kind(0.6) == "mixed"
        assert _ic_label_kind(0.999) == "mixed"

    def test_ic_mean_label_switches_by_ratio(self) -> None:
        with patch("ui.components.backtest.backtest_result_panel.I18n.get") as mock_i18n:
            _ic_mean_label(1.0)
            mock_i18n.assert_called_with("backtest_metric_ic_mean")
            _ic_mean_label(0.0)
            mock_i18n.assert_called_with("backtest_metric_ic_mean_sort")
            _ic_mean_label(0.5)
            mock_i18n.assert_called_with("backtest_metric_ic_mean_mixed")

    def test_ic_ir_label_switches_by_ratio(self) -> None:
        with patch("ui.components.backtest.backtest_result_panel.I18n.get") as mock_i18n:
            _ic_ir_label(1.0)
            mock_i18n.assert_called_with("backtest_metric_ic_ir")
            _ic_ir_label(0.0)
            mock_i18n.assert_called_with("backtest_metric_ic_ir_sort")
            _ic_ir_label(0.5)
            mock_i18n.assert_called_with("backtest_metric_ic_ir_mixed")

    def test_ic_tooltip_by_ratio(self) -> None:
        # 纯真实口径（1.0）→ 无 tooltip
        assert _ic_sort_tooltip(1.0) == ""
        with patch("ui.components.backtest.backtest_result_panel.I18n.get") as mock_i18n:
            tip = _ic_sort_tooltip(0.0)
            assert tip != ""
            mock_i18n.assert_called_with("backtest_metric_ic_sort_tooltip")
        with patch("ui.components.backtest.backtest_result_panel.I18n.get") as mock_i18n:
            _ic_sort_tooltip(0.4)
            mock_i18n.assert_called_with("backtest_metric_ic_mixed_tooltip", percent="40")
        # 下取整：ratio<1 不得显示为「100%」（与「混合」标签自相矛盾）。
        with patch("ui.components.backtest.backtest_result_panel.I18n.get") as mock_i18n:
            _ic_sort_tooltip(0.995)
            mock_i18n.assert_called_with("backtest_metric_ic_mixed_tooltip", percent="99")


class TestInvestedVisibility:
    """BT-03: 仓位运用效率指标的颜色与现金稀释告警。"""

    def test_invested_color_thresholds(self) -> None:
        """颜色阈值与报告语义一致（含边界）：>=80% 正常（无现金拖累），>=70% 警告，<70% 红色。"""
        assert _invested_color(0.9) == AppColors.SUCCESS
        assert _invested_color(0.8) == AppColors.SUCCESS  # >=80% 无现金拖累
        assert _invested_color(0.75) == AppColors.WARNING
        assert _invested_color(0.7) == AppColors.WARNING  # >=70% 警告区
        assert _invested_color(0.65) == AppColors.ERROR  # <70% 资金闲置严重（与告警条阈值对齐）
        assert _invested_color(0.4) == AppColors.ERROR

    def test_invested_warning_none_when_absent_or_high(self) -> None:
        assert _invested_warning(None) is None
        assert _invested_warning(0.72) is None

    def test_invested_warning_shown_when_below_threshold(self) -> None:
        with patch("ui.components.backtest.backtest_result_panel.I18n.get") as mock_i18n:
            mock_i18n.return_value = "mock_text"
            warning = _invested_warning(0.5)

        assert isinstance(warning, ft.Container)
        mock_i18n.assert_called_with("backtest_investment_warning", percent="50")

    def test_metrics_section_includes_invested_warning_when_sparse(self) -> None:
        """avg_invested_pct < 0.7 → metrics section 含告警条（title前）。"""
        with patch("ui.components.backtest.backtest_result_panel.I18n.get") as mock_i18n:
            mock_i18n.return_value = "mock_text"
            content = _build_metrics_section({"avg_invested_pct": 0.2})

        assert isinstance(content, ft.Column)
        # controls: [title, 告警条, row1, row2, row3]
        assert len(content.controls) == 5
        assert isinstance(content.controls[1], ft.Container)


class TestDelistWarning:
    """BT-02: 退市清算影响说明条 (count>0 时渲染, count=0 时 None)."""

    def test_delist_warning_none_when_count_zero(self) -> None:
        assert _delist_warning(0, 0.0, 0.3) is None

    def test_delist_warning_shown_when_count_positive(self) -> None:
        """count>0 → 返回 Container, i18n key 为 backtest_delist_warning, 金额千分位 + 回收率."""
        with patch("ui.components.backtest.backtest_result_panel.I18n.get") as mock_i18n:
            mock_i18n.return_value = "mock_text"
            warning = _delist_warning(2, 12345.6, 0.3)

        assert isinstance(warning, ft.Container)
        mock_i18n.assert_called_with("backtest_delist_warning", count=2, amount="12,345.60", recovery_rate="30")

    def test_delist_warning_shows_recovery_rate(self) -> None:
        """D1-m3: 回收率假设随退市说明条透传 (0.15 → "15")."""
        with patch("ui.components.backtest.backtest_result_panel.I18n.get") as mock_i18n:
            mock_i18n.return_value = "mock_text"
            _delist_warning(1, 100.0, 0.15)

        mock_i18n.assert_called_with("backtest_delist_warning", count=1, amount="100.00", recovery_rate="15")

    def test_metrics_section_includes_delist_warning_when_positive(self) -> None:
        """delist_liquidation_count>0 → metrics section 含退市说明条 (title 前, 位于 invested 前)."""
        with patch("ui.components.backtest.backtest_result_panel.I18n.get") as mock_i18n:
            mock_i18n.return_value = "mock_text"
            content = _build_metrics_section(
                {},
                delist_liquidation_count=1,
                delist_loss_amount=5000.0,
            )

        assert isinstance(content, ft.Column)
        # controls: [title, delist_warning, row1, row2, row3]
        assert len(content.controls) == 5
        assert isinstance(content.controls[1], ft.Container)

    def test_metrics_section_no_delist_warning_when_zero(self) -> None:
        """delist_liquidation_count=0 (默认) → 无退市说明条."""
        with patch("ui.components.backtest.backtest_result_panel.I18n.get") as mock_i18n:
            mock_i18n.return_value = "mock_text"
            content = _build_metrics_section({})

        assert isinstance(content, ft.Column)
        assert len(content.controls) == 4  # title + row1 + row2 + row3


class TestBuildEmptyContent:
    """_build_empty_content 纯函数单测。"""

    def test_build_empty_content(self) -> None:
        with patch("ui.components.backtest.backtest_result_panel.I18n.get") as mock_i18n:
            mock_i18n.return_value = "mock_text"
            content = _build_empty_content()

        assert isinstance(content, ft.Column)
        assert len(content.controls) == 1


class TestEmptyStateMatrix:
    """BRR-F2: 空态判定须覆盖 metrics/trades/nav_curve/ic_series/period_stats 五面。

    仅任一数据面存在时即视为有结果，渲染正常结果结构（缺失区块走各自空占位），
    不得误判为空态而隐藏有效结果；五面全空/None 时才渲染空态。
    """

    @staticmethod
    def _render(**kwargs: Any) -> list[object]:
        component = make_component(BacktestResultPanel, **kwargs)
        run_mount_effects(component)
        return _walk_controls(render_once(component))

    @staticmethod
    def _has_empty_hint(controls: list[object]) -> bool:
        return any(isinstance(c, ft.Text) and c.value == I18n.get("backtest_no_result") for c in controls)

    @classmethod
    def _assert_empty_state(cls, controls: list[object]) -> None:
        assert not any(isinstance(c, ft.Tabs) for c in controls)
        assert cls._has_empty_hint(controls)

    @classmethod
    def _assert_result_state(cls, controls: list[object]) -> None:
        assert any(isinstance(c, ft.Tabs) for c in controls)
        assert not cls._has_empty_hint(controls)

    def test_all_five_empty_renders_empty_state(self, mock_i18n_state: object, mock_app_colors_state: object) -> None:
        """五面全空（默认 props）→ 空态，且不渲染任何图表容器。"""
        controls = self._render()
        self._assert_empty_state(controls)
        assert not any(isinstance(c, (fch.LineChart, fch.BarChart)) for c in controls)

    def test_only_ic_series_renders_result_with_ic_chart(
        self, mock_i18n_state: object, mock_app_colors_state: object
    ) -> None:
        """仅 IC 序列 → 非空态，IC 柱状图可见。"""
        controls = self._render(ic_series=(0.02, -0.01))
        self._assert_result_state(controls)
        assert any(isinstance(c, fch.BarChart) for c in controls)

    def test_only_period_stats_renders_result_with_monthly_table(
        self, mock_i18n_state: object, mock_app_colors_state: object
    ) -> None:
        """仅周期统计 → 非空态，月度表（4 列）可见。"""
        controls = self._render(period_stats=(("2024-01", 0.1, 0.05, 0.05),))
        self._assert_result_state(controls)
        monthly_tables = [c for c in controls if isinstance(c, ft.DataTable) and len(c.columns) == 4]
        assert len(monthly_tables) == 1
        assert len(monthly_tables[0].rows) == 1

    def test_only_metrics_renders_result_state(self, mock_i18n_state: object, mock_app_colors_state: object) -> None:
        """仅 metrics → 非空态（指标区渲染，缺键走 N/A 卡片）。"""
        controls = self._render(metrics=(("total_return", 0.1),))
        self._assert_result_state(controls)
        assert any(isinstance(c, ft.Text) and c.value == I18n.get("backtest_metrics_title") for c in controls)

    def test_only_trades_renders_result_with_trades_table(
        self, mock_i18n_state: object, mock_app_colors_state: object
    ) -> None:
        """仅成交记录 → 非空态，成交明细表（6 列）可见。"""
        controls = self._render(trades=_make_trades(1))
        self._assert_result_state(controls)
        trades_tables = [c for c in controls if isinstance(c, ft.DataTable) and len(c.columns) == 6]
        assert len(trades_tables) == 1
        assert len(trades_tables[0].rows) == 1

    def test_only_nav_curve_renders_result_with_nav_chart(
        self, mock_i18n_state: object, mock_app_colors_state: object
    ) -> None:
        """仅净值曲线 → 非空态，净值折线图可见。"""
        controls = self._render(nav_curve=(100.0, 110.0))
        self._assert_result_state(controls)
        assert any(isinstance(c, fch.LineChart) for c in controls)

    def test_mixed_ic_and_period_stats_renders_both(
        self, mock_i18n_state: object, mock_app_colors_state: object
    ) -> None:
        """混合（IC + 周期统计）→ 非空态，两区块均可见。"""
        controls = self._render(ic_series=(0.02,), period_stats=(("2024-01", 0.1, None, None),))
        self._assert_result_state(controls)
        assert any(isinstance(c, fch.BarChart) for c in controls)
        assert any(isinstance(c, ft.DataTable) and len(c.columns) == 4 for c in controls)

    def test_all_five_present_renders_full_result(self, mock_i18n_state: object, mock_app_colors_state: object) -> None:
        """五面全有 → 非空态，净值图/成交表/IC 图/月度表均可见。"""
        controls = self._render(
            metrics=(("total_return", 0.1),),
            trades=_make_trades(1),
            nav_curve=(100.0, 110.0),
            ic_series=(0.02,),
            period_stats=(("2024-01", 0.1, 0.05, 0.05),),
        )
        self._assert_result_state(controls)
        assert any(isinstance(c, fch.LineChart) for c in controls)
        assert any(isinstance(c, fch.BarChart) for c in controls)
        assert any(isinstance(c, ft.DataTable) and len(c.columns) == 6 for c in controls)
        assert any(isinstance(c, ft.DataTable) and len(c.columns) == 4 for c in controls)


class TestBuildNavChart:
    """_build_nav_chart 纯函数单测。"""

    def test_build_nav_chart_with_data(self, sample_result: BacktestResult) -> None:
        with patch("ui.components.backtest.backtest_result_panel.I18n.get") as mock_i18n:
            mock_i18n.return_value = "mock_text"
            container = _build_nav_chart((1_000_000.0, 1_010_000.0))

        # content 变为 Column（图例行 + LineChart）；LineChart 在 controls[1]
        assert isinstance(container.content, ft.Column)
        assert isinstance(container.content.controls[1], fch.LineChart)

    def test_build_nav_chart_empty(self, empty_result: BacktestResult) -> None:
        with patch("ui.components.backtest.backtest_result_panel.I18n.get") as mock_i18n:
            mock_i18n.return_value = "mock_text"
            container = _build_nav_chart(())

        assert isinstance(container, ft.Container)
        assert isinstance(container.content, ft.Text)

    def test_build_nav_chart_no_result(self) -> None:
        with patch("ui.components.backtest.backtest_result_panel.I18n.get") as mock_i18n:
            mock_i18n.return_value = "mock_text"
            container = _build_nav_chart(())

        assert isinstance(container, ft.Container)
        assert isinstance(container.content, ft.Text)

    def test_build_nav_chart_uses_gradient_area_under_strategy_line(self) -> None:
        """flet-charts 1.2：策略净值曲线下方渐变面积（WHOLE_CHART + LinearGradient）。"""
        with patch("ui.components.backtest.backtest_result_panel.I18n.get") as mock_i18n:
            mock_i18n.return_value = "mock_text"
            container = _build_nav_chart((1_000_000.0, 1_010_000.0))

        chart = container.content.controls[1]
        assert isinstance(chart, fch.LineChart)
        strategy_data = next(data for data in chart.data_series if data.gradient_area is not None)
        assert strategy_data.gradient_area == fch.LineChartGradientArea.WHOLE_CHART
        assert isinstance(strategy_data.below_line_gradient, ft.LinearGradient)
        assert strategy_data.below_line_gradient.colors[0] != strategy_data.below_line_gradient.colors[1]


class TestBuildTradesTable:
    """_build_trades_table 纯函数单测。"""

    def test_build_trades_table_with_data(self, sample_result: BacktestResult) -> None:
        with patch("ui.components.backtest.backtest_result_panel.I18n.get") as mock_i18n:
            mock_i18n.return_value = "mock_text"
            container = _build_trades_table(_to_trade_rows(sample_result.trades), 0, MagicMock())

        assert isinstance(container, ft.Container)
        assert isinstance(container.content, ft.Column)

    def test_build_trades_table_empty(self, empty_result: BacktestResult) -> None:
        with patch("ui.components.backtest.backtest_result_panel.I18n.get") as mock_i18n:
            mock_i18n.return_value = "mock_text"
            container = _build_trades_table((), 0, MagicMock())

        assert isinstance(container, ft.Container)
        assert isinstance(container.content, ft.Text)

    def test_build_trades_table_no_result(self) -> None:
        with patch("ui.components.backtest.backtest_result_panel.I18n.get") as mock_i18n:
            mock_i18n.return_value = "mock_text"
            container = _build_trades_table(None, 0, MagicMock())

        assert isinstance(container, ft.Container)
        assert isinstance(container.content, ft.Text)

    def test_trades_table_pnl_uses_a_share_direction_colors(self) -> None:
        """成交盈亏方向遵循 A 股红涨绿跌；买卖 action 语义色保持不变。"""
        trades = (
            TradeRow(
                trade_date="2024-01-02",
                ts_code="000001.SZ",
                action="sell",
                price=11.0,
                volume=1000,
                realized_pnl=100.0,
            ),
            TradeRow(
                trade_date="2024-01-03",
                ts_code="000002.SZ",
                action="sell",
                price=9.0,
                volume=1000,
                realized_pnl=-50.0,
            ),
            TradeRow(
                trade_date="2024-01-04",
                ts_code="000003.SZ",
                action="buy",
                price=10.0,
                volume=1000,
                realized_pnl=0.0,
            ),
        )
        with patch("ui.components.backtest.backtest_result_panel.I18n.get") as mock_i18n:
            mock_i18n.return_value = "mock_text"
            container = _build_trades_table(trades, 0, MagicMock())

        table = container.content.controls[0]
        assert isinstance(table, ft.DataTable)
        assert [row.cells[5].content.color for row in table.rows] == [
            AppColors.UP_RED,
            AppColors.DOWN_GREEN,
            AppColors.TEXT_PRIMARY,
        ]
        # action 语义色（买=成功绿 / 卖=错误红）不在本报告范围，锁定其不被误改。
        assert [row.cells[2].content.color for row in table.rows] == [
            AppColors.ERROR,
            AppColors.ERROR,
            AppColors.SUCCESS,
        ]

    def test_trades_pagination_prev_page_calls_setter(self) -> None:
        """分页 prev_button on_click 调用 set_trades_page(page-1)。"""
        set_trades_page = MagicMock()
        with patch("ui.components.backtest.backtest_result_panel.I18n.get") as mock_i18n:
            mock_i18n.return_value = "mock_text"
            container = _build_trades_table(_make_trades(51), 1, set_trades_page)

        # pagination 是 Column 的第 2 个控件（DataTable 后）
        pagination = container.content.controls[1]
        prev_btn = pagination.controls[0]
        assert isinstance(prev_btn, ft.IconButton)
        assert prev_btn.disabled is False  # trades_page=1，可向前翻页
        # 触发 on_click（Flet on_click Union 类型含 0 参分支，pyright 推断为 0 参，运行时接收 ControlEvent）
        prev_btn.on_click(MagicMock())  # type: ignore[call-issue]  # [reason: Flet on_click Union 含 0 参分支，pyright 推断为 0 参，运行时接收 ControlEvent]
        set_trades_page.assert_called_once_with(0)

    def test_trades_pagination_prev_disabled_at_page_zero(self, sample_result: BacktestResult) -> None:
        """trades_page=0 时 prev_button disabled。"""
        with patch("ui.components.backtest.backtest_result_panel.I18n.get") as mock_i18n:
            mock_i18n.return_value = "mock_text"
            container = _build_trades_table(_to_trade_rows(sample_result.trades), 0, MagicMock())

        pagination = container.content.controls[1]
        prev_btn = pagination.controls[0]
        assert prev_btn.disabled is True


def _make_trades(count: int, prefix: str = "OLD") -> tuple[TradeRow, ...]:
    """构造 count 条可区分来源的成交记录（ts_code 前缀标识所属结果）。"""
    return tuple(
        TradeRow(
            trade_date=f"2024-01-{(i % 28) + 1:02d}",
            ts_code=f"{prefix}{i:05d}.SZ",
            action="buy" if i % 2 == 0 else "sell",
            price=10.0 + i,
            volume=1000 + i,
            realized_pnl=0.0 if i % 2 == 0 else 100.0,
        )
        for i in range(count)
    )


def _walk_controls(control: object) -> list[object]:
    """递归收集控件树内所有控件（支持 content / controls / tabs）。"""
    found: list[object] = [control]
    content = getattr(control, "content", None)
    if content is not None:
        found.extend(_walk_controls(content))
    for child in getattr(control, "controls", None) or []:
        found.extend(_walk_controls(child))
    for tab in getattr(control, "tabs", None) or []:
        found.extend(_walk_controls(tab))
    return found


def _trades_view(tree: object) -> tuple[ft.DataTable, ft.IconButton, ft.IconButton, ft.Text]:
    """从渲染树提取成交表 + 上一页/下一页按钮 + 页码文案。"""
    controls = _walk_controls(tree)
    tables = [c for c in controls if isinstance(c, ft.DataTable) and len(c.columns) == 6]
    assert tables, "渲染树中未找到成交明细表"
    prev_btns = [c for c in controls if isinstance(c, ft.IconButton) and c.icon == ft.Icons.NAVIGATE_BEFORE]
    next_btns = [c for c in controls if isinstance(c, ft.IconButton) and c.icon == ft.Icons.NAVIGATE_NEXT]
    # 页码文案形如 "1-50 / 101"：仅由数字、短横、空格与斜杠组成。
    page_texts = [
        c
        for c in controls
        if isinstance(c, ft.Text)
        and isinstance(c.value, str)
        and " / " in c.value
        and c.value.replace("-", "").replace(" ", "").replace("/", "").isdigit()
    ]
    assert len(prev_btns) == 1 and len(next_btns) == 1, "翻页按钮数量异常"
    assert len(page_texts) == 1, f"页码文案数量异常: {[t.value for t in page_texts]}"
    return tables[0], prev_btns[0], next_btns[0], page_texts[0]


def _mount_panel(trades: tuple[TradeRow, ...], run_id: str | None) -> Any:
    """挂载 BacktestResultPanel（带非空指标以渲染结果区）。"""
    component = make_component(
        BacktestResultPanel,
        metrics=(("total_return", 0.1),),
        trades=trades,
        run_id=run_id,
    )
    run_mount_effects(component)
    return component


def _first_row_code(table: ft.DataTable) -> str | None:
    return table.rows[0].cells[1].content.value


def _invoke(handler: Any, *args: Any) -> None:
    """调用 Flet 事件回调（stub 声明 0 参且可为 None，运行时接收 ControlEvent）。"""
    handler(*args)


class TestResolveTradesPage:
    """UIR-F11-004: 渲染前页码 clamp（切片/按钮/文案同帧一致）。"""

    @pytest.mark.parametrize(
        ("trades_page", "total_rows", "expected"),
        [
            (0, 0, 0),
            (2, 0, 0),
            (0, 1, 0),
            (3, 1, 0),
            (0, 50, 0),
            (2, 50, 0),
            (0, 51, 0),
            (1, 51, 1),
            (5, 51, 1),
            (2, 101, 2),
            (99, 101, 2),
            (-1, 101, 0),
        ],
    )
    def test_clamped_to_last_page(self, trades_page: int, total_rows: int, expected: int) -> None:
        assert _resolve_trades_page(trades_page, total_rows) == expected


class TestTradesPageAcrossResults:
    """UIR-F11-004: 结果身份变化时翻页复位，且首帧不越界。"""

    def test_101_to_10_first_frame_is_clamped(self, mock_i18n_state: object, mock_app_colors_state: object) -> None:
        """101 条翻到第 3 页 → props 更新为 10 条：首帧即 1-10/10，上一页禁用。"""
        component = _mount_panel(_make_trades(101), "run-a")
        for _ in range(2):
            _, _, next_btn, _ = _trades_view(render_once(component))
            _invoke(next_btn.on_click, MagicMock())
        _, prev_btn, next_btn, page_text = _trades_view(render_once(component))
        assert page_text.value == "101-101 / 101"
        assert next_btn.disabled is True

        component.kwargs["trades"] = _make_trades(10, "NEW")
        component.kwargs["run_id"] = "run-b"
        table, prev_btn, next_btn, page_text = _trades_view(render_once(component))
        # 首帧（effect 执行前）已夹取到第 1 页，切片/文案/按钮一致。
        assert page_text.value == "1-10 / 10"
        assert prev_btn.disabled is True
        assert next_btn.disabled is True
        assert len(table.rows) == 10
        assert _first_row_code(table) == "NEW00000.SZ"

    def test_101_to_51_first_frame_clamped_then_reset(
        self, mock_i18n_state: object, mock_app_colors_state: object
    ) -> None:
        """101 条第 3 页 → 51 条：首帧落在有效末页，effect 后复位到第 1 页。"""
        component = _mount_panel(_make_trades(101), "run-a")
        for _ in range(2):
            _, _, next_btn, _ = _trades_view(render_once(component))
            _invoke(next_btn.on_click, MagicMock())

        component.kwargs["trades"] = _make_trades(51, "NEW")
        component.kwargs["run_id"] = "run-b"
        _, prev_btn, next_btn, page_text = _trades_view(render_once(component))
        assert page_text.value == "51-51 / 51"
        assert prev_btn.disabled is False
        assert next_btn.disabled is True

        component._run_render_effects()
        _, prev_btn, _, page_text = _trades_view(render_once(component))
        assert page_text.value == "1-50 / 51"
        assert prev_btn.disabled is True

    def test_51_to_empty_to_101_resets(self, mock_i18n_state: object, mock_app_colors_state: object) -> None:
        """51 条第 2 页 → 空结果（run_id None）→ 101 条新结果：从第 1 页开始。"""
        component = _mount_panel(_make_trades(51), "run-a")
        _, _, next_btn, _ = _trades_view(render_once(component))
        _invoke(next_btn.on_click, MagicMock())
        _, _, _, page_text = _trades_view(render_once(component))
        assert page_text.value == "51-51 / 51"

        component.kwargs["trades"] = ()
        component.kwargs["run_id"] = None
        render_once(component)  # 空结果帧
        component._run_render_effects()

        component.kwargs["trades"] = _make_trades(101, "NEW")
        component.kwargs["run_id"] = "run-c"
        table, prev_btn, _, page_text = _trades_view(render_once(component))
        assert page_text.value == "1-50 / 101"
        assert prev_btn.disabled is True
        assert _first_row_code(table) == "NEW00000.SZ"

    def test_same_count_different_run_resets(self, mock_i18n_state: object, mock_app_colors_state: object) -> None:
        """两次条数相同但 run_id 不同：不得因条数相同保留旧页。"""
        component = _mount_panel(_make_trades(101), "run-a")
        for _ in range(2):
            _, _, next_btn, _ = _trades_view(render_once(component))
            _invoke(next_btn.on_click, MagicMock())
        _, _, _, page_text = _trades_view(render_once(component))
        assert page_text.value == "101-101 / 101"

        component.kwargs["trades"] = _make_trades(101, "NEW")
        component.kwargs["run_id"] = "run-b"
        render_once(component)  # 新结果首帧（同条数，页码仍合法）
        component._run_render_effects()
        table, prev_btn, _, page_text = _trades_view(render_once(component))
        assert page_text.value == "1-50 / 101"
        assert prev_btn.disabled is True
        assert _first_row_code(table) == "NEW00000.SZ"

    def test_same_run_rerender_keeps_valid_page(self, mock_i18n_state: object, mock_app_colors_state: object) -> None:
        """同一 run 的重渲染（如 locale/theme 切换）不回到第 1 页。"""
        component = _mount_panel(_make_trades(101), "run-a")
        _, _, next_btn, _ = _trades_view(render_once(component))
        _invoke(next_btn.on_click, MagicMock())
        _, _, _, page_text = _trades_view(render_once(component))
        assert page_text.value == "51-100 / 101"

        component._run_render_effects()
        _, prev_btn, _, page_text = _trades_view(render_once(component))
        assert page_text.value == "51-100 / 101"
        assert prev_btn.disabled is False


class TestBuildIcChart:
    """_build_ic_chart 纯函数单测。"""

    def test_build_ic_chart_with_data(self, sample_result: BacktestResult) -> None:
        with patch("ui.components.backtest.backtest_result_panel.I18n.get") as mock_i18n:
            mock_i18n.return_value = "mock_text"
            container = _build_ic_chart((0.02, 0.04, -0.01, 0.05))

        assert isinstance(container, ft.Container)
        assert isinstance(container.content, fch.BarChart)

    def test_build_ic_chart_empty(self, empty_result: BacktestResult) -> None:
        with patch("ui.components.backtest.backtest_result_panel.I18n.get") as mock_i18n:
            mock_i18n.return_value = "mock_text"
            container = _build_ic_chart(())

        assert isinstance(container, ft.Container)
        assert isinstance(container.content, ft.Text)

    def test_build_ic_chart_labels_only_extremes(self, sample_result: BacktestResult) -> None:
        """flet-charts 1.2：只给正/负 IC 极值柱直标数值，避免密集柱标签重叠。"""
        with patch("ui.components.backtest.backtest_result_panel.I18n.get") as mock_i18n:
            mock_i18n.return_value = "mock_text"
            container = _build_ic_chart((0.01, -0.05, 0.03), ("2024-01", "2024-02", "2024-03"))

        chart = container.content
        assert isinstance(chart, fch.BarChart)
        labelled = {group.x: group.rods[0].label.text for group in chart.groups if group.rods[0].label is not None}
        assert labelled == {1: "-0.05", 2: "+0.03"}, "仅负向最小值与正向最大值柱带直标"

    def test_build_ic_chart_no_result(self) -> None:
        with patch("ui.components.backtest.backtest_result_panel.I18n.get") as mock_i18n:
            mock_i18n.return_value = "mock_text"
            container = _build_ic_chart(())

        assert isinstance(container, ft.Container)
        assert isinstance(container.content, ft.Text)


class TestBacktestChartContext:
    """图表语境增强（日期横轴/轴标题/图例/基准/摘要）.

    用真实 ``I18n.get(key)`` 同源比对（不 patch 为 mock 文本），
    断言与实现采用同一取值路径，避免退化弱断言。
    """

    def test_nav_chart_date_labels_and_axis_title(self) -> None:
        """底轴含日期 labels；底/左轴 title 与真实 i18n 同源。"""
        container = _build_nav_chart((100.0, 110.0), ("2024-01-02", "2024-01-03"))
        chart = container.content.controls[1]
        assert isinstance(chart, fch.LineChart)
        assert chart.bottom_axis.labels[0].label == "2024-01-02"
        assert chart.bottom_axis.labels[1].value == 1
        assert chart.bottom_axis.title.value == I18n.get("backtest_chart_axis_date")
        assert chart.left_axis.title.value == I18n.get("backtest_chart_axis_nav_value")

    def test_nav_chart_strategy_tooltip_contains_date_and_series(self) -> None:
        """单系列 hover 明细包含日期与策略图例文本（同源 i18n）。"""
        container = _build_nav_chart((100.0, 110.0), ("2024-01-02", "2024-01-03"))
        chart = container.content.controls[1]
        point = chart.data_series[0].points[0]
        assert point.tooltip == f"2024-01-02 {I18n.get('backtest_chart_legend_strategy')}: 100"

    def test_nav_chart_single_series_without_benchmark(self) -> None:
        """无基准 → 单系列，图例仅策略一项。"""
        container = _build_nav_chart((100.0, 110.0), ("2024-01-02", "2024-01-03"))
        chart = container.content.controls[1]
        legend_row = container.content.controls[0]
        assert len(chart.data_series) == 1
        assert len(legend_row.controls) == 1

    def test_nav_chart_two_series_when_benchmark_present(self) -> None:
        """基准与净值等长 → 双系列 + 双图例（策略/基准）。"""
        container = _build_nav_chart(
            (100.0, 110.0),
            ("2024-01-02", "2024-01-03"),
            (100.0, 108.0),
        )
        chart = container.content.controls[1]
        legend_row = container.content.controls[0]
        assert len(chart.data_series) == 2
        assert len(legend_row.controls) == 2
        # 基准系列为虚线段
        assert chart.data_series[1].dash_pattern == [6, 4]

    def test_nav_chart_benchmark_len_mismatch_dropped(self) -> None:
        """基准长度与净值不一致（数据异常）→ 不渲染基准，图例仅策略。

        MINOR-08: 显式提示条出现（不静默隐藏），LineChart 位于第 3 个控件（图例/提示/图）。
        """
        container = _build_nav_chart((100.0, 110.0), ("a", "b"), (100.0,))
        chart = container.content.controls[2]
        assert isinstance(chart, fch.LineChart)
        assert len(chart.data_series) == 1
        assert len(container.content.controls[0].controls) == 1

    def test_nav_chart_benchmark_len_mismatch_shows_notice(self) -> None:
        """MINOR-08: 基准长度不一致 → 显式提示条（i18n 同源），基准曲线不渲染。"""
        container = _build_nav_chart((100.0, 110.0), ("a", "b"), (100.0,))
        # controls: [图例行, 基准不完整提示, LineChart]
        assert len(container.content.controls) == 3
        notice = container.content.controls[1]
        assert isinstance(notice, ft.Row)
        notice_texts = [c for c in notice.controls if isinstance(c, ft.Text)]
        assert [t.value for t in notice_texts] == [I18n.get("backtest_benchmark_incomplete")]
        chart = container.content.controls[2]
        assert isinstance(chart, fch.LineChart)
        assert len(chart.data_series) == 1

    def test_nav_chart_benchmark_empty_no_notice(self) -> None:
        """MINOR-08: 基准为空（未配置基准）→ 无提示条，仅图例行 + LineChart。"""
        container = _build_nav_chart((100.0, 110.0), ("a", "b"), ())
        assert len(container.content.controls) == 2
        assert isinstance(container.content.controls[1], fch.LineChart)

    def test_nav_chart_axis_labels_sampled_when_many_dates(self) -> None:
        """MINOR-08: 大量日期 → 横轴刻度抽样（<=8），首尾 label 正确。"""
        dates = tuple(f"2024-01-{d:02d}" for d in range(1, 31))  # 30 个日期
        container = _build_nav_chart(tuple(100.0 + i for i in range(30)), dates)
        chart = container.content.controls[1]
        assert isinstance(chart, fch.LineChart)
        labels = chart.bottom_axis.labels
        assert 6 <= len(labels) <= 10
        assert labels[0].value == 0
        assert labels[0].label == "2024-01-01"
        assert labels[-1].value == 29
        assert labels[-1].label == "2024-01-30"

    def test_nav_chart_axis_labels_all_when_few_dates(self) -> None:
        """MINOR-08: 少量日期（<=8）→ 全量标签，回归不变。"""
        container = _build_nav_chart((100.0, 110.0), ("2024-01-02", "2024-01-03"))
        chart = container.content.controls[1]
        assert isinstance(chart, fch.LineChart)
        labels = chart.bottom_axis.labels
        assert len(labels) == 2
        assert labels[0].label == "2024-01-02"
        assert labels[1].label == "2024-01-03"

    def test_ic_chart_date_labels_and_tooltip(self) -> None:
        """IC 图底轴日期 labels、轴 title、rod hover 明细（真实 i18n 同源）。"""
        container = _build_ic_chart((0.02, -0.01), ("2024-01-02", "2024-01-03"))
        chart = container.content
        assert isinstance(chart, fch.BarChart)
        assert chart.bottom_axis.labels[0].label == "2024-01-02"
        assert chart.bottom_axis.title.value == I18n.get("backtest_chart_axis_date")
        assert chart.left_axis.title.value == I18n.get("backtest_chart_axis_ic_value")
        assert "2024-01-02" in str(chart.groups[0].rods[0].tooltip)

    def test_chart_summary_selectable_and_content(self) -> None:
        """摘要可选中且内容与真实 i18n 同源（来源/总收益/最大回撤）。"""
        text = _build_chart_summary(
            "test_strategy",
            "000300.SH",
            ("2024-01-02", "2024-01-31"),
            (100.0, 110.0),
            {"total_return": 0.1, "max_drawdown": 0.05},
        )
        assert isinstance(text, ft.Text)
        assert text.selectable is True
        assert I18n.get("backtest_chart_summary_source", strategy="test_strategy", benchmark="000300.SH") in text.value
        assert I18n.get("backtest_chart_summary_total_return", value="10.00%") in text.value
        assert I18n.get("backtest_chart_summary_max_dd", value="5.00%") in text.value
        # DAT-07①: 摘要末尾显式标注基本面数据为最新修订版（重述偏差 tradeoff）
        assert I18n.get("backtest_chart_summary_data_note") in text.value
        # DAT-08②: 摘要末尾仍显式标注行业口径（as-of 还原 + 上游覆盖深度残余）
        assert I18n.get("backtest_chart_summary_industry_note") in text.value

    def test_chart_summary_missing_metrics_omit_percent_lines(self) -> None:
        """BRR-F1: 指标缺键 → 摘要不生成收益/回撤百分比行（不伪装 0.00%）。"""
        text = _build_chart_summary("test_strategy", "000300.SH", ("2024-01-02", "2024-01-31"), (100.0, 110.0), {})
        assert I18n.get("backtest_chart_summary_total_return", value="0.00%") not in text.value
        assert I18n.get("backtest_chart_summary_max_dd", value="0.00%") not in text.value

    def test_chart_summary_explicit_none_omits_percent_lines(self) -> None:
        """BRR-F1: 指标值为 None（未测量）→ 摘要不生成百分比行。"""
        text = _build_chart_summary(
            "test_strategy",
            "000300.SH",
            ("2024-01-02", "2024-01-31"),
            (100.0, 110.0),
            {"total_return": None, "max_drawdown": None},
        )
        assert I18n.get("backtest_chart_summary_total_return", value="0.00%") not in text.value
        assert I18n.get("backtest_chart_summary_max_dd", value="0.00%") not in text.value

    def test_chart_summary_real_zero_still_renders_zero_percent(self) -> None:
        """BRR-F1: 真实 0 仍在摘要中生成 0.00% 行。"""
        text = _build_chart_summary(
            "test_strategy",
            "000300.SH",
            ("2024-01-02", "2024-01-31"),
            (100.0, 110.0),
            {"total_return": 0.0, "max_drawdown": 0.0},
        )
        assert I18n.get("backtest_chart_summary_total_return", value="0.00%") in text.value
        assert I18n.get("backtest_chart_summary_max_dd", value="0.00%") in text.value

    def test_chart_summary_translates_historical_strategy_name(self) -> None:
        """E1: 历史英文旧值经 translate_strategy_name 兜底翻译（不再原样透传）。"""
        from ui.i18n import translate_strategy_name

        I18n.set_locale("zh_CN")
        text = _build_chart_summary(
            "Value Investing",  # 历史英文旧值（库内未迁移数据）
            "000300.SH",
            ("2024-01-02", "2024-01-31"),
            (100.0, 110.0),
            {"total_return": 0.1, "max_drawdown": 0.05},
        )
        # 渲染策略名为翻译后值（"价值投资"），非原始英文
        translated = translate_strategy_name("Value Investing")
        assert translated == "价值投资"
        assert I18n.get("backtest_chart_summary_source", strategy=translated, benchmark="000300.SH") in text.value
        # 英文旧值不再原样透传进摘要文本（整段 text 应无该英文策略名）
        assert "Value Investing" not in text.value
        I18n.set_locale("zh_CN")


class TestBuildMonthlyTable:
    """_build_monthly_table 纯函数单测。"""

    def test_build_monthly_table_with_data(self, sample_result: BacktestResult) -> None:
        with patch("ui.components.backtest.backtest_result_panel.I18n.get") as mock_i18n:
            mock_i18n.return_value = "mock_text"
            container = _build_monthly_table(_to_period_stats_rows(sample_result.period_stats))

        assert isinstance(container, ft.Container)
        assert isinstance(container.content, ft.DataTable)

    def test_build_monthly_table_empty(self, empty_result: BacktestResult) -> None:
        with patch("ui.components.backtest.backtest_result_panel.I18n.get") as mock_i18n:
            mock_i18n.return_value = "mock_text"
            container = _build_monthly_table(())

        assert isinstance(container, ft.Container)
        assert isinstance(container.content, ft.Text)

    def test_build_monthly_table_no_result(self) -> None:
        with patch("ui.components.backtest.backtest_result_panel.I18n.get") as mock_i18n:
            mock_i18n.return_value = "mock_text"
            container = _build_monthly_table(())

        assert isinstance(container, ft.Container)
        assert isinstance(container.content, ft.Text)

    def test_missing_benchmark_and_excess_render_na_not_zero(self) -> None:
        """UIR-F11-003: 基准/超额缺失（None）→ 单元格 N/A + 中性色，不得渲染 0.00%。"""
        with patch("ui.components.backtest.backtest_result_panel.I18n.get") as mock_i18n:
            mock_i18n.return_value = "mock_text"
            container = _build_monthly_table((("2024-01", 0.1, None, None),))

        table = container.content
        assert isinstance(table, ft.DataTable)
        texts = [cell.content for cell in table.rows[0].cells if isinstance(cell.content, ft.Text)]
        assert [t.value for t in texts] == ["2024-01", "10.00%", "N/A", "N/A"]
        assert texts[2].color == AppColors.TEXT_SECONDARY
        assert texts[3].color == AppColors.TEXT_SECONDARY

    def test_real_zero_benchmark_and_excess_render_zero_percent(self) -> None:
        """真实 0 收益仍渲染 0.00%（缺失与零值可区分，且零值不误判涨跌色）。"""
        with patch("ui.components.backtest.backtest_result_panel.I18n.get") as mock_i18n:
            mock_i18n.return_value = "mock_text"
            container = _build_monthly_table((("2024-01", 0.0, 0.0, 0.0),))

        table = container.content
        assert isinstance(table, ft.DataTable)
        texts = [cell.content for cell in table.rows[0].cells if isinstance(cell.content, ft.Text)]
        assert [t.value for t in texts] == ["2024-01", "0.00%", "0.00%", "0.00%"]
        assert texts[1].color == AppColors.TEXT_PRIMARY
        assert texts[3].color == AppColors.TEXT_PRIMARY

    def test_monthly_return_direction_uses_a_share_colors(self) -> None:
        """月表收益/超额方向遵循 A 股红涨绿跌（正 UP_RED / 负 DOWN_GREEN）。"""
        with patch("ui.components.backtest.backtest_result_panel.I18n.get") as mock_i18n:
            mock_i18n.return_value = "mock_text"
            container = _build_monthly_table((("2024-01", 0.05, 0.01, 0.02), ("2024-02", -0.02, 0.01, -0.03)))

        table = container.content
        assert isinstance(table, ft.DataTable)
        positive = [cell.content for cell in table.rows[0].cells]
        negative = [cell.content for cell in table.rows[1].cells]
        assert positive[1].color == AppColors.UP_RED
        assert positive[3].color == AppColors.UP_RED
        assert negative[1].color == AppColors.DOWN_GREEN
        assert negative[3].color == AppColors.DOWN_GREEN


class TestScrollableTableMigration:
    """P1-03 / Flet 1.2: 月度表/成交表使用核心 ft.DataTable(scroll=...)（sticky header + 双向滚动）。

    - 长周期月度表（60 个月）末行必须可渲染，不被 TabBarView 裁切；
    - 表格须固定表头（fixed_top_rows=1）且 expand=True（否则行不构建）；
    - build_rows_on_demand 随 E2E 模式切换（E2E 全量构建保语义树确定）。
    """

    @staticmethod
    def _monthly_stats(count: int) -> tuple[tuple[str, float, float, float], ...]:
        return tuple(
            (
                f"{2024 + i // 12}-{i % 12 + 1:02d}",
                0.01 * ((i % 5) - 2),
                0.005,
                0.01 * ((i % 5) - 2) - 0.005,
            )
            for i in range(count)
        )

    def test_monthly_60_rows_uses_scrollable_table_and_last_row_renderable(self) -> None:
        stats = self._monthly_stats(60)
        container = _build_monthly_table(stats)

        table = container.content
        assert isinstance(table, ft.DataTable)
        assert table.expand is True
        assert table.fixed_top_rows == 1
        # 核心滚动模式 + 等高行 + 内容最小宽度（取代 DataTable2 的 min_width/data_row_height）
        assert table.scroll == ft.ScrollMode.AUTO
        assert table.min_content_width == _MONTHLY_TABLE_MIN_WIDTH
        assert table.data_row_min_height == table.data_row_max_height
        assert len(table.rows) == 60
        # 末行（2028-12）必须存在于渲染结果中（长周期不再被裁切）
        last_row = table.rows[-1]
        assert last_row.cells[0].content.value == "2028-12"
        assert last_row.cells[0].content.color == AppColors.TEXT_PRIMARY

    def test_trades_200_rows_uses_scrollable_table_with_sticky_header(self) -> None:
        container = _build_trades_table(_make_trades(200), 0, MagicMock())

        assert isinstance(container.content, ft.Column)
        table = container.content.controls[0]
        assert isinstance(table, ft.DataTable)
        assert table.expand is True
        assert table.fixed_top_rows == 1
        assert table.scroll == ft.ScrollMode.AUTO
        assert table.min_content_width == _TRADES_TABLE_MIN_WIDTH
        assert table.data_row_min_height == table.data_row_max_height
        # 分页切片：首页 50 行（内部滚动由 ft.DataTable.scroll 承载，表头固定）
        assert len(table.rows) == _TRADES_PAGE_SIZE
        assert table.rows[0].cells[1].content.value == "OLD00000.SZ"

    @pytest.mark.parametrize(("e2e", "expected"), [(False, True), (True, False)])
    def test_build_rows_on_demand_follows_e2e_mode(
        self, monkeypatch: pytest.MonkeyPatch, e2e: bool, expected: bool
    ) -> None:
        """非 E2E 按视口构建；E2E 全量构建保证语义树确定性。"""
        monkeypatch.setattr("ui.components.backtest.backtest_result_panel.is_e2e_mode", lambda: e2e)

        monthly = _build_monthly_table(self._monthly_stats(2)).content
        assert isinstance(monthly, ft.DataTable)
        assert monthly.build_rows_on_demand is expected

        trades = _build_trades_table(_make_trades(2), 0, MagicMock()).content.controls[0]
        assert isinstance(trades, ft.DataTable)
        assert trades.build_rows_on_demand is expected


class TestBacktestResultPanelContract:
    """契约守护测试：声明式组件禁止命令式模式。"""

    def test_no_imperative_patterns(self) -> None:
        """grep 命令式禁止模式 = 0（did_mount/will_unmount/refresh_locale/.update()/class X(ft.Container)/set_result/set_chart_min_height）。"""
        from pathlib import Path

        panel_path = (
            Path(__file__).parent.parent.parent.parent / "ui" / "components" / "backtest" / "backtest_result_panel.py"
        )
        content = panel_path.read_text(encoding="utf-8")

        forbidden_patterns = [
            "def did_mount",
            "def will_unmount",
            "def refresh_locale",
            "self.update()",
            "class BacktestResultPanel(ft.Container)",
            "class BacktestResultPanel(ft.UserControl)",
            "PageRefMixin",
            "def set_result",
            "def set_chart_min_height",
        ]
        for pattern in forbidden_patterns:
            assert pattern not in content, f"禁止命令式模式: {pattern}"

    def test_is_declarative_component(self) -> None:
        """验证是 @ft.component 声明式组件。"""
        from pathlib import Path

        panel_path = (
            Path(__file__).parent.parent.parent.parent / "ui" / "components" / "backtest" / "backtest_result_panel.py"
        )
        content = panel_path.read_text(encoding="utf-8")

        assert "@ft.component" in content
        assert "def BacktestResultPanel(" in content

    def test_trades_page_reset_on_new_result(self) -> None:
        """UIR-F11-004: 新回测结果到达时翻页重置到第 1 页（use_effect 依赖 run_id）。

        声明式组件渲染逻辑由 Flet 框架保证，本测试按本文件契约守护范式
        校验重置 effect 的关键结构存在且依赖结果身份（非条数/引用推断），
        防止回退为无重置实现。
        """
        from pathlib import Path

        panel_path = (
            Path(__file__).parent.parent.parent.parent / "ui" / "components" / "backtest" / "backtest_result_panel.py"
        )
        content = panel_path.read_text(encoding="utf-8")

        assert "ft.use_effect(_reset_trades_page, dependencies=[run_id])" in content
        assert "set_trades_page(0)" in content
        assert "_resolve_trades_page(trades_page, total_rows)" in content

    def test_uses_i18n_observable_state(self) -> None:
        """验证通过 ft.use_state(get_observable_state) 订阅 i18n 自动重渲染。"""
        from pathlib import Path

        panel_path = (
            Path(__file__).parent.parent.parent.parent / "ui" / "components" / "backtest" / "backtest_result_panel.py"
        )
        content = panel_path.read_text(encoding="utf-8")

        assert "ft.use_state(get_observable_state)" in content
