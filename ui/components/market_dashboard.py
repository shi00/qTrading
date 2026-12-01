"""market_dashboard — 声明式组件 (Phase B.1).

从命令式 class 子类重写为 @ft.component 函数组件范式
(CLAUDE.md §3.2 MVVM, §3.3 声明式 UI).

变更要点:
- 旧命令式容器子类 → ``@ft.component def MarketDashboard(...)``
- 移除所有命令式 API（数据推送/主题刷新/语言刷新/手动刷新/数据缓存/概念卡回收池）
- i18n/theme 通过 ``ft.use_state(*.get_observable_state)`` 订阅自动重渲染
- 状态驱动渲染: 数据由消费方通过 props 推送触发重渲染
- L771 合规: 接收 tuple[MarketIndexRow, ...] / HsgtRow / tuple[HotConceptRow, ...]
  替代 dict
"""

import typing

import flet as ft

from ui.components.unit_format import format_hsgt_amount, is_valid_number
from ui.i18n import I18n, get_observable_state
from ui.testing.anchor import anchored
from ui.testing.e2e_ids import EIDS, Eid
from ui.theme import AppColors, AppStyles
from ui.viewmodels.home_view_model import UNKNOWN_PCT_CHANGE, HotConceptRow, HsgtRow, MarketIndexRow

# PR-4 Task 4.1 P2-2: KPI 卡片 i18n key → EID 映射 (LABEL kind, 走 textContent 通道)
_KPI_EIDS: dict[str, Eid] = {
    "home_index_sh": EIDS.HOME.KPI_SH,
    "home_index_sz": EIDS.HOME.KPI_SZ,
    "home_index_cyb": EIDS.HOME.KPI_CYB,
    "home_northbound": EIDS.HOME.KPI_NORTHBOUND,
}


def _resolve_color(color_str: str | None) -> str:
    """Resolve RED/GREEN/GREY color name to AppColors token."""
    name = (color_str or "").upper()
    if name == "RED":
        return AppColors.UP_RED
    if name == "GREEN":
        return AppColors.DOWN_GREEN
    return AppColors.TEXT_SECONDARY


# UX-08: 卡片"无数据"占位符全集 — 上游 market_data_service 产出单横线 "-",
# VM 缺键兜底 "--", 空串为防御. 真实零值 "0.00" 不在集内 (视为有数据).
# MINOR-12: 指数卡与北向卡共用同一判定集 (两者上游无数据均产出 "-").
_EMPTY_VALUES = frozenset({"", "--", "-"})


def _has_value(value: str) -> bool:
    """UX-08: 值是否为真实数据 — 非占位符 (真实零值 "0.00" 视为有数据)."""
    return value not in _EMPTY_VALUES


def _has_index_data(info: MarketIndexRow) -> bool:
    """UX-08: 指数卡是否有数据 — value 非占位符 (真实零值 "0.00" 视为有数据)."""
    return _has_value(info.value)


def _has_hsgt_data(info: HsgtRow) -> bool:
    """MINOR-12: 北向卡是否有数据 — 净额有效（含真实零值）即有数据。

    D5-09: 判定基于语言无关的原始净额；缺失/NaN/Inf 视为无数据（R21），
    真实 0.0 属于合法零流向，不得误判为空态。
    """
    return is_valid_number(info.north_money)


# D5-09: 流向语义枚举 → i18n 文案 key（渲染层按当前 locale 翻译）。
_HSGT_FLOW_I18N: dict[str, str] = {
    "inflow": "home_inflow",
    "outflow": "home_outflow",
    "flat": "home_hsgt_flat",
}


def _resolve_hsgt_flow(info: HsgtRow) -> str | None:
    """解析流向枚举；上游缺枚举时按净额符号兜底，缺失返回 None（R21）。"""
    if info.flow in _HSGT_FLOW_I18N:
        return info.flow
    amount = info.north_money
    if amount is None:
        return None
    if amount > 0:
        return "inflow"
    if amount < 0:
        return "outflow"
    return "flat"


def _hsgt_flow_color(flow: str | None) -> str:
    """流向 → AppColors token（A股红涨绿跌，持平中性）。"""
    if flow == "inflow":
        return AppColors.UP_RED
    if flow == "outflow":
        return AppColors.DOWN_GREEN
    return AppColors.TEXT_SECONDARY


def _as_of_label(as_of: str | None, data_date: str) -> str | None:
    """UIR-F03-002: 分量 as_of 与页头主日期不同时返回日期提示文案, 否则 None.

    - as_of 为 None (无数据/日期未知, 含旧缓存): 不渲染日期行 — 不伪称归属 (R21);
    - as_of 与页头主日期一致: 页头已表达, 省略避免冗余;
    - 仅单分量回退到更早交易日时展示 "数据截至: {date}"。
    """
    if not as_of or as_of == data_date:
        return None
    return I18n.get("home_card_as_of").format(date=as_of)


def _build_index_card(title_key: str, info: MarketIndexRow, data_date: str = "--") -> ft.Container:
    """Build a single index card (SH/SZ/CYB) — pure function.

    UX-08: 无数据 (value 为占位符) 时渲染"暂无数据"占位并省略 change 行 —
    避免占位 '-' 与真实负值混淆 (报告 P2-08: 指数无数据仍渲染固定空卡).
    无数据卡仅标题+占位 (2 控件), 不强制等高 (报告"不误读"优先, YAGNI).

    UIR-F03-002: 分量 as_of 与页头主日期不同时追加日期提示行 (单分量回退场景)。
    """
    style = AppStyles.dashboard_card()
    has_data = _has_index_data(info)
    value_text = ft.Text(
        info.value if has_data else I18n.get("home_index_empty"),
        size=AppStyles.FONT_SIZE_HEADLINE,
        weight=ft.FontWeight.BOLD,
        color=AppColors.TEXT_PRIMARY if has_data else AppColors.TEXT_SECONDARY,
        no_wrap=True,  # 中文占位防折行 (卡宽窄, 单行保证)
    )
    change_controls = (
        [
            ft.Text(
                info.change,
                size=AppStyles.FONT_SIZE_LG,
                weight=ft.FontWeight.BOLD,
                color=_resolve_color(info.color),
            )
        ]
        if has_data
        else []
    )
    # UIR-F03-002: 空卡（暂无数据）不渲染 as_of，避免「暂无数据 + 数据截至」自相矛盾（R21）。
    as_of_text = _as_of_label(info.as_of, data_date) if has_data else None
    as_of_controls = (
        [
            ft.Text(
                as_of_text,
                size=AppStyles.FONT_SIZE_BODY_SM,
                color=AppColors.TEXT_HINT,
            )
        ]
        if as_of_text
        else []
    )
    column_controls: list[ft.Control] = [
        anchored(
            _KPI_EIDS[title_key],
            ft.Text(
                I18n.get(title_key),
                size=AppStyles.FONT_SIZE_LG,
                color=AppColors.TEXT_SECONDARY,
                no_wrap=True,
            ),
        ),
        value_text,
        *change_controls,
        *as_of_controls,
    ]
    return ft.Container(
        content=ft.Column(column_controls, spacing=5),
        padding=style["padding"],
        bgcolor=style["bgcolor"],
        border_radius=style["border_radius"],
        border=style["border"],
        shadow=style["shadow"],
        col={"xs": 6, "sm": 6, "md": 3, "lg": 3},
    )


def _build_hsgt_card(info: HsgtRow, data_date: str = "--") -> ft.Container:
    """Build the northbound funds (HSGT) card — pure function.

    MINOR-12: 无数据（净额缺失）时渲染中性占位文案并省略 sub — 避免空态被
    着色的"数值+流向"样式误读为真实净流入/流出。有数据时按流向着色。

    D5-09: 金额量级换算与流向文案在此按当前 I18n locale 动态完成；输入为
    语言无关的原始净额（百万元）与语义枚举，locale 切换后卡片自动重渲染。

    UIR-F03-002: 分量 as_of 与页头主日期不同时追加日期提示行 (单分量回退场景)。
    """
    style = AppStyles.dashboard_card()
    has_data = _has_hsgt_data(info)
    flow = _resolve_hsgt_flow(info)
    value_text = ft.Text(
        format_hsgt_amount(info.north_money) if has_data else I18n.get("home_index_empty"),
        size=AppStyles.FONT_SIZE_HEADLINE,
        weight=ft.FontWeight.BOLD,
        color=_hsgt_flow_color(flow) if has_data else AppColors.TEXT_SECONDARY,
        no_wrap=True,  # 中文占位防折行 (与指数卡一致)
    )
    sub_controls = (
        [
            ft.Text(
                I18n.get(_HSGT_FLOW_I18N[flow]),
                size=AppStyles.FONT_SIZE_BODY_SM,
                color=AppColors.TEXT_SECONDARY,
            )
        ]
        if has_data and flow is not None
        else []
    )
    # UIR-F03-002: 空卡（暂无数据）不渲染 as_of，避免「暂无数据 + 数据截至」自相矛盾（R21）。
    as_of_text = _as_of_label(info.as_of, data_date) if has_data else None
    as_of_controls = (
        [
            ft.Text(
                as_of_text,
                size=AppStyles.FONT_SIZE_BODY_SM,
                color=AppColors.TEXT_HINT,
            )
        ]
        if as_of_text
        else []
    )
    return ft.Container(
        content=ft.Column(
            [
                anchored(
                    EIDS.HOME.KPI_NORTHBOUND,
                    ft.Text(
                        I18n.get("home_northbound"),
                        size=AppStyles.FONT_SIZE_LG,
                        color=AppColors.TEXT_SECONDARY,
                        no_wrap=True,
                    ),
                ),
                value_text,
                *sub_controls,
                *as_of_controls,
            ],
            spacing=5,
        ),
        padding=style["padding"],
        bgcolor=style["bgcolor"],
        border_radius=style["border_radius"],
        border=style["border"],
        shadow=style["shadow"],
        col={"xs": 6, "sm": 6, "md": 3, "lg": 3},
    )


def _build_concept_card(item: HotConceptRow) -> ft.Container:
    """Build a single hot concept card — pure function.

    MINOR-12: 涨跌幅分三档 — 红(涨)/绿(跌)/中性(平). 仅显式 red/green 判定涨跌
    (与上游 news_fetcher 产出的 "red"/"green"/"grey" 一致); 中性档 (如 "grey"、
    空串或未知色) 使用中性色且不渲染趋势图标, 避免 0 涨跌幅被误标为下跌.
    未知哨兵 "--" 一律中性且无图标, 不沿用残留 color, 避免未知被误标涨跌 (R21).
    """
    color_str = (item.color or "").lower()
    if item.change == UNKNOWN_PCT_CHANGE:
        # 未知涨跌幅（哨兵）始终中性且无趋势图标，不得被残留 color 误标涨跌（R21）
        trend_color = AppColors.TEXT_SECONDARY
        trend_icon = None
    elif "red" in color_str:
        trend_color = AppColors.UP_RED
        trend_icon = ft.Icons.TRENDING_UP
    elif "green" in color_str:
        trend_color = AppColors.DOWN_GREEN
        trend_icon = ft.Icons.TRENDING_DOWN
    else:
        trend_color = AppColors.TEXT_SECONDARY
        trend_icon = None

    change_row_controls: list[ft.Control] = []
    if trend_icon is not None:
        change_row_controls.append(ft.Icon(trend_icon, size=AppStyles.FONT_SIZE_TITLE, color=trend_color))
    change_row_controls.append(
        ft.Text(
            item.change,
            size=AppStyles.FONT_SIZE_TITLE,
            weight=ft.FontWeight.BOLD,
            color=trend_color,
        )
    )
    return ft.Container(
        content=ft.Column(
            [
                ft.Text(
                    item.name,
                    size=AppStyles.FONT_SIZE_LG,
                    weight=ft.FontWeight.BOLD,
                    color=AppColors.TEXT_PRIMARY,
                    no_wrap=True,
                ),
                ft.Row(
                    change_row_controls,
                    spacing=4,
                    vertical_alignment=ft.CrossAxisAlignment.CENTER,
                ),
            ],
            spacing=5,
        ),
        padding=AppStyles.SPACING_LG,
        bgcolor=AppColors.SURFACE,
        border_radius=4,
        border=ft.Border.all(1, AppColors.BORDER),
        col=AppStyles.COL_QUARTER,
    )


@ft.component
def MarketDashboard(
    indices: tuple[MarketIndexRow, ...] = (),
    hsgt: HsgtRow | None = None,
    hot_concepts: tuple[HotConceptRow, ...] = (),
    data_date: str = "--",
) -> ft.Column:
    """Market Dashboard Component (declarative).

    Displays market indices (SH/SZ/CYB), northbound funds (HSGT),
    and hot concepts. Data is pushed via props (replaces
    the old imperative data-push API). i18n/theme auto-rerender via
    ``ft.use_state`` subscription.

    UIR-F03-002: ``data_date`` 为页头主批次日期, 用于判定分量 as_of 是否
    需要在卡片内单独标注日期 (单分量回退到更早交易日时展示)。

    L771 合规: 接收 tuple[MarketIndexRow, ...] / HsgtRow / tuple[HotConceptRow, ...]
    替代 dict.
    """
    # Subscribe to i18n + theme changes (auto-rerender on locale/theme switch)
    ft.use_state(get_observable_state)
    ft.use_state(AppColors.get_observable_state)

    if hsgt is None:
        hsgt = HsgtRow()

    # --- Indices row (3 indices + 1 HSGT, always 4 cards) ---
    index_titles = ["home_index_sh", "home_index_sz", "home_index_cyb"]
    index_cards: list[ft.Control] = []
    for i in range(3):
        info = indices[i] if i < len(indices) else MarketIndexRow()
        index_cards.append(_build_index_card(index_titles[i], info, data_date))
    index_cards.append(_build_hsgt_card(hsgt, data_date))

    indices_row = ft.ResponsiveRow(index_cards, run_spacing=10)

    # --- Hot concepts section ---
    concepts_title = ft.Text(
        I18n.get("home_hot_concepts"),
        size=AppStyles.FONT_SIZE_TITLE,
        weight=ft.FontWeight.BOLD,
        color=AppColors.TEXT_PRIMARY,
    )

    concept_cards: list[ft.Control] = []
    if hot_concepts:
        for item in hot_concepts:
            concept_cards.append(_build_concept_card(item))
    else:
        concept_cards.append(
            ft.Container(
                col=typing.cast("ft.ResponsiveNumber", AppStyles.COL_FULL),
                content=ft.Text(
                    I18n.get("home_hot_concepts_empty"),
                    size=AppStyles.FONT_SIZE_BODY_SM,
                    color=AppColors.TEXT_HINT,
                ),
            )
        )

    concepts_row = ft.ResponsiveRow(concept_cards, run_spacing=10)
    concepts_section = ft.Column([concepts_title, concepts_row], spacing=10)

    return ft.Column(
        [
            indices_row,
            ft.Container(height=10),
            concepts_section,
            ft.Divider(height=20, color=AppColors.TRANSPARENT),
        ],
        spacing=10,
    )
