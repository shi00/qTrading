"""ui/components/market_dashboard.py 声明式契约守护测试 (Phase B.1).

业务逻辑由消费方 ViewModel 单元测试覆盖。View 层测试聚焦于契约守护
（grep 检查禁止的命令式模式），参照 test_settings_widgets.py 模式。

Phase 1.2 扩展：追加纯函数测试 + 组件体测试，覆盖 _resolve_color /
_build_index_card / _build_hsgt_card / _build_concept_card 分支逻辑
及 MarketDashboard 组件体渲染。
"""

# pyright: reportAttributeAccessIssue=false, reportOptionalMemberAccess=false
# 本文件含测试替身/mock/monkey-patch 模式，触发 动态属性访问（mock/stub/monkey-patch）, Optional 成员访问（mock 返回 None）。
# pyright 无法验证替身类与生产类型的兼容性，统一在此文件局部禁用相关告警，
# 测试行为由测试用例本身验证。

import ast
from pathlib import Path

import flet as ft
import pytest

from ui.viewmodels.home_view_model import HotConceptRow, HsgtRow, MarketIndexRow

pytestmark = pytest.mark.unit


@pytest.fixture(autouse=True)
def _reset_locale_zh():
    """北向金额/文案断言依赖默认 zh 口径；用例结束归位，避免跨用例 locale 泄漏。"""
    from ui.i18n import I18n

    original = I18n.current_locale()
    I18n.set_locale("zh_CN")
    yield
    I18n.set_locale(original)


def _source_without_docstrings(source: str) -> str:
    """移除模块/函数/类 docstring 后的源码，用于契约守护检查。"""
    tree = ast.parse(source)
    docstring_lines: set[int] = set()

    def _collect(
        node: ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef | ast.Module,
    ) -> None:
        body = getattr(node, "body", None)
        if not body:
            return
        first = body[0]
        if isinstance(first, ast.Expr) and isinstance(first.value, ast.Constant) and isinstance(first.value.value, str):
            end_lineno = first.end_lineno or first.lineno
            docstring_lines.update(range(first.lineno, end_lineno + 1))

    _collect(tree)  # type: ignore[arg-type]
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            _collect(node)

    lines = source.splitlines()
    code_lines = [line for i, line in enumerate(lines, 1) if i not in docstring_lines]
    return "\n".join(code_lines)


def _code_source() -> str:
    """源码（去除 docstring），用于禁止模式检查。"""
    import ui.components.market_dashboard as mod

    return _source_without_docstrings(Path(mod.__file__).read_text(encoding="utf-8"))


def _raw_source() -> str:
    """原始源码（含 docstring），用于正向契约检查。"""
    import ui.components.market_dashboard as mod

    return Path(mod.__file__).read_text(encoding="utf-8")


class TestMarketDashboardContract:
    """MarketDashboard 声明式组件契约守护测试。"""

    def test_component_is_ft_component(self):
        """DoD: MarketDashboard 必须被 @ft.component 装饰。"""
        from ui.components.market_dashboard import MarketDashboard

        assert hasattr(MarketDashboard, "__wrapped__"), "MarketDashboard 必须用 @ft.component 装饰"

    def test_no_class_inheritance(self):
        """DoD: 禁止命令式 class 继承 Flet 控件。"""
        assert "class MarketDashboard(" not in _code_source()

    def test_no_did_mount(self):
        """DoD: 禁止命令式 did_mount 生命周期回调。"""
        assert "did_mount" not in _code_source()

    def test_no_will_unmount(self):
        """DoD: 禁止命令式 will_unmount 生命周期回调。"""
        assert "will_unmount" not in _code_source()

    def test_no_update_call(self):
        """DoD: 禁止命令式 .update()。"""
        assert ".update()" not in _code_source()

    def test_no_update_data(self):
        """DoD: 禁止命令式数据推送 API（改用 data prop 推送）。"""
        assert "update_data" not in _code_source()

    def test_no_update_theme(self):
        """DoD: 禁止命令式主题刷新（声明式通过 Observable state 自动重渲染）。"""
        assert "update_theme" not in _code_source()

    def test_no_update_locale(self):
        """DoD: 禁止命令式语言刷新（声明式通过 Observable state 自动重渲染）。"""
        assert "update_locale" not in _code_source()

    def test_no_last_data_cache(self):
        """DoD: 禁止数据缓存（声明式 state 驱动渲染）。"""
        assert "_last_data" not in _code_source()

    def test_no_concept_skeleton_pool(self):
        """DoD: 禁止概念卡回收池（skeleton + update 模式，改 state 驱动渲染）。"""
        assert "_build_concept_card_skeleton" not in _code_source()
        assert "_update_concept_card" not in _code_source()

    def test_no_page_ref(self):
        """DoD: 禁止 PageRefMixin/_page_ref。"""
        assert "PageRefMixin" not in _code_source()
        assert "_page_ref" not in _code_source()

    def test_subscribes_i18n(self):
        """DoD: 必须订阅 get_observable_state（i18n 自动重渲染）。"""
        assert "get_observable_state" in _raw_source()

    def test_subscribes_app_colors(self):
        """DoD: 必须订阅 AppColors.get_observable_state（theme 自动重渲染）。"""
        assert "AppColors.get_observable_state" in _raw_source()


# ============================================================================
# 纯函数测试 — _resolve_color / _build_index_card / _build_hsgt_card / _build_concept_card
# ============================================================================


class TestResolveColor:
    """_resolve_color 纯函数测试：验证 RED/GREEN/其他 颜色映射。"""

    def test_red_maps_to_up(self, mock_i18n_state, mock_app_colors_state) -> None:
        """'RED' → AppColors.UP_RED（A股红涨）。"""
        from ui.components.market_dashboard import _resolve_color
        from ui.theme import AppColors

        assert _resolve_color("RED") == AppColors.UP_RED

    def test_green_maps_to_down(self, mock_i18n_state, mock_app_colors_state) -> None:
        """'GREEN' → AppColors.DOWN_GREEN（A股绿跌）。"""
        from ui.components.market_dashboard import _resolve_color
        from ui.theme import AppColors

        assert _resolve_color("GREEN") == AppColors.DOWN_GREEN

    def test_none_returns_text_secondary(self, mock_i18n_state, mock_app_colors_state) -> None:
        """None → AppColors.TEXT_SECONDARY（中性灰）。"""
        from ui.components.market_dashboard import _resolve_color
        from ui.theme import AppColors

        assert _resolve_color(None) == AppColors.TEXT_SECONDARY

    def test_empty_string_returns_text_secondary(self, mock_i18n_state, mock_app_colors_state) -> None:
        """'' → AppColors.TEXT_SECONDARY。"""
        from ui.components.market_dashboard import _resolve_color
        from ui.theme import AppColors

        assert _resolve_color("") == AppColors.TEXT_SECONDARY

    def test_other_color_returns_text_secondary(self, mock_i18n_state, mock_app_colors_state) -> None:
        """未识别的颜色名 → AppColors.TEXT_SECONDARY。"""
        from ui.components.market_dashboard import _resolve_color
        from ui.theme import AppColors

        assert _resolve_color("BLUE") == AppColors.TEXT_SECONDARY

    def test_case_insensitive(self, mock_i18n_state, mock_app_colors_state) -> None:
        """大小写不敏感：'red' 与 'RED' 等价。"""
        from ui.components.market_dashboard import _resolve_color
        from ui.theme import AppColors

        assert _resolve_color("red") == AppColors.UP_RED
        assert _resolve_color("green") == AppColors.DOWN_GREEN


class TestBuildIndexCard:
    """_build_index_card 纯函数测试：验证指数卡片渲染。"""

    def test_full_info_renders_value_and_change(self, mock_i18n_state, mock_app_colors_state) -> None:
        """完整 info：value/change 显示，color 解析为 AppColors token。"""
        from ui.components.market_dashboard import _build_index_card
        from ui.i18n import I18n
        from ui.theme import AppColors

        info = MarketIndexRow(value="3000.50", change="+1.2%", color="RED")
        card = _build_index_card("home_index_sh", info)

        assert isinstance(card, ft.Container)
        col = card.content
        # 第 1 项：title = I18n.get(title_key)（不依赖具体翻译值）
        assert col.controls[0].value == I18n.get("home_index_sh")
        # 第 2 项：value
        assert col.controls[1].value == "3000.50"
        # 第 3 项：change
        assert col.controls[2].value == "+1.2%"
        # color 解析为 UP
        assert col.controls[2].color == AppColors.UP_RED

    def test_empty_info_shows_empty_placeholder(self, mock_i18n_state, mock_app_colors_state) -> None:
        """UX-08: 无数据 info → 渲染 '暂无数据' 占位, 不渲染 change 行 (2 控件)."""
        from ui.components.market_dashboard import _build_index_card
        from ui.i18n import I18n
        from ui.theme import AppColors

        card = _build_index_card("home_index_sh", MarketIndexRow())

        col = card.content
        assert col.controls[1].value == I18n.get("home_index_empty")
        assert col.controls[1].color == AppColors.TEXT_SECONDARY
        assert len(col.controls) == 2, "无数据卡仅标题+占位 (无 change 行)"

    def test_missing_color_uses_text_secondary(self, mock_i18n_state, mock_app_colors_state) -> None:
        """info 无 color 字段 → _resolve_color(None) = TEXT_SECONDARY。"""
        from ui.components.market_dashboard import _build_index_card
        from ui.theme import AppColors

        card = _build_index_card("home_index_sh", MarketIndexRow(value="1", change="0%"))

        col = card.content
        assert col.controls[2].color == AppColors.TEXT_SECONDARY

    def test_col_config_is_4_per_row(self, mock_i18n_state, mock_app_colors_state) -> None:
        """卡片 col 配置：xs/sm=6, md/lg=3（4 列布局）。"""
        from ui.components.market_dashboard import _build_index_card

        card = _build_index_card("home_index_sh", MarketIndexRow())

        assert card.col == {"xs": 6, "sm": 6, "md": 3, "lg": 3}


class TestHasIndexData:
    """UX-08: _has_index_data 判定 — 占位符全集识别 + 真实零值不误判。"""

    def test_has_data_true(self) -> None:
        from ui.components.market_dashboard import _has_index_data

        assert _has_index_data(MarketIndexRow(value="1234.56")) is True

    def test_has_data_false_single_dash(self) -> None:
        """上游占位符单横线 '-' (market_data_service 产出) → 无数据."""
        from ui.components.market_dashboard import _has_index_data

        assert _has_index_data(MarketIndexRow(value="-")) is False

    def test_has_data_false_double_dash(self) -> None:
        """VM 缺键兜底 '--' → 无数据."""
        from ui.components.market_dashboard import _has_index_data

        assert _has_index_data(MarketIndexRow(value="--")) is False

    def test_has_data_false_empty(self) -> None:
        from ui.components.market_dashboard import _has_index_data

        assert _has_index_data(MarketIndexRow(value="")) is False

    def test_has_data_true_zero_value(self) -> None:
        """真实零值 '0.00' 视为有数据 (验收: 无零值误读)."""
        from ui.components.market_dashboard import _has_index_data

        assert _has_index_data(MarketIndexRow(value="0.00")) is True


class TestHasHsgtData:
    """MINOR-12/D5-09: _has_hsgt_data 判定 — 有效净额即数据, 真实 0 值不误判。"""

    def test_has_data_true(self) -> None:
        from ui.components.market_dashboard import _has_hsgt_data

        assert _has_hsgt_data(HsgtRow(north_money=100.0)) is True

    def test_has_data_false_default(self) -> None:
        """HsgtRow() 默认净额 None → 无数据."""
        from ui.components.market_dashboard import _has_hsgt_data

        assert _has_hsgt_data(HsgtRow()) is False

    def test_has_data_false_none(self) -> None:
        """显式 None（上游缺失）→ 无数据 (R21)."""
        from ui.components.market_dashboard import _has_hsgt_data

        assert _has_hsgt_data(HsgtRow(north_money=None, flow=None)) is False

    def test_has_data_false_nan(self) -> None:
        """NaN 非合法业务值 → 无数据 (R21 不伪装)."""
        from ui.components.market_dashboard import _has_hsgt_data

        assert _has_hsgt_data(HsgtRow(north_money=float("nan"))) is False

    def test_has_data_true_real_zero_flow(self) -> None:
        """真实零流向 (0.0 + flat) 视为有数据 (不被中性色误判)."""
        from ui.components.market_dashboard import _has_hsgt_data

        assert _has_hsgt_data(HsgtRow(north_money=0.0, flow="flat")) is True


class TestBuildHsgtCard:
    """_build_hsgt_card 纯函数测试：验证北向资金卡片渲染。"""

    def test_full_info_renders_value_and_sub(self, mock_i18n_state, mock_app_colors_state) -> None:
        """完整 info：原始净额按 locale 换算，flow 翻译为文案，颜色解析。"""
        from ui.components.market_dashboard import _build_hsgt_card
        from ui.i18n import I18n
        from ui.theme import AppColors

        # 10000 百万元 = 100 亿元
        info = HsgtRow(north_money=10000.0, flow="inflow")
        card = _build_hsgt_card(info)

        assert isinstance(card, ft.Container)
        col = card.content
        # 第 1 项：title = I18n.get("home_northbound")
        assert col.controls[0].value == I18n.get("home_northbound")
        # 第 2 项：value（按当前 locale 换算）
        assert col.controls[1].value == "100.00亿"
        # 第 3 项：sub（flow 翻译）
        assert col.controls[2].value == I18n.get("home_inflow")
        # value 的 color 解析为 UP
        assert col.controls[1].color == AppColors.UP_RED

    def test_empty_info_shows_placeholder(self, mock_i18n_state, mock_app_colors_state) -> None:
        """MINOR-12: 无数据 info → 渲染中性占位 (首页 '暂无数据'), 省略 sub 行 (2 控件)."""
        from ui.components.market_dashboard import _build_hsgt_card
        from ui.i18n import I18n
        from ui.theme import AppColors

        card = _build_hsgt_card(HsgtRow())

        col = card.content
        assert col.controls[1].value == I18n.get("home_index_empty")
        assert col.controls[1].color == AppColors.TEXT_SECONDARY
        assert len(col.controls) == 2, "无数据卡仅标题+占位 (无 sub 行)"

    def test_missing_amount_ignores_stale_flow(self, mock_i18n_state, mock_app_colors_state) -> None:
        """R21: 净额缺失时即使携带 flow 也不得渲染着色数值/流向 (空态优先)."""
        from ui.components.market_dashboard import _build_hsgt_card
        from ui.i18n import I18n

        card = _build_hsgt_card(HsgtRow(north_money=None, flow="inflow"))

        col = card.content
        assert col.controls[1].value == I18n.get("home_index_empty")
        assert len(col.controls) == 2

    def test_real_zero_flow_renders_value_not_placeholder(self, mock_i18n_state, mock_app_colors_state) -> None:
        """真实零流向 (0.0 + flat) → 渲染数值+「持平」(非占位)."""
        from ui.components.market_dashboard import _build_hsgt_card
        from ui.i18n import I18n
        from ui.theme import AppColors

        card = _build_hsgt_card(HsgtRow(north_money=0.0, flow="flat"))

        col = card.content
        assert col.controls[1].value == "0万"
        assert col.controls[1].color == AppColors.TEXT_SECONDARY  # flat → 中性
        assert col.controls[2].value == I18n.get("home_hsgt_flat")
        assert len(col.controls) == 3


class TestHsgtLocaleRendering:
    """D5-09: 北向金额量级与流向文案由渲染层按当前 locale 动态换算。"""

    def test_zh_large_amount_uses_yi(self, mock_i18n_state, mock_app_colors_state) -> None:
        from ui.components.market_dashboard import _build_hsgt_card
        from ui.i18n import I18n

        card = _build_hsgt_card(HsgtRow(north_money=500.0, flow="inflow"))
        col = card.content
        assert col.controls[1].value == f"5.00{I18n.get('unit_yi')}"
        assert col.controls[2].value == I18n.get("home_inflow")

    def test_zh_small_amount_uses_wan(self, mock_i18n_state, mock_app_colors_state) -> None:
        from ui.components.market_dashboard import _build_hsgt_card
        from ui.i18n import I18n

        card = _build_hsgt_card(HsgtRow(north_money=50.0, flow="inflow"))
        col = card.content
        assert col.controls[1].value == f"5000{I18n.get('unit_wan')}"

    def test_en_large_amount_uses_billion(self, mock_i18n_state, mock_app_colors_state) -> None:
        from ui.components.market_dashboard import _build_hsgt_card
        from ui.i18n import I18n

        I18n.set_locale("en_US")
        card = _build_hsgt_card(HsgtRow(north_money=1500.0, flow="inflow"))
        col = card.content
        assert col.controls[1].value == f"1.50{I18n.get('unit_yi')}"
        assert col.controls[2].value == I18n.get("home_inflow")

    def test_en_small_amount_uses_million(self, mock_i18n_state, mock_app_colors_state) -> None:
        from ui.components.market_dashboard import _build_hsgt_card
        from ui.i18n import I18n

        I18n.set_locale("en_US")
        card = _build_hsgt_card(HsgtRow(north_money=500.0, flow="inflow"))
        col = card.content
        assert col.controls[1].value == f"500{I18n.get('unit_wan')}"

    def test_locale_switch_recomputes_from_same_raw_row(self, mock_i18n_state, mock_app_colors_state) -> None:
        """同一原始行在 zh/en 下渲染不同 —— 证明换算与翻译发生在渲染层而非缓存。"""
        from ui.components.market_dashboard import _build_hsgt_card
        from ui.i18n import I18n

        info = HsgtRow(north_money=500.0, flow="inflow")
        zh_col = _build_hsgt_card(info).content
        I18n.set_locale("en_US")
        en_col = _build_hsgt_card(info).content

        assert zh_col.controls[1].value != en_col.controls[1].value
        assert zh_col.controls[2].value != en_col.controls[2].value

    def test_negative_flow_uses_down_green(self, mock_i18n_state, mock_app_colors_state) -> None:
        from ui.components.market_dashboard import _build_hsgt_card
        from ui.i18n import I18n
        from ui.theme import AppColors

        card = _build_hsgt_card(HsgtRow(north_money=-50.0, flow="outflow"))
        col = card.content
        assert col.controls[1].value == "-5000万"
        assert col.controls[1].color == AppColors.DOWN_GREEN
        assert col.controls[2].value == I18n.get("home_outflow")

    def test_missing_flow_derives_from_amount_sign(self, mock_i18n_state, mock_app_colors_state) -> None:
        """上游缺 flow 枚举时按净额符号兜底（不伪装缺失）。"""
        from ui.components.market_dashboard import _build_hsgt_card
        from ui.i18n import I18n

        card = _build_hsgt_card(HsgtRow(north_money=500.0, flow=None))
        assert card.content.controls[2].value == I18n.get("home_inflow")


class TestAsOfLabel:
    """UIR-F03-002: _as_of_label 纯函数测试 — 分量日期提示行的显示条件。"""

    def test_none_as_of_returns_none(self, mock_i18n_state, mock_app_colors_state) -> None:
        """as_of None (无数据/日期未知/旧缓存) → 不渲染日期行 (R21 不伪称)."""
        from ui.components.market_dashboard import _as_of_label

        assert _as_of_label(None, "20260615") is None

    def test_matching_date_returns_none(self, mock_i18n_state, mock_app_colors_state) -> None:
        """as_of 与页头主日期一致 → 页头已表达, 省略避免冗余."""
        from ui.components.market_dashboard import _as_of_label

        assert _as_of_label("20260615", "20260615") is None

    def test_earlier_date_returns_formatted_label(self, mock_i18n_state, mock_app_colors_state) -> None:
        """as_of 早于页头主日期 (单分量回退) → 返回 '数据截至: {date}' 格式化文案."""
        from ui.components.market_dashboard import _as_of_label
        from ui.i18n import I18n

        label = _as_of_label("20260614", "20260615")

        assert label == I18n.get("home_card_as_of").format(date="20260614")

    def test_empty_string_as_of_returns_none(self, mock_i18n_state, mock_app_colors_state) -> None:
        """as_of 空串 (脏值防御) → 视同未知, 不渲染."""
        from ui.components.market_dashboard import _as_of_label

        assert _as_of_label("", "20260615") is None


class TestIndexCardAsOfRow:
    """UIR-F03-002: 指数卡 as_of 日期行渲染条件。"""

    def test_earlier_as_of_appends_date_row(self, mock_i18n_state, mock_app_colors_state) -> None:
        """as_of ≠ 页头日期 → 卡片追加第 4 控件 (日期提示行)."""
        from ui.components.market_dashboard import _build_index_card
        from ui.i18n import I18n
        from ui.theme import AppColors, AppStyles

        info = MarketIndexRow(value="3000.00", change="+1.00%", color="RED", as_of="20260614")
        card = _build_index_card("home_index_sh", info, data_date="20260615")

        col = card.content
        assert len(col.controls) == 4
        assert col.controls[3].value == I18n.get("home_card_as_of").format(date="20260614")
        assert col.controls[3].size == AppStyles.FONT_SIZE_BODY_SM
        assert col.controls[3].color == AppColors.TEXT_HINT

    def test_matching_as_of_omits_date_row(self, mock_i18n_state, mock_app_colors_state) -> None:
        """as_of == 页头日期 → 仅 3 控件 (标题+值+涨跌), 无日期行."""
        from ui.components.market_dashboard import _build_index_card

        info = MarketIndexRow(value="3000.00", change="+1.00%", color="RED", as_of="20260615")
        card = _build_index_card("home_index_sh", info, data_date="20260615")

        col = card.content
        assert len(col.controls) == 3

    def test_none_as_of_omits_date_row(self, mock_i18n_state, mock_app_colors_state) -> None:
        """as_of None (旧缓存/无数据) → 无日期行 (R21 不伪称)."""
        from ui.components.market_dashboard import _build_index_card

        info = MarketIndexRow(value="3000.00", change="+1.00%", color="RED", as_of=None)
        card = _build_index_card("home_index_sh", info, data_date="20260615")

        col = card.content
        assert len(col.controls) == 3

    def test_empty_card_omits_date_row(self, mock_i18n_state, mock_app_colors_state) -> None:
        """UIR-F03-002: 空卡即使 as_of 早于页头, 也不出现「暂无数据 + 数据截至」."""
        from ui.components.market_dashboard import _build_index_card
        from ui.i18n import I18n

        info = MarketIndexRow(value="-", change="-", color="GREY", as_of="20260614")
        card = _build_index_card("home_index_sh", info, data_date="20260615")

        col = card.content
        expected = I18n.get("home_card_as_of").format(date="20260614")
        assert len(col.controls) == 2
        assert all(getattr(c, "value", None) != expected for c in col.controls)


class TestHsgtCardAsOfRow:
    """UIR-F03-002: 北向卡 as_of 日期行渲染条件 (核心缺陷场景: 北向回退 D-1)。"""

    def test_earlier_as_of_appends_date_row(self, mock_i18n_state, mock_app_colors_state) -> None:
        """北向回退 D-1 (as_of ≠ 页头日期) → 卡片追加日期提示行."""
        from ui.components.market_dashboard import _build_hsgt_card
        from ui.i18n import I18n
        from ui.theme import AppColors

        info = HsgtRow(north_money=8000.0, flow="outflow", as_of="20260614")
        card = _build_hsgt_card(info, data_date="20260615")

        col = card.content
        assert len(col.controls) == 4
        assert col.controls[3].value == I18n.get("home_card_as_of").format(date="20260614")
        assert col.controls[3].color == AppColors.TEXT_HINT

    def test_matching_as_of_omits_date_row(self, mock_i18n_state, mock_app_colors_state) -> None:
        """as_of == 页头日期 (双回退/新数据) → 无日期行, 保持 3 控件."""
        from ui.components.market_dashboard import _build_hsgt_card

        info = HsgtRow(north_money=8000.0, flow="outflow", as_of="20260615")
        card = _build_hsgt_card(info, data_date="20260615")

        col = card.content
        assert len(col.controls) == 3

    def test_empty_card_omits_date_row(self, mock_i18n_state, mock_app_colors_state) -> None:
        """UIR-F03-002: 空北向卡即使 as_of 早于页头, 也不出现「暂无数据 + 数据截至」."""
        from ui.components.market_dashboard import _build_hsgt_card
        from ui.i18n import I18n

        info = HsgtRow(north_money=None, flow=None, as_of="20260614")
        card = _build_hsgt_card(info, data_date="20260615")

        col = card.content
        expected = I18n.get("home_card_as_of").format(date="20260614")
        assert len(col.controls) == 2
        assert all(getattr(c, "value", None) != expected for c in col.controls)


class TestBuildConceptCard:
    """_build_concept_card 纯函数测试：验证热门概念卡片渲染。"""

    def test_red_color_uses_up_and_trending_up_icon(self, mock_i18n_state, mock_app_colors_state) -> None:
        """color 含 'red' → is_up=True, color=UP, icon=TRENDING_UP。"""
        from ui.components.market_dashboard import _build_concept_card
        from ui.theme import AppColors

        item = HotConceptRow(name="AI", change="+3.5%", color="red")
        card = _build_concept_card(item)

        assert isinstance(card, ft.Container)
        col = card.content
        # 第 1 项：name
        assert col.controls[0].value == "AI"
        # 第 2 项：Row(Icon, Text)
        row = col.controls[1]
        icon = row.controls[0]
        text = row.controls[1]
        assert icon.icon == ft.Icons.TRENDING_UP
        assert icon.color == AppColors.UP_RED
        assert text.value == "+3.5%"
        assert text.color == AppColors.UP_RED

    def test_green_color_uses_down_and_trending_down_icon(self, mock_i18n_state, mock_app_colors_state) -> None:
        """color 含 'green' → is_down=True, color=DOWN, icon=TRENDING_DOWN。"""
        from ui.components.market_dashboard import _build_concept_card
        from ui.theme import AppColors

        item = HotConceptRow(name="新能源", change="-2.1%", color="green")
        card = _build_concept_card(item)

        col = card.content
        row = col.controls[1]
        icon = row.controls[0]
        assert icon.icon == ft.Icons.TRENDING_DOWN
        assert icon.color == AppColors.DOWN_GREEN

    def test_neutral_grey_color_uses_secondary_and_no_icon(self, mock_i18n_state, mock_app_colors_state) -> None:
        """MINOR-12: 上游 'grey' (涨跌幅 0) → 中性色, 不渲染趋势图标 (仅 Text)."""
        from ui.components.market_dashboard import _build_concept_card
        from ui.theme import AppColors

        item = HotConceptRow(name="银行", change="0.00%", color="grey")
        card = _build_concept_card(item)

        col = card.content
        row = col.controls[1]
        assert len(row.controls) == 1, "中性档不渲染趋势图标"
        text = row.controls[0]
        assert isinstance(text, ft.Text)
        assert text.value == "0.00%"
        assert text.color == AppColors.TEXT_SECONDARY

    def test_missing_color_is_neutral(self, mock_i18n_state, mock_app_colors_state) -> None:
        """MINOR-12: item 无 color ('') → 中性档 (不再默认判跌), 无图标。"""
        from ui.components.market_dashboard import _build_concept_card
        from ui.theme import AppColors

        item = HotConceptRow(name="x", change="0%")
        card = _build_concept_card(item)

        col = card.content
        row = col.controls[1]
        assert len(row.controls) == 1
        assert row.controls[0].color == AppColors.TEXT_SECONDARY

    def test_unknown_color_is_neutral(self, mock_i18n_state, mock_app_colors_state) -> None:
        """MINOR-12: 未识别颜色 (如 'blue') → 中性档, 不误判为跌。"""
        from ui.components.market_dashboard import _build_concept_card
        from ui.theme import AppColors

        card = _build_concept_card(HotConceptRow(name="x", change="+1%", color="blue"))

        row = card.content.controls[1]
        assert len(row.controls) == 1
        assert row.controls[0].color == AppColors.TEXT_SECONDARY

    def test_missing_name_falls_back_to_dash(self, mock_i18n_state, mock_app_colors_state) -> None:
        """item 无 name → 显示 '--'。"""
        from ui.components.market_dashboard import _build_concept_card

        card = _build_concept_card(HotConceptRow(change="0%"))

        col = card.content
        assert col.controls[0].value == "--"

    def test_missing_change_uses_unknown_sentinel(self, mock_i18n_state, mock_app_colors_state) -> None:
        """item 无 change → 未知哨兵 '--'（中性档仅 Text, 无图标），不得伪装 0.00%。"""
        from ui.components.market_dashboard import _build_concept_card
        from ui.theme import AppColors

        card = _build_concept_card(HotConceptRow(name="x"))

        col = card.content
        row = col.controls[1]
        assert len(row.controls) == 1, "未知档不渲染趋势图标"
        text = row.controls[0]
        assert text.value == "--"
        assert text.color == AppColors.TEXT_SECONDARY

    def test_unknown_sentinel_differs_from_explicit_zero(self, mock_i18n_state, mock_app_colors_state) -> None:
        """显式 '0.00%' 是真实平盘，必须与未知哨兵 '--' 区分渲染。"""
        from ui.components.market_dashboard import _build_concept_card

        unknown = _build_concept_card(HotConceptRow(name="x"))
        zero = _build_concept_card(HotConceptRow(name="x", change="0.00%", color="grey"))

        assert unknown.content.controls[1].controls[0].value == "--"
        assert zero.content.controls[1].controls[0].value == "0.00%"

    def test_unknown_sentinel_ignores_stale_trend_color(self, mock_i18n_state, mock_app_colors_state) -> None:
        """哨兵 '--' 即使携带残留 color='red' 也不得渲染涨/跌图标与趋势色（R21）。"""
        from ui.components.market_dashboard import _build_concept_card
        from ui.theme import AppColors

        card = _build_concept_card(HotConceptRow(name="x", change="--", color="red"))

        row = card.content.controls[1]
        assert len(row.controls) == 1, "未知档不渲染趋势图标"
        assert row.controls[0].value == "--"
        assert row.controls[0].color == AppColors.TEXT_SECONDARY

    def test_col_config_is_6_per_row_on_mobile(self, mock_i18n_state, mock_app_colors_state) -> None:
        """卡片 col 配置：xs=6, sm=4, md=3, lg=2。"""
        from ui.components.market_dashboard import _build_concept_card

        card = _build_concept_card(HotConceptRow(name="x"))

        assert card.col == {"xs": 6, "sm": 4, "md": 3, "lg": 2}


# ============================================================================
# 组件体测试 — 用 attach_fake_page 驱动 MarketDashboard 渲染
# ============================================================================


from tests.unit.ui.component_renderer import (  # noqa: E402
    make_component,
    render_once,
    run_mount_effects,
)


class TestMarketDashboardBody:
    """MarketDashboard 组件体测试：验证 data 解析与布局。"""

    def test_none_data_renders_empty_state(self, mock_i18n_state, mock_app_colors_state) -> None:
        """无参数 → indices/hsgt 为空，hot_concepts 显示 empty 提示。"""
        from ui.components.market_dashboard import MarketDashboard

        component = make_component(MarketDashboard)
        run_mount_effects(component)
        result = render_once(component)

        assert isinstance(result, ft.Column)
        # 第 1 项：indices_row（4 张空卡片）
        indices_row = result.controls[0]
        assert isinstance(indices_row, ft.ResponsiveRow)
        assert len(indices_row.controls) == 4
        # 第 3 项：concepts_section（含 empty 提示）
        concepts_section = result.controls[2]
        concepts_row = concepts_section.controls[1]
        assert len(concepts_row.controls) == 1  # empty 提示

    def test_full_data_renders_indices_and_concepts(self, mock_i18n_state, mock_app_colors_state) -> None:
        """完整 data：3 indices + hsgt + 多个 hot_concepts。"""
        from ui.components.market_dashboard import MarketDashboard

        indices = (
            MarketIndexRow(value="3000", change="+1%", color="RED"),
            MarketIndexRow(value="10000", change="-0.5%", color="GREEN"),
            MarketIndexRow(value="2000", change="+0.3%", color="RED"),
        )
        hsgt = HsgtRow(north_money=5000.0, flow="inflow")
        hot_concepts = (
            HotConceptRow(name="AI", change="+3%", color="red"),
            HotConceptRow(name="新能源", change="-1%", color="green"),
        )
        component = make_component(MarketDashboard, indices=indices, hsgt=hsgt, hot_concepts=hot_concepts)
        run_mount_effects(component)
        result = render_once(component)

        indices_row = result.controls[0]
        assert len(indices_row.controls) == 4  # 3 indices + 1 hsgt
        concepts_section = result.controls[2]
        concepts_row = concepts_section.controls[1]
        assert len(concepts_row.controls) == 2  # 2 concept cards

    def test_mixed_component_dates_renders_as_of_row_on_fallback_card(
        self, mock_i18n_state, mock_app_colors_state
    ) -> None:
        """UIR-F03-002 核心场景: 北向回退 D-1、指数当日 → 北向卡渲染日期行, 指数卡不渲染."""
        from ui.components.market_dashboard import MarketDashboard
        from ui.i18n import I18n

        indices = (
            MarketIndexRow(value="3000", change="+1%", color="RED", as_of="20260615"),
            MarketIndexRow(value="10000", change="-0.5%", color="GREEN", as_of="20260615"),
            MarketIndexRow(value="2000", change="+0.3%", color="RED", as_of="20260615"),
        )
        hsgt = HsgtRow(north_money=5000.0, flow="inflow", as_of="20260614")
        component = make_component(MarketDashboard, indices=indices, hsgt=hsgt, hot_concepts=(), data_date="20260615")
        run_mount_effects(component)
        result = render_once(component)

        indices_row = result.controls[0]
        assert len(indices_row.controls) == 4
        # 指数卡 (as_of == data_date): 3 控件, 无日期行
        for i in range(3):
            assert len(indices_row.controls[i].content.controls) == 3
        # 北向卡 (as_of != data_date): 4 控件, 第 4 项为日期提示行
        hsgt_card = indices_row.controls[3]
        hsgt_col = hsgt_card.content
        assert len(hsgt_col.controls) == 4
        assert hsgt_col.controls[3].value == I18n.get("home_card_as_of").format(date="20260614")

    def test_empty_hot_concepts_shows_empty_hint(self, mock_i18n_state, mock_app_colors_state) -> None:
        """hot_concepts=() → 显示 empty 提示卡片。"""
        from ui.components.market_dashboard import MarketDashboard
        from ui.i18n import I18n

        component = make_component(MarketDashboard, hot_concepts=())
        run_mount_effects(component)
        result = render_once(component)

        concepts_section = result.controls[2]
        concepts_row = concepts_section.controls[1]
        assert len(concepts_row.controls) == 1
        # empty 提示的 Text = I18n.get("home_hot_concepts_empty")
        empty_card = concepts_row.controls[0]
        empty_text = empty_card.content
        assert empty_text.value == I18n.get("home_hot_concepts_empty")

    def test_concept_card_zero_change_renders_neutral(self, mock_i18n_state, mock_app_colors_state) -> None:
        """MINOR-12: 涨跌幅 0 的概念卡 → 中性色, 不渲染趋势图标 (组件层回归)."""
        from ui.components.market_dashboard import MarketDashboard
        from ui.theme import AppColors

        hot_concepts = (HotConceptRow(name="银行", change="0.00%", color="grey"),)
        component = make_component(MarketDashboard, hot_concepts=hot_concepts)
        run_mount_effects(component)
        result = render_once(component)

        concepts_row = result.controls[2].controls[1]
        card = concepts_row.controls[0]
        row = card.content.controls[1]
        assert len(row.controls) == 1, "中性档无趋势图标"
        assert row.controls[0].color == AppColors.TEXT_SECONDARY

    def test_partial_indices_fills_empty_cards(self, mock_i18n_state, mock_app_colors_state) -> None:
        """indices 不足 3 个：缺失部分用 MarketIndexRow() 填充（仍渲染 4 张卡片）。"""
        from ui.components.market_dashboard import MarketDashboard
        from ui.i18n import I18n

        indices = (MarketIndexRow(value="3000", change="+1%", color="RED"),)
        component = make_component(MarketDashboard, indices=indices)
        run_mount_effects(component)
        result = render_once(component)

        indices_row = result.controls[0]
        assert len(indices_row.controls) == 4
        # UX-08: 补位卡无数据 → 显示占位文本 (标题 + 占位, 无 change 行)
        missing_card = indices_row.controls[1]
        missing_col = missing_card.content
        assert missing_col.controls[1].value == I18n.get("home_index_empty")
        assert len(missing_col.controls) == 2

    def test_index_card_shows_empty_placeholder_when_no_data(self, mock_i18n_state, mock_app_colors_state) -> None:
        """UX-08: 上游占位 '-' → 指数卡渲染"暂无数据"占位 (组件层回归)."""
        from ui.components.market_dashboard import MarketDashboard
        from ui.i18n import I18n

        indices = (MarketIndexRow(value="-"), MarketIndexRow(value="1234.56", change="+0.5%"))
        component = make_component(MarketDashboard, indices=indices)
        run_mount_effects(component)
        result = render_once(component)

        indices_row = result.controls[0]
        empty_card = indices_row.controls[0]
        empty_col = empty_card.content
        assert empty_col.controls[1].value == I18n.get("home_index_empty")
        assert len(empty_col.controls) == 2
        # 相邻有数据卡保持 3 控件 (value + change) 不受影响
        data_card = indices_row.controls[1]
        assert len(data_card.content.controls) == 3

    def test_index_card_renders_zero_value_as_data(self, mock_i18n_state, mock_app_colors_state) -> None:
        """UX-08: 真实零值 '0.00' → 组件层渲染零值 + change 行 (无零值误读)."""
        from ui.components.market_dashboard import MarketDashboard

        indices = (MarketIndexRow(value="0.00", change="0%", color="GREY"),)
        component = make_component(MarketDashboard, indices=indices)
        run_mount_effects(component)
        result = render_once(component)

        indices_row = result.controls[0]
        card = indices_row.controls[0]
        col = card.content
        assert col.controls[1].value == "0.00"
        assert len(col.controls) == 3

    def test_none_hsgt_renders_placeholder(self, mock_i18n_state, mock_app_colors_state) -> None:
        """MINOR-12: hsgt=None → HsgtRow() 默认无数据 → 渲染中性占位 (非着色数值)."""
        from ui.components.market_dashboard import MarketDashboard
        from ui.i18n import I18n
        from ui.theme import AppColors

        component = make_component(MarketDashboard, hsgt=None)
        run_mount_effects(component)
        result = render_once(component)

        indices_row = result.controls[0]
        # hsgt 卡片渲染占位 (标题 + 占位, 无 sub 行)
        hsgt_card = indices_row.controls[3]
        col = hsgt_card.content
        assert col.controls[1].value == I18n.get("home_index_empty")
        assert col.controls[1].color == AppColors.TEXT_SECONDARY
        assert len(col.controls) == 2

    def test_empty_indices_renders_4_cards(self, mock_i18n_state, mock_app_colors_state) -> None:
        """indices=() → 3 张空 index 卡片 + 1 张 hsgt 卡片（共 4 张）。"""
        from ui.components.market_dashboard import MarketDashboard

        component = make_component(MarketDashboard, indices=())
        run_mount_effects(component)
        result = render_once(component)

        indices_row = result.controls[0]
        assert len(indices_row.controls) == 4
