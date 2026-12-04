"""股票详情弹窗（声明式 V1）。

变更要点（Phase 3.2.7）：
- 旧命令式 ``ft.AlertDialog`` 子类 → ``@ft.component def StockDetailDialog(...)``
- ``use_state(open)`` 控制 dialog 显隐，``ft.use_dialog`` 自动挂载/卸载到 page overlay
- i18n/theme 通过 ``ft.use_state(*.get_observable_state)`` 自动重渲染
- K 线图通过 ``use_effect`` 异步加载纯数据状态（``chart_state``），
  ``use_memo`` 在渲染期按当前主题/i18n 生成控件树（切主题/语言即时生效）
- 移除命令式生命周期回调、手动 update、``show_dialog``/``pop_dialog``、
  ``refresh_locale``、``update_data``
- 实例方法转为模块级纯函数（``_format_val``/``_info_chip``/``_build_title``/``_build_content``/
  ``_dialog_size``/``_load_chart_async``），可独立单测
- 消费方（ScreenerView）通过重新实例化推送 props（过渡期，Task 3.6.2 ScreenerView
  声明式重写后改为父组件 state 驱动）
"""

import dataclasses
import datetime
import json
import logging
import math
import typing
from collections.abc import Callable, Mapping

import flet as ft
import flet_charts as fch

from ui.components._markdown_safe import safe_open_url
from ui.components.chart_utils import KlineChartData, generate_kline_chart_data
from ui.components.flet_type_helpers import safe_on_click
from ui.components.news_insight_panel import NewsInsightPanel
from ui.components.risk_disclaimer import build_risk_disclaimer
from ui.components.sentiment_bar import SentimentBar
from ui.components.unit_format import (
    TUSHARE_AMOUNT_UNIT,  # noqa: F401  # 公开常量 re-export（外部/测试经本模块引用）
    TUSHARE_MV_UNIT,  # noqa: F401  # 公开常量 re-export（外部/测试经本模块引用）
    format_amount,
    format_mv,
    format_vol,
    is_valid_number,
)
from ui.i18n import I18n, get_observable_state
from ui.testing.anchor import anchored
from ui.testing.e2e_ids import EIDS
from ui.theme import AppColors, AppStyles
from ui.viewmodels.news_insight_types import NewsInsightState
from ui.viewmodels.sentiment_index_types import SentimentIndexState
from strategies.attribution import FilterCondition, RankAttribution, attribution_from_json
from utils.sanitizers import DataSanitizer

logger = logging.getLogger(__name__)

# K 线图状态：status + payload 纯数据（View = f(state)，控件树不入 state）。
ChartStatus = typing.Literal["loading", "empty", "ready", "error"]
ChartPayload = KlineChartData | str | None
ChartState = tuple[ChartStatus, ChartPayload]

# 单位换算与数值格式化统一由 ui/components/unit_format.py 承载（CRITICAL-02：
# 结果表与详情框共用同一「列 → 原始单位 → 展示单位」元数据，杜绝两套口径）。
# 本模块经上方 import 复用 format_mv/format_vol/format_amount/is_valid_number，
# 并 re-export TUSHARE_MV_UNIT/TUSHARE_AMOUNT_UNIT 以兼容既有引用。

# --- 模块级纯函数（由旧实例方法转换） ---


def _format_val(stock_data: dict, key: str, suffix: str = "") -> str:
    """格式化 stock_data[key]，处理 NaN/非数值（纯函数）。"""
    val = stock_data.get(key)
    if not is_valid_number(val):
        return "-"
    try:
        return f"{float(typing.cast('float | int', val)):.2f}{suffix}"
    except (ValueError, TypeError):
        return "-"


def _format_mv(stock_data: dict, key: str) -> str:
    """格式化市值（万元 → 亿）。"""
    return format_mv(stock_data.get(key))


def _format_vol(stock_data: dict, key: str) -> str:
    """格式化成交量。"""
    return format_vol(stock_data.get(key))


def _format_amount(stock_data: dict, key: str) -> str:
    """格式化成交额（千元 → 亿）。"""
    return format_amount(stock_data.get(key))


def _info_chip(label, value, color=None) -> ft.Container:
    """Create an info chip with label and value."""
    return ft.Container(
        content=ft.Column(
            [
                ft.Text(label, size=AppStyles.FONT_SIZE_CAPTION, color=AppColors.TEXT_SECONDARY),
                ft.Text(
                    str(value),
                    size=AppStyles.FONT_SIZE_LG,
                    weight=ft.FontWeight.W_500,
                    color=color or AppColors.TEXT_PRIMARY,
                ),
            ],
            spacing=2,
            horizontal_alignment=ft.CrossAxisAlignment.CENTER,
        ),
        padding=ft.Padding.all(8),
        bgcolor=AppColors.SURFACE_VARIANT,
        border_radius=8,
        width=120,
    )


def _industry_text(stock_data: dict, key: str) -> str:
    """取行业文本，None/NaN/空串统一显示 '-'（纯函数）。"""
    v = stock_data.get(key)
    if v is None or (isinstance(v, float) and math.isnan(v)):
        return "-"
    s = str(v)
    return s if s else "-"


def _build_industry_chips(stock_data: dict) -> ft.Control:
    """DAT-08③：按数据源列集展示行业分类。

    live 模式（screening 结果含 industry_sw_l2 / industry_tushare 两列）分别展示
    申万二级与 Tushare 行业芯片；历史模式（screening_history 仅单列 industry，
    已存策略选用分类）fallback 展示单芯片。
    """
    if "industry_sw_l2" in stock_data:
        return ft.Row(
            [
                _info_chip(I18n.get("detail_industry_sw_l2"), _industry_text(stock_data, "industry_sw_l2")),
                _info_chip(I18n.get("detail_industry_tushare"), _industry_text(stock_data, "industry_tushare")),
            ],
            spacing=8,
        )
    return _info_chip(I18n.get("detail_industry"), _industry_text(stock_data, "industry"))


def _build_prediction_badge(value) -> ft.Container:
    """Task 4.3 (FR-UX-005): 构建 WIN/LOSS 徽章 (模块级纯函数, 可独立单测)."""
    val_str = str(value).upper() if value is not None else ""
    if val_str == "WIN":
        color = AppColors.SUCCESS
        text = I18n.get("prediction_win")
        icon = ft.Icons.CHECK_CIRCLE
    elif val_str == "LOSS":
        color = AppColors.ERROR
        text = I18n.get("prediction_loss")
        icon = ft.Icons.CANCEL
    else:
        color = AppColors.TEXT_HINT
        text = "-"
        icon = ft.Icons.REMOVE
    return ft.Container(
        content=ft.Row(
            [
                ft.Icon(icon, color=color, size=AppStyles.FONT_SIZE_TITLE),
                ft.Text(
                    text,
                    color=color,
                    size=AppStyles.FONT_SIZE_BODY_SM,
                    weight=ft.FontWeight.BOLD,
                ),
            ],
            alignment=ft.MainAxisAlignment.CENTER,
            spacing=4,
        ),
        border=ft.Border.all(1, color),
        border_radius=12,
        padding=ft.Padding.symmetric(horizontal=10, vertical=3),
    )


def _format_pct_with_sign(val) -> str:
    """Task 4.3 (FR-UX-005): 带符号格式化百分比数值 (纯函数)."""
    if not is_valid_number(val):
        return "-"
    val_f = float(val)
    sign = "+" if val_f > 0 else ""
    return f"{sign}{val_f:.2f}"


def _format_pct_change(val) -> tuple[str, str]:
    """价格区涨跌幅三态格式化 (纯函数).

    R21: 缺失/NaN/非法数值 → ("-", 中性色), 不伪装为 "0.00%";
    0 为合法平盘值 → ("0.00%", 中性色), 不误标跌色.
    返回 (展示文本, 颜色 token): >0 涨色 / <0 跌色 / 其余中性色.
    """
    pct: float | None = None
    if is_valid_number(val):
        try:
            pct = float(val)
        except (ValueError, TypeError):
            # int 子类 __float__ 抛错等非法场景 → 视为缺失（对齐 _format_val 防御口径）
            pct = None
    if pct is None:
        return "-", AppColors.TEXT_SECONDARY
    text = f"{_format_pct_with_sign(pct)}%"
    if pct > 0:
        return text, AppColors.UP_RED
    if pct < 0:
        return text, AppColors.DOWN_GREEN
    return text, AppColors.TEXT_SECONDARY


def _has_review_value(v) -> bool:
    """Task 4.3: 检查复盘值是否非空 (None/NaN/空字符串 → False)."""
    if v is None:
        return False
    if isinstance(v, float) and v != v:  # NaN (v != v 是 NaN 标准 idiom)
        return False
    return not (isinstance(v, str) and not v.strip())


def _snapshot_display_value(value: object) -> object:
    """把冻结快照值还原为可读普通结构（仅用于文本展示，不回写状态）。

    D16-008: 公开行经深冻结后嵌套值为 MappingProxyType/tuple；直接 ``str()`` 会
    渲染成 ``mappingproxy(...)``。此处递归还原为 dict/list 以保持与旧展示一致。
    """
    if isinstance(value, Mapping):
        return {k: _snapshot_display_value(v) for k, v in value.items()}
    if isinstance(value, (list, tuple, set, frozenset)):
        return [_snapshot_display_value(v) for v in value]
    return value


def _build_params_snapshot_section(params) -> ft.Control:
    """Task 4.3 (FR-UX-005): 结构化展示 params_snapshot (Mapping/str/None 三态)."""
    if params is None:
        return ft.Container()
    # 如果是 str, 尝试解析为 dict (JSONB 字段读取后可能是 str)
    if isinstance(params, str):
        if not params.strip():
            return ft.Container()
        try:
            params = json.loads(params)
        except (ValueError, TypeError):
            # 解析失败, 原样展示
            return ft.Container(
                content=ft.Text(
                    params,
                    size=AppStyles.FONT_SIZE_BODY_SM,
                    color=AppColors.TEXT_SECONDARY,
                    selectable=True,
                ),
                padding=10,
                bgcolor=AppColors.SURFACE_VARIANT,
                border_radius=8,
            )
    # D16-008: 冻结快照为 Mapping (MappingProxyType) 而非 dict, 仍须渲染。
    if not isinstance(params, Mapping) or not params:
        return ft.Container()
    # key-value 列表
    rows = [
        ft.Row(
            [
                ft.Text(
                    str(k),
                    size=AppStyles.FONT_SIZE_BODY_SM,
                    weight=ft.FontWeight.BOLD,
                    color=AppColors.TEXT_PRIMARY,
                ),
                ft.Text(
                    str(_snapshot_display_value(v)),
                    size=AppStyles.FONT_SIZE_BODY_SM,
                    color=AppColors.TEXT_SECONDARY,
                    selectable=True,
                    expand=True,
                ),
            ],
            spacing=8,
        )
        for k, v in params.items()
    ]
    return ft.Container(
        content=ft.Column(rows, spacing=4),
        padding=10,
        bgcolor=AppColors.SURFACE_VARIANT,
        border_radius=8,
        border=ft.Border.all(1, AppColors.BORDER),
    )


def _build_review_section(stock_data: dict) -> ft.Control:
    """Task 4.3 (FR-UX-005): 复盘区 (徽章 + t1/t5/alpha + params_snapshot).

    无复盘数据时返回空 Container.
    """
    prediction_result = stock_data.get("prediction_result")
    t1_pct = stock_data.get("t1_pct")
    t5_pct = stock_data.get("t5_pct")
    alpha = stock_data.get("alpha")
    params_snapshot = stock_data.get("params_snapshot")

    if not any(_has_review_value(v) for v in [prediction_result, t1_pct, t5_pct, alpha, params_snapshot]):
        return ft.Container()

    return ft.Column(
        [
            ft.Container(height=10),
            ft.Text(
                I18n.get("review_section_title"),
                size=AppStyles.FONT_SIZE_LG,
                weight=ft.FontWeight.BOLD,
                color=AppColors.PRIMARY,
            ),
            ft.Text(
                I18n.get("review_basis_label"),
                size=AppStyles.FONT_SIZE_CAPTION,
                color=AppColors.TEXT_SECONDARY,
            ),
            ft.Divider(height=5, color=AppColors.DIVIDER),
            ft.Row(
                [
                    _build_prediction_badge(prediction_result),
                    _info_chip(I18n.get("col_t1_pct"), _format_pct_with_sign(t1_pct)),
                    _info_chip(I18n.get("col_t5_pct"), _format_pct_with_sign(t5_pct)),
                    _info_chip(I18n.get("col_alpha"), _format_pct_with_sign(alpha)),
                ],
            ),
            _build_params_snapshot_section(params_snapshot),
        ],
    )


# --- UX-04 筛选归因渲染 ---

# 归因数值的单位后缀（按列）。金额/数量类已由策略层经 threshold_in_data_unit 换算到数据单位，
# 此处仅需要百分比类显示后缀；其余列（倍数等）无后缀。
_ATTR_FIELD_SUFFIX = {
    "dv_ttm": "%",
    "turnover_rate": "%",
    "pct_chg": "%",
    "or_yoy": "%",
    "netprofit_yoy": "%",
    "roe": "%",
    "roe_annualized": "%",
    "debt_to_assets": "%",
}

# 运算符 → (i18n key)。between 为区间，其余为单值比较。
_ATTR_OP_I18N = {
    "gt": "filter_op_g",
    "geq": "filter_op_ge",
    "lt": "filter_op_l",
    "leq": "filter_op_le",
    "between": "filter_op_between",
}


def _fmt_attr_num(val) -> str:
    """格式化归因数值（2 位小数），NaN/None → '-'。"""
    if not is_valid_number(val):
        return "-"
    return f"{float(val):.2f}"


def _fmt_attr_value(val, suffix: str) -> str:
    """格式化归因数值并追加单位后缀；缺失值返回 '-'（R21：不渲染 "-%" 等伪值）。"""
    text = _fmt_attr_num(val)
    return text if text == "-" else text + suffix


def _attr_label(column: str | None, column_label_fn: Callable[[str], str] | None) -> str:
    """列名 → 简洁展示别名。

    复用 VM 注入的 ``column_label_fn``（内部调 ``get_column_alias``）翻译，MVVM 下 View 不直接
    import data 业务对象。``get_column_alias`` 返回 "col (别名)" 复合格式，归因卡片取括号内别名；
    函数缺失/翻译失败回退裸列名。
    """
    if not column:
        return "-"
    if column_label_fn is None:
        return column
    alias = column_label_fn(column)
    if not alias or alias == column:
        return column
    if "(" in alias and alias.endswith(")"):
        return alias[alias.find("(") + 1 : -1]
    return alias


def _build_attribution_condition_row(cond: FilterCondition, column_label_fn: Callable[[str], str] | None) -> ft.Row:
    """渲染单条筛选条件：'股息率(TTM) = 3.2% > 2.0%' + 通过标记。"""
    label = _attr_label(cond.column, column_label_fn)
    suffix = _ATTR_FIELD_SUFFIX.get(cond.column, "")
    actual = _fmt_attr_value(cond.actual, suffix)

    if cond.operator == "between":
        lo, hi = typing.cast(tuple[typing.Any, typing.Any], cond.threshold)
        op_text = I18n.get("filter_op_between")
        threshold_text = f"({_fmt_attr_value(lo, suffix)}, {_fmt_attr_value(hi, suffix)})"
    else:
        op_key = _ATTR_OP_I18N.get(cond.operator, cond.operator)
        op_text = I18n.get(op_key)
        threshold_text = _fmt_attr_value(cond.threshold, suffix)

    return ft.Row(
        [
            ft.Text(
                f"{label} = {actual} {op_text} {threshold_text}",
                size=AppStyles.FONT_SIZE_BODY_SM,
                color=AppColors.TEXT_PRIMARY,
            ),
            ft.Container(expand=True),
            # 无障碍：通过标记为图标+文字叠加，不依赖纯颜色
            ft.Icon(ft.Icons.CHECK_CIRCLE, size=AppStyles.FONT_SIZE_TITLE, color=AppColors.SUCCESS),
        ],
        vertical_alignment=ft.CrossAxisAlignment.CENTER,
    )


def _build_attribution_rank(rank: RankAttribution | None, column_label_fn: Callable[[str], str] | None) -> ft.Control:
    """渲染排名归因：'排名：{position} / {total}（按{field}，{order}）'。"""
    if rank is None:
        return ft.Container()
    field_label = _attr_label(rank.field, column_label_fn)
    order = I18n.get("filter_order_asc" if rank.ascending else "filter_order_desc")
    position = rank.position if rank.position is not None else "-"
    total = rank.total if rank.total is not None else "-"
    rank_text = I18n.get("filter_attribution_rank").format(
        position=position,
        total=total,
        field=field_label,
        order=order,
    )
    return ft.Row(
        [
            ft.Icon(ft.Icons.LOCATION_ON_OUTLINED, size=AppStyles.FONT_SIZE_TITLE, color=AppColors.TEXT_SECONDARY),
            ft.Text(
                rank_text,
                size=AppStyles.FONT_SIZE_BODY_SM,
                color=AppColors.TEXT_SECONDARY,
            ),
        ],
        spacing=4,
        vertical_alignment=ft.CrossAxisAlignment.CENTER,
    )


def _build_attribution_section(stock_data: dict, column_label_fn: Callable[[str], str] | None = None) -> ft.Control:
    """构建筛选归因卡片（UX-04）。

    仅当行数据含结构化筛选归因时渲染；否则返回空 Container。
    归因 JSON 反序列化失败 / 无条件时安全跳过（不 raise）。
    D3-09: 实时行用 ``_filter_attribution``，历史行（screening_history.filter_attribution）
    用 ``filter_attribution``；依次解析并在前者解析失败/缺失时回退后者（不得用 ``or``
    短路——pandas NaN 为 truthy 会阻断回退）。
    """
    attr = attribution_from_json(stock_data.get("_filter_attribution"))
    if attr is None:
        attr = attribution_from_json(stock_data.get("filter_attribution"))
    if attr is None or not attr.conditions:
        return ft.Container()

    rows = [_build_attribution_condition_row(c, column_label_fn) for c in attr.conditions]
    return ft.Column(
        [
            ft.Container(height=10),
            ft.Text(
                I18n.get("filter_attribution_title"),
                size=AppStyles.FONT_SIZE_LG,
                weight=ft.FontWeight.BOLD,
                color=AppColors.PRIMARY,
            ),
            ft.Divider(height=5, color=AppColors.DIVIDER),
            ft.Text(
                I18n.get("filter_attribution_note"),
                size=AppStyles.FONT_SIZE_CAPTION,
                color=AppColors.TEXT_SECONDARY,
            ),
            ft.Column(rows, spacing=4),
            _build_attribution_rank(attr.rank, column_label_fn),
        ],
    )


def _build_title(stock_data: dict) -> ft.Row:
    """构建对话框标题（股票名称 + 代码）。"""
    code = stock_data.get("ts_code", "")
    name = stock_data.get("name", "")
    return ft.Row(
        [
            ft.Text(
                f"{name}",
                size=AppStyles.FONT_SIZE_HEADLINE,
                weight=ft.FontWeight.BOLD,
                color=AppColors.TEXT_PRIMARY,
            ),
            ft.Text(f"({code})", size=AppStyles.FONT_SIZE_LG, color=AppColors.TEXT_SECONDARY),
        ],
        vertical_alignment=ft.CrossAxisAlignment.CENTER,
    )


def _chart_loading_content(text_key: str) -> ft.Control:
    """K 线图加载中占位（文案 key 在渲染期解析，locale 切换即时生效）。"""
    return ft.Column(
        [
            ft.ProgressRing(),
            ft.Text(
                I18n.get(text_key),
                size=AppStyles.FONT_SIZE_BODY_SM,
                color=AppColors.TEXT_SECONDARY,
            ),
        ],
        alignment=ft.MainAxisAlignment.CENTER,
        horizontal_alignment=ft.CrossAxisAlignment.CENTER,
    )


def _initial_chart_content() -> ft.Control:
    """K 线图初始占位（加载中）。"""
    return _chart_loading_content("detail_loading_chart")


def _initial_chart_state() -> ChartState:
    """K 线图初始状态（纯数据，控件树在渲染期由 ``_render_chart_state`` 生成）。"""
    return ("loading", None)


def _build_chart_legend() -> ft.Control:
    """P3-15 色盲友好: K 线图例文字标注涨/跌, 不依赖颜色区分（渲染期取色/文案）。"""
    return ft.Row(
        [
            ft.Icon(ft.Icons.CIRCLE, size=AppStyles.FONT_SIZE_BODY_SM, color=AppColors.UP_RED),
            ft.Text(
                I18n.get("detail_kline_rise"),
                size=AppStyles.FONT_SIZE_BODY_SM,
                color=AppColors.TEXT_SECONDARY,
            ),
            ft.Container(width=AppStyles.SPACING_MD),
            ft.Icon(ft.Icons.CIRCLE, size=AppStyles.FONT_SIZE_BODY_SM, color=AppColors.DOWN_GREEN),
            ft.Text(
                I18n.get("detail_kline_fall"),
                size=AppStyles.FONT_SIZE_BODY_SM,
                color=AppColors.TEXT_SECONDARY,
            ),
        ],
        alignment=ft.MainAxisAlignment.CENTER,
        spacing=AppStyles.SPACING_XS,
    )


def _themed_volume_groups(chart_data: KlineChartData) -> list[fch.BarChartGroup]:
    """按当前主题 token 重建成交量柱。

    ``generate_kline_chart_data`` 在生成时把 ``AppColors.UP_RED`` / ``DOWN_GREEN``
    烘焙进 ``BarChartRod.color``，切主题后需按涨跌方向重新着色（P2-05）。
    """
    groups: list[fch.BarChartGroup] = []
    for group, spot in zip(chart_data.volume_groups, chart_data.spots, strict=False):
        color = AppColors.UP_RED if spot.close >= spot.open else AppColors.DOWN_GREEN
        groups.append(
            dataclasses.replace(
                group,
                rods=[dataclasses.replace(rod, color=color) for rod in group.rods],
            )
        )
    return groups


def _build_chart_controls(chart_data: KlineChartData) -> ft.Control:
    """由纯数据构建 K 线主图 + 成交量副图 + 图例 + 复权标注（渲染期执行）。"""
    chart_controls: list[ft.Control] = [
        fch.CandlestickChart(
            spots=chart_data.spots,
            interactive=True,
            min_x=chart_data.min_x,
            max_x=chart_data.max_x,
            min_y=chart_data.min_y,
            max_y=chart_data.max_y,
            bottom_axis=fch.ChartAxis(labels=chart_data.date_labels),
            tooltip=fch.CandlestickChartTooltip(max_width=200),
            expand=2,
        ),
    ]

    # 成交量副图（仅有量数据时显示）
    volume_groups = _themed_volume_groups(chart_data)
    if volume_groups:
        chart_controls.append(
            fch.BarChart(
                groups=volume_groups,
                interactive=True,
                min_y=0,
                max_y=chart_data.max_volume * 1.1,
                bottom_axis=fch.ChartAxis(labels=chart_data.date_labels),
                expand=True,
            )
        )

    chart_controls.append(_build_chart_legend())

    # D5-01: 复权口径显式标注——adj_factor 缺失/异常时不得冒充前复权（R21）。
    adjustment_key = "detail_kline_qfq" if chart_data.adjustment == "qfq" else "detail_kline_unadjusted_missing_adj"
    chart_controls.append(
        ft.Text(
            I18n.get(adjustment_key),
            size=AppStyles.FONT_SIZE_CAPTION,
            color=AppColors.TEXT_SECONDARY,
        )
    )

    return ft.Column(
        chart_controls,
        expand=True,
        horizontal_alignment=ft.CrossAxisAlignment.CENTER,
    )


def _render_chart_state(state: ChartState) -> ft.Control:
    """把 K 线纯数据状态渲染为控件树（每帧按当前主题/i18n 生成）。"""
    status, payload = state
    if status == "loading":
        return _chart_loading_content(payload if isinstance(payload, str) else "detail_loading_chart")
    if status == "empty":
        return ft.Text(
            I18n.get(payload if isinstance(payload, str) else "detail_no_history"),
            color=AppColors.TEXT_HINT,
        )
    if status == "error":
        return ft.Text(
            I18n.get(payload if isinstance(payload, str) else "detail_err_chart_unknown"),
            color=AppColors.ERROR,
        )
    if isinstance(payload, KlineChartData):
        return _build_chart_controls(payload)
    return _chart_loading_content("detail_loading_chart")


def _dialog_size(page: ft.Page | None) -> tuple[int, int]:
    """基于窗口尺寸计算对话框宽高，加上限约束（纯函数）。"""
    if not page:
        return 900, 700  # 回退默认值
    win_w = int(page.window.width or 1280)
    win_h = int(page.window.height or 800)
    w = min(max(win_w - 80, 600), 900)
    h = min(max(win_h - 80, 500), 700)
    return w, h


def _build_content(
    stock_data: dict,
    chart_content: ft.Control,
    width: int,
    height: int,
    column_label_fn: Callable[[str], str] | None = None,
    news_panel: ft.Control | None = None,
    sentiment_strip: ft.Control | None = None,
) -> ft.Container:
    """构建详情内容（K线图 + AI分析 + 价格 + 估值 + 财务 + 基础信息）。"""
    # Chart container（content 由 chart_content state 驱动）
    chart_container = ft.Container(
        content=chart_content,
        height=350,
        alignment=ft.Alignment.CENTER,
        bgcolor=AppColors.BACKGROUND,
        border=ft.Border.all(1, AppColors.BORDER),
        border_radius=8,
    )

    # Price section
    close = _format_val(stock_data, "close", I18n.get("unit_yuan"))
    # R21: pct_chg 缺失/NaN → "-" 中性色（对齐同区 _format_val 缺失口径，不伪装为
    # "0.00%"）；0 为合法平盘 → "0.00%" 中性色，不误标跌色。见 _format_pct_change。
    pct_str, pct_color = _format_pct_change(stock_data.get("pct_chg"))

    price_section = ft.Column(
        [
            ft.Text(
                I18n.get("detail_sec_price"),
                size=AppStyles.FONT_SIZE_LG,
                weight=ft.FontWeight.BOLD,
                color=AppColors.PRIMARY,
            ),
            ft.Divider(height=5, color=AppColors.DIVIDER),
            ft.Row(
                [
                    _info_chip(I18n.get("detail_price"), close),
                    _info_chip(
                        I18n.get("detail_pct_chg"),
                        pct_str,
                        color=pct_color,
                    ),
                    _info_chip(
                        I18n.get("detail_turnover"),
                        _format_val(stock_data, "turnover_rate", "%"),
                    ),
                ],
            ),
            ft.Row(
                [
                    _info_chip(
                        I18n.get("detail_vol"),
                        _format_vol(stock_data, "vol"),
                    ),
                    _info_chip(
                        I18n.get("detail_amount"),
                        _format_amount(stock_data, "amount"),
                    ),
                ],
            ),
        ],
    )

    # Valuation section
    valuation_section = ft.Column(
        [
            ft.Container(height=10),
            ft.Text(
                I18n.get("detail_sec_valuation"),
                size=AppStyles.FONT_SIZE_LG,
                weight=ft.FontWeight.BOLD,
                color=AppColors.PRIMARY,
            ),
            ft.Divider(height=5, color=AppColors.DIVIDER),
            ft.Row(
                [
                    _info_chip(
                        I18n.get("detail_pe"),
                        _format_val(stock_data, "pe_ttm"),
                    ),
                    _info_chip(I18n.get("detail_pb"), _format_val(stock_data, "pb")),
                    _info_chip(
                        I18n.get("detail_ps"),
                        _format_val(stock_data, "ps_ttm"),
                    ),
                ],
            ),
            ft.Row(
                [
                    _info_chip(
                        I18n.get("detail_dividend"),
                        _format_val(stock_data, "dv_ttm", "%"),
                    ),
                    _info_chip(
                        I18n.get("detail_total_mv"),
                        _format_mv(stock_data, "total_mv"),
                    ),
                    _info_chip(
                        I18n.get("detail_circ_mv"),
                        _format_mv(stock_data, "circ_mv"),
                    ),
                ],
            ),
        ],
    )

    # Financial section
    financial_section = ft.Column(
        [
            ft.Container(height=10),
            ft.Text(
                I18n.get("detail_sec_financial"),
                size=AppStyles.FONT_SIZE_LG,
                weight=ft.FontWeight.BOLD,
                color=AppColors.PRIMARY,
            ),
            ft.Divider(height=5, color=AppColors.DIVIDER),
            ft.Row(
                [
                    _info_chip(
                        I18n.get("detail_roe"),
                        _format_val(stock_data, "roe", "%"),
                    ),
                    _info_chip(
                        I18n.get("detail_gpm"),
                        _format_val(stock_data, "grossprofit_margin", "%"),
                    ),
                    _info_chip(
                        I18n.get("detail_debt_ratio"),
                        _format_val(stock_data, "debt_to_assets", "%"),
                    ),
                ],
            ),
            ft.Row(
                [
                    _info_chip(
                        I18n.get("detail_rev_yoy"),
                        _format_val(stock_data, "or_yoy", "%"),
                    ),
                    _info_chip(
                        I18n.get("detail_profit_yoy"),
                        _format_val(stock_data, "netprofit_yoy", "%"),
                    ),
                ],
            ),
        ],
    )

    # Basic info section
    basic_section = ft.Column(
        [
            ft.Container(height=10),
            ft.Text(
                I18n.get("detail_sec_basic"),
                size=AppStyles.FONT_SIZE_LG,
                weight=ft.FontWeight.BOLD,
                color=AppColors.PRIMARY,
            ),
            ft.Divider(height=5, color=AppColors.DIVIDER),
            ft.Row(
                [
                    _build_industry_chips(stock_data),
                    _info_chip(
                        I18n.get("detail_list_date"),
                        # R21: list_date 缺失/NaN/空串 → "-"，不裸露 "nan"
                        # （DataFrame 行转 dict 后 NULL 常为 NaN；复用 _industry_text 缺失口径）
                        _industry_text(stock_data, "list_date"),
                    ),
                ],
            ),
        ],
    )

    # AI Analysis Section
    ai_section: ft.Control = ft.Container()
    ai_reason = stock_data.get("ai_reason")
    ai_score = stock_data.get("ai_score")

    # R21: ai_score 缺失/NaN/非数值 → 不渲染评分徽章（score_val=None）。live 模式
    # DataFrame 行与历史 JSONB 均可产出 NaN（未分析字段普遍为 NaN），旧实现
    # float(nan) 不抛错且 nan 比较恒 False，徽章会裸露 "nan" 并落入 ERROR 红标，
    # 把缺失评分伪装成低分；对齐本模块 _format_val 的 is_valid_number 缺失口径。
    score_val: float | None = float(ai_score) if ai_score is not None and is_valid_number(ai_score) else None

    if _has_review_value(ai_reason) or score_val is not None:
        score_badge = (
            ft.Container(
                content=ft.Text(
                    f"{I18n.get('detail_ai_score_prefix')}{score_val}",
                    color=AppColors.TEXT_ON_PRIMARY,
                    weight=ft.FontWeight.BOLD,
                ),
                bgcolor=(
                    AppColors.SUCCESS
                    if score_val >= 80
                    else (AppColors.WARNING if score_val >= 60 else AppColors.ERROR)
                ),
                padding=ft.Padding.symmetric(horizontal=10, vertical=5),
                border_radius=12,
            )
            if score_val is not None
            else ft.Container()
        )

        ai_section = ft.Column(
            [
                ft.Container(height=10),
                ft.Row(
                    [
                        ft.Icon(ft.Icons.AUTO_AWESOME, color=AppColors.ACCENT),
                        ft.Text(
                            I18n.get("detail_ai_analysis"),
                            size=AppStyles.FONT_SIZE_TITLE,
                            weight=ft.FontWeight.BOLD,
                            color=AppColors.ACCENT,
                        ),
                        ft.Container(expand=True),
                        score_badge,
                    ],
                    vertical_alignment=ft.CrossAxisAlignment.CENTER,
                ),
                ft.Divider(height=10, color=AppColors.DIVIDER),
                ft.Container(
                    content=ft.Markdown(
                        # R21: ai_reason 缺失/NaN/空串 → i18n 占位，不裸露 "nan"
                        str(ai_reason) if _has_review_value(ai_reason) else I18n.get("detail_ai_no_analysis"),
                        extension_set=ft.MarkdownExtensionSet.GITHUB_WEB,
                        selectable=True,
                        on_tap_link=safe_open_url,
                    ),
                    padding=10,
                    bgcolor=AppColors.SURFACE_VARIANT,
                    border_radius=8,
                    border=ft.Border.all(1, AppColors.BORDER),
                ),
                # --- AI Thinking Chain ---
                ft.ExpansionTile(
                    title=ft.Text(
                        I18n.get("detail_ai_thinking"),
                        size=AppStyles.FONT_SIZE_BODY_SM,
                        color=AppColors.TEXT_SECONDARY,
                    ),
                    controls=[
                        ft.Container(
                            content=ft.Markdown(
                                # R21: thinking 缺失/NaN → 不渲染折叠区（守卫见下方条件）
                                stock_data.get("thinking", I18n.get("detail_ai_no_thinking")),
                                extension_set=ft.MarkdownExtensionSet.GITHUB_WEB,
                                selectable=True,
                                on_tap_link=safe_open_url,
                            ),
                            padding=10,
                            bgcolor=AppColors.SURFACE_VARIANT,
                            border_radius=8,
                            border=ft.Border.all(1, AppColors.BORDER),
                        ),
                    ],
                )
                if _has_review_value(stock_data.get("thinking"))
                else ft.Container(),
            ],
        )

    sections: list[ft.Control] = [
        chart_container,
    ]
    if sentiment_strip is not None:
        sections.append(sentiment_strip)  # N5-3：日度情绪条紧随 K 线之下
    sections.extend(
        [
            ai_section,
            # UX-09 / MAJOR-01: 个股详情 AI 区块下方固定风险提示（AI 评分/预测非投资建议）。
            build_risk_disclaimer(compact=True),
            _build_attribution_section(stock_data, column_label_fn),  # UX-04 筛选条件归因
            price_section,
            valuation_section,
            financial_section,
            basic_section,
            _build_review_section(stock_data),  # Task 4.3 (FR-UX-005)
        ]
    )
    if news_panel is not None:
        sections.append(news_panel)
    return ft.Container(
        content=ft.Column(sections, scroll=ft.ScrollMode.AUTO),
        width=width,
        height=height,
    )


async def _load_chart_async(
    data_processor,
    stock_data: dict,
    ts_code: str,
    set_chart_state: Callable[[ChartState], None],
    is_valid: Callable[[], bool],
) -> None:
    """异步加载 K 线纯数据并通过 ``set_chart_state`` 更新状态。

    纯逻辑函数（接收 ``set_chart_state`` 回调），可独立单测。
    state 仅含 ``(status, payload)`` 纯数据，控件树由 ``_render_chart_state``
    在渲染期按当前主题/i18n 生成，避免切换主题/语言后停留旧控件（P2-05）。
    ``is_valid`` 为代次校验回调：每次写入前及 ``await`` 耗时点后调用，
    返回 False 时跳过写入，使弹窗关闭 / 股票切换 / 组件卸载后的迟到结果失效，
    避免更新已卸载组件（F05）。
    CancelledError（BaseException）不被 ``except Exception`` 捕获，自动传播（R2）。
    """

    def _commit(status: ChartStatus, payload: ChartPayload = None) -> None:
        """仅在代次仍有效时提交图表状态写入（失效则丢弃迟到结果）。"""
        if is_valid():
            set_chart_state((status, payload))

    if not data_processor:
        _commit("error", "detail_err_no_processor")
        return

    try:
        # 显示加载中
        _commit("loading", "detail_loading_history")

        # 拉取历史数据（365 天）
        df = await data_processor.get_stock_history(ts_code, days=365)

        # 底层请求不可取消（或已取消但晚到）时，代次已变化则丢弃结果
        if not is_valid():
            return

        if df.empty:
            _commit("empty", "detail_no_history")
            return

        # 确保 vol 列存在
        if "vol" not in df.columns:
            df["vol"] = 0

        chart_title = f"{stock_data.get('name', '')} ({ts_code})"

        # 数据转换为 flet-charts 原生数据结构（纯内存操作，无需 ThreadPoolManager）
        chart_data = generate_kline_chart_data(df, title=chart_title)
        _commit("ready", chart_data)

    except Exception as e:
        from utils.error_classifier import classify_error

        logger.error("Error loading chart: %s", DataSanitizer.sanitize_error(e), exc_info=True)
        error_info = classify_error(e, context="chart")
        _commit("error", error_info.get("message_key", "detail_err_chart_unknown"))


@ft.component
def StockDetailDialog(
    stock_data: dict | None = None,
    data_processor=None,
    page: ft.Page | None = None,
    open_state: bool = False,
    on_close: Callable[[], None] | None = None,
    on_add_to_watchlist: Callable[[str, str], None] | None = None,
    on_start_research: Callable[[dict], None] | None = None,
    column_label_fn: Callable[[str], str] | None = None,
    news_state: NewsInsightState | None = None,
    news_on_generate: Callable[[], None] | None = None,
    news_on_retry: Callable[[], None] | None = None,
    news_on_cancel: Callable[[], None] | None = None,
    sentiment_state: SentimentIndexState | None = None,
    sentiment_on_select_day: Callable[[datetime.date], None] | None = None,
    sentiment_on_cancel: Callable[[], None] | None = None,
    context_note: str | None = None,
) -> ft.Container:  # pragma: no cover  # UI 组件闭包（hooks/use_dialog/事件处理器）不可无头单测
    """股票详情弹窗（声明式 V1）。

    CLAUDE.md §3.2 MVVM + §3.3 声明式范式 + Phase 3.0.2 spike 模式：
    - ``use_state(open)`` 控制 dialog 显隐，``ft.use_dialog`` 自动挂载/卸载到 page overlay
    - i18n / theme 通过 ``ft.use_state(*.get_observable_state)`` 自动重渲染
    - K 线图通过 ``use_effect`` 异步加载纯数据状态，``use_memo`` 按当前
      主题/i18n 在渲染期生成控件树（切主题/语言即时生效）
    - 无 ``did_mount``/``will_unmount``/手动 update/``show_dialog``/``pop_dialog``

    Args:
        stock_data: 股票原始数据字典
        data_processor: 提供 ``async get_stock_history(ts_code, days)`` 的数据源（duck-typed）。
            可为 ``DataProcessor``，亦可为按代码直接取数的 ``StockDetailService``
            （UX-09 MAJOR-04：使详情可由任意页面按 ts_code 打开，无需构造 DataProcessor）。
        page: ft.Page 引用（用于计算对话框尺寸）
        open_state: 初始打开状态（消费方重新实例化推送，每次为 True）
        on_close: 关闭回调（消费方用于清理引用）
        on_add_to_watchlist: 加入关注回调 (ts_code, stock_name); 为 None 时不显示按钮
        column_label_fn: 列名 → 展示别名解析函数（消费方注入 ``vm.get_column_alias`` 的包装，
            符合 MVVM「View 不直接 import data」契约）；为 None 时归因卡片回退裸列名。
        news_state: 新闻风险解读不可变状态快照；为 None 时不渲染新闻风险区
            （非 None 时由本弹窗渲染 NewsInsightPanel）。
        news_on_generate: 生成风险解读命令（§12 第 2 步按钮触发）
        news_on_retry: 重试命令（degraded/error 重试按钮触发）
        news_on_cancel: 关闭弹窗时同步取消在途任务（§12 第 6 步，不在 handler 中 await）
        sentiment_state: N5-3 新闻情绪指数不可变状态快照；为 None 时不渲染情绪条。
        sentiment_on_select_day: 点击情绪柱选中/收起某日 → 展开当日新闻明细命令。
        sentiment_on_cancel: 关闭弹窗时取消情绪指数在途任务（双任务槽，同 news_on_cancel）。
        context_note: 标题下方提示条文案（如「当前资料」标注）；None 时不渲染
            （既有调用点零变化）。
    """
    # --- i18n / theme 订阅（locale 或主题切换自动重渲染）---
    i18n_state, _ = ft.use_state(get_observable_state)
    theme_state, _ = ft.use_state(AppColors.get_observable_state)

    # --- dialog 显隐 state（从 prop 初始化）---
    open_, set_open = ft.use_state(open_state)

    # --- K 线图加载状态（纯数据，控件树在渲染期生成）---
    chart_state, set_chart_state = ft.use_state(_initial_chart_state)

    data = stock_data or {}

    # 对话框尺寸
    width, height = _dialog_size(page)

    # --- K 线图异步加载 effect（open 变为 True 时触发）---
    # 显式同步 cleanup（不能依赖 setup 的返回值，1.0.3 调度器丢弃 async setup
    # 的返回值）+ 代次标记：卸载 / 依赖变化时递增 chart_generation_ref，使在途
    # 请求的迟到结果失效，避免更新已卸载组件（F05）。
    chart_generation_ref = ft.use_ref(0)
    # N15: 收起/发起研究的一次性守卫。消费方按「重新实例化推送 open_state=True」
    # 打开详情（见 open_state 参数说明），因此实例内关闭即终态；同帧内重复点击
    # 「发起研究」不得重复准备草稿。
    closed_ref = ft.use_ref(False)

    async def _load_chart_effect() -> None:
        if not open_ or not data_processor:
            return
        ts_code = data.get("ts_code", "")
        if not ts_code:
            return
        chart_generation_ref.current = (chart_generation_ref.current or 0) + 1
        generation = chart_generation_ref.current

        def _is_valid() -> bool:
            return chart_generation_ref.current == generation

        await _load_chart_async(
            data_processor,
            data,
            ts_code,
            set_chart_state,
            _is_valid,
        )

    def _cleanup_chart_effect() -> None:
        # 递增代次，令在途（可能不可取消）的迟到结果失效
        chart_generation_ref.current = (chart_generation_ref.current or 0) + 1

    ft.use_effect(
        _load_chart_effect,
        dependencies=[open_, data.get("ts_code", "")],
        cleanup=_cleanup_chart_effect,
    )

    # --- 关闭处理（state 驱动，非 pop_dialog）---
    def _close(_e) -> None:
        if closed_ref.current:
            return
        closed_ref.current = True
        set_open(False)
        if news_on_cancel is not None:
            news_on_cancel()
        if sentiment_on_cancel is not None:
            sentiment_on_cancel()
        if on_close is not None:
            on_close()

    # --- 加入关注处理（FR-UX-004, Task 4.2）---
    def _add_to_watchlist(_e) -> None:
        if on_add_to_watchlist is not None:
            on_add_to_watchlist(data.get("ts_code", ""), data.get("name", ""))

    # --- 详情发起研究（N15）：回执数据原样转发，随后收起详情 ---
    def _start_research(_e) -> None:
        """转发研究草稿请求后收起详情，避免详情与研究面板两层观察界面叠加。"""
        if closed_ref.current or on_start_research is None:
            return
        on_start_research(data)
        _close(_e)

    news_panel = (
        NewsInsightPanel(
            news_state=news_state,
            sentiment_state=sentiment_state,
            news_on_generate=news_on_generate,
            news_on_retry=news_on_retry,
        )
        if news_state is not None
        else None
    )

    # N5-3：K 线下方日度情绪条（state 为 None 不渲染；点击柱由消费方命令展开当日新闻）
    sentiment_strip = (
        SentimentBar(sentiment_state=sentiment_state, on_select_day=sentiment_on_select_day)
        if sentiment_state is not None
        else None
    )

    # --- K 线控件按图表状态 + 当前主题/i18n 渲染（切主题/语言重建，其余渲染命中缓存）---
    chart_content = ft.use_memo(
        lambda: _render_chart_state(chart_state),
        dependencies=[chart_state, theme_state.theme_name, i18n_state.locale],
    )

    # --- 条件渲染 dialog + use_dialog 自动挂载/卸载 ---
    actions = [anchored(EIDS.DETAIL_DIALOG.CLOSE_BUTTON, ft.TextButton(I18n.get("common_close"), on_click=_close))]
    if on_start_research is not None:
        # R2-I06 / N15: 股票详情 → 只准备研究草稿（收起草稿发起的详情、不自动发送、不重跑选股）
        actions.insert(
            0,
            ft.TextButton(
                I18n.get("agent_research_start"),
                icon=ft.Icons.SCIENCE_OUTLINED,
                on_click=safe_on_click(_start_research),
            ),
        )
    if on_add_to_watchlist is not None:
        actions.insert(0, ft.TextButton(I18n.get("watchlist_add"), on_click=_add_to_watchlist))
    dialog_title: ft.Control = _build_title(data)
    if context_note:
        dialog_title = ft.Column(
            [
                dialog_title,
                ft.Container(
                    content=ft.Text(
                        context_note,
                        size=AppStyles.FONT_SIZE_CAPTION,
                        color=AppColors.TEXT_SECONDARY,
                    ),
                    padding=AppStyles.SPACING_XS,
                    bgcolor=AppColors.SURFACE_VARIANT,
                    border_radius=4,
                ),
            ],
            spacing=AppStyles.SPACING_XS,
            tight=True,
        )
    dialog = (
        ft.AlertDialog(
            modal=False,
            on_dismiss=_close,
            title=dialog_title,
            content=_build_content(data, chart_content, width, height, column_label_fn, news_panel, sentiment_strip),
            actions=actions,
            actions_alignment=ft.MainAxisAlignment.END,
        )
        if open_
        else None
    )
    ft.use_dialog(dialog)

    # 宿主容器（不可见，仅承载 use_dialog hook）
    return ft.Container(width=0, height=0)
