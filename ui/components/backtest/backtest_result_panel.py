"""回测结果展示面板（声明式 V1）。

展示回测结果：
- 指标卡片
- 净值曲线图表
- 交易明细表格
- IC 序列图表
- 月度统计表格

变更要点（Phase 3.2.6 + D11）：
- 旧命令式 Container 子类 → ``@ft.component def BacktestResultPanel(metrics, trades, nav_curve, ic_series, period_stats)``
- 纯展示组件（接收渲染就绪 props，D11 不再接收 BacktestResult 领域对象），按 project_memory
  责任分层原则用 ``use_state`` 管理 trades_page/selected_tab（UI 局部状态），不建 VM（YAGNI）
- i18n 通过 ``ft.use_state(get_observable_state)`` 订阅自动重渲染
- 移除命令式生命周期回调、手动 update、手动 locale 刷新、set_result 方法
- 消费方 BacktestView 通过重新实例化推送 props（过渡期，Task 3.6.3 BacktestView 声明式
  重写后改为父组件 state 驱动）
- 提取模块级纯函数（颜色判断/metric_card/各子构建器），可独立单测
"""

from __future__ import annotations

import logging
import typing
from collections.abc import Callable

import flet as ft
import flet_charts as fch

from ui.components.datatable2_table import HEADER_HEIGHT as _TABLE_HEADING_HEIGHT
from ui.components.datatable2_table import ROW_HEIGHT as _TABLE_ROW_HEIGHT
from ui.components.flet_type_helpers import safe_controls
from ui.i18n import I18n, get_observable_state, translate_strategy_name
from ui.theme import AppColors, AppStyles
from ui.viewmodels.backtest_view_model import TradeRow
from utils.app_env import is_e2e_mode

logger = logging.getLogger(__name__)

_TRADES_PAGE_SIZE = 50

# 表格最小宽度（触发水平滚动阈值；低于该宽度时 ft.DataTable 内部横向滚动）
_TRADES_TABLE_MIN_WIDTH = 720
_MONTHLY_TABLE_MIN_WIDTH = 520

# AppStyles.COL_QUARTER 推断为 dict[str, int]，与 ft.ResponsiveNumber 不兼容，cast 一次复用
_COL_QUARTER = typing.cast("ft.ResponsiveNumber", AppStyles.COL_QUARTER)


# --- Pure color helpers (可独立单测) ---


def _get_color_for_value(value: float) -> str:
    """收益方向颜色：遵循 A 股红涨绿跌（正收益 UP_RED / 负收益 DOWN_GREEN）。"""
    if value > 0:
        return AppColors.UP_RED
    elif value < 0:
        return AppColors.DOWN_GREEN
    return AppColors.TEXT_PRIMARY


def _format_pct(value: float | None) -> str:
    """月表收益文本：None（该月未测量/基准缺失）渲染 N/A，不伪装成 0.00%（R21）。"""
    return "N/A" if value is None else f"{value * 100:.2f}%"


def _pct_color(value: float | None) -> str:
    """月表涨跌颜色：None 走中性次要色且不参与 >/< 比较（缺失≠零收益）。"""
    if value is None:
        return AppColors.TEXT_SECONDARY
    return _get_color_for_value(value)


def _get_color_for_sharpe(sharpe: float) -> str:
    if sharpe >= 1.5:
        return AppColors.SUCCESS
    elif sharpe >= 0.5:
        return AppColors.WARNING
    elif sharpe < 0:
        return AppColors.ERROR
    return AppColors.TEXT_PRIMARY


def _get_color_for_ic(ic: float) -> str:
    if abs(ic) >= 0.05:
        return AppColors.SUCCESS if ic > 0 else AppColors.ERROR
    return AppColors.TEXT_PRIMARY


# MINOR-08: 图表横轴最多刻度数——净值/IC 序列逐日一标签会密集不可读，
# 超过该阈值即等间隔抽样（首尾必含），使刻度数落在 6~10 的可读区间。
_MAX_AXIS_TICKS = 8
# MINOR-08: 最大回撤颜色分档阈值（<= _DRAWDOWN_NORMAL_MAX 视为正常，含 0 无回撤）。
_DRAWDOWN_NORMAL_MAX = 0.05
_DRAWDOWN_WARNING_MAX = 0.2


def _sample_tick_indices(total: int, max_ticks: int = _MAX_AXIS_TICKS) -> tuple[int, ...]:
    """等间隔抽样轴刻度索引（首尾必含，最多 ``max_ticks`` 个）。

    MINOR-08: 逐日一轴标签使横轴密集不可读；``total <= max_ticks`` 时全量返回，
    否则等间隔抽样（首尾索引必含），返回升序去重后的索引元组。
    """
    if total <= 0:
        return ()
    if total <= max_ticks:
        return tuple(range(total))
    step = (total - 1) / (max_ticks - 1)
    return tuple(sorted({round(i * step) for i in range(max_ticks)}))


def _get_color_for_drawdown(drawdown: float) -> str:
    """最大回撤颜色分档（MINOR-08）。

    - ``<= _DRAWDOWN_NORMAL_MAX``：正常/中性色（含 0% 无回撤，不再误判为警告色）
    - ``<= _DRAWDOWN_WARNING_MAX``：警告色
    - 其余：严重（红色）
    """
    if drawdown <= _DRAWDOWN_NORMAL_MAX:
        return AppColors.TEXT_PRIMARY
    if drawdown <= _DRAWDOWN_WARNING_MAX:
        return AppColors.WARNING
    return AppColors.ERROR


def _optional_metric_card(
    label: str,
    value: float | None,
    format_value: Callable[[float], str],
    color_for: Callable[[float], str],
    tooltip: str | None = None,
) -> ft.Container:
    """指标卡（R21）：缺键/None 显示 N/A 与次要色，真实 0 仍按值渲染。"""
    if value is None:
        text, color = "N/A", AppColors.TEXT_SECONDARY
    else:
        text, color = format_value(value), color_for(value)
    return ft.Container(content=_metric_card(label, text, color, tooltip), col=_COL_QUARTER)


def _profit_factor_card(metrics: dict) -> ft.Container:
    """盈亏比卡片：无亏损交易时指标无定义（None），显示 N/A（D4-5）。"""
    pf = metrics.get("profit_factor")
    if pf is None:
        value = "N/A"
        color = AppColors.TEXT_SECONDARY
    else:
        value = f"{pf:.2f}"
        color = AppColors.SUCCESS if pf > 1 else AppColors.ERROR
    return ft.Container(
        content=_metric_card(I18n.get("backtest_metric_profit_factor"), value, color),
        col=_COL_QUARTER,
    )


# --- Pure builders (接收必要参数，无 self 依赖) ---


def _metric_card(label: str, value: str, value_color: str, tooltip: str | None = None) -> ft.Container:
    return ft.Container(
        content=ft.Column(
            [
                ft.Text(
                    label,
                    size=AppStyles.FONT_SIZE_CAPTION,
                    color=AppColors.TEXT_SECONDARY,
                    tooltip=tooltip,
                ),
                ft.Text(value, size=AppStyles.FONT_SIZE_HEADLINE, weight=ft.FontWeight.BOLD, color=value_color),
            ],
            spacing=4,
        ),
        padding=AppStyles.SPACING_MD,
        bgcolor=AppColors.CARD_BG,
        border_radius=8,
    )


def _ic_label_kind(real_score_ratio: float) -> str:
    """MINOR-02: 由独立打分占比判定 IC 口径三态（真实 / 混合 / 排序）。

    1.0=全部 IC 观测来自独立打分（真实）；0.0=全无（排序）；其余为混合口径。
    不设任意阈值：纯真实口径须 100% 覆盖，部分缺失不得冒充纯真实口径（R21）。
    """
    if real_score_ratio >= 1.0:
        return "real"
    if real_score_ratio <= 0.0:
        return "sort"
    return "mixed"


def _ic_sort_tooltip(real_score_ratio: float) -> str:
    """BT-01/MINOR-02: 排序/混合口径的 IC 卡片附 tooltip 说明语义。"""
    kind = _ic_label_kind(real_score_ratio)
    if kind == "real":
        return ""
    if kind == "sort":
        return I18n.get("backtest_metric_ic_sort_tooltip")
    # 占比下取整，避免 ratio<1（混合口径）时四舍五入显示为「100%」而自相矛盾。
    percent = f"{int(real_score_ratio * 100)}"
    return I18n.get("backtest_metric_ic_mixed_tooltip", percent=percent)


def _ic_mean_label(real_score_ratio: float) -> str:
    key = {
        "real": "backtest_metric_ic_mean",
        "mixed": "backtest_metric_ic_mean_mixed",
        "sort": "backtest_metric_ic_mean_sort",
    }[_ic_label_kind(real_score_ratio)]
    return I18n.get(key)


def _ic_ir_label(real_score_ratio: float) -> str:
    key = {
        "real": "backtest_metric_ic_ir",
        "mixed": "backtest_metric_ic_ir_mixed",
        "sort": "backtest_metric_ic_ir_sort",
    }[_ic_label_kind(real_score_ratio)]
    return I18n.get(key)


def _invested_color(pct: float) -> str:
    """BT-03: 投资比例颜色。>=80%（无现金拖累）正常，>=70% 警告，<70%（资金闲置严重）红色。"""
    if pct >= 0.8:
        return AppColors.SUCCESS
    if pct >= 0.7:
        return AppColors.WARNING
    return AppColors.ERROR


def _invested_warning(avg_invested_pct: float | None) -> ft.Container | None:
    """BT-03: avg_invested_pct < 0.7 时返回现金稀释告警条，否则 None。"""
    if avg_invested_pct is None or avg_invested_pct >= 0.7:
        return None
    return ft.Container(
        content=ft.Row(
            [
                ft.Icon(ft.Icons.INFO_OUTLINE, size=AppStyles.FONT_SIZE_TITLE, color=AppColors.WARNING),
                ft.Text(
                    I18n.get("backtest_investment_warning", percent=f"{avg_invested_pct * 100:.0f}"),
                    size=AppStyles.FONT_SIZE_CAPTION,
                    color=AppColors.WARNING,
                    expand=True,
                ),
            ],
            spacing=8,
        ),
        padding=AppStyles.SPACING_SM,
        bgcolor=AppColors.CARD_BG,
        border_radius=8,
    )


def _delist_warning(delist_count: int, delist_loss_amount: float, delist_recovery_rate: float) -> ft.Container | None:
    """BT-02 + D1-m3: 有退市强制清算（count>0）时返回退市影响说明条，否则 None。

    让用户评估退市假设（delist_recovery_rate 经验估计）对收益的影响权重：
    显示退市清算笔数、因回收率折扣相对全额变现被扣减的账面金额，以及所采用的回收率假设
    （修复 D1-m3：此前回收率不落库、UI 不可见，历史结果无法复现该假设）。
    """
    if delist_count <= 0:
        return None
    return ft.Container(
        content=ft.Row(
            [
                ft.Icon(ft.Icons.WARNING_AMBER, size=AppStyles.FONT_SIZE_TITLE, color=AppColors.WARNING),
                ft.Text(
                    I18n.get(
                        "backtest_delist_warning",
                        count=delist_count,
                        amount=f"{delist_loss_amount:,.2f}",
                        recovery_rate=f"{delist_recovery_rate * 100:.0f}",
                    ),
                    size=AppStyles.FONT_SIZE_CAPTION,
                    color=AppColors.WARNING,
                    expand=True,
                ),
            ],
            spacing=8,
        ),
        padding=AppStyles.SPACING_SM,
        bgcolor=AppColors.CARD_BG,
        border_radius=8,
    )


def _build_metrics_section(
    metrics: dict,
    real_score_ratio: float = 1.0,
    delist_liquidation_count: int = 0,
    delist_loss_amount: float = 0.0,
    delist_recovery_rate: float = 0.3,
) -> ft.Column:
    # D5-C1: 无定义指标（None）在面板渲染为 N/A 并走次要色，不调用颜色函数
    # （_get_color_for_sharpe/_get_color_for_ic 对 None 非安全）。
    sharpe = metrics.get("sharpe_ratio")
    ic_mean = metrics.get("ic_mean")
    ic_ir = metrics.get("ic_ir")
    row1 = ft.ResponsiveRow(
        controls=safe_controls(
            [
                _optional_metric_card(
                    I18n.get("backtest_metric_total_return"),
                    metrics.get("total_return"),
                    lambda v: f"{v * 100:.2f}%",
                    _get_color_for_value,
                ),
                ft.Container(
                    content=_metric_card(
                        I18n.get("backtest_metric_annual_return"),
                        f"{metrics['annualized_return'] * 100:.2f}%"
                        if metrics.get("annualized_return") is not None
                        else "N/A",
                        _get_color_for_value(metrics["annualized_return"])
                        if metrics.get("annualized_return") is not None
                        else AppColors.TEXT_SECONDARY,
                        tooltip=I18n.get("backtest_metric_annual_return_na_tooltip")
                        if metrics.get("annualized_return") is None
                        else None,
                    ),
                    col=_COL_QUARTER,
                ),
                ft.Container(
                    content=_metric_card(
                        I18n.get("backtest_metric_sharpe"),
                        f"{sharpe:.2f}" if sharpe is not None else "N/A",
                        _get_color_for_sharpe(sharpe) if sharpe is not None else AppColors.TEXT_SECONDARY,
                    ),
                    col=_COL_QUARTER,
                ),
                _optional_metric_card(
                    I18n.get("backtest_metric_max_dd"),
                    metrics.get("max_drawdown"),
                    lambda v: f"{v * 100:.2f}%",
                    _get_color_for_drawdown,
                ),
            ]
        ),
        spacing=AppStyles.SPACING_MD,
        run_spacing=AppStyles.SPACING_MD,
    )

    row2 = ft.ResponsiveRow(
        controls=safe_controls(
            [
                _profit_factor_card(metrics),
                ft.Container(
                    content=_metric_card(
                        _ic_mean_label(real_score_ratio),
                        f"{ic_mean:.4f}" if ic_mean is not None else "N/A",
                        _get_color_for_ic(ic_mean) if ic_mean is not None else AppColors.TEXT_SECONDARY,
                        tooltip=_ic_sort_tooltip(real_score_ratio) or None,
                    ),
                    col=_COL_QUARTER,
                ),
                ft.Container(
                    content=_metric_card(
                        _ic_ir_label(real_score_ratio),
                        f"{ic_ir:.2f}" if ic_ir is not None else "N/A",
                        _get_color_for_ic(ic_ir) if ic_ir is not None else AppColors.TEXT_SECONDARY,
                        tooltip=_ic_sort_tooltip(real_score_ratio) or None,
                    ),
                    col=_COL_QUARTER,
                ),
                _optional_metric_card(
                    I18n.get("backtest_metric_total_trades"),
                    metrics.get("total_trades"),
                    lambda v: f"{v}",
                    lambda _v: AppColors.TEXT_PRIMARY,
                ),
            ]
        ),
        spacing=AppStyles.SPACING_MD,
        run_spacing=AppStyles.SPACING_MD,
    )

    # BT-03: 第三行展示仓位运用效率指标（资金闲置可见性）
    avg_invested = metrics.get("avg_invested_pct")
    min_invested = metrics.get("min_invested_pct")
    row3 = ft.ResponsiveRow(
        controls=safe_controls(
            [
                ft.Container(
                    content=_metric_card(
                        I18n.get("backtest_metric_avg_invested_pct"),
                        f"{float(avg_invested) * 100:.1f}%" if avg_invested is not None else "N/A",
                        _invested_color(float(avg_invested)) if avg_invested is not None else AppColors.TEXT_SECONDARY,
                        tooltip=I18n.get("backtest_metric_invested_tooltip"),
                    ),
                    col=_COL_QUARTER,
                ),
                ft.Container(
                    content=_metric_card(
                        I18n.get("backtest_metric_min_invested_pct"),
                        f"{float(min_invested) * 100:.1f}%" if min_invested is not None else "N/A",
                        _invested_color(float(min_invested)) if min_invested is not None else AppColors.TEXT_SECONDARY,
                    ),
                    col=_COL_QUARTER,
                ),
                _optional_metric_card(
                    I18n.get("backtest_metric_cash_drag_days"),
                    metrics.get("cash_drag_days"),
                    lambda v: f"{int(v)}",
                    lambda v: AppColors.ERROR if v > 0 else AppColors.TEXT_PRIMARY,
                    tooltip=I18n.get("backtest_metric_cash_drag_tooltip"),
                ),
            ]
        ),
        spacing=AppStyles.SPACING_MD,
        run_spacing=AppStyles.SPACING_MD,
    )

    invested_warning = _invested_warning(float(avg_invested) if avg_invested is not None else None)
    delist_warning = _delist_warning(delist_liquidation_count, delist_loss_amount, delist_recovery_rate)

    return ft.Column(
        [
            ft.Text(
                I18n.get("backtest_metrics_title"),
                size=AppStyles.FONT_SIZE_TITLE,
                weight=ft.FontWeight.BOLD,
                color=AppColors.TEXT_PRIMARY,
            ),
            *([delist_warning] if delist_warning is not None else []),
            *([invested_warning] if invested_warning is not None else []),
            row1,
            row2,
            row3,
        ],
        spacing=12,
    )


def _build_empty_content() -> ft.Column:
    return ft.Column(
        [
            ft.Container(
                content=ft.Column(
                    [
                        ft.Icon(ft.Icons.ASSESSMENT, size=AppStyles.ICON_SIZE_XXL, color=AppColors.TEXT_SECONDARY),
                        ft.Text(
                            I18n.get("backtest_no_result"),
                            size=AppStyles.FONT_SIZE_TITLE,
                            color=AppColors.TEXT_SECONDARY,
                        ),
                        ft.Text(
                            I18n.get("backtest_run_hint"),
                            size=AppStyles.FONT_SIZE_BODY_SM,
                            color=AppColors.TEXT_HINT,
                        ),
                    ],
                    horizontal_alignment=ft.CrossAxisAlignment.CENTER,
                    spacing=16,
                ),
                expand=True,
                alignment=ft.Alignment.CENTER,
            ),
        ],
        expand=True,
    )


def _legend_item(color: str, label: str) -> ft.Row:
    """自绘图例项 (色块 + 文本) — 图表图例. flet_charts 无内置图例."""
    return ft.Row(
        controls=[
            ft.Container(width=12, height=12, bgcolor=color, border_radius=2),
            ft.Text(label, size=AppStyles.FONT_SIZE_BODY_SM, color=AppColors.TEXT_SECONDARY),
        ],
        spacing=6,
        vertical_alignment=ft.CrossAxisAlignment.CENTER,
    )


def _benchmark_incomplete_notice() -> ft.Row:
    """MINOR-08: 基准数据不完整（长度与净值不一致）时的显式提示条。

    R21: 已知不可信信号（基准缺失/错位）不得静默隐藏，须显式告知用户。
    """
    return ft.Row(
        [
            ft.Icon(ft.Icons.WARNING_AMBER, size=AppStyles.FONT_SIZE_TITLE, color=AppColors.WARNING),
            ft.Text(
                I18n.get("backtest_benchmark_incomplete"),
                size=AppStyles.FONT_SIZE_BODY_SM,
                color=AppColors.WARNING,
                expand=True,
            ),
        ],
        spacing=8,
    )


def _build_nav_chart(
    nav_curve: tuple[float, ...],
    nav_dates: tuple[str, ...] = (),
    benchmark_curve: tuple[float, ...] = (),
) -> ft.Container:
    """净值/基准对比折线图（回测图表语境增强）.

    - 底轴: 日期自定义 labels（``nav_dates``，按 ``_sample_tick_indices`` 抽样避免密集）；
      空则回退序号自动标签。
    - 左轴: 净值单位标题。
    - 折线 hover 明细: 日期 + 系列名 + 千分位净值。
    - 基准: ``benchmark_curve`` 非空且长度等于 ``nav_curve`` 时才渲染虚线段系列；
      长度不一致时显式提示（``_benchmark_incomplete_notice``），不静默隐藏。
    - 顶部自绘图例（策略/基准色块 + 文本）。
    """
    if not nav_curve:
        return ft.Container(
            content=ft.Text(I18n.get("backtest_no_nav_data"), color=AppColors.TEXT_SECONDARY),
            alignment=ft.Alignment.CENTER,
            expand=True,
        )

    has_dates = bool(nav_dates)
    axis_labels = [fch.ChartAxisLabel(value=i, label=nav_dates[i]) for i in _sample_tick_indices(len(nav_dates))]

    strategy_legend = I18n.get("backtest_chart_legend_strategy")
    strategy_points = []
    for i, v in enumerate(nav_curve):
        kwargs = {"x": i, "y": float(v)}
        if has_dates and i < len(nav_dates):
            kwargs["tooltip"] = f"{nav_dates[i]} {strategy_legend}: {v:,.0f}"
        strategy_points.append(fch.LineChartDataPoint(**kwargs))

    chart_data = [
        fch.LineChartData(
            points=strategy_points,
            color=AppColors.PRIMARY,
            stroke_width=2,
            # flet-charts 1.2：净值曲线下方渐变面积（色值经 AppColors + with_opacity，R23 合规）
            gradient_area=fch.LineChartGradientArea.WHOLE_CHART,
            below_line_gradient=ft.LinearGradient(
                begin=ft.Alignment.TOP_CENTER,
                end=ft.Alignment.BOTTOM_CENTER,
                colors=[
                    ft.Colors.with_opacity(0.22, AppColors.PRIMARY),
                    ft.Colors.with_opacity(0.0, AppColors.PRIMARY),
                ],
            ),
        )
    ]

    # 基准系列: 仅当非空且长度一致才渲染（数据异常时退化不渲染，避免错位）
    if benchmark_curve and len(benchmark_curve) == len(nav_curve):
        benchmark_legend = I18n.get("backtest_chart_legend_benchmark")
        benchmark_points = []
        for i, v in enumerate(benchmark_curve):
            kwargs = {"x": i, "y": float(v)}
            if has_dates and i < len(nav_dates):
                kwargs["tooltip"] = f"{nav_dates[i]} {benchmark_legend}: {v:,.0f}"
            benchmark_points.append(fch.LineChartDataPoint(**kwargs))
        chart_data.append(
            fch.LineChartData(
                points=benchmark_points,
                color=AppColors.TEXT_SECONDARY,
                stroke_width=1.5,
                dash_pattern=[6, 4],
            )
        )

    legend_items: list[ft.Control] = [_legend_item(AppColors.PRIMARY, strategy_legend)]
    if len(chart_data) > 1:
        legend_items.append(_legend_item(AppColors.TEXT_SECONDARY, I18n.get("backtest_chart_legend_benchmark")))

    # MINOR-08: 基准非空但与净值长度不一致 → 不渲染基准系列（避免错位），并显式提示（不静默隐藏）
    benchmark_incomplete = bool(benchmark_curve) and len(benchmark_curve) != len(nav_curve)

    chart_content: list[ft.Control] = [ft.Row(controls=legend_items, spacing=16)]
    if benchmark_incomplete:
        chart_content.append(_benchmark_incomplete_notice())
    chart_content.append(
        fch.LineChart(
            data_series=chart_data,
            border=ft.Border.all(1, AppColors.DIVIDER),
            left_axis=fch.ChartAxis(
                title=ft.Text(I18n.get("backtest_chart_axis_nav_value")),
                label_size=50,
            ),
            bottom_axis=fch.ChartAxis(
                title=ft.Text(I18n.get("backtest_chart_axis_date")),
                labels=axis_labels,
                label_size=40,
            ),
            tooltip=fch.LineChartTooltip(),
            expand=True,
        )
    )

    container = ft.Container(
        content=ft.Column(
            controls=chart_content,
            spacing=8,
            expand=True,
        ),
        padding=AppStyles.SPACING_LG,
        expand=True,
    )
    return container


def _resolve_trades_page(trades_page: int, total_rows: int, page_size: int = _TRADES_PAGE_SIZE) -> int:
    """UIR-F11-004: 渲染前把当前页夹取到 ``[0, last_page]``。

    结果条数变少（新结果/清空）后组件本地 ``use_state`` 可能仍停留在旧页，
    切片/按钮/页码必须基于同一有效页计算，避免首帧渲染 ``100:10`` 的空表格
    与 ``"101-10 / 10"`` 错误文案。
    """
    total_pages = max(1, (total_rows + page_size - 1) // page_size)
    return min(max(trades_page, 0), total_pages - 1)


def _build_trades_table(
    trades: tuple[TradeRow, ...],
    trades_page: int,
    set_trades_page: Callable[[int], None],
) -> ft.Container:
    if not trades:
        return ft.Container(
            content=ft.Text(I18n.get("backtest_no_trades"), color=AppColors.TEXT_SECONDARY),
            alignment=ft.Alignment.CENTER,
            expand=True,
        )

    total_rows = len(trades)
    total_pages = max(1, (total_rows + _TRADES_PAGE_SIZE - 1) // _TRADES_PAGE_SIZE)
    effective_page = _resolve_trades_page(trades_page, total_rows)
    start = effective_page * _TRADES_PAGE_SIZE
    end = min(start + _TRADES_PAGE_SIZE, total_rows)

    columns = [
        ft.DataColumn(label=ft.Text(I18n.get("backtest_col_date"), color=AppColors.TEXT_PRIMARY)),
        ft.DataColumn(label=ft.Text(I18n.get("backtest_col_code"), color=AppColors.TEXT_PRIMARY)),
        ft.DataColumn(label=ft.Text(I18n.get("backtest_col_action"), color=AppColors.TEXT_PRIMARY)),
        ft.DataColumn(label=ft.Text(I18n.get("backtest_col_price"), color=AppColors.TEXT_PRIMARY)),
        ft.DataColumn(label=ft.Text(I18n.get("backtest_col_volume"), color=AppColors.TEXT_PRIMARY)),
        ft.DataColumn(label=ft.Text(I18n.get("backtest_col_pnl"), color=AppColors.TEXT_PRIMARY)),
    ]

    rows = []
    for trade in trades[start:end]:
        action = trade.action
        action_color = AppColors.SUCCESS if action == "buy" else AppColors.ERROR
        pnl = trade.realized_pnl
        # 成交盈亏方向：A 股红涨绿跌（action 颜色保持买卖语义，不受此影响）
        pnl_color = AppColors.UP_RED if pnl > 0 else AppColors.DOWN_GREEN if pnl < 0 else AppColors.TEXT_PRIMARY

        rows.append(
            ft.DataRow(
                cells=[
                    ft.DataCell(ft.Text(trade.trade_date, color=AppColors.TEXT_PRIMARY)),
                    ft.DataCell(ft.Text(trade.ts_code, color=AppColors.TEXT_PRIMARY)),
                    ft.DataCell(ft.Text(action, color=action_color)),
                    ft.DataCell(ft.Text(f"{trade.price:.2f}", color=AppColors.TEXT_PRIMARY)),
                    ft.DataCell(ft.Text(f"{trade.volume:,}", color=AppColors.TEXT_PRIMARY)),
                    ft.DataCell(ft.Text(f"{pnl:.2f}", color=pnl_color)),
                ]
            )
        )

    page_info = ft.Text(
        f"{start + 1}-{end} / {total_rows}",
        size=AppStyles.FONT_SIZE_BODY_SM,
        color=AppColors.TEXT_SECONDARY,
    )

    def _prev_page(e):
        if effective_page > 0:
            set_trades_page(effective_page - 1)

    def _next_page(e):
        if effective_page < total_pages - 1:
            set_trades_page(effective_page + 1)

    pagination = ft.Row(
        [
            ft.IconButton(
                ft.Icons.NAVIGATE_BEFORE,
                on_click=_prev_page,
                disabled=effective_page == 0,
                tooltip=I18n.get("common_prev_page"),
            ),
            page_info,
            ft.IconButton(
                ft.Icons.NAVIGATE_NEXT,
                on_click=_next_page,
                disabled=effective_page >= total_pages - 1,
                tooltip=I18n.get("common_next_page"),
            ),
        ],
        alignment=ft.MainAxisAlignment.CENTER,
        spacing=8,
    )

    return ft.Container(
        content=ft.Column(
            controls=safe_controls(
                [
                    # ft.DataTable(scroll=...): 原生 sticky header + 双向滚动 (有界高度必须),
                    # 表头不再随行滚动移出；不再外包 Column(scroll=AUTO)（会与内部滚动叠加）。
                    ft.DataTable(
                        columns=columns,
                        rows=rows,
                        expand=True,
                        scroll=ft.ScrollMode.AUTO,
                        fixed_top_rows=1,
                        data_row_min_height=_TABLE_ROW_HEIGHT,
                        data_row_max_height=_TABLE_ROW_HEIGHT,
                        heading_row_height=_TABLE_HEADING_HEIGHT,
                        min_content_width=_TRADES_TABLE_MIN_WIDTH,
                        heading_row_color=AppColors.TABLE_HEADER_BG,
                        data_row_color={ft.ControlState.HOVERED: AppColors.TABLE_ROW_HOVER},
                        border=ft.Border.all(1, AppColors.DIVIDER),
                        vertical_lines=ft.BorderSide(1, AppColors.DIVIDER),
                        # 视口按需构建行；E2E 下显式全量构建，保证语义树行控件确定性。
                        build_rows_on_demand=not is_e2e_mode(),
                    ),
                    pagination,
                ]
            ),
            expand=True,
        ),
        padding=AppStyles.SPACING_LG,
        expand=True,
    )


def _build_ic_chart(
    ic_series: tuple[float, ...],
    ic_dates: tuple[str, ...] = (),
) -> ft.Container:
    """IC 柱状图（回测图表语境增强）.

    - 左轴: IC 值标题；底轴: 日期 label（``ic_dates``；空则序号）。
    - 每根柱加 hover 明细: 日期 + IC 值。
    """
    if not ic_series:
        return ft.Container(
            content=ft.Text(I18n.get("backtest_no_ic_data"), color=AppColors.TEXT_SECONDARY),
            alignment=ft.Alignment.CENTER,
            expand=True,
        )

    axis_labels = [fch.ChartAxisLabel(value=i, label=ic_dates[i]) for i in _sample_tick_indices(len(ic_dates))]
    has_dates = bool(ic_dates)

    bars = []
    # 只给正/负 IC 极值柱直标数值：期数密集时全柱打标会重叠（flet-charts 1.2 BarChartRodLabel）
    max_ic_idx = max(range(len(ic_series)), key=lambda idx: ic_series[idx]) if ic_series else None
    min_ic_idx = min(range(len(ic_series)), key=lambda idx: ic_series[idx]) if ic_series else None
    label_idxs = {idx for idx in (max_ic_idx, min_ic_idx) if idx is not None and ic_series[idx] != 0}
    for i, ic in enumerate(ic_series):
        color = AppColors.SUCCESS if ic > 0 else AppColors.ERROR if ic < 0 else AppColors.TEXT_SECONDARY
        rod_kwargs: dict[str, typing.Any] = {"from_y": 0, "to_y": float(ic), "color": color, "width": 8}
        if has_dates and i < len(ic_dates):
            rod_kwargs["tooltip"] = f"{ic_dates[i]} IC: {ic:.4f}"
        if i in label_idxs:
            rod_kwargs["label"] = fch.BarChartRodLabel(
                text=f"{ic:+.2f}",
                text_style=ft.TextStyle(size=AppStyles.FONT_SIZE_CAPTION, color=color),
            )
        bars.append(fch.BarChartGroup(x=i, rods=[fch.BarChartRod(**rod_kwargs)]))

    container = ft.Container(
        content=fch.BarChart(
            groups=bars,
            border=ft.Border.all(1, AppColors.DIVIDER),
            left_axis=fch.ChartAxis(
                title=ft.Text(I18n.get("backtest_chart_axis_ic_value")),
                label_size=50,
            ),
            bottom_axis=fch.ChartAxis(
                title=ft.Text(I18n.get("backtest_chart_axis_date")),
                labels=axis_labels,
                label_size=40,
            ),
            expand=True,
        ),
        padding=AppStyles.SPACING_LG,
        expand=True,
    )
    return container


def _build_chart_summary(
    strategy_name: str | None,
    benchmark_name: str | None,
    nav_dates: tuple[str, ...],
    nav_curve: tuple[float, ...],
    metrics: dict,
) -> ft.Text:
    """回测文本摘要（可选中复制）.

    聚合数据来源/回测区间/期初·期末净值/总收益/最大回撤。
    仅复用 metrics 已计算字段、nav_curve/nav_dates，不新增计算。
    返回 ``selectable=True`` 的 ``ft.Text`` 供用户复制。
    """
    lines = [
        I18n.get(
            "backtest_chart_summary_source",
            # E1：策略名接入翻译入口（历史库值英文/裸 key 经 core 兜底映射翻译，
            # 新数据 name_key 直接翻译），与筛选结果表走同一 translate_strategy_name。
            strategy=translate_strategy_name(strategy_name) or "-",
            benchmark=benchmark_name or "-",
        )
    ]
    if nav_dates:
        lines.append(
            I18n.get(
                "backtest_chart_summary_range",
                start=nav_dates[0],
                end=nav_dates[-1],
            )
        )
    if nav_curve:
        lines.append(I18n.get("backtest_chart_summary_start_nav", nav=f"{nav_curve[0]:,.0f}"))
        lines.append(I18n.get("backtest_chart_summary_end_nav", nav=f"{nav_curve[-1]:,.0f}"))
    total_return = metrics.get("total_return")
    if total_return is not None:
        lines.append(I18n.get("backtest_chart_summary_total_return", value=f"{total_return * 100:.2f}%"))
    max_drawdown = metrics.get("max_drawdown")
    if max_drawdown is not None:
        lines.append(I18n.get("backtest_chart_summary_max_dd", value=f"{max_drawdown * 100:.2f}%"))

    # DAT-07①: 回测报告显式标注"基本面数据为最新修订版，存在重述偏差"（accepted tradeoff，见 docs/debt/known-technical-debt.md）
    lines.append(I18n.get("backtest_chart_summary_data_note"))
    # DAT-08②: 行业归属已按交易日 as-of 还原（迁移 0020 + screener_dao LATERAL），
    # 提示改为声明残余「历史深度受申万成分接口覆盖范围限制」（见 docs/debt/known-technical-debt.md）
    lines.append(I18n.get("backtest_chart_summary_industry_note"))

    return ft.Text(
        value="\n".join(lines),
        selectable=True,
        size=AppStyles.FONT_SIZE_CAPTION,
        color=AppColors.TEXT_SECONDARY,
    )


def _build_monthly_table(
    period_stats: tuple[tuple[str, float | None, float | None, float | None], ...],
) -> ft.Container:
    if not period_stats:
        return ft.Container(
            content=ft.Text(I18n.get("backtest_no_monthly_data"), color=AppColors.TEXT_SECONDARY),
            alignment=ft.Alignment.CENTER,
            expand=True,
        )

    columns = [
        ft.DataColumn(label=ft.Text(I18n.get("backtest_col_month"), color=AppColors.TEXT_PRIMARY)),
        ft.DataColumn(label=ft.Text(I18n.get("backtest_col_return"), color=AppColors.TEXT_PRIMARY)),
        ft.DataColumn(label=ft.Text(I18n.get("backtest_col_benchmark"), color=AppColors.TEXT_PRIMARY)),
        ft.DataColumn(label=ft.Text(I18n.get("backtest_col_excess"), color=AppColors.TEXT_PRIMARY)),
    ]

    rows = []
    for year_month, monthly_ret, bench_ret, excess in period_stats:
        rows.append(
            ft.DataRow(
                cells=[
                    ft.DataCell(ft.Text(year_month, color=AppColors.TEXT_PRIMARY)),
                    ft.DataCell(ft.Text(_format_pct(monthly_ret), color=_pct_color(monthly_ret))),
                    # 基准列固定中性色；缺失（None）走次要色以区分「未测量」与「零涨跌」
                    ft.DataCell(
                        ft.Text(
                            _format_pct(bench_ret),
                            color=AppColors.TEXT_PRIMARY if bench_ret is not None else AppColors.TEXT_SECONDARY,
                        )
                    ),
                    ft.DataCell(ft.Text(_format_pct(excess), color=_pct_color(excess))),
                ]
            )
        )

    return ft.Container(
        # ft.DataTable(scroll=...): 原生 sticky header + 内部纵向滚动，长周期（如 60 个月）末行不再被裁切；
        # expand=True 提供有界高度，min_content_width 触发窄窗口水平滚动。
        content=ft.DataTable(
            columns=columns,
            rows=rows,
            expand=True,
            scroll=ft.ScrollMode.AUTO,
            fixed_top_rows=1,
            data_row_min_height=_TABLE_ROW_HEIGHT,
            data_row_max_height=_TABLE_ROW_HEIGHT,
            heading_row_height=_TABLE_HEADING_HEIGHT,
            min_content_width=_MONTHLY_TABLE_MIN_WIDTH,
            heading_row_color=AppColors.TABLE_HEADER_BG,
            data_row_color={ft.ControlState.HOVERED: AppColors.TABLE_ROW_HOVER},
            border=ft.Border.all(1, AppColors.DIVIDER),
            vertical_lines=ft.BorderSide(1, AppColors.DIVIDER),
            # 视口按需构建行；E2E 下显式全量构建，保证语义树行控件确定性。
            build_rows_on_demand=not is_e2e_mode(),
        ),
        padding=AppStyles.SPACING_LG,
        expand=True,
    )


def _build_content(
    metrics: tuple[tuple[str, float], ...],
    trades: tuple[TradeRow, ...],
    nav_curve: tuple[float, ...],
    nav_dates: tuple[str, ...],
    benchmark_curve: tuple[float, ...],
    ic_series: tuple[float, ...],
    ic_dates: tuple[str, ...],
    period_stats: tuple[tuple[str, float | None, float | None, float | None], ...],
    strategy_name: str | None,
    benchmark_name: str | None,
    real_score_ratio: float,
    delist_liquidation_count: int,
    delist_loss_amount: float,
    delist_recovery_rate: float,
    trades_page: int,
    set_trades_page: Callable[[int], None],
    selected_tab: int,
    set_selected_tab: Callable[[int], None],
) -> ft.Column:
    """组装回测结果内容（metrics + Tabs 三件套）。

    D11: 消费渲染就绪 props（metrics/trades/nav_curve/ic_series/period_stats），
    不再接收 BacktestResult 领域对象。
    附加 nav_dates/benchmark_curve/ic_dates/strategy_name/benchmark_name；
    净值 Tab 顶部加可复制文本摘要。
    """
    # V1 三件套：selected_index/on_change 在 ft.Tabs 上（ft.TabBar 无这两个参数，
    # 仅有 on_click/on_hover；Flet 0.85.3 API 已验证）
    tab_bar = ft.TabBar(
        tabs=[
            ft.Tab(label=I18n.get("backtest_tab_nav_curve")),
            ft.Tab(label=I18n.get("backtest_tab_trades")),
            ft.Tab(label=I18n.get("backtest_tab_ic_series")),
            ft.Tab(label=I18n.get("backtest_tab_monthly")),
        ],
    )

    return ft.Column(
        [
            _build_metrics_section(
                dict(metrics),
                real_score_ratio=real_score_ratio,
                delist_liquidation_count=delist_liquidation_count,
                delist_loss_amount=delist_loss_amount,
                delist_recovery_rate=delist_recovery_rate,
            ),
            ft.Divider(color=AppColors.DIVIDER),
            ft.Tabs(
                length=4,
                selected_index=selected_tab,
                animation_duration=300,
                expand=True,
                on_change=lambda e: set_selected_tab(e.control.selected_index),
                content=ft.Column(
                    expand=True,
                    controls=[
                        tab_bar,
                        ft.TabBarView(
                            expand=True,
                            controls=[
                                ft.Column(
                                    expand=True,
                                    controls=safe_controls(
                                        [
                                            ft.Text(
                                                I18n.get("backtest_chart_summary_title"),
                                                size=AppStyles.FONT_SIZE_TITLE,
                                                weight=ft.FontWeight.BOLD,
                                                color=AppColors.TEXT_PRIMARY,
                                            ),
                                            _build_chart_summary(
                                                strategy_name,
                                                benchmark_name,
                                                nav_dates,
                                                nav_curve,
                                                dict(metrics),
                                            ),
                                            _build_nav_chart(nav_curve, nav_dates, benchmark_curve),
                                        ]
                                    ),
                                ),
                                _build_trades_table(trades, trades_page, set_trades_page),
                                _build_ic_chart(ic_series, ic_dates),
                                _build_monthly_table(period_stats),
                            ],
                        ),
                    ],
                ),
            ),
        ],
        spacing=12,
        expand=True,
    )


@ft.component
def BacktestResultPanel(
    metrics: tuple[tuple[str, float], ...] = (),
    trades: tuple[TradeRow, ...] = (),
    run_id: str | None = None,
    nav_curve: tuple[float, ...] = (),
    nav_dates: tuple[str, ...] = (),
    benchmark_curve: tuple[float, ...] = (),
    ic_series: tuple[float, ...] = (),
    ic_dates: tuple[str, ...] = (),
    period_stats: tuple[tuple[str, float | None, float | None, float | None], ...] = (),
    strategy_name: str | None = None,
    benchmark_name: str | None = None,
    real_score_ratio: float = 1.0,
    delist_liquidation_count: int = 0,
    delist_loss_amount: float = 0.0,
    delist_recovery_rate: float = 0.3,
) -> ft.Container:
    """回测结果展示面板（声明式）。

    CLAUDE.md §3.2 MVVM + §3.3 声明式范式：
    - 纯展示组件（接收渲染就绪 props），用 ``use_state`` 管理
      trades_page/selected_tab（UI 局部状态），不建 VM（YAGNI）
    - i18n 通过 ``ft.use_state(get_observable_state)`` 自动重渲染
    - 无 page ref / 生命周期回调 / 手动刷新

    Args:
        metrics/trades/nav_curve/ic_series/period_stats: BacktestState 渲染就绪字段
            （D11 拆解，源自 BacktestResult；五个数据面全部为空/None 时显示空状态）
        run_id: 当前展示结果的稳定身份（BacktestResult.run_id）。身份变化即视为
            新结果/空结果，翻页重置到第 1 页；不得用条数相同推断同一次运行。
        nav_dates/benchmark_curve/ic_dates/strategy_name/benchmark_name:
            图表语境素材（日期横轴/基准曲线/文本摘要数据来源）。
    """
    # --- Subscribe to i18n changes (auto-rerender on locale switch) ---
    ft.use_state(get_observable_state)
    # --- Subscribe to theme changes (auto-rerender on theme switch) ---
    ft.use_state(AppColors.get_observable_state)

    # --- UI local state (trades pagination + selected tab) ---
    trades_page, set_trades_page = ft.use_state(0)
    selected_tab, set_selected_tab = ft.use_state(0)

    # UIR-F11-004: 按结果身份（run_id）重置翻页。旧实现依赖 trades 引用相等，
    # 两次条数相同但不同的运行不会重置；且 effect 异步执行，首帧可能越界。
    # 首帧越界由 _build_trades_table 内的 _resolve_trades_page clamp 兜底，
    # 本 effect 负责把本地页码真正复位，后续翻页从第 1 页开始。
    def _reset_trades_page() -> None:
        set_trades_page(0)

    ft.use_effect(_reset_trades_page, dependencies=[run_id])

    # BRR-F2: 空态判定须覆盖全部五个数据面——仅任一面存在（如只有 IC 序列或
    # 只有周期统计）即视为有结果，渲染正常结果结构（缺失区块走各自空占位）；
    # 仅当五面全部为空/None 时才渲染空态，避免隐藏有效结果（R21 不伪装缺失）。
    if not any((metrics, trades, nav_curve, ic_series, period_stats)):
        content = _build_empty_content()
    else:
        content = _build_content(
            metrics,
            trades,
            nav_curve,
            nav_dates,
            benchmark_curve,
            ic_series,
            ic_dates,
            period_stats,
            strategy_name,
            benchmark_name,
            real_score_ratio,
            delist_liquidation_count,
            delist_loss_amount,
            delist_recovery_rate,
            trades_page,
            set_trades_page,
            selected_tab,
            set_selected_tab,
        )

    return ft.Container(
        expand=True,
        content=content,
    )
