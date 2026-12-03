from collections.abc import Mapping
from datetime import date, datetime
import dataclasses
from decimal import Decimal
from typing import Literal, cast

import polars as pl
import pytest

import ui.i18n as ui_i18n
from core.i18n import I18n
from strategies.backtest.config import BacktestConfig, BacktestResult
from strategies.backtest.metrics import BacktestMetrics, PROFIT_THRESHOLD
from strategies.backtest.report import BacktestReport


def _trades_with_pnl(pnls: list[float | None]) -> pl.DataFrame:
    """构造 format_trade_summary 所需的主动平仓 trades 表（realized_pnl 可含 None）。"""
    return pl.DataFrame(
        {
            "trade_date": [date(2024, 1, 2)] * len(pnls),
            "ts_code": ["000001.SZ"] * len(pnls),
            "action": ["sell"] * len(pnls),
            "exit_reason": ["REBALANCE"] * len(pnls),
            "price": [10.0] * len(pnls),
            "volume": [1000] * len(pnls),
            "realized_pnl": pnls,
        }
    )


def _trades_with_scope(rows: list[tuple[str, str | None, float | None]]) -> pl.DataFrame:
    """构造含 action / exit_reason / realized_pnl 的 trades，用于验证主动平仓口径。"""
    return pl.DataFrame(
        {
            "trade_date": [date(2024, 1, 2)] * len(rows),
            "ts_code": ["000001.SZ"] * len(rows),
            "action": [row[0] for row in rows],
            "exit_reason": [row[1] for row in rows],
            "price": [10.0] * len(rows),
            "volume": [1000] * len(rows),
            "realized_pnl": [row[2] for row in rows],
        }
    )


@pytest.fixture(autouse=True)
def reset_i18n():
    """Ensure I18n is initialized in zh_CN for each test.

    A2-fix3: 不清空 _listeners (保留 ui/i18n.py _sync_i18n_state 全局订阅).
    Regression fix: 保存/恢复 _listeners 快照, 清理测试中 subscribe 的泄漏回调.
    """
    saved_listeners = list(I18n._listeners) if I18n._listeners else None
    I18n._initialized = False
    I18n._locale = "zh_CN"
    I18n._strings_cache = {}
    I18n._missing_keys = {}
    ui_i18n._i18n_state = None
    I18n.initialize("zh_CN")
    yield
    I18n._listeners = saved_listeners
    I18n._initialized = False
    I18n._locale = "zh_CN"
    I18n._strings_cache = {}
    I18n._missing_keys = {}
    ui_i18n._i18n_state = None


@pytest.fixture
def backtest_config() -> BacktestConfig:
    return BacktestConfig(
        start_date=date(2024, 1, 1),
        end_date=date(2024, 1, 31),
        initial_capital=1_000_000.0,
    )


@pytest.fixture
def backtest_result(backtest_config: BacktestConfig) -> BacktestResult:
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
                "ts_code": ["000001.SZ", "000001.SZ"],
                "action": ["buy", "sell"],
                "exit_reason": [None, "REBALANCE"],
                "price": [10.0, 11.0],
                "volume": [1000, 1000],
                "realized_pnl": [0.0, 800.0],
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
            "total_return": 0.01,
            "annualized_return": 0.12,
            "sharpe_ratio": 1.5,
            "max_drawdown": 0.05,
            "calmar_ratio": 2.4,
            "ic_mean": 0.03,
            "ic_ir": 0.5,
            "win_rate": 0.6,
            "profit_factor": 1.8,
            "total_trades": 2,
        },
        ic_series=pl.Series([0.02, 0.04]),
        period_stats=pl.DataFrame(
            {
                "year_month": ["2024-01"],
                "monthly_return": [0.01],
                "benchmark_return": [0.008],
                "excess_return": [0.002],
                "start_nav": [100.0],
                "end_nav": [101.0],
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


class TestBacktestReport:
    def test_format_summary_uses_metrics_dict(self, backtest_result: BacktestResult) -> None:
        report = BacktestReport()
        summary = report.format_summary(backtest_result)
        assert "test_strategy" in summary
        assert "1.00%" in summary
        assert "1.5000" in summary
        assert "5.00%" in summary

    def test_format_summary_with_empty_metrics(self, empty_result: BacktestResult) -> None:
        report = BacktestReport()
        summary = report.format_summary(empty_result)
        assert "empty_strategy" in summary
        # 缺键表示「指标未算出」，渲染 N/A，不伪装成真实 0（R21）
        assert "0.00%" not in summary
        for key in ("total_return", "max_drawdown", "total_trades"):
            assert f"{I18n.get(f'report_{key}')}: N/A" in summary

    def test_format_summary_win_rate_none_renders_na(self, backtest_result: BacktestResult) -> None:
        """win_rate 为 None（无主动决策平仓）时渲染 N/A，与 profit_factor 一致（D4-6）。"""
        result = dataclasses.replace(
            backtest_result,
            metrics={**backtest_result.metrics, "win_rate": None},
        )
        summary = BacktestReport().format_summary(result)
        assert f"{I18n.get('report_win_rate')}: N/A" in summary

    def test_format_summary_all_optional_none_render_na(self, backtest_result: BacktestResult) -> None:
        """D5-C1/M3 门禁: 所有可能为 None 的指标键同时置 None 时，format_summary 逐项渲染
        ``<label>: N/A`` 且不抛异常。把「逐项手写 N/A 分支容易漏」变成门禁——当前
        sharpe_ratio 即为此前漏网处，本测试对其显式约束（R21 对齐）。"""
        none_keys = [
            "annualized_return",
            "sharpe_ratio",
            "calmar_ratio",
            "ic_mean",
            "ic_ir",
            "win_rate",
            "profit_factor",
        ]
        result = dataclasses.replace(
            backtest_result,
            metrics={**backtest_result.metrics, **{k: None for k in none_keys}},
        )
        summary = BacktestReport().format_summary(result)
        for k in none_keys:
            # 所有可 None 指标键的 i18n key 均为 `report_<key>`，渲染一致为 `:` 加 N/A
            assert f"{I18n.get(f'report_{k}')}: N/A" in summary, f"metric {k} 未渲染 N/A"

    def test_format_summary_with_data_warnings(self, backtest_result: BacktestResult) -> None:
        result_with_warning = backtest_result.with_warnings(list(backtest_result.data_warnings) + ["test warning"])
        report = BacktestReport()
        summary = report.format_summary(result_with_warning)
        assert I18n.get("report_section_data_warnings") in summary
        assert "test warning" in summary

    def test_format_monthly_stats(self, backtest_result: BacktestResult) -> None:
        report = BacktestReport()
        stats = report.format_monthly_stats(backtest_result)
        assert "2024-01" in stats
        assert "1.00%" in stats

    def test_format_monthly_stats_empty(self, empty_result: BacktestResult) -> None:
        report = BacktestReport()
        stats = report.format_monthly_stats(empty_result)
        assert I18n.get("report_no_monthly_stats") in stats

    def test_format_monthly_stats_none_benchmark_renders_na(self, backtest_result: BacktestResult) -> None:
        """M18-F3: 基准该月无数据（None，如基准指数全区间缺行）渲染 N/A，
        不得伪装成 0.00%（与 BT-04「None=未测量≠0」语义衔接）。"""
        result = dataclasses.replace(
            backtest_result,
            period_stats=pl.DataFrame(
                {
                    "year_month": ["2024-01"],
                    "monthly_return": [0.01],
                    "benchmark_return": [None],
                    "excess_return": [None],
                    "start_nav": [100.0],
                    "end_nav": [101.0],
                }
            ),
        )
        stats = BacktestReport().format_monthly_stats(result)
        assert "2024-01" in stats
        assert "1.00%" in stats
        assert "N/A" in stats
        # 月度收益与基准/超额列均不得出现 0.00%（None 不再被抹平为 0）
        assert "0.00%" not in stats

    def test_format_monthly_stats_zero_return_still_renders_zero(self, backtest_result: BacktestResult) -> None:
        """M18-F3 对照：真实 0.0 收益仍渲染 0.00%，None 与 0 语义不混淆。"""
        result = dataclasses.replace(
            backtest_result,
            period_stats=pl.DataFrame(
                {
                    "year_month": ["2024-01"],
                    "monthly_return": [0.0],
                    "benchmark_return": [0.0],
                    "excess_return": [0.0],
                    "start_nav": [100.0],
                    "end_nav": [100.0],
                }
            ),
        )
        stats = BacktestReport().format_monthly_stats(result)
        assert "0.00%" in stats
        assert "N/A" not in stats

    def test_format_monthly_stats_non_finite_renders_na(self, backtest_result: BacktestResult) -> None:
        """UIR-F11-003: NaN/inf（畸形/旧历史快照）与 None 同口径渲染 N/A，不得输出 nan%。"""
        result = dataclasses.replace(
            backtest_result,
            period_stats=pl.DataFrame(
                {
                    "year_month": ["2024-01"],
                    "monthly_return": [float("nan")],
                    "benchmark_return": [float("inf")],
                    "excess_return": [None],
                    "start_nav": [100.0],
                    "end_nav": [101.0],
                }
            ),
        )
        stats = BacktestReport().format_monthly_stats(result)
        assert "nan%" not in stats
        assert "inf%" not in stats
        assert "N/A" in stats

    def test_format_trade_summary(self, backtest_result: BacktestResult) -> None:
        report = BacktestReport()
        trade_summary = report.format_trade_summary(backtest_result)
        assert f"{I18n.get('report_total_trades_count')}: 2" in trade_summary
        assert "800.00" in trade_summary

    def test_format_trade_summary_empty(self, empty_result: BacktestResult) -> None:
        report = BacktestReport()
        trade_summary = report.format_trade_summary(empty_result)
        assert I18n.get("report_no_trades") in trade_summary

    def test_format_trade_summary_zero_pnl_not_counted_as_loss(self, backtest_result: BacktestResult) -> None:
        """realized_pnl == 0 归入 DRAW，不计入亏损次数。

        backtest_result 的 realized_pnl = [0.0, 800.0]：
        - 800.0 为盈利
        - 0.0 为平局（DRAW），不再计入亏损
        """
        report = BacktestReport()
        summary = report.format_trade_summary(backtest_result)
        assert f"{I18n.get('report_winning_count')}: 1" in summary
        assert f"{I18n.get('report_losing_count')}: 0" in summary

    def test_format_trade_summary_draw_excluded_from_loss(self, backtest_result: BacktestResult) -> None:
        """混合盈亏中 0 归入 DRAW，仅负值计入亏损。"""
        trades_with_draw = pl.DataFrame(
            {
                "trade_date": [date(2024, 1, 2), date(2024, 1, 3), date(2024, 1, 4)],
                "ts_code": ["000001.SZ", "000001.SZ", "000002.SZ"],
                "action": ["buy", "sell", "sell"],
                "exit_reason": [None, "REBALANCE", "REBALANCE"],
                "price": [10.0, 11.0, 9.0],
                "volume": [1000, 1000, 1000],
                "realized_pnl": [0.0, 800.0, -500.0],
            }
        )
        result = dataclasses.replace(backtest_result, trades=trades_with_draw)
        report = BacktestReport()
        summary = report.format_trade_summary(result)
        assert f"{I18n.get('report_total_trades_count')}: 3" in summary
        assert f"{I18n.get('report_winning_count')}: 1" in summary
        assert f"{I18n.get('report_losing_count')}: 1" in summary

    def test_profit_threshold_shared_constant(self) -> None:
        """PROFIT_THRESHOLD 常量在 report 与 metrics 间共享，值为 0.0"""
        assert PROFIT_THRESHOLD == 0.0


class TestFormatTradeSummaryExtremes:
    """BR-01: max_win 只取盈利组、max_loss 只取亏损组；无对应样本渲染 N/A（R21）。

    分组口径沿用 PROFIT_THRESHOLD（0 归 DRAW，既非盈利也非亏损），不得改变。
    """

    def test_all_profits_max_loss_renders_na(self, backtest_result: BacktestResult) -> None:
        result = dataclasses.replace(backtest_result, trades=_trades_with_pnl([100.0, 200.0]))
        summary = BacktestReport().format_trade_summary(result)
        assert f"{I18n.get('report_winning_count')}: 2" in summary
        assert f"{I18n.get('report_losing_count')}: 0" in summary
        assert f"{I18n.get('report_max_win')}: 200.00" in summary
        assert f"{I18n.get('report_max_loss')}: N/A" in summary

    def test_all_losses_max_win_renders_na(self, backtest_result: BacktestResult) -> None:
        result = dataclasses.replace(backtest_result, trades=_trades_with_pnl([-100.0, -50.0]))
        summary = BacktestReport().format_trade_summary(result)
        assert f"{I18n.get('report_winning_count')}: 0" in summary
        assert f"{I18n.get('report_losing_count')}: 2" in summary
        assert f"{I18n.get('report_max_win')}: N/A" in summary
        assert f"{I18n.get('report_max_loss')}: -100.00" in summary

    def test_only_draw_both_extremes_na_but_avg_zero(self, backtest_result: BacktestResult) -> None:
        """仅 DRAW：两极值均 N/A（无对应分组样本），均值仍按真实 0 渲染 0.00。"""
        result = dataclasses.replace(backtest_result, trades=_trades_with_pnl([0.0, 0.0]))
        summary = BacktestReport().format_trade_summary(result)
        assert f"{I18n.get('report_winning_count')}: 0" in summary
        assert f"{I18n.get('report_losing_count')}: 0" in summary
        assert f"{I18n.get('report_max_win')}: N/A" in summary
        assert f"{I18n.get('report_max_loss')}: N/A" in summary
        assert f"{I18n.get('report_avg_profit')}: 0.00" in summary

    def test_no_valid_pnl_renders_na(self, backtest_result: BacktestResult) -> None:
        """realized_pnl 全为 None：无有效 PNL，两极值均 N/A，交易总数如实保留。"""
        result = dataclasses.replace(backtest_result, trades=_trades_with_pnl([None, None]))
        summary = BacktestReport().format_trade_summary(result)
        assert f"{I18n.get('report_total_trades_count')}: 2" in summary
        assert f"{I18n.get('report_max_win')}: N/A" in summary
        assert f"{I18n.get('report_max_loss')}: N/A" in summary

    def test_mixed_sample_uses_grouped_extremes(self, backtest_result: BacktestResult) -> None:
        result = dataclasses.replace(backtest_result, trades=_trades_with_pnl([-100.0, 0.0, 50.0, 200.0]))
        summary = BacktestReport().format_trade_summary(result)
        assert f"{I18n.get('report_winning_count')}: 2" in summary
        assert f"{I18n.get('report_losing_count')}: 1" in summary
        assert f"{I18n.get('report_max_win')}: 200.00" in summary
        assert f"{I18n.get('report_max_loss')}: -100.00" in summary
        assert "N/A" not in summary

    def test_real_zero_not_rendered_as_extreme(self, backtest_result: BacktestResult) -> None:
        """真实 0 属 DRAW，不得被当作极值 0.00；无盈利组时 max_win 必须是 N/A 而非 0.00。"""
        result = dataclasses.replace(backtest_result, trades=_trades_with_pnl([0.0, -100.0]))
        summary = BacktestReport().format_trade_summary(result)
        assert f"{I18n.get('report_max_win')}: N/A" in summary
        assert f"{I18n.get('report_max_win')}: 0.00" not in summary
        assert f"{I18n.get('report_max_loss')}: -100.00" in summary

    def test_to_markdown(self, backtest_result: BacktestResult) -> None:
        report = BacktestReport()
        md = report.to_markdown(backtest_result)
        assert I18n.get("report_title", strategy_name="test_strategy") in md
        assert "test_strategy" in md
        assert f"## {I18n.get('report_section_summary')}" in md
        assert f"## {I18n.get('report_section_monthly')}" in md
        assert f"## {I18n.get('report_section_trades')}" in md

    def test_to_markdown_with_warnings(self, backtest_result: BacktestResult) -> None:
        result_with_warning = backtest_result.with_warnings(list(backtest_result.data_warnings) + ["test warning"])
        report = BacktestReport()
        md = report.to_markdown(result_with_warning)
        assert f"## {I18n.get('report_section_data_warnings')}" in md

    def test_report_translates_historical_strategy_name(self, backtest_result: BacktestResult) -> None:
        """E1: 报告导出（summary + markdown）历史英文旧值经兜底翻译，不再原样透传。"""
        from core.i18n import I18n

        I18n.set_locale("zh_CN")
        result = dataclasses.replace(backtest_result, strategy_name="Value Investing")
        report = BacktestReport()
        summary = report.format_summary(result)
        md = report.to_markdown(result)
        # 摘要与标题均渲染翻译后策略名（zh_CN 下 "价值投资"）
        assert f"{I18n.get('report_strategy')}: 价值投资" in summary
        assert I18n.get("report_title", strategy_name="价值投资") in md
        assert "Value Investing" not in summary
        assert "Value Investing" not in md
        # A-2 边界声明：映射外历史值（E0 未枚举）在导出路径原样透传，留 E2 迁移处理
        result_unmapped = dataclasses.replace(backtest_result, strategy_name="Momentum 策略")
        summary_unmapped = BacktestReport().format_summary(result_unmapped)
        assert f"{I18n.get('report_strategy')}: Momentum 策略" in summary_unmapped
        I18n.set_locale("zh_CN")


class TestBacktestDelistSummary:
    """BT-02: 退市清算分项统计在导出报告 summary 的呈现。

    count=0（默认）时不输出，避免干扰无退市场景；count>0 时呈现
    笔数/账面扣减/回收率提示，让用户评估退市假设影响权重。
    """

    def test_no_delist_lines_when_count_zero(self, backtest_result: BacktestResult) -> None:
        summary = BacktestReport().format_summary(backtest_result)
        assert I18n.get("report_delist_liquidation_count") not in summary
        assert I18n.get("report_delist_loss_amount") not in summary

    def test_delist_lines_when_count_positive(self, backtest_result: BacktestResult) -> None:
        result = dataclasses.replace(
            backtest_result,
            delist_liquidation_count=2,
            delist_loss_amount=12345.678,
        )
        summary = BacktestReport().format_summary(result)
        assert f"{I18n.get('report_delist_liquidation_count')}: 2" in summary
        assert f"{I18n.get('report_delist_loss_amount')}: 12,345.68" in summary
        rate = result.config.delist_recovery_rate
        assert I18n.get("report_delist_note", rate=rate) in summary

    def test_delist_lines_in_markdown(self, backtest_result: BacktestResult) -> None:
        result = dataclasses.replace(
            backtest_result,
            delist_liquidation_count=1,
            delist_loss_amount=5000.0,
        )
        md = BacktestReport().to_markdown(result)
        assert I18n.get("report_delist_liquidation_count") in md


class TestBacktestReportI18nLocale:
    """中英文标签验证：切换 locale 后报告标签应随之变化。"""

    def test_summary_labels_in_zh_cn(self, backtest_result: BacktestResult) -> None:
        I18n.set_locale("zh_CN")
        report = BacktestReport()
        summary = report.format_summary(backtest_result)
        assert I18n.get("report_strategy") in summary
        assert I18n.get("report_total_return") in summary
        assert I18n.get("report_sharpe_ratio") in summary
        assert I18n.get("report_max_drawdown") in summary

    def test_summary_labels_in_en_us(self, backtest_result: BacktestResult) -> None:
        I18n.set_locale("en_US")
        report = BacktestReport()
        summary = report.format_summary(backtest_result)
        assert I18n.get("report_strategy") in summary
        assert I18n.get("report_total_return") in summary
        assert I18n.get("report_sharpe_ratio") in summary
        assert I18n.get("report_max_drawdown") in summary

    def test_markdown_sections_in_zh_cn(self, backtest_result: BacktestResult) -> None:
        I18n.set_locale("zh_CN")
        report = BacktestReport()
        md = report.to_markdown(backtest_result)
        assert f"## {I18n.get('report_section_summary')}" in md
        assert f"## {I18n.get('report_section_monthly')}" in md
        assert f"## {I18n.get('report_section_trades')}" in md

    def test_markdown_sections_in_en_us(self, backtest_result: BacktestResult) -> None:
        I18n.set_locale("en_US")
        report = BacktestReport()
        md = report.to_markdown(backtest_result)
        assert f"## {I18n.get('report_section_summary')}" in md
        assert f"## {I18n.get('report_section_monthly')}" in md
        assert f"## {I18n.get('report_section_trades')}" in md

    def test_locale_switch_changes_labels(self, backtest_result: BacktestResult) -> None:
        """切换 locale 后，相同 key 的标签文本应不同。"""
        report = BacktestReport()
        I18n.set_locale("zh_CN")
        zh_summary = report.format_summary(backtest_result)
        zh_label = I18n.get("report_total_return")

        I18n.set_locale("en_US")
        en_summary = report.format_summary(backtest_result)
        en_label = I18n.get("report_total_return")

        assert zh_label != en_label
        assert zh_label in zh_summary
        assert en_label in en_summary

    def test_no_trades_label_in_both_locales(self, empty_result: BacktestResult) -> None:
        report = BacktestReport()
        I18n.set_locale("zh_CN")
        assert report.format_trade_summary(empty_result) == I18n.get("report_no_trades")

        I18n.set_locale("en_US")
        assert report.format_trade_summary(empty_result) == I18n.get("report_no_trades")

    def test_no_monthly_stats_label_in_both_locales(self, empty_result: BacktestResult) -> None:
        report = BacktestReport()
        I18n.set_locale("zh_CN")
        assert report.format_monthly_stats(empty_result) == I18n.get("report_no_monthly_stats")

        I18n.set_locale("en_US")
        assert report.format_monthly_stats(empty_result) == I18n.get("report_no_monthly_stats")


class TestBacktestReportI18nParamInjection:
    """参数注入验证：report_title 含 strategy_name，report_data_warnings 含 count。"""

    def test_report_title_includes_strategy_name(self, backtest_result: BacktestResult) -> None:
        report = BacktestReport()
        md = report.to_markdown(backtest_result)
        expected_title = I18n.get("report_title", strategy_name=backtest_result.strategy_name)
        assert f"# {expected_title}" in md

    def test_report_data_warnings_includes_count(self, backtest_result: BacktestResult) -> None:
        warnings = ["w1", "w2", "w3"]
        result_with_warnings = backtest_result.with_warnings(warnings)
        report = BacktestReport()
        summary = report.format_summary(result_with_warnings)
        expected_line = I18n.get("report_data_warnings", count=len(warnings)) + ":"
        assert expected_line in summary

    def test_report_generated_at_includes_time_and_run_id(self, backtest_result: BacktestResult) -> None:
        report = BacktestReport()
        md = report.to_markdown(backtest_result)
        assert backtest_result.run_id in md
        assert I18n.get("report_run_id") in md or "Run ID" in md or "运行ID" in md


class TestFormatTradeSummaryEmptyGroupAverages:
    """BR-01 / R21: 空分组均值渲染 N/A，不以 0.00 冒充「已测得」的平均盈亏。"""

    def test_all_profits_avg_loss_renders_na(self, backtest_result: BacktestResult) -> None:
        result = dataclasses.replace(backtest_result, trades=_trades_with_pnl([100.0, 200.0]))
        summary = BacktestReport().format_trade_summary(result)
        assert f"{I18n.get('report_avg_win')}: 150.00" in summary
        assert f"{I18n.get('report_avg_loss')}: N/A" in summary
        assert f"{I18n.get('report_avg_loss')}: 0.00" not in summary

    def test_all_losses_avg_win_renders_na(self, backtest_result: BacktestResult) -> None:
        result = dataclasses.replace(backtest_result, trades=_trades_with_pnl([-100.0, -50.0]))
        summary = BacktestReport().format_trade_summary(result)
        assert f"{I18n.get('report_avg_win')}: N/A" in summary
        assert f"{I18n.get('report_avg_win')}: 0.00" not in summary
        assert f"{I18n.get('report_avg_loss')}: -75.00" in summary

    def test_no_valid_pnl_all_averages_na(self, backtest_result: BacktestResult) -> None:
        """realized_pnl 全为 None：无任何有效样本，三组均值均 N/A。"""
        result = dataclasses.replace(backtest_result, trades=_trades_with_pnl([None, None]))
        summary = BacktestReport().format_trade_summary(result)
        for label in ("report_avg_profit", "report_avg_win", "report_avg_loss"):
            assert f"{I18n.get(label)}: N/A" in summary

    def test_mixed_sample_averages_render_values(self, backtest_result: BacktestResult) -> None:
        result = dataclasses.replace(backtest_result, trades=_trades_with_pnl([-100.0, 0.0, 50.0, 200.0]))
        summary = BacktestReport().format_trade_summary(result)
        assert f"{I18n.get('report_avg_profit')}: 37.50" in summary
        assert f"{I18n.get('report_avg_win')}: 125.00" in summary
        assert f"{I18n.get('report_avg_loss')}: -100.00" in summary


class TestFormatTradeSummaryDecisionScope:
    """D4-08: 主动平仓统计复用 metrics 白名单，buy/退市强平不混入；缺列时降级 N/A。"""

    def test_buy_fill_excluded_even_with_nonzero_pnl(self, backtest_result: BacktestResult) -> None:
        """buy 行即使携带非零 realized_pnl（异常数据）也按 action 白名单排除。"""
        trades = _trades_with_scope([("buy", None, 999.0), ("sell", "REBALANCE", 100.0)])
        summary = BacktestReport().format_trade_summary(dataclasses.replace(backtest_result, trades=trades))
        assert f"{I18n.get('report_total_trades_count')}: 2" in summary
        assert f"{I18n.get('report_active_close_count')}: 1" in summary
        assert f"{I18n.get('report_winning_count')}: 1  {I18n.get('report_losing_count')}: 0" in summary
        assert f"{I18n.get('report_avg_profit')}: 100.00" in summary
        assert f"{I18n.get('report_max_win')}: 100.00" in summary
        assert "999.00" not in summary

    def test_delisted_liquidation_excluded_from_active_stats(self, backtest_result: BacktestResult) -> None:
        """DELISTED 强平单不计入主动平仓笔数/均值/胜负，退市损失由 result 字段单独展示。"""
        trades = _trades_with_scope([("sell", "REBALANCE", 200.0), ("sell", "DELISTED", -1000.0), ("buy", None, 0.0)])
        summary = BacktestReport().format_trade_summary(dataclasses.replace(backtest_result, trades=trades))
        assert f"{I18n.get('report_total_trades_count')}: 3" in summary
        assert f"{I18n.get('report_active_close_count')}: 1" in summary
        assert f"{I18n.get('report_winning_count')}: 1  {I18n.get('report_losing_count')}: 0" in summary
        assert f"{I18n.get('report_avg_profit')}: 200.00" in summary
        assert f"{I18n.get('report_max_win')}: 200.00" in summary
        assert f"{I18n.get('report_max_loss')}: N/A" in summary
        assert "-1,000.00" not in summary

    def test_draw_counted_in_active_denominator_not_win_loss(self, backtest_result: BacktestResult) -> None:
        """平局计入主动平仓总笔数分母，但不计盈利/亏损；均值包含平局样本。"""
        trades = _trades_with_scope(
            [("sell", "REBALANCE", 0.0), ("sell", "REBALANCE", 100.0), ("sell", "REBALANCE", -50.0)]
        )
        summary = BacktestReport().format_trade_summary(dataclasses.replace(backtest_result, trades=trades))
        assert f"{I18n.get('report_active_close_count')}: 3" in summary
        assert f"{I18n.get('report_winning_count')}: 1  {I18n.get('report_losing_count')}: 1" in summary
        assert f"{I18n.get('report_avg_profit')}: 16.67" in summary
        assert f"{I18n.get('report_max_win')}: 100.00" in summary
        assert f"{I18n.get('report_max_loss')}: -50.00" in summary
        # 与 metrics 胜率共用同一分母（3 笔主动平仓中 1 笔盈利）
        assert BacktestMetrics.calc_win_rate(trades) == pytest.approx(1 / 3)

    def test_no_active_close_renders_na_averages(self, backtest_result: BacktestResult) -> None:
        """仅有 buy 与退市强平：主动平仓 0 笔是事实，均值/极值无定义渲染 N/A。"""
        trades = _trades_with_scope([("buy", None, 0.0), ("sell", "DELISTED", -100.0)])
        summary = BacktestReport().format_trade_summary(dataclasses.replace(backtest_result, trades=trades))
        assert f"{I18n.get('report_total_trades_count')}: 2" in summary
        assert f"{I18n.get('report_active_close_count')}: 0" in summary
        assert f"{I18n.get('report_winning_count')}: 0  {I18n.get('report_losing_count')}: 0" in summary
        assert f"{I18n.get('report_avg_profit')}: N/A" in summary
        assert f"{I18n.get('report_max_win')}: N/A  {I18n.get('report_max_loss')}: N/A" in summary
        # 列存在时「零主动平仓」是确定事实，不应出现缺列提示
        assert I18n.get("report_active_close_unavailable_note") not in summary

    def test_signal_reason_is_active_close(self, backtest_result: BacktestResult) -> None:
        """SIGNAL 属主动平仓白名单，与 REBALANCE 同口径计入。"""
        trades = _trades_with_scope([("sell", "SIGNAL", 100.0), ("sell", "DELISTED", -50.0)])
        summary = BacktestReport().format_trade_summary(dataclasses.replace(backtest_result, trades=trades))
        assert f"{I18n.get('report_active_close_count')}: 1" in summary
        assert f"{I18n.get('report_winning_count')}: 1  {I18n.get('report_losing_count')}: 0" in summary
        assert f"{I18n.get('report_avg_profit')}: 100.00" in summary

    def test_missing_exit_reason_renders_na_and_note(self, backtest_result: BacktestResult) -> None:
        """缺 exit_reason 列（历史持久化 trades）时主动平仓统计未知，全部 N/A 并给出提示。"""
        trades = pl.DataFrame(
            {
                "trade_date": [date(2024, 1, 2)],
                "ts_code": ["000001.SZ"],
                "action": ["sell"],
                "price": [10.0],
                "volume": [1000],
                "realized_pnl": [100.0],
            }
        )
        summary = BacktestReport().format_trade_summary(dataclasses.replace(backtest_result, trades=trades))
        assert f"{I18n.get('report_total_trades_count')}: 1" in summary
        assert f"{I18n.get('report_active_close_count')}: N/A" in summary
        assert f"{I18n.get('report_winning_count')}: N/A  {I18n.get('report_losing_count')}: N/A" in summary
        assert f"{I18n.get('report_avg_profit')}: N/A" in summary
        assert f"{I18n.get('report_avg_win')}: N/A  {I18n.get('report_avg_loss')}: N/A" in summary
        assert f"{I18n.get('report_max_win')}: N/A  {I18n.get('report_max_loss')}: N/A" in summary
        assert I18n.get("report_active_close_unavailable_note") in summary
        # 未知口径下不得把单行 100.00 伪装成完整统计
        assert "100.00" not in summary


class TestFormatSummaryMetricGuards:
    """R21: summary 全部指标缺键/None/非有限值时渲染 N/A，不伪装成 0、不抛 TypeError。"""

    _PCT_KEYS = ("total_return", "annualized_return", "max_drawdown", "win_rate")
    _RATIO_KEYS = ("sharpe_ratio", "calmar_ratio", "ic_mean", "ic_ir", "profit_factor")
    _ALL_KEYS = (*_PCT_KEYS, *_RATIO_KEYS, "total_trades")

    @staticmethod
    def _rendered_line(summary: str, key: str) -> str:
        label = I18n.get(f"report_{key}")
        return next(line for line in summary.splitlines() if line.startswith(f"{label}:"))

    def _summary_with_metrics(self, result: BacktestResult, metrics: Mapping[str, object]) -> str:
        merged = cast(dict[str, float], metrics)
        return BacktestReport().format_summary(dataclasses.replace(result, metrics=merged))

    def test_missing_keys_render_na(self, backtest_result: BacktestResult) -> None:
        metrics = {k: v for k, v in backtest_result.metrics.items() if k not in self._ALL_KEYS}
        summary = self._summary_with_metrics(backtest_result, metrics)
        for key in self._ALL_KEYS:
            assert self._rendered_line(summary, key) == f"{I18n.get(f'report_{key}')}: N/A"

    def test_explicit_none_render_na(self, backtest_result: BacktestResult) -> None:
        metrics = {**backtest_result.metrics, **dict.fromkeys(self._ALL_KEYS)}
        summary = self._summary_with_metrics(backtest_result, metrics)
        for key in self._ALL_KEYS:
            assert self._rendered_line(summary, key) == f"{I18n.get(f'report_{key}')}: N/A"

    @pytest.mark.parametrize("key", _ALL_KEYS)
    @pytest.mark.parametrize("value", [float("nan"), float("inf"), float("-inf")])
    def test_non_finite_renders_na(self, backtest_result: BacktestResult, key: str, value: float) -> None:
        summary = self._summary_with_metrics(backtest_result, {**backtest_result.metrics, key: value})
        assert self._rendered_line(summary, key) == f"{I18n.get(f'report_{key}')}: N/A"

    def test_real_zero_still_renders_zero(self, backtest_result: BacktestResult) -> None:
        summary = self._summary_with_metrics(
            backtest_result,
            {
                **backtest_result.metrics,
                **dict.fromkeys(self._PCT_KEYS, 0.0),
                **dict.fromkeys(self._RATIO_KEYS, 0.0),
                "total_trades": 0,
            },
        )
        assert self._rendered_line(summary, "total_return") == f"{I18n.get('report_total_return')}: 0.00%"
        assert self._rendered_line(summary, "sharpe_ratio") == f"{I18n.get('report_sharpe_ratio')}: 0.0000"
        assert self._rendered_line(summary, "total_trades") == f"{I18n.get('report_total_trades')}: 0"

    @pytest.mark.parametrize(
        ("key", "value"),
        [
            ("total_return", True),
            ("max_drawdown", "0.05"),
            ("sharpe_ratio", Decimal("0.01")),
            ("total_trades", True),
            ("total_trades", 2.5),
        ],
    )
    def test_non_numeric_or_non_integer_count_renders_na(
        self, backtest_result: BacktestResult, key: str, value: object
    ) -> None:
        summary = self._summary_with_metrics(backtest_result, {**backtest_result.metrics, key: value})
        assert self._rendered_line(summary, key) == f"{I18n.get(f'report_{key}')}: N/A"


class TestBacktestReportCredibilityFields:
    """D05-08 / R21(BT-03): 导出报告必须披露取消态、失败交易日、IC 口径、
    实际生效加权方式与被跳过订单，不得把「不可信/已取消」导出为「无任何问题」。"""

    @staticmethod
    def _make_result(
        backtest_result: BacktestResult,
        *,
        status: Literal["COMPLETED", "CANCELLED"] = "COMPLETED",
        real_score_ratio: float = 1.0,
        effective_position_sizing: str | None = None,
        failed_signal_dates: tuple[dict, ...] = (),
        skipped_orders: pl.DataFrame | None = None,
        position_sizing: Literal["equal_weight", "market_cap_weight", "rank_weighted"] = "market_cap_weight",
    ) -> BacktestResult:
        config = dataclasses.replace(backtest_result.config, position_sizing=position_sizing)
        return dataclasses.replace(
            backtest_result,
            config=config,
            status=status,
            real_score_ratio=real_score_ratio,
            effective_position_sizing=effective_position_sizing,
            failed_signal_dates=failed_signal_dates,
            skipped_orders=skipped_orders if skipped_orders is not None else pl.DataFrame(),
        )

    def test_cancelled_failed_dates_and_credibility_fields(self, backtest_result: BacktestResult) -> None:
        failed = tuple({"date": date(2024, 1, day), "error": f"boom-{day}"} for day in range(1, 13))
        skipped = pl.DataFrame({"reason": ["no_quote", "no_quote", "down_limit", "weird_reason"]})
        result = self._make_result(
            backtest_result,
            status="CANCELLED",
            real_score_ratio=0.0,
            effective_position_sizing="market_cap_weight_partial",
            failed_signal_dates=failed,
            skipped_orders=skipped,
        )
        report = BacktestReport()
        summary = report.format_summary(result)

        # 1) 取消态首行醒目提示（不得导出为「已完成」）。
        assert summary.splitlines()[0] == I18n.get("report_status_cancelled")
        # 2) 失败交易日总数 + 前 10 条明细，第 11 条起不再展开。
        assert I18n.get("report_failed_signal_dates", count=12) in summary
        assert "boom-10" in summary
        assert "boom-11" not in summary
        # 3) 排序 IC 口径与「配置 ≠ 实际」的加权方式。
        assert I18n.get("report_ic_basis_sort") in summary
        sizing_note = I18n.get(
            "report_position_sizing_note",
            effective=I18n.get("report_position_sizing_market_cap_weight_partial"),
            configured=I18n.get("report_position_sizing_market_cap_weight"),
        )
        assert sizing_note in summary
        # 4) 跳过订单总笔数 + 按 reason 聚合（未知原因归并）。
        assert I18n.get("report_skipped_orders", count=4) in summary
        assert I18n.get("backtest_skip_no_quote", count=2) in summary
        assert I18n.get("backtest_skip_down_limit", count=1) in summary
        assert I18n.get("backtest_skip_unknown", count=1) in summary

        # format_summary 与 to_markdown 口径一致（markdown 内嵌 summary）。
        md = report.to_markdown(result)
        for expected in (
            I18n.get("report_status_cancelled"),
            I18n.get("report_failed_signal_dates", count=12),
            I18n.get("report_ic_basis_sort"),
            sizing_note,
            I18n.get("report_skipped_orders", count=4),
        ):
            assert expected in md

    @pytest.mark.parametrize(("ratio", "percent"), [(0.5, 50), (0.999, 99)])
    def test_mixed_ic_basis_uses_floored_percentage(
        self, backtest_result: BacktestResult, ratio: float, percent: int
    ) -> None:
        result = self._make_result(backtest_result, real_score_ratio=ratio)
        summary = BacktestReport().format_summary(result)
        assert I18n.get("report_ic_basis_mixed", percent=percent) in summary

    def test_non_finite_real_score_ratio_marked_unknown(self, backtest_result: BacktestResult) -> None:
        result = self._make_result(backtest_result, real_score_ratio=float("nan"))
        summary = BacktestReport().format_summary(result)
        assert I18n.get("report_ic_basis_unknown") in summary

    def test_completed_result_has_no_cancel_marker(self, backtest_result: BacktestResult) -> None:
        summary = BacktestReport().format_summary(backtest_result)
        md = BacktestReport().to_markdown(backtest_result)
        assert I18n.get("report_status_cancelled") not in summary
        assert I18n.get("report_status_cancelled") not in md

    def test_empty_failed_dates_no_block(self, backtest_result: BacktestResult) -> None:
        summary = BacktestReport().format_summary(self._make_result(backtest_result))
        assert I18n.get("report_failed_signal_dates", count=0) not in summary

    def test_skipped_orders_without_reason_column(self, backtest_result: BacktestResult) -> None:
        skipped = pl.DataFrame({"trade_date": [date(2024, 1, 2), date(2024, 1, 3)]})
        summary = BacktestReport().format_summary(self._make_result(backtest_result, skipped_orders=skipped))
        assert I18n.get("report_skipped_orders", count=2) in summary
        assert I18n.get("report_skipped_reasons_unavailable") in summary

    def test_failed_error_sanitized_and_truncated(self, backtest_result: BacktestResult) -> None:
        result = self._make_result(
            backtest_result,
            failed_signal_dates=({"date": date(2024, 1, 2), "error": "token=SECRET123 " + "x" * 200},),
        )
        summary = BacktestReport().format_summary(result)
        assert "SECRET123" not in summary
        assert "x" * 121 not in summary

    def test_effective_sizing_equal_to_config_not_flagged(self, backtest_result: BacktestResult) -> None:
        result = self._make_result(
            backtest_result,
            effective_position_sizing="market_cap_weight",
            position_sizing="market_cap_weight",
        )
        summary = BacktestReport().format_summary(result)
        assert I18n.get("report_position_sizing_market_cap_weight") not in summary
        assert I18n.get("report_position_sizing_unrecorded") not in summary

    def test_unrecorded_effective_sizing_flagged(self, backtest_result: BacktestResult) -> None:
        result = self._make_result(
            backtest_result,
            effective_position_sizing=None,
            position_sizing="market_cap_weight",
        )
        summary = BacktestReport().format_summary(result)
        assert (
            I18n.get(
                "report_position_sizing_note",
                effective=I18n.get("report_position_sizing_unrecorded"),
                configured=I18n.get("report_position_sizing_market_cap_weight"),
            )
            in summary
        )
